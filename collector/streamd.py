"""Stream daemon (B7): live WS capture from both venues into the stream
archive. This data is unrecoverable — neither venue serves historical
books or full prints — so the daemon's one job is: never lose what it saw,
and mark honestly what it missed (stream_gaps).

    python -m collector.streamd [--db data/hyxstream.duckdb]
                             [--watchlist hyxlab/watchlist.json]
                             [--raw-frames data/raw_frames | --raw-frames '']
                             [--env .env]
                             [--smoke SECONDS]   # bounded run, then exit

Connections (each an independent task; one failing never stops others):
- kalshi-trades: exchange-wide trade firehose (~105 ev/s observed).
- kalshi-books-N: orderbook_delta for open markets of the watchlist's
  `kalshi_series` AND `kalshi_book_series` (books only -- the REST
  collector polls only the first), sharded across connections of at most
  `kalshi_book_shard_max` markets (collector/bookcov.py). Since 2026-10-20
  the set follows market_lifecycle_v2 and is edited in place with
  `update_subscription`; a ticker-set change no longer reconnects. REST
  reconciliation every RECONCILE_SECS is the backstop.
- kalshi-lifecycle: exchange-wide market_lifecycle_v2 (stream_lifecycle).
- kalshi-ticker: exchange-wide ticker channel (stream_ticker).
KXMVE* combos are dropped from both tables unless the watchlist opts in
(`kalshi_ticker_include_mve`, `kalshi_lifecycle_include_mve`). Every Kalshi
text frame is also kept verbatim in hourly compressed files
(collector/rawframes.py), off the DuckDB write path.
- poly-books: market channel for watchlist polymarket_pairs tokens;
  skipped while the pair list is empty (pairs land with B3.5).

Gap discipline: a gap row is written for every reconnect, every Kalshi
seq jump, daemon downtime (mark_startup_gap), and — bounded to the first
frame actually received — every Kalshi ws sequence reset ('seq_reset':
each (re)connect starts a fresh sid/seq, and a process restart loses the
in-process last_recv, so the row starts from the last PERSISTED recv_ts;
S-188 loss class 3). Replay treats books as unknown inside gaps until
the next snapshot.

Writes go to the stream store's own DuckDB (see streamstore.py for why
not the main archive), flushed every FLUSH_SECS.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import os
import signal
import time as _time
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import websockets
import websockets.frames as ws_frames

from collector.bookcov import SHARD_MAX, BookCoverage, Shard
from collector.heartbeat import ConnBeat, HeartbeatBook
from collector.rawframes import RETAIN_DAYS as RAW_RETAIN_DAYS
from collector.rawframes import RawFrameWriter
from collector.venues import kalshi, kalshi_ws, polymarket_ws
from hyxlab.lockid import db_owner_lock_or_reason
from hyxlab.memcap import cgroup_sock_throttled, glibc_arena_heaps, rss_anon_mb
from hyxlab.store import lock_holder, lock_refused
from hyxlab.streamstore import SHARD_SID_STRIDE, StreamStore

FLUSH_SECS = 15.0
# How long the flusher waits before trying again after the FIRST lock refusal
# of an episode, instead of a full FLUSH_SECS (EXP-1391). The holder that
# refuses this daemon is, 263 times in 273 closed episodes over 2026-10-20..27,
# `hyxlab-shadow`'s 20s read poll, which the kernel's lock table measures at
# p50 0.167s / max 0.188s per hold; the collision rate doubled every ~2 days
# with event volume (17 -> 81/day) and each one parked the buffer for a full
# period, 15.9s of span per episode, ~20 min/day of archive lag at 81. One
# retry at this delay resolves a sub-second holder; a longer one (the 10:00Z
# QA walk, a user's transient unit) fails it too and the loop is back on
# FLUSH_SECS, so a long stall costs exactly one extra attach attempt (~20ms
# when refused). Once per episode, not on every failure: the ledger's
# `sample_gap_max_s` is the instrument's resolution and a 2s cadence under a
# long holder would both hammer it and mis-state nothing -- but it would
# also be a second sampling regime inside one episode. The record carries
# `retry_s` when this delay closed it, so a reader differencing a ~2s span
# knows which floor it is looking at (collector.qa._hold_phrase).
LOCK_RETRY_SECS = 2.0
#: A single flush that holds the archive this long gets its own journal
#: line. One flush period: at that length consecutive flushes leave no gap
#: a reader's retry ladder can land in.
LONG_FLUSH_HOLD_S = FLUSH_SECS
STATS_SECS = 300.0
TICKER_REFRESH_SECS = 3600.0  # poly token-set refresh
# Kalshi book-set REST reconciliation, the backstop under the lifecycle
# channel. 15 min, not the old hourly: a 15-minute series lists a market per
# period, so a missed lifecycle frame costs at most one period's book. One
# get_markets call per series, paced by SERIES_PAUSE_S like the old refresh.
RECONCILE_SECS = 900.0
# WHERE in the quarter-hour the periodic walk starts (V2-378, 2026-10-23). The
# walk is ~90 s of GETs that no rate governor sees (p90 105 s, max 128 s on
# 10-23), and the hylshi family-book collector and hyxlab-collect both start on
# the :X0/:X5 marks (the collector's pass runs ~140-190 s). RECONCILE_SECS is a
# multiple of 300, so a walk keeps whatever offset it starts at -- and before
# this the offset was wherever the last restart left it: on 10-23 the walks
# started 131 s, 441 s, then 650 s after a quarter-hour (the last = :X0:50,
# inside a collector pass on every walk). Walks start
# RECONCILE_OFFSET_S after each UTC quarter-hour instead, which (a) puts them in
# the gap between the quarter's pass and the next :X5 one and (b) fixes the
# listing delay of markets that open ON the quarter -- the hourly KXBTCD ladders
# (no `created` lifecycle frame at all) and the 15-minute series (created ~8 h
# ahead, so a restart forgets them), which on 10-23 reached the book set only
# through this walk, 3.6 / 9.0 / 12.3 min after opening depending on the
# restart. Here: offset + one walk, ~4.5 min, every day.
RECONCILE_OFFSET_S = float(os.environ.get("HYXLAB_RECONCILE_OFFSET_S", "180"))
# An added market's book needs a snapshot. If none arrives this long after
# `add_markets` (the docs do not say add_markets sends one), ask for it with
# `get_snapshot`. The counters `books_snap_auto` / `books_snap_requested`
# say which the venue actually does.
SNAPSHOT_WAIT_S = 10.0
# Coalesce lifecycle adds for this long before sending one update command,
# so a burst of listings is one command, not one per market (code 27 is a
# per-subscription command rate limit).
BOOK_BATCH_S = 1.0
# How long a quiet books shard has to answer its liveness probe (one
# `get_snapshot`) before it is declared dead air.
PROBE_WAIT_S = 60.0
# Combos are ~95% of exchange-wide markets (1,217,514 of 1,259,025 traded on
# 2026-10-20) and would dominate the ticker and lifecycle tables. Raw frames
# keep them regardless.
MVE_PREFIX = "KXMVE"
POLY_PING_SECS = 10.0
# Polymarket subscription probe (EXP-2007, see collector.heartbeat): a
# connection with no data frame and no probe answer for this long sends a
# dynamic re-subscribe of its held set; the venue answers "NO NEW ASSETS"
# (intact) or re-sends books for assets it had dropped. 30 s means every
# fully silent minute carries at least one answered probe, and a busy
# connection never sends one. The answer is expected inside the wait below.
POLY_PROBE_QUIET_S = 30.0
POLY_PROBE_WAIT_S = 10.0
POLY_TOP_MARKETS = 50  # busiest books streamed even without verified pairs
BACKOFF_MAX = 60.0
# Reconnect a Kalshi channel that goes silent this long. Both channels
# chatter continuously (trades ~105 ev/s exchange-wide; books across
# ~500 open tickers), so real silence means a half-dead connection:
# WS pings keep the TCP session alive while the subscription is gone,
# and recv() otherwise blocks forever — the trades channel came back
# from a 07:00Z reconnect unsubscribed and archived zero trades for
# 75+ minutes with no error (2026-08-13).
DEAD_AIR_SECS = 300.0
# Channels that are legitimately quieter. The exchange-wide lifecycle stream
# is driven by listings and determinations; the 15-minute series alone put
# several on it every 15 minutes, so 20 min of silence is still a dead
# subscription, but 5 min need not be. (A quiet BOOKS shard is probed rather
# than given a longer timeout -- see PROBE_WAIT_S.)
DEAD_AIR_BY_CHANNEL = {"lifecycle": 1200.0}
# Space the per-series ticker-refresh calls apart (see open_tickers).
# 1.0s since 2026-10-23 (was 0.35): the book walk grew from 32 to 76 series
# and a staging boot at 0.35s drew six 429s in ~30s on a key the live
# trader and the hylshi collector share. The same pause now spaces PAGES
# within a series too (KXNCAAFSPREAD alone lists >2,000 open markets).
SERIES_PAUSE_S = float(os.environ.get("HYXLAB_SERIES_PAUSE_S", "1.0"))
# One series' open-market walk: Kalshi's largest /markets page, and enough
# pages that no series this daemon books comes near the end. The old walk
# took get_markets' default 10 x 200 and silently kept the first 2,000.
OPEN_TICKERS_PAGE = 1000
OPEN_TICKERS_MAX_PAGES = 100
# A restart boots the book set from the last reconciliation's result when it
# is at most this old, so a restart costs no REST burst at all; the first
# reconciliation then runs at the next phase-locked slot (RECONCILE_OFFSET_S),
# but not sooner than BOOT_RECONCILE_MIN_S, so a crash loop cannot become a
# walk loop.
TICKER_CACHE_MAX_AGE_S = 3600.0
BOOT_RECONCILE_MIN_S = 120.0
# Retry waits when a book task's subscription set comes back EMPTY (venue
# REST down at boot); the last rung repeats until the set is non-empty.
# Subscribing empty captures nothing — and the hourly in-loop refresh may
# never fire if the venue drops the empty subscription — so neither book
# task ever subscribes with an empty set.
EMPTY_SET_RETRY_LADDER = (10, 30, 60, 120)

# Flush-stall ledger. A failed flush is already journalled, but the journal
# is the WRONG instrument for the question "how long does the backlog get":
# it records only the FAILURES, never the success that ends an episode, so a
# duration read off it is an interpolation between the first and last failure
# line; it rolls at the host's retention (7d here); and it is per-boot-session
# text nothing downstream can aggregate. (The ledger fixes the aggregation and
# the end time; it does NOT give a short hold a duration -- it samples only
# when it has rows to write, and cannot resolve below that spacing, which is
# what `hold_lower_s` and `sample_gap_max_s` publish. A SAMPLE IS A FLUSH THAT
# OPENED THE FILE: a tick with an empty buffer never attaches and so is
# evidence about nothing, which is why the flusher gates `ok()` on
# `FlushOutcome.touched` (EXP-1390, mistakes #103). Nothing here bounds the
# gap between the lock being taken and the first sample that noticed, so an
# episode's span is NOT an upper bound on a hold -- only the holder measures
# that.) Measured over the 7 days to
# 2026-09-11 -- 101 episodes, 76 of them a single failed flush whose ~15s span
# is this ledger's floor rather than a stall length, three ~30 min,
# and TWO of those three reached SPILL_CAP (34,691 and 286 rows moved to the
# sidecar) -- so the tail this ledger exists to bound is real and recurring,
# and the cause is a long-lived READ-ONLY reader: a duckdb read-only handle
# takes a shared lock the writer cannot upgrade past (the 09-09 and 09-10
# episodes name `simulator.shadow` as the holder).
STALL_LOG = "data/stream_stalls.jsonl"
# A stall that outlives the daemon (OOM, restart, host crash) must still be
# on disk, so an episode past this age writes an interim `open` record and
# refreshes it at this cadence. Short episodes -- the 75% that are one failed
# flush -- write exactly one `closed` record and nothing else, so the quiet
# case stays quiet. 300s is well inside the ~30 min tail above and 20x
# FLUSH_SECS, i.e. it cannot fire for the common case.
STALL_HEARTBEAT_S = 300.0

# Wall-clock the SHUTDOWN drain is allowed to spend flushing, and the reason
# a shutdown path needs one at all: systemd stops this unit with SIGTERM and
# SIGKILLs whatever is left `TimeoutStopSec` later. Until 2026-09-18 the unit
# set no `TimeoutStopSec`, so that deadline was systemd's default 90s -- a
# number nothing in this repo had written down, let alone budgeted against.
#
# The drain's cost is `rows / StreamStore.FLUSH_ROWS_PER_S` (7,100/s,
# measured), so 90s bought ~639,000 rows, and the drain's OWN bound is much
# larger than that: `flush()` writes the buffer AND the whole sidecar in one
# transaction, and the sidecar is unbounded -- the 7h poly-sweep wedge its
# own comment prices is 6.3M rows, ~890s, 10x the deadline. Measured
# end-to-end at 2M rows: 285.6s.
#
# What a SIGKILL mid-drain costs is the point. DuckDB rolls the transaction
# back and the sidecar survives (it is unlinked only after commit) -- but
# `flush()` has already moved the in-memory buffers into locals by then, and
# SIGKILL runs no `except BaseException` to put them back and no `spill_all`
# to save them. Up to SPILL_CAP rows (~27 min of tape) die with no gap row
# to mark the hole, which is precisely the loss `_final_drain` exists to
# prevent. So the drain now REFUSES a flush it cannot finish and spills
# instead: `spill_all` moved the same 400,000 rows in 1.11s against
# `flush()`'s 56.46s (51x), is equally lossless, and the next boot drains
# the sidecar ahead of the buffer, by design.
#
# 90s is a deliberate 1.6x over the in-memory worst case (SPILL_CAP/
# FLUSH_ROWS_PER_S = 56.3s), so a full buffer ALWAYS flushes and only a
# sidecar backlog can trip the refusal. `TimeoutStopSec=180` in the unit is
# 2x this, leaving the rest of the stop path -- websocket close, task
# cancellation, a periodic flush still in flight on its worker thread -- a
# budget of its own. `tests/test_drain_budget.py` pins both ratios.
#
# 2026-10-23, coverage expansion: the figures above are the `executemany`
# era. The staged-CSV insert raised FLUSH_ROWS_PER_S to 100,000 (half the
# slowest temp-DB reading; see its comment), so a SPILL_CAP buffer (2M
# rows since the same date) flushes in ~20s and 90s buys ~9M rows. The budget is deliberately NOT cut
# to match: the new rate is a temp-database measurement until it is
# re-measured on the live file, and an over-generous budget only means a
# drain is attempted that would have been declined -- inside a
# TimeoutStopSec that still leaves 90s for the rest of the stop path,
# including the raw-frame writer's close (RAW_CLOSE_S).
DRAIN_BUDGET_S = 90.0

# How long the shutdown drain will wait for a PERIODIC flush to get out of
# its way, out of the budget above.
#
# `flusher()` runs `store.flush()` via `asyncio.to_thread`, and `run()`'s
# `finally` cancels that task before calling `_final_drain`. Cancelling a
# task awaiting `to_thread` returns in 0.00s while the worker thread keeps
# running -- it is joined only at interpreter exit (measured 2026-09-18).
# So without a lock the drain writes CONCURRENTLY with a flush already in
# flight, on one buffer and one sidecar: measured, 400 sidecar rows became
# 800 archived rows, and a 60-row `spill_all` was deleted by the in-flight
# flush's post-commit unlink -- absent from archive, sidecar and buffer
# alike, with the gap rows that would have marked the hole sitting in the
# same lost batch. `StreamStore._flush_lock` closes that; this is the
# drain's half, because it CANNOT wait forever -- SIGKILL arrives
# `TimeoutStopSec` after SIGTERM whether the flusher finished or not.
#
# The wait is charged against DRAIN_BUDGET_S rather than added to it: a
# drain that waited 30s has 30s less to write in, since the deadline runs
# from SIGTERM. 30s leaves 60s = 6,000,000 rows at the post-2026-10-23
# rate (426,000 at the old one), still over the SPILL_CAP buffer (20s at
# 2M rows; 56.3s at 400k then) the drain is REQUIRED to flush, so waiting never turns an
# ordinary restart into a sidecar handoff. `tests/test_flush_concurrency.py`
# pins that composition and the unit's `TimeoutStopSec` covers the sum.
DRAIN_LOCK_WAIT_S = 30.0

# The raw-frame writer's close on the stop path: drain its queue and close
# the hour's files. Runs AFTER the final drain, inside the TimeoutStopSec
# margin over DRAIN_BUDGET_S (180 - 90 s). The queue is bounded at 64 MB of
# frame text, which zstd compresses in well under a second, so this is a
# ceiling for a stalled disk, not an expected duration.
RAW_CLOSE_S = 10.0


def load_env(path: str | Path = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines, no quoting; existing
    environment wins (systemd EnvironmentFile= takes this same file)."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _log(msg: str) -> None:
    print(f"[streamd] {datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


def flush_holds_clause(holds: tuple[int, float, float]) -> str:
    """`flush_hold=<flushes>/<total s>/<max s>`: what this daemon's own write
    attaches held `hyxstream.duckdb` for since the last stats line. The
    owner is the file's largest holder and was its only unmeasured one
    (mistakes #211); a reader's `contended_n` is this number seen from the
    other side."""
    n, total, worst = holds
    return f"flush_hold={n}/{total:.1f}/{worst:.1f}"


def flush_steps_clause(steps: tuple[float, float, float, float]) -> str:
    """`flush_steps=<stage in hold>/<load>/<commit>/<close>`: the period's
    `flush_hold` seconds by what the flush was doing (2 decimals: a step is
    tenths of a second a flush). The remainder is the sidecar's parse."""
    return "flush_steps=" + "/".join(f"{s:.2f}" for s in steps)


def long_flush_line(held_s: float | None, rows: int) -> str | None:
    """The journal line for ONE flush that held the archive a whole flush
    period or more, else None. A flush that never opened the file
    (`held_s` None) held nothing and prints nothing."""
    if held_s is None or held_s < LONG_FLUSH_HOLD_S:
        return None
    return f"long flush: held {held_s:.1f}s for {rows} rows"


#: How often `Daemon.loop_watch` asks the event loop for a turn. The tick is
#: the instrument's RESOLUTION (#92): a stall of S seconds delays the wake it
#: overlaps by between `S - LOOP_TICK_S` and S, so a reading is a LOWER bound
#: on the stall and at most one tick short of it; a stall shorter than a tick
#: can fall wholly between two wakes and read 0.
LOOP_TICK_S = 0.25
#: A wake this late is counted on the stats line (`loop_lag=<max>/<n>`).
LOOP_LATE_S = 1.0
#: A wake this late gets its own journal line, with the clock time a reader
#: needs to pair it with the connection drops that follow it. Under the
#: websocket keepalive (20 s ping, 20 s timeout) by an order of magnitude:
#: what this is for is the question "was the loop reading its sockets when
#: the venues hung up", and a stall far short of the timeout still answers it.
LOOP_STALL_LOG_S = 2.0


class LoopLagWatch:
    """How late the event loop ran a timer it was asked to run, per stats
    period: the one reading that says whether this daemon was READING its
    sockets.

    Why it exists (mistakes #220): since the 2026-10-23 coverage expansion
    ~95% of this daemon's `ConnectionClosedError: no close frame received or
    sent` drops land in 08-15Z (26-113 a day against 0-12 outside it), on
    EVERY connection of BOTH venues alike -- so the common factor is this
    process or this box, not a venue. The journal could refute a lossy path
    (the REST units saw one network error in the same hours) and the
    daemon's own 429 retries (they run on worker threads and do not line up),
    and could say nothing about the remaining suspect, because every stall
    instrument here measures the FLUSH thread. Every receive loop, every
    keepalive pong and every socket read runs on the event loop; a loop that
    stops for seconds is a slow consumer to 26 servers at once.

    Takes no lock: `note` and `take` both run on the loop thread.
    """

    def __init__(self) -> None:
        self._ticks = 0
        self._max = 0.0
        self._late = 0

    def note(self, lag_s: float) -> None:
        self._ticks += 1
        self._max = max(self._max, lag_s)
        if lag_s >= LOOP_LATE_S:
            self._late += 1

    def take(self) -> tuple[float, int] | None:
        """`(worst lag, wakes late by LOOP_LATE_S or more)` since the last
        call, and reset. None when no tick ran -- an unwatched period is
        unmeasured, never a clean 0.0 (#91)."""
        if not self._ticks:
            return None
        out = (self._max, self._late)
        self._ticks, self._max, self._late = 0, 0.0, 0
        return out


def loop_lag_clause(lag: tuple[float, int]) -> str:
    """`loop_lag=<worst s>/<wakes >= LOOP_LATE_S late>` for the period: a
    lower bound on the longest time the event loop went without running,
    at most `LOOP_TICK_S` short of it."""
    worst, late = lag
    return f"loop_lag={worst:.2f}/{late}"


def loop_stall_line(lag_s: float) -> str | None:
    """The journal line for ONE wake that came `LOOP_STALL_LOG_S` or more
    late, else None."""
    if lag_s < LOOP_STALL_LOG_S:
        return None
    return (
        f"loop stall: the event loop ran {lag_s:.1f}s late"
        " (no socket was read and no pong sent for at least that long)"
    )


#: A whole-universe silence this long is counted on the stats line
#: (`rx_gap=<max>/<n>`). The daemon receives ~7,000 frames a second across 26
#: connections of two venues, so two seconds with none on ANY of them is not
#: a quiet market.
RX_SILENT_S = 2.0
#: A silence this long gets its own journal line when it ENDS, at the clock
#: time a reader needs to pair it with whatever stopped the path.
RX_SILENCE_LOG_S = 5.0


class RxSilenceWatch:
    """The longest time NO connection delivered a frame, per stats period:
    the reading that says the PATH stopped, as `LoopLagWatch` says the
    process did.

    Why it exists: from 2026-11-20 16:34Z, 1.3% of trades were archived 5-15 s
    late on both venues, QA's latency check went red, and two passes read it
    as a degraded link. It was a ~10 s total loss of the path every ~308 s --
    the box's own WiFi background scan, 300 s after the last one completed
    (9 scans of 9 against a gateway ping, 2026-11-21 14:20-15:02Z; 0 of 8.1M
    trades late on the other radio). No socket drops in 10 s (the keepalive
    is 20 s + 20 s) and TCP delivers the backlog, so nothing here counted
    it: no GAP row, no reconnect, `loop_lag` flat, the received totals whole.
    221 such holes in 22 h were visible only as `recv_ts - src_ts`, which
    takes an archive attach to read and needs the venue's clock.

    `frames` is bumped by the receive loops; `note` runs on `loop_watch`'s
    tick and sees whether it moved. The reading is the time between the tick
    that last saw a frame and the tick that next saw one: an UPPER bound on
    the silence, at most two ticks over it, and one tick (`LOOP_TICK_S`)
    when frames never stopped. A stalled LOOP stops the ticks and the reads
    alike and so reads as a silence too -- read `loop_lag` beside it.

    Takes no lock: every caller runs on the loop thread.
    """

    def __init__(self) -> None:
        self.frames = 0
        self._seen = 0
        self._last_rx: float | None = None
        self._ticks = 0
        self._max = 0.0
        self._n = 0

    def note(self, now: float) -> float | None:
        """One tick at loop time `now`. Returns the silence that just ENDED
        (None when no frame arrived since the last tick, or on the first
        frame ever -- there is no earlier frame to measure from)."""
        self._ticks += 1
        if self.frames == self._seen:
            return None
        self._seen = self.frames
        ended = None
        if self._last_rx is not None:
            ended = now - self._last_rx
            self._max = max(self._max, ended)
            if ended >= RX_SILENT_S:
                self._n += 1
        self._last_rx = now
        return ended

    def take(self, now: float) -> tuple[float, int] | None:
        """`(longest silence, silences of RX_SILENT_S or more that ended)`
        since the last call, and reset. A silence still OPEN at `now` is in
        the maximum (a dead path must not print as its last good period) and
        is counted in the period it ends in. None when no tick ran or no
        frame was ever received -- unmeasured, never a clean 0.0 (#91)."""
        if not self._ticks or self._last_rx is None:
            self._ticks = 0
            return None
        out = (max(self._max, now - self._last_rx), self._n)
        self._ticks, self._max, self._n = 0, 0.0, 0
        return out


def rx_gap_clause(gap: tuple[float, int]) -> str:
    """`rx_gap=<longest s>/<silences >= RX_SILENT_S>` for the period."""
    worst, n = gap
    return f"rx_gap={worst:.2f}/{n}"


def rx_silence_line(silence_s: float | None) -> str | None:
    """The journal line for ONE whole-universe silence of `RX_SILENCE_LOG_S`
    or more, printed when the first frame after it arrives; else None."""
    if silence_s is None or silence_s < RX_SILENCE_LOG_S:
        return None
    return (
        f"rx silence: no frame on any connection for {silence_s:.1f}s"
        " (the path or the loop, not a venue -- read loop_lag and HOSTNET)"
    )


#: Connections whose every frame is timed against the venue's send clock on
#: the stats line. The same two the lag ledger reads (`collector.rawlag`):
#: one connection each, a few to ~1,100 frames a second -- the books shards
#: are the hot path and trades reads within ~0.2 s of them (2026-11-22).
RECV_LAG_CHANNELS = ("trades", "ticker")


class RecvLagWatch:
    """Receive time minus the venue's `sending_ts_ms`, per watched channel
    and stats period: `rx_lag=trades:<p50>/<p99>/<frames>,ticker:...`.

    Why it exists: the hourly lag ledger (mistakes #232) reads the RAW FRAME
    files, and under 6 GB free the raw copy yields the disk (#227) -- from
    2026-11-22 09:50Z every hour was `UNMEASURED` exactly while the path was
    worst and the Sunday slate was coming. The daemon holds both clocks for
    every frame it parses, whether or not a copy is kept.

    The lag includes this box's clock error against the venue's (NTP is not
    verified here): read a STEP, or a p99 seconds over its p50, never the
    last 10 ms. Quantiles are `rawlag._q`'s, so the two readings compare.

    Takes no lock: every caller runs on the loop thread.
    """

    def __init__(self, partition: bool = False) -> None:
        self._lags: dict[str, array] = {}
        #: EDG-153, HYXLAB_STREAM_RXLAG_PARTITION: pick the two order
        #: statistics by numpy selection instead of a full `sorted()`. Same
        #: values exactly (the same rank of the same samples); the sort is a C
        #: call that holds the GIL on the loop thread for 0.09-0.29 s at the
        #: 0.6-1.4M samples a busy period now carries.
        self.partition = partition

    def note(self, channel: str, recv_ts: datetime, sending_ts_ms: object) -> None:
        """One parsed frame. A channel not watched, or a frame with no usable
        send time (a control ack, a truncated frame), is not a sample."""
        if channel not in RECV_LAG_CHANNELS:
            return
        if isinstance(sending_ts_ms, bool) or not isinstance(sending_ts_ms, (int, float)):
            return
        lags = self._lags.get(channel)
        if lags is None:
            lags = self._lags[channel] = array("d")
        lags.append(recv_ts.timestamp() - sending_ts_ms / 1000.0)

    def take(self) -> dict[str, tuple[float, float, int]] | None:
        """`{channel: (p50 s, p99 s, frames)}` since the last call, and
        reset. None when no watched frame carried a send time -- unmeasured,
        never a clean 0.0 (#91); a channel with no sample is absent."""
        taken, self._lags = self._lags, {}
        out: dict[str, tuple[float, float, int]] = {}
        for channel, lags in taken.items():
            n = len(lags)
            i50, i99 = min(n - 1, int(0.5 * n)), min(n - 1, int(0.99 * n))
            if self.partition:
                import numpy as np  # only a daemon with the key on pays the import

                vals = np.frombuffer(lags, dtype=np.float64).copy()
                vals.partition([i50, i99])
                out[channel] = (float(vals[i50]), float(vals[i99]), n)
                continue
            srt = sorted(lags)
            out[channel] = (srt[i50], srt[i99], n)
        return out or None


def recv_lag_clause(lags: dict[str, tuple[float, float, int]]) -> str:
    """`rx_lag=<channel>:<p50 s>/<p99 s>/<frames>,...` in a fixed order."""
    return "rx_lag=" + ",".join(
        f"{c}:{lags[c][0]:.2f}/{lags[c][1]:.2f}/{lags[c][2]}" for c in sorted(lags)
    )


# -- feed options (EDG-153) ----------------------------------------------------
# Four changes, each OFF unless its environment key is set, so a merge alone
# changes nothing: (1) the venue's dedicated market-data host with the general
# host as fallback, (2) a timed websocket ping per connection, (3) a stamp at
# frame ARRIVAL beside `recv_ts`, published as the hold between the two, and
# (4) the stall instruments plus one blocking call taken off the loop. Every
# reading goes to the stats line or the journal; no stored column, raw-frame
# line or table changes meaning, and `recv_ts` is stamped where it always was.
# Keys are read from the process environment, which `load_env` fills from the
# unit's `.env` without overriding what systemd set (a drop-in's
# `Environment=` wins).

#: Seconds a ping waits for its pong before it is counted as a timeout. The
#: connection itself is websockets' keepalive's to close (20 s + 20 s); this
#: reading never closes anything.
PING_WAIT_S = 10.0
#: `rx_hold` histogram: 0.1 ms bins to 2 s, then one overflow bin (the exact
#: maximum is kept beside it).
RX_HOLD_BIN_S = 0.0001
RX_HOLD_BINS = 20_000
#: A gen-2 collection this long gets its own journal line, at its clock time.
GC_PAUSE_LOG_S = 0.25
#: The stall sampler's own wake period, and the least time between two of its
#: journal lines (a stall storm prints one line per this many seconds).
STALL_SAMPLE_TICK_S = 0.05
STALL_SAMPLE_MIN_GAP_S = 10.0


def _env_float(env, key: str, default: float, bad: list[str]) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        bad.append(f"{key}={raw!r} is not a number; using {default:g}")
        return default
    if v < 0 or v != v:
        bad.append(f"{key}={raw!r} is negative; using {default:g}")
        return default
    return v


def _env_wss(env, key: str, bad: list[str]) -> str | None:
    url = (env.get(key) or "").strip()
    if not url:
        return None
    if not url.startswith("wss://"):
        bad.append(f"{key}={url!r} is not a wss:// URL; ignored")
        return None
    return url


def _env_flag(env, key: str, bad: list[str]) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    bad.append(f"{key}={raw!r} is not a flag; off")
    return False


@dataclass(frozen=True)
class FeedConfig:
    """The EDG-153 keys. `FeedConfig()` is the pre-EDG-153 daemon exactly."""

    #: HYXLAB_KALSHI_WS_MD_URL -- market-data host for trades/ticker/books/lifecycle.
    md_url: str | None = None
    #: HYXLAB_KALSHI_WS_MD_CHANNELS -- which of those four move (comma list).
    md_channels: frozenset[str] = kalshi_ws.MARKET_DATA_CHANNELS
    #: HYXLAB_KALSHI_WS_MD_SIGN_PATH -- the signed path on that host, when it
    #: is not the URL's own path.
    md_sign_path: str | None = None
    #: HYXLAB_KALSHI_WS_USER_URL -- `fill`/`user_orders` host (no connection
    #: of this daemon carries either channel today).
    user_url: str | None = None
    #: HYXLAB_KALSHI_WS_PRIMARY_RETRY_S -- after a fallback, seconds before a
    #: reconnect tries the configured host again.
    primary_retry_s: float = 900.0
    #: HYXLAB_KALSHI_WS_PING_S -- seconds between timed pings per connection; 0 off.
    ping_s: float = 0.0
    #: HYXLAB_STREAM_ARRIVAL_STAMP -- stamp each message when its last byte
    #: reaches the process; publish `rx_hold` (arrival -> recv_ts).
    arrival_stamp: bool = False
    #: HYXLAB_STREAM_GC_WATCH -- time every cyclic-GC collection.
    gc_watch: bool = False
    #: HYXLAB_STREAM_STALL_STACK_S -- loop silence (s) that makes the sampler
    #: thread print where the main thread is; 0 off.
    stall_stack_s: float = 0.0
    #: HYXLAB_STREAM_RXLAG_PARTITION -- `rx_lag` quantiles by numpy selection
    #: instead of a full sort ON THE LOOP (same values, ~20x less time).
    rxlag_partition: bool = False

    @classmethod
    def from_env(cls, env=None) -> tuple[FeedConfig, list[str]]:
        """(config, complaints). A bad value is the default plus a complaint,
        never an exception: a typo in a drop-in must not stop the recorder."""
        env = os.environ if env is None else env
        bad: list[str] = []
        md_url = _env_wss(env, "HYXLAB_KALSHI_WS_MD_URL", bad)
        user_url = _env_wss(env, "HYXLAB_KALSHI_WS_USER_URL", bad)
        chans_raw = (env.get("HYXLAB_KALSHI_WS_MD_CHANNELS") or "").strip()
        md_channels = kalshi_ws.MARKET_DATA_CHANNELS
        if chans_raw:
            asked = {c.strip() for c in chans_raw.split(",") if c.strip()}
            unknown = asked - kalshi_ws.MARKET_DATA_CHANNELS
            if unknown:
                bad.append(f"HYXLAB_KALSHI_WS_MD_CHANNELS names {sorted(unknown)}; ignored")
            md_channels = frozenset(asked & kalshi_ws.MARKET_DATA_CHANNELS)
        sign = (env.get("HYXLAB_KALSHI_WS_MD_SIGN_PATH") or "").strip() or None
        if sign is not None and not sign.startswith("/"):
            bad.append(f"HYXLAB_KALSHI_WS_MD_SIGN_PATH={sign!r} does not start with '/'; ignored")
            sign = None
        cfg = cls(
            md_url=md_url,
            md_channels=md_channels,
            md_sign_path=sign,
            user_url=user_url,
            primary_retry_s=_env_float(env, "HYXLAB_KALSHI_WS_PRIMARY_RETRY_S", 900.0, bad),
            ping_s=_env_float(env, "HYXLAB_KALSHI_WS_PING_S", 0.0, bad),
            arrival_stamp=_env_flag(env, "HYXLAB_STREAM_ARRIVAL_STAMP", bad),
            gc_watch=_env_flag(env, "HYXLAB_STREAM_GC_WATCH", bad),
            stall_stack_s=_env_float(env, "HYXLAB_STREAM_STALL_STACK_S", 0.0, bad),
            rxlag_partition=_env_flag(env, "HYXLAB_STREAM_RXLAG_PARTITION", bad),
        )
        return cfg, bad

    def describe(self) -> str | None:
        """One journal line of what is ON, or None for the default daemon."""
        on = []
        if self.md_url:
            chans = ",".join(sorted(self.md_channels)) or "none"
            on.append(f"md_host={kalshi_ws.host_of(self.md_url)} for {chans}")
            if self.md_sign_path:
                on.append(f"md_sign_path={self.md_sign_path}")
            on.append(f"primary_retry_s={self.primary_retry_s:g}")
        if self.user_url:
            on.append(f"user_host={kalshi_ws.host_of(self.user_url)} (no connection uses it)")
        if self.ping_s:
            on.append(f"ping_s={self.ping_s:g}")
        if self.arrival_stamp:
            on.append("arrival_stamp")
        if self.gc_watch:
            on.append("gc_watch")
        if self.stall_stack_s:
            on.append(f"stall_stack_s={self.stall_stack_s:g}")
        if self.rxlag_partition:
            on.append("rxlag_partition")
        return ("feed options (EDG-153): " + "; ".join(on)) if on else None


class WsRttWatch:
    """Websocket ping -> pong round trip per connection group and stats period:
    `ws_rtt=<group>:<min>/<p50>/<max>/<pongs>/<timeouts>,...` in ms.

    Why (hylshi EDG-150): `recv_ts - sending_ts_ms` mixes the path with this
    box's clock error against the venue's, and that error moved 68 ms across
    boots under a "synced" SNTP client -- the floor of every lag reading here is
    a clock reading. A round trip needs one clock, ours, so half of it bounds
    the one-way path with no clock in it. It does include this event loop: the
    pong is timed when the transport hands its bytes over, so a stalled loop
    lengthens it -- read `loop_lag` beside it, and the MINIMUM as the path.

    Takes no lock: every caller runs on the loop thread."""

    def __init__(self) -> None:
        self._rtt: dict[str, list[float]] = {}
        self._timeouts: dict[str, int] = {}

    def note(self, group: str, rtt_s: float) -> None:
        self._rtt.setdefault(group, []).append(rtt_s)

    def timeout(self, group: str) -> None:
        self._timeouts[group] = self._timeouts.get(group, 0) + 1

    def take(self) -> dict[str, tuple[float, float, float, int, int]] | None:
        """`{group: (min s, p50 s, max s, pongs, timeouts)}` since the last
        call, and reset. None when no ping was answered or timed out -- an
        unpinged period is unmeasured, never 0 ms (#91). A group with only
        timeouts reads NaN for its three times."""
        rtt, self._rtt = self._rtt, {}
        tos, self._timeouts = self._timeouts, {}
        out: dict[str, tuple[float, float, float, int, int]] = {}
        for group in set(rtt) | set(tos):
            vals = sorted(rtt.get(group, ()))
            n = len(vals)
            if n:
                out[group] = (
                    vals[0],
                    vals[min(n - 1, int(0.5 * n))],
                    vals[-1],
                    n,
                    tos.get(group, 0),
                )
            else:
                nan = float("nan")
                out[group] = (nan, nan, nan, 0, tos.get(group, 0))
        return out or None


def ws_rtt_clause(rtt: dict[str, tuple[float, float, float, int, int]]) -> str:
    """`ws_rtt=<group>:<min ms>/<p50 ms>/<max ms>/<pongs>/<timeouts>,...`."""

    def ms(v: float) -> str:
        return "nan" if v != v else f"{v * 1000:.1f}"

    return "ws_rtt=" + ",".join(
        f"{g}:{ms(r[0])}/{ms(r[1])}/{ms(r[2])}/{r[3]}/{r[4]}" for g, r in sorted(rtt.items())
    )


class RxHoldWatch:
    """Time from a message's ARRIVAL in this process to its `recv_ts` stamp,
    over every Kalshi connection, per stats period: `rx_hold=<p50>/<p99>/<max>
    /<frames>` in ms.

    Arrival is the moment the transport handed the daemon the TCP chunk holding
    the message's last byte (`StampedClientConnection.data_received`), before
    websockets parsed, inflated and queued it. `recv_ts` is stamped after
    `ws.recv()` returns (`_kalshi_loop`), so the difference is the inflate, the
    queue and the loop's wait to get round to this connection: the part of
    every lag reading that is THIS daemon. The kernel's socket buffer is still
    before both stamps.

    A fixed-bin histogram, not a sample list: ~7,000 frames a second would make
    a sorted list the very kind of on-loop stall it is here to find.

    Takes no lock: every caller runs on the loop thread."""

    def __init__(self) -> None:
        self._bins = array("L")
        self._n = 0
        self._max = 0.0
        self._reset()

    def _reset(self) -> None:
        self._bins = array("L", [0]) * (RX_HOLD_BINS + 1)
        self._n = 0
        self._max = 0.0

    def note(self, hold_s: float) -> None:
        i = int(hold_s / RX_HOLD_BIN_S) if hold_s > 0 else 0
        self._bins[i if i < RX_HOLD_BINS else RX_HOLD_BINS] += 1
        self._n += 1
        if hold_s > self._max:
            self._max = hold_s

    def take(self) -> tuple[float, float, float, int] | None:
        """`(p50 s, p99 s, max s, frames)` since the last call, and reset. A
        quantile is its bin's LOWER edge (0.1 ms resolution); past the last
        bin it is the exact maximum. None when no frame was stamped."""
        if not self._n:
            return None
        bins, n, worst = self._bins, self._n, self._max
        self._reset()
        out = []
        for q in (0.5, 0.99):
            rank = min(n - 1, int(q * n))
            seen = 0
            for i, c in enumerate(bins):
                seen += c
                if seen > rank:
                    out.append(worst if i == RX_HOLD_BINS else i * RX_HOLD_BIN_S)
                    break
        return out[0], out[1], worst, n


def rx_hold_clause(hold: tuple[float, float, float, int]) -> str:
    """`rx_hold=<p50 ms>/<p99 ms>/<max ms>/<frames>`."""
    p50, p99, worst, n = hold
    return f"rx_hold={p50 * 1000:.1f}/{p99 * 1000:.1f}/{worst * 1000:.1f}/{n}"


class GcPauseWatch:
    """Every cyclic garbage collection, timed through `gc.callbacks`, per stats
    period: `gc=<gen-2 collections>/<longest gen-2 s>/<all generations s>`.

    Why: on this interpreter (CPython 3.14.5, thresholds (2000, 10, 10)) the
    collector is generational and stop-the-world, and a gen-2 pass walks every
    tracked object -- measured offline 2026-11-24, 90 ms at 0.5M tracked
    objects and 232 ms at 2M. A collection holds the GIL whichever thread
    triggered it, so a flush thread's collection stops the receive loop too,
    and nothing else on the stats line can see one: `loop_lag` sees the stall,
    not its cause.

    The callback runs under the GIL on whichever thread collected, so the two
    halves of one collection never interleave with another's."""

    def __init__(self) -> None:
        self._t0: float | None = None
        self._n2 = 0
        self._max2 = 0.0
        self._total = 0.0
        self._lines: list[str] = []
        self._installed = False

    def install(self) -> None:
        if not self._installed:
            import gc

            gc.callbacks.append(self._cb)
            self._installed = True

    def uninstall(self) -> None:
        if self._installed:
            import gc

            with contextlib.suppress(ValueError):
                gc.callbacks.remove(self._cb)
            self._installed = False

    def _cb(self, phase: str, info: dict) -> None:
        if phase == "start":
            self._t0 = _time.perf_counter()
            return
        if self._t0 is None:
            return
        d = _time.perf_counter() - self._t0
        self._t0 = None
        self._total += d
        if info.get("generation") == 2:
            self._n2 += 1
            self._max2 = max(self._max2, d)
            if d >= GC_PAUSE_LOG_S:
                # Buffered, not printed: a print here would run inside the
                # collector's callback, on whatever thread collected.
                self._lines.append(
                    f"gc pause: a gen-2 collection held the interpreter {d:.2f}s"
                    f" (collected {info.get('collected')}) -- read loop_lag"
                )

    def drain_lines(self) -> list[str]:
        out, self._lines = self._lines, []
        return out

    def take(self) -> tuple[int, float, float] | None:
        """`(gen-2 collections, longest gen-2 s, seconds in all collections)`
        since the last call, and reset; None when not installed."""
        if not self._installed:
            return None
        out = (self._n2, self._max2, self._total)
        self._n2, self._max2, self._total = 0, 0.0, 0.0
        return out


def gc_clause(g: tuple[int, float, float]) -> str:
    """`gc=<gen-2 n>/<longest gen-2 s>/<all-generation total s>`."""
    return f"gc={g[0]}/{g[1]:.3f}/{g[2]:.2f}"


class StallSampler:
    """A watchdog THREAD that names what the event loop is doing while it is
    late: when `loop_watch`'s heartbeat is `threshold_s` old, it prints the main
    thread's Python stack and every other thread's innermost frame.

    `loop_lag` says the loop stopped; this says where. Two shapes, told apart
    by the sampler's OWN lateness, which the line carries: a coroutine running
    Python for a long time leaves the GIL to this thread every switch interval,
    so the sample lands mid-stall with a stack naming the coroutine and the
    sampler is on time; a C call or a collection that HOLDS the GIL (a sort, a
    gen-2 pass, a native library call) stops this thread too, so it wakes late
    by about the stall, and the stack shows where the loop resumed -- read `gc=`
    and the other threads' frames for the holder.

    Never raises into the daemon: the thread is a daemon thread, every sample
    is wrapped, and it stops when `stop()` is called or the process exits."""

    def __init__(self, threshold_s: float, beat: Callable[[], float], log: Callable[[str], None]):
        import threading

        self.threshold_s = threshold_s
        self._beat = beat
        self._log = log
        self._stop = threading.Event()
        self._main = threading.main_thread().ident
        self._thread = threading.Thread(target=self._run, name="stall-sampler", daemon=True)
        self.samples = 0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        last_beat: float | None = None
        last_line = -1e9
        while not self._stop.is_set():
            asked = _time.monotonic()
            if self._stop.wait(STALL_SAMPLE_TICK_S):
                return
            now = _time.monotonic()
            late = max(0.0, now - asked - STALL_SAMPLE_TICK_S)
            beat = self._beat()
            age = now - beat
            if (
                age < self.threshold_s
                or beat == last_beat
                or now - last_line < STALL_SAMPLE_MIN_GAP_S
            ):
                continue
            last_beat, last_line = beat, now
            try:
                self._log(self.sample_line(age, late))
                self.samples += 1
            except Exception as exc:  # an instrument must never be the failure
                self._log(f"stall sample failed: {type(exc).__name__}: {exc}")

    def sample_line(self, age: float, late: float) -> str:
        import sys
        import threading
        import traceback

        frames = sys._current_frames()
        main = frames.get(self._main)
        stack = traceback.extract_stack(main, limit=12) if main is not None else []
        where = (
            " < ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in reversed(stack))
            or "?"
        )
        others = []
        names = {t.ident: t.name for t in threading.enumerate()}
        for ident, fr in frames.items():
            if ident in (self._main, threading.get_ident()):
                continue
            code = fr.f_code
            others.append(
                f"{names.get(ident, ident)}@{Path(code.co_filename).name}:{fr.f_lineno}:{code.co_name}"
            )
        shape = "GIL held (C call or GC)" if late >= 0.5 * age else "Python on the loop"
        return (
            f"stall sample: loop silent {age:.2f}s, sampler {late:.2f}s late ({shape});"
            f" main {where}; threads {'; '.join(sorted(others)) or 'none'}"
        )


class StampedClientConnection(websockets.ClientConnection):
    """A client connection that stamps each MESSAGE at arrival: the monotonic
    time the transport delivered the chunk holding its final frame's last byte,
    queued in arrival order for `_kalshi_loop` to pop beside `recv_ts`.

    Only installed when HYXLAB_STREAM_ARRIVAL_STAMP is on (`create_connection=`
    of `websockets.connect`). The queue pairs one stamp with one message
    because websockets' assembler hands messages over in the order their final
    frames were processed, and never drops one; a connection whose reader
    stops reading pauses the transport at the queue's high-water mark, so the
    stamps cannot outgrow the messages."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.arrivals: collections.deque[int] = collections.deque()
        self._chunk_ns = 0

    def data_received(self, data: bytes) -> None:
        self._chunk_ns = _time.monotonic_ns()
        super().data_received(data)

    def process_event(self, event) -> None:
        super().process_event(event)
        if (
            isinstance(event, ws_frames.Frame)
            and event.fin
            and event.opcode in ws_frames.DATA_OPCODES
        ):
            self.arrivals.append(self._chunk_ns)


def feed_clauses(extra: dict) -> str:
    """The EDG-153 stats clauses, in a fixed order, each with its leading
    space: `ws_rtt=`, `rx_hold=`, `gc=`. A missing or None reading is no
    clause."""
    out = ""
    if extra.get("rtt"):
        out += f" {ws_rtt_clause(extra['rtt'])}"
    if extra.get("hold"):
        out += f" {rx_hold_clause(extra['hold'])}"
    if extra.get("gc"):
        out += f" {gc_clause(extra['gc'])}"
    return out


def stats_line(
    prefix: str,
    stats: dict,
    flushed: int | None,
    sock: str | None,
    holds: tuple[int, float, float] | None = None,
    steps: tuple[float, float, float, float] | None = None,
    loop: tuple[float, int] | None = None,
    rx: tuple[float, int] | None = None,
    rxlag: dict[str, tuple[float, float, int]] | None = None,
    extra: dict | None = None,
) -> str:
    """The daemon's periodic / shutdown stats line, rendered in ONE place.

    Two publishers (the `STATS_SECS` report and `shutdown;`) carry the same
    reading; a field added to one and not the other is a wrong number in
    the other (#95). `rss_anon_mb` is read at render time -- the line IS
    the sample -- and it is the daemon's own anonymous RSS, the only
    memory figure the cgroup cannot give (mistakes #134: the 4G cap's
    `memory.current` is mostly the page cache of this daemon's own
    archive writes). An unmeasured sample is None, never 0.0 (#91).
    """
    rss = rss_anon_mb()
    rss_s = "None" if rss is None else f"{rss:.1f}"
    # The split of that RSS the cgroup cannot give either: how much of it is
    # glibc arena retention (memcap.glibc_arena_heaps) -- `arena_mb=<MiB>/<heaps>`.
    arena = glibc_arena_heaps()
    arena_s = "None" if arena is None else f"{arena[1]:.1f}/{arena[0]}"
    # `last flush`: the rows the flush tick just before this line landed --
    # an INSTANT, not the period's total (the old label `flushed N this
    # round` was read as a total; mistakes #168, #92). The period's
    # received totals are the counters in `stats`, differenced by the reader.
    flushed_s = "" if flushed is None else f" (last flush {flushed} rows)"
    sock_s = "" if sock is None else f" {sock}"
    # BEFORE the hold clauses: the digest's STREAMHOLD pattern anchors
    # `flush_hold=`/`flush_steps=` at the END of the line (`health.py`), so a
    # field appended after them would blind the digest of every tree that
    # reads this journal with the older pattern.
    loop_s = "" if loop is None else f" {loop_lag_clause(loop)}"
    rx_s = "" if rx is None else f" {rx_gap_clause(rx)}"
    rxlag_s = "" if rxlag is None else f" {recv_lag_clause(rxlag)}"
    # EDG-153 readings, each present only when its key is on and it measured
    # something; after `rx_lag` and before the hold clauses for the reason
    # given above (and `_STREAMRX_RE` needs `rx_gap=` followed by a space).
    extra_s = "" if not extra else feed_clauses(extra)
    holds_s = "" if holds is None else f" {flush_holds_clause(holds)}"
    # Only beside the total it splits: steps without holds would be a
    # reading with nothing to be a share of.
    steps_s = "" if holds is None or steps is None else f" {flush_steps_clause(steps)}"
    return (
        f"{prefix}stats {stats}{flushed_s} rss_anon_mb={rss_s} arena_mb={arena_s}{sock_s}"
        f"{loop_s}{rx_s}{rxlag_s}{extra_s}{holds_s}{steps_s}"
    )


class SockThrottleWatch:
    """The cgroup's `sock_throttled` counter, as a DELTA per stats line.

    `scripts/cgmem.sh` prints the counter once, at stop, as a total over the
    whole run: `hyxlab-stream`'s 2026-10-10 .. 10-14 run (3d18h) left
    `sock_throttled=441` and the next run (5h56m) left 0, and nothing can
    say WHEN the 441 happened -- during the 02:48Z hold that buffered
    393,435 rows, during a sidecar drain, or spread over four days. The
    kernel throttles a cgroup's sockets when the cgroup is under memory
    pressure (ops.md: this unit lives at its cap against page cache), and a
    throttled socket on a daemon whose job is to RECEIVE is events arriving
    late or a venue closing a slow consumer -- the cost that `max` reclaim
    events alone say nothing about. So the daemon reads its own counter at
    every stats line and publishes the increment beside the event counts it
    may have cost, the way a stall is ledgered next to the flush it failed:
    measured at the victim, with a timestamp the victim holds.

    Unreadable is `?`, never 0 -- a `--smoke` run outside a cgroup, or a
    kernel without the key, must not read as "no throttling".
    """

    def __init__(self, reader: Callable[[], int | None] = cgroup_sock_throttled) -> None:
        self._reader = reader
        self.last: int | None = None

    def note(self) -> tuple[str, int]:
        """`(suffix for the stats line, increment since the last call)`.
        The first call's increment is 0: the counter's past belongs to the
        previous stats period, which was never read, not to this one."""
        cur = self._reader()
        if cur is None:
            self.last = None
            return "sock_throttled=?", 0
        delta = 0 if self.last is None else max(0, cur - self.last)
        self.last = cur
        return f"sock_throttled={cur} (+{delta})", delta


def _venue_clock_note(exc: BaseException, now: datetime) -> str:
    """For a REJECTED handshake, the box clock against the venue's `Date`.

    The 2026-10-05 kalshi outage (mistakes #108) was 56 minutes of
    `HTTP 401` on every handshake from a box clock +41.3s fast, and the
    journal said only "401" -- the cause was found from the timesyncd step
    that ended it. A rejection still carries the venue's `Date` header
    (CloudFront sets it on the 401), so the next skew outage names itself.

    `Date` is WHOLE seconds, floored at the server, and `now` is read after
    the response crossed the network, so `now - Date` is an UPPER bound on
    the box's lead and the lead is at least that minus 1s minus the RTT.
    Published as that interval, never as a bare offset. "" when there is
    no response or no parseable `Date` -- absence is not a zero."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    raw = headers.get("Date") if headers is not None else None
    if not raw:
        return ""
    try:
        venue = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return ""
    if venue.tzinfo is None:
        return ""
    off = (now - venue).total_seconds()
    return f" [box - venue Date {off:+.1f}s; box lead in [{off - 1:+.1f}s - rtt, {off:+.1f}s]]"


async def _fetch_until_nonempty(fetch, channel: str, what: str):
    """Run `fetch` in a thread, retrying on EMPTY_SET_RETRY_LADDER (last
    rung repeats forever) until the result is non-empty."""
    items = await asyncio.to_thread(fetch)
    rung = 0
    while not items:
        wait = EMPTY_SET_RETRY_LADDER[min(rung, len(EMPTY_SET_RETRY_LADDER) - 1)]
        _log(f"{channel}: empty {what}; retrying in {wait}s")
        await asyncio.sleep(wait)
        items = await asyncio.to_thread(fetch)
        rung += 1
    return items


def open_tickers_detail(
    series_list: list[str], pause_s: float = SERIES_PAUSE_S
) -> tuple[set[str], set[str]]:
    """Open market tickers for the given series (REST), and the series whose
    walk did NOT complete -- raised, or ran out of pages with the cursor
    still live. A reconciliation must not read an incomplete series as
    "these markets closed": that is how a 429 would unsubscribe a series.

    `pause_s` spaces the calls APART and, passed through to get_markets,
    the pages within one series. The burst is what matters: measured
    2026-08-02 at 23 series the refresh drew 429s from /markets
    (KXPAYROLLS, KXU3), and on 2026-10-23 a 76-series staging boot at
    0.35s drew six in ~30s. kalshi._get_with_429_retry recovers from
    those, but recovering from a burst we chose to send is worse than not
    sending it: retries land in the same window and the walk stretches out
    anyway, on a key other processes are trading on."""
    out: set[str] = set()
    incomplete: set[str] = set()
    for i, s in enumerate(series_list):
        if i and pause_s:
            _time.sleep(pause_s)
        try:
            markets, truncated = kalshi.get_markets(
                series_ticker=s,
                status="open",
                limit=OPEN_TICKERS_PAGE,
                max_pages=OPEN_TICKERS_MAX_PAGES,
                pause_s=pause_s,
                with_truncated=True,
            )
        except Exception as exc:  # one bad series must not sink the refresh
            _log(f"kalshi-books: ticker refresh failed for {s}: {exc}")
            incomplete.add(s)
            continue
        out.update(m["ticker"] for m in markets)
        if truncated:
            _log(f"kalshi-books: {s} walk TRUNCATED at {len(markets)} markets")
            incomplete.add(s)
    return out, incomplete


@dataclass(frozen=True)
class WalkResult:
    """One periodic reconcile walk, with what it cost on the shared Kalshi
    REST budget -- the half the journal could not give (status 2026-10-24
    03:55Z: a walk's span was inferred from its 429 lines, so a walk that
    drew none had no duration, and the overlap with the collector's :X5 pass
    was argued from a design note's 110-130 s gap rather than read).
    `rate_limit_d`/`unretried_d` are the kalshi ledger's process-wide
    deltas across the walk; this daemon's only REST caller is the walk, so
    the delta is the walk's own."""

    tickers: set[str]
    incomplete: set[str]
    series_n: int
    started: datetime
    ended: datetime
    elapsed_s: float
    rate_limit_d: int
    unretried_d: int


def reconcile_walk(series_list: list[str], pause_s: float = SERIES_PAUSE_S) -> WalkResult:
    """`open_tickers_detail`, timed, with the 429 ledger's delta across it."""
    r0, u0 = kalshi.rate_limit_retries(), kalshi.rate_limit_unretried()
    started = datetime.now(UTC)
    t0 = _time.monotonic()
    tickers, incomplete = open_tickers_detail(series_list, pause_s)
    return WalkResult(
        tickers=tickers,
        incomplete=incomplete,
        series_n=len(series_list),
        started=started,
        ended=datetime.now(UTC),
        elapsed_s=_time.monotonic() - t0,
        rate_limit_d=kalshi.rate_limit_retries() - r0,
        unretried_d=kalshi.rate_limit_unretried() - u0,
    )


def walk_line(w: WalkResult) -> str:
    """The ONE renderer of a walk (mistakes #95): every field of the result
    is on the line, and `tests/test_stream_coverage.py` perturbs each."""
    return (
        f"kalshi-books: reconcile walk {w.elapsed_s:.1f}s"
        f" ({w.started:%H:%M:%S} -> {w.ended:%H:%M:%S}),"
        f" {len(w.tickers)} tickers across {w.series_n} series,"
        f" 429 retried +{w.rate_limit_d} unretried +{w.unretried_d},"
        f" incomplete {len(w.incomplete)}"
    )


def open_tickers(series_list: list[str], pause_s: float = SERIES_PAUSE_S) -> set[str]:
    """`open_tickers_detail` without the completeness half."""
    return open_tickers_detail(series_list, pause_s)[0]


def secs_to_next_reconcile(
    now: float,
    min_s: float = 0.0,
    period: float | None = None,
    offset: float | None = None,
) -> float:
    """Seconds from wall-clock `now` (epoch s) to the first reconciliation
    slot at least `min_s` away. Slots are the epoch times congruent to
    `offset` modulo `period`; the epoch is a UTC quarter-hour boundary, so
    with period 900 a slot is `offset` seconds past :00/:15/:30/:45."""
    period = RECONCILE_SECS if period is None else period
    offset = RECONCILE_OFFSET_S if offset is None else offset
    t = now + min_s
    slot = (t - offset) // period * period + offset
    if slot < t:
        slot += period
    return slot - now


class FlushStalls:
    """Append-only ledger of flush-stall EPISODES (see STALL_LOG).

    One episode = the span from the first failed flush to the next successful
    one. The daemon is the only process that can see both ends, which is the
    whole reason this is written here and not derived by a reader from the
    journal.

    Two record shapes, and the difference is load-bearing:

      closed  the episode ENDED at `at`; `duration_s` is the exact SPAN
              between the two ledger events. That is not the hold, and the
              difference is the instrument's sampling period -- read
              `hold_lower_s`/`period_s` in `_record` before comparing
              durations, especially at the short end where the span is a
              constant.
      open    the episode had lasted `duration_s` as of `at` and the daemon
              had not yet seen it end. It is a LOWER BOUND, never a claim
              that the stall is still running now -- the daemon may have been
              killed a second later, and a reader that treats `open` as
              "ongoing" would report a stall that ended weeks ago as live.

    An episode that ends normally therefore writes `closed` whether or not it
    also wrote heartbeats, and a reader keyed on `started` takes the longest
    record it has for that episode.

    Writes are best-effort: an unwritable ledger must never take down the
    daemon whose one job is not losing what it saw.
    """

    #: Distinct holders retained per episode. Two is the most any episode in
    #: the 250-episode ledger has ever shown; the headroom is for a stall long
    #: enough to outlive several readers, and the bound is what keeps one
    #: record from growing with the stall's duration.
    HOLDERS_MAX = 8

    def __init__(self, path: str | Path | None = None, period_s: float = FLUSH_SECS) -> None:
        # Resolved at WRITE time, never bound here: STALL_LOG is relative to
        # the working directory and the suite patches it (the same default-arg
        # trap `collector.collect.acquire_writer_lock` documents).
        self._path = path
        # The SAMPLING PERIOD this ledger observes holds through, recorded on
        # every episode so a reader can tell a measurement from a bound (see
        # `_record`). Injected rather than read off the module at write time
        # because a record's resolution is whatever the flusher ran at when
        # the episode happened, not whatever the constant says today.
        self._period_s = period_s
        self.started: datetime | None = None
        self.fails = 0
        # The LAST failed attempt of the open episode, and the widest spacing
        # between two consecutive ones. Both are measured; `period_s` above is
        # only what the flusher SLEEPS, and the loop is `sleep(period_s)` THEN
        # the attempt, so the observed spacing is that plus the attempt's own
        # cost plus event-loop lag. Measured 2026-09-29 over the 21 failures of
        # the 02:34:45Z episode: 15.2 s to 93.0 s apart, mean 24.2 s -- so a
        # bound derived from the constant is off by up to 6x (EXP-1390).
        self.last_fail_at: datetime | None = None
        self.sample_gap_max_s = 0.0
        self.peak_pending = 0
        self.spilled = 0
        # The last failure's message, carried onto the CLOSED record too: an
        # episode that ended is the one an operator reads after the fact, and
        # "30 minutes" without "who held the lock" is half the finding.
        self.last_error = ""
        # Distinct lock holders seen during the open episode, resolved to a
        # systemd unit at the moment of the collision (see `observe`).
        self.holders: list[str] = []
        # The quick-retry delay the flusher took after the open episode's
        # first refusal, if it took one (LOCK_RETRY_SECS); None otherwise.
        # Published on the record so a ~2s single-fail span is read against
        # the floor that produced it and not against `period_s`.
        self.retry_s: float | None = None
        self._last_written: datetime | None = None

    def _write(self, rec: dict) -> None:
        path = Path(self._path or STALL_LOG)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError as exc:
            _log(f"stall ledger unwritable ({type(exc).__name__}: {exc})")

    def _record(self, state: str, now: datetime, **extra) -> None:
        assert self.started is not None
        self._write(
            {
                "at": now.isoformat(),
                "state": state,
                "started": self.started.isoformat(),
                "duration_s": round((now - self.started).total_seconds(), 1),
                "fails": self.fails,
                # THE RESOLUTION OF THE INSTRUMENT, and why `duration_s` is not
                # a hold. This ledger learns the archive is unwritable only by
                # ATTEMPTING a flush, and it attempts one every `period_s`. So
                # an episode's span is the hold ROUNDED UP to the next sampling
                # point, and the rounding error is the whole quantity for a
                # short hold: measured 2026-09-27 over this ledger's 275 closed
                # episodes, 254 of them (92%) have `fails == 1` and a span of
                # 18.56s +/- 1.63s -- a CONSTANT, `period_s` plus the ending
                # flush's own duration. Three holds that morning of ~0.1s,
                # 7.141s (the holder's own `held_s`, mistakes #91) and ~0.1s
                # all logged ~19.3s. Nothing distinguished them here.
                #
                # `period_s` IS THE NOMINAL CADENCE AND NOT THE OBSERVED ONE.
                # The flusher sleeps `period_s` and THEN attempts, so a real
                # spacing is that plus the attempt's own cost plus event-loop
                # lag: measured 2026-09-29 over the 21 failures of the
                # 02:34:45Z episode, 15.2 s to 93.0 s apart, mean 24.2 s
                # (EXP-1390). `sample_gap_max_s` is the widest spacing this
                # episode actually saw -- the resolution of the instrument,
                # measured, which is what a reader must difference against.
                "period_s": self._period_s,
                "sample_gap_max_s": round(self.sample_gap_max_s, 1),
                # THE HOLD BOUND IS NOW MEASURED, NOT DERIVED. The file was
                # unwritable at the first failed attempt and at the last, so
                # the hold spanned at least the interval BETWEEN THEM -- two
                # timestamps this ledger holds, and no constant. It used to be
                # `(fails - 1) * period_s`, which read 300.0 s for that same
                # 02:34:45Z episode against a measured 483.1 s: safe, being a
                # lower bound, and wrong by 183 s of a 13-minute exclusion.
                # For the 92% single-fail case both give 0.0 -- the honest
                # reading, and the reason this field is published instead of
                # left to the reader: a single-fail episode bounds the hold
                # ABOVE and says nothing else.
                "hold_lower_s": round(self._hold_lower_s(), 1),
                # The floor a SINGLE-FAIL span sits on when the flusher came
                # back early (EXP-1391): absent/None means every attempt in
                # this episode was `period_s` apart.
                "retry_s": self.retry_s,
                "peak_pending": self.peak_pending,
                "spilled": self.spilled,
                "error": self.last_error,
                # Always present, empty list included: "nothing named a live
                # holder" is a reading (a disk error, or a lock left behind by
                # a dead process), and a key that vanishes in that case would
                # be indistinguishable from an old record written before the
                # field existed.
                "holders": list(self.holders),
                **extra,
            }
        )
        self._last_written = now

    def _hold_lower_s(self) -> float:
        """Seconds the archive is PROVEN to have been unwritable: the span
        from the first failed attempt to the last. 0.0 for a single-fail
        episode, which proves nothing below the sampling gap."""
        if self.started is None or self.last_fail_at is None:
            return 0.0
        return max(0.0, (self.last_fail_at - self.started).total_seconds())

    def arm(self, now: datetime) -> None:
        """Announce that the producer is alive, from now.

        WHY A LEDGER NEEDS AN EPOCH. The reader decides an EMPTY ledger by
        asking the journal whether any flush failed; without an epoch, every
        failure the journal remembers from BEFORE this code was deployed --
        or from before the daemon was restarted onto it -- counts as evidence
        that the producer is dead. The first QA run after any deployment
        would read INERT on a perfectly healthy daemon, which is the alarm a
        producer-liveness check exists to make believable.

        Written on every start and never rotated away by the reader: a daemon
        up for 30 days must still be able to say when it armed, so this record
        is looked up OUTSIDE the reader's window.
        """
        self._write({"at": now.isoformat(), "state": "armed"})

    def observe(self, pending: int, spilled: int, exc: BaseException, now: datetime) -> None:
        """Account one failed flush against the episode, writing nothing.

        Split out of `failed` because the shutdown path needs the accounting
        WITHOUT the heartbeat: `interrupted` writes its own record at the
        same instant, and two records for one episode at the same duration
        leave the reader (which keeps the LONGEST per `started`) picking
        between them on a tie -- where the one it must not pick is the one
        without the handoff count.

        THE HOLDER IS RESOLVED HERE AND CAN BE RESOLVED NOWHERE ELSE. The
        name lives in `/proc/<pid>/cgroup`, which stops existing when the
        holder exits -- so an episode whose holder is not named at the
        collision can never be attributed afterwards. It was not, and the
        cost came due on 2026-09-25: a 3,057 s stall spilled 387,856 rows,
        and the unit responsible was named a pass later by eliminating the
        timers that had NOT fired in the window. That inference happened to
        be right (`hyxlab-divergence`, PID 3026564, confirmed against the
        journal), and it could not have separated any of the three long
        holders this box actually has -- the divergence replay, the shadow
        daemon, and an autonomous pass's own probes -- because DuckDB names
        the holder's EXECUTABLE and all three are `/usr/bin/python3.14`.
        """
        if self.started is None:
            self.started = now
            self.fails = 0
            self._last_written = None
            self.last_fail_at = None
            self.sample_gap_max_s = 0.0
        if self.last_fail_at is not None:
            gap = (now - self.last_fail_at).total_seconds()
            self.sample_gap_max_s = max(self.sample_gap_max_s, gap)
        self.last_fail_at = now
        self.fails += 1
        self.last_error = _short_err(exc)
        # DISTINCT and first-seen order, because a holder CHANGES mid-episode:
        # the 09-20 20:19Z episode was held by PID 2828640 at 300 s and by
        # 2830076 at 600 s, so a single-valued field would have reported
        # whichever end of the stall the reader happened to look at. Capped
        # so a pathological episode cannot grow the record without bound --
        # and the cap also ends the per-failure /proc lookups once reached.
        if len(self.holders) < self.HOLDERS_MAX:
            # Best-effort exactly as the ledger's writes are, and for a
            # stronger reason: the lookup reads a filesystem that is racing
            # the holder's exit, from inside the flush-FAILURE path of the
            # daemon whose one job is not losing what it saw. It may cost an
            # episode its name; it may not cost the tape.
            try:
                who = lock_holder(exc)
            except Exception as exc2:  # noqa: BLE001 — see above
                _log(f"stall holder unresolvable ({type(exc2).__name__}: {exc2})")
                who = None
            if who and who not in self.holders:
                self.holders.append(who)
        self.peak_pending = max(self.peak_pending, pending)
        self.spilled = max(self.spilled, spilled)

    def failed(
        self,
        pending: int,
        spilled: int,
        exc: BaseException,
        now: datetime,
        retry_s: float | None = None,
    ) -> None:
        """One failed flush. Opens an episode if none is open. `retry_s` is
        the early retry the flusher is about to take, recorded on the episode
        so its span is legible (see LOCK_RETRY_SECS)."""
        self.observe(pending, spilled, exc, now)
        assert self.started is not None
        if retry_s is not None:
            self.retry_s = retry_s
        since = self._last_written or self.started
        if (now - self.started).total_seconds() >= STALL_HEARTBEAT_S and (
            now - since
        ).total_seconds() >= STALL_HEARTBEAT_S:
            self._record("open", now)

    def interrupted(self, now: datetime, handoff: int = 0, spilled: int | None = None) -> None:
        """Record an episode this process will not see the end of.

        Written `open` and never `closed`: the drain that would have ended
        the stall is the thing that just failed, so the stall outlived the
        daemon and `duration_s` is a lower bound. Forced regardless of
        `STALL_HEARTBEAT_S` — shutdown is the last chance this episode has
        to be written down at all, and a 20 s stall that ate a restart is
        exactly the one no heartbeat would ever have reached.

        `handoff` is the slice of `spilled` that went to the sidecar at
        SHUTDOWN rather than at SPILL_CAP. The reader needs the two apart: a
        cap spill says a stall ran an hour and the daemon is at its memory
        bound, a condition to fix; a handoff says a restart landed during a
        stall and the sidecar caught what the process would otherwise have
        dropped, which is the design working. Failing on the second would
        raise the alarm exactly when the safety net held. Carried as a count
        beside `spilled`, not as a separate state, so `spilled` stays the
        total that left memory.
        """
        if self.started is None:
            return
        # `spilled` on this record is the ledger's copy, advanced only by
        # `observe` -- which the DECLINED and SKIPPED branches never call
        # (no flush failed there). Without this, a handoff of N rows was
        # recorded beside a `spilled` that did not include it, and QA's
        # `spilled - handoff` read a design-working handoff as negative cap
        # rows. The FAILED branch observes first and passes nothing.
        if spilled is not None:
            self.spilled = max(self.spilled, spilled)
        self._record("open", now, interrupted=True, handoff=handoff)

    def ok(self, now: datetime) -> None:
        """A flush succeeded. Closes an open episode; a no-op otherwise."""
        if self.started is None:
            return
        self._record("closed", now)
        self.started = None
        self.peak_pending = 0
        self.spilled = 0
        self.last_error = ""
        self.holders = []
        self.retry_s = None


def _ticker_detail(tickers: set[str], keep: int = 20) -> str:
    """A bounded ticker list for a subscription-log row."""
    head = sorted(tickers)[:keep]
    more = len(tickers) - len(head)
    return ",".join(head) + (f",+{more}" if more else "")


def _disconnect_reason(exc: BaseException) -> str:
    """The subscription log's reason vocabulary for a dropped connection.
    The daemon raises its own ConnectionErrors with fixed texts for the two
    decisions it makes; everything else is the exception class."""
    msg = str(exc)
    if "dead air" in msg:
        return "dead_air"
    if "seq gap" in msg:
        return "seq_gap"
    if "market limit" in msg:
        return "market_limit"
    return type(exc).__name__


def _short_err(exc: BaseException) -> str:
    """First line of the exception, bounded. DuckDB's lock error is a
    paragraph with a URL in it; the ledger needs the class and the holder,
    not the manual."""
    first = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {first}"[:200]


class Daemon:
    def __init__(
        self, store: StreamStore, watchlist: dict, raw: RawFrameWriter | None = None
    ) -> None:
        self.store = store
        self.watchlist = watchlist
        # Condition ids of `polymarket_book_markets` last resolved to tokens;
        # None until the first read, so the first reading is always logged.
        self._poly_book_found: set[str] | None = None
        # Raw-frame copy; None (tests, `--raw-frames ''`) keeps nothing.
        self.raw = raw
        self.books: BookCoverage | None = None
        self._book_tasks: dict[int, asyncio.Task] = {}
        self._book_wake: asyncio.Event | None = None
        self._reconcile_now = False
        self._cmd_id = 1  # 1 is every connection's subscribe
        self.key_id = os.environ.get("KALSHI_API_KEY_ID", "")
        pem_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")
        self.pem = Path(pem_path).read_bytes() if pem_path and Path(pem_path).exists() else b""
        self.stats: dict[str, int] = {}
        self.sock_throttle = SockThrottleWatch()
        self.loop_lag = LoopLagWatch()
        self._spill_corrupt_seen = 0
        self.stalls = FlushStalls()
        # Per-connection minute heartbeats + subscription log (EXP-2007).
        self._hb = HeartbeatBook(store)
        # EDG-153 options: all off unless a key is set (`FeedConfig`).
        self._feed, complaints = FeedConfig.from_env()
        for c in complaints:
            _log(f"feed options: {c}")
        if (line := self._feed.describe()) is not None:
            _log(line)

    def report_stats(self) -> dict:
        """The dict both stats publishers render: the daemon's counters plus
        the raw-frame writer's (`raw_written/dropped/errors/queued_bytes/
        pruned_days`, and `raw_last_error` when one is set). The writer
        counts its errors and never raises -- `prune` runs `rmtree` on the
        writer thread -- so without this merge a failed or successful prune
        of a 15 GB day directory left NO journal line (the writer's first
        production prune is due 2026-11-07, on a disk 3 days from full)."""
        raw = getattr(self, "raw", None)  # `__new__`-assembled Daemons (tests)
        if raw is None:
            return self.stats
        merged: dict = {**self.stats, **raw.stats()}
        if raw.last_error:
            merged["raw_last_error"] = raw.last_error
        return merged

    @property
    def recv_lag(self) -> RecvLagWatch:
        """Built on first use, like `rx_gap`, for the same `__new__` tests."""
        w = self.__dict__.get("_recv_lag")
        if w is None:
            w = self._recv_lag = RecvLagWatch(partition=self.feed.rxlag_partition)
        return w

    @property
    def feed(self) -> FeedConfig:
        """The EDG-153 options; the all-off default for `__new__` Daemons."""
        f = self.__dict__.get("_feed")
        if f is None:
            f = self._feed = FeedConfig()
        return f

    @property
    def ws_rtt(self) -> WsRttWatch:
        w = self.__dict__.get("_ws_rtt")
        if w is None:
            w = self._ws_rtt = WsRttWatch()
        return w

    @property
    def rx_hold(self) -> RxHoldWatch:
        w = self.__dict__.get("_rx_hold")
        if w is None:
            w = self._rx_hold = RxHoldWatch()
        return w

    @property
    def gc_watch(self) -> GcPauseWatch:
        w = self.__dict__.get("_gc_watch")
        if w is None:
            w = self._gc_watch = GcPauseWatch()
        return w

    def feed_extras(self) -> dict | None:
        """The EDG-153 stats readings for one period, handed over (each watch
        resets). None when every option is off, so the line is the old one."""
        f = self.feed
        if not (f.ping_s or f.arrival_stamp or f.gc_watch):
            return None
        return {
            "rtt": self.ws_rtt.take() if f.ping_s else None,
            "hold": self.rx_hold.take() if f.arrival_stamp else None,
            "gc": self.gc_watch.take() if f.gc_watch else None,
        }

    def _start_feed_watches(self) -> None:
        """GC timing and the stall sampler, when their keys are on."""
        f = self.feed
        if f.gc_watch:
            self.gc_watch.install()
        if f.stall_stack_s:
            self.loop_beat = _time.monotonic()
            self._sampler = StallSampler(
                f.stall_stack_s, lambda: self.__dict__.get("loop_beat", 0.0), _log
            )
            self._sampler.start()

    def _stop_feed_watches(self) -> None:
        if self.feed.gc_watch:
            self.gc_watch.uninstall()
        sampler = self.__dict__.get("_sampler")
        if sampler is not None:
            sampler.stop()

    def _drain_feed_lines(self) -> None:
        if self.feed.gc_watch:
            for line in self.gc_watch.drain_lines():
                _log(line)

    async def _ws_pinger(self, ws, group: str, every_s: float) -> None:
        """Ping `ws` every `every_s` and time each pong (`WsRttWatch`). An
        unanswered ping is counted, never acted on; a closed connection ends
        the task quietly -- the receive loop owns reconnects."""
        while True:
            await asyncio.sleep(every_s)
            try:
                waiter = await ws.ping()
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            try:
                rtt = await asyncio.wait_for(asyncio.shield(waiter), timeout=PING_WAIT_S)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                self.ws_rtt.timeout(group)
                continue
            except Exception:
                return
            self.ws_rtt.note(group, float(rtt))

    @property
    def rx_gap(self) -> RxSilenceWatch:
        """Built on first use, like `hb`: the receive loops bump it on every
        frame, and tests drive those loops on `__new__`-assembled Daemons."""
        rx = self.__dict__.get("_rx_gap")
        if rx is None:
            rx = self._rx_gap = RxSilenceWatch()
        return rx

    @property
    def hb(self) -> HeartbeatBook:
        """Built on first use when `__init__` did not run (tests assemble a
        Daemon with `__new__` and only the attributes they exercise)."""
        hb = self.__dict__.get("_hb")
        if hb is None:
            hb = self._hb = HeartbeatBook(self.store)
        return hb

    def _count(self, key: str, n: int) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

    def _gap(
        self,
        venue: str,
        channel: str,
        since: datetime | None,
        reason: str,
        shard: int | None = None,
    ) -> None:
        now = datetime.now(UTC)
        self.store.append_gap(venue, channel, since or now, now, reason, shard)
        _log(f"{venue}/{channel} GAP ({reason})" + (f" shard={shard}" if shard is not None else ""))

    def _clock_check(
        self,
        venue: str,
        channel: str,
        recv_ts: datetime,
        last: datetime | None,
        shard: int | None = None,
    ):
        """recv_ts moving backwards = the system clock stepped (e.g. NTP
        kicking in on a skewed box). Not lost coverage, but timestamps
        around the step are non-monotonic — record it so replay knows."""
        if last is not None and recv_ts < last:
            self._gap(
                venue,
                channel,
                recv_ts,
                f"clock_step_{(recv_ts - last).total_seconds():.1f}s",
                shard,
            )

    # -- connection loops --------------------------------------------------

    async def kalshi_trades(self) -> None:
        await self._kalshi_loop("trades", lambda: kalshi_ws.subscribe_trades(), None)

    async def kalshi_lifecycle(self) -> None:
        await self._kalshi_loop("lifecycle", lambda: kalshi_ws.subscribe_lifecycle(), None)

    async def kalshi_ticker(self) -> None:
        await self._kalshi_loop("ticker", lambda: kalshi_ws.subscribe_ticker(), None)

    def _book_series(self) -> list[str]:
        """Books-only series join the REST-polled ones. `kalshi_book_series`
        exists so the stream can carry a series' books WITHOUT the collector
        (which reads only `kalshi_series`) starting to poll it."""
        return sorted(
            set(self.watchlist.get("kalshi_series", []))
            | set(self.watchlist.get("kalshi_book_series", []))
        )

    def _include_mve(self, table: str) -> bool:
        return bool(self.watchlist.get(f"kalshi_{table}_include_mve", False))

    def _wake_books(self) -> None:
        if self._book_wake is not None:
            self._book_wake.set()

    async def kalshi_books(self) -> None:
        """Own the book set: boot it from REST, follow the lifecycle channel,
        reconcile against REST every RECONCILE_SECS, and keep one connection
        task per shard. Returns only when every shard's loop has returned on
        its own (missing credentials) -- a shard closed for being empty is
        not that."""
        series = self._book_series()
        if not series:
            _log("kalshi-books: no series in watchlist; task idle")
            return
        # An empty INITIAL set (REST down at boot) would leave books dark
        # until the next reconciliation — keep retrying until tickers exist.
        mono = asyncio.get_event_loop().time
        cached, age = self._read_ticker_cache(series)
        if cached:
            tickers = cached
            next_reconcile = mono() + secs_to_next_reconcile(
                _time.time(), min_s=BOOT_RECONCILE_MIN_S
            )
            _log(f"kalshi-books: booting from the {age:.0f}s-old open-ticker cache")
        else:
            tickers = await _fetch_until_nonempty(
                lambda: open_tickers(series), "kalshi-books", "initial ticker set"
            )
            next_reconcile = mono() + secs_to_next_reconcile(
                _time.time(), min_s=BOOT_RECONCILE_MIN_S
            )
            self._write_ticker_cache(series, set(tickers))
        cov = BookCoverage(set(series), int(self.watchlist.get("kalshi_book_shard_max", SHARD_MAX)))
        self.books = cov
        self._book_wake = asyncio.Event()
        self._reconcile_now = False
        for sh in cov.boot(set(tickers)):
            self._start_shard(sh)
        _log(
            f"kalshi-books: {len(tickers)} open tickers across {len(series)} series"
            f" on {len(cov.shards)} connection(s) (<= {cov.shard_max} each)"
        )
        # The lifecycle-announced queue is in-memory state; the archive holds
        # the `created` frames it was built from. Without this a restart
        # forgot every market created before it (the 15-minute series are
        # created 24-30h ahead) and the walk re-added each ~4m45s after
        # its open -- 18-28% of a KXBTC15M market's prints with no book
        # (measured 2026-10-29, 7 of 8 top markets). The walk stays the
        # backstop if the read fails.
        try:
            opens = await asyncio.to_thread(self.store.announced_opens)
        except Exception as exc:  # the boot must not die on its own archive
            _log(f"kalshi-books: announced opens unreadable ({exc}); the walk is the backstop")
            opens = {}
        waiting, due = cov.seed_announced(opens)
        _log(
            f"kalshi-books: {waiting} lifecycle-announced opens restored from the archive"
            f" ({len(opens)} announced in the lookback), {due} already open and queued"
        )
        while True:
            live = [t for t in self._book_tasks.values() if not t.done()]
            if self._book_tasks and not live:
                return
            wait_s = max(0.0, next_reconcile - mono())
            if cov.pending_open:
                wait_s = min(wait_s, 1.0)
            waker = asyncio.ensure_future(self._book_wake.wait())
            done, _ = await asyncio.wait(
                [*live, waker], timeout=wait_s, return_when=asyncio.FIRST_COMPLETED
            )
            waker.cancel()
            if waker in done:
                self._book_wake.clear()
                await asyncio.sleep(BOOK_BATCH_S)  # coalesce a burst of listings
            cov.due_opens()
            if mono() >= next_reconcile or self._reconcile_now:
                self._reconcile_now = False
                # The NEXT phase-locked slot, never sooner than
                # BOOT_RECONCILE_MIN_S: an out-of-phase walk (lifecycle
                # reconnect) does not get a second one a minute later.
                next_reconcile = mono() + secs_to_next_reconcile(
                    _time.time(), min_s=BOOT_RECONCILE_MIN_S
                )
                walk = await asyncio.to_thread(reconcile_walk, series)
                _log(walk_line(walk))
                rest, incomplete = walk.tickers, walk.incomplete
                if rest:
                    cov.reconcile(set(rest), _time.monotonic(), incomplete)
                else:
                    _log("kalshi-books: reconciliation read nothing; keeping the held set")
                await self._apply_books()
                if rest and not incomplete:
                    self._write_ticker_cache(series, cov.held)
                continue
            await self._apply_books()

    def _ticker_cache_path(self) -> Path:
        return Path(f"{self.store.path}.book_tickers.json")

    def _read_ticker_cache(self, series: list[str]) -> tuple[set[str], float]:
        """(tickers, age_s) from the last complete walk, or (empty, 0) when
        there is none, it is older than TICKER_CACHE_MAX_AGE_S, or it was
        written for a different series list. Never raises."""
        try:
            rec = json.loads(self._ticker_cache_path().read_text())
            age = (datetime.now(UTC) - datetime.fromisoformat(rec["at"])).total_seconds()
            if rec.get("series") == sorted(series) and 0 <= age <= TICKER_CACHE_MAX_AGE_S:
                return set(rec["tickers"]), age
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return set(), 0.0

    def _write_ticker_cache(self, series: list[str], tickers: set[str]) -> None:
        path = self._ticker_cache_path()
        rec = {
            "at": datetime.now(UTC).isoformat(),
            "series": sorted(series),
            "tickers": sorted(tickers),
        }
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec))
            os.replace(tmp, path)
        except OSError as exc:
            _log(f"kalshi-books: open-ticker cache unwritable ({exc})")

    def _start_shard(self, sh: Shard) -> None:
        self._book_tasks[sh.idx] = asyncio.create_task(
            self._kalshi_loop(
                "books", lambda sh=sh: kalshi_ws.subscribe_books(sorted(sh.assigned)), sh
            ),
            name=f"kalshi-{sh.label}",
        )

    async def _apply_books(self) -> None:
        cov = self.books
        if cov is None:
            return
        adds, removes = cov.take()
        if adds or removes:
            touched, created, emptied = cov.apply(adds, removes)
            for sh in emptied:
                # Deliberate close, not a failure: no gap row. Nothing it
                # carried is wanted any more.
                b = self.hb.beat("kalshi", "books", sh.label, sh.idx)
                b.n_markets = 0
                self.hb.sub(b, "closed", "emptied")
                self.hb.retire(b)
                task = self._book_tasks.pop(sh.idx, None)
                if task is not None:
                    task.cancel()
                _log(f"kalshi-{sh.label}: no markets left; connection closed")
            for sh in created:
                self._start_shard(sh)
                _log(f"kalshi-{sh.label}: opened for {len(sh.assigned)} market(s)")
            for idx in touched:
                sh = cov.find(idx)
                if sh is not None and sh not in created:
                    await self._sync_shard(sh)
        self.stats["books_shards"] = len(cov.shards)
        self.stats["books_held"] = len(cov.held)

    def _next_cmd(self) -> int:
        self._cmd_id = getattr(self, "_cmd_id", 1) + 1
        return self._cmd_id

    async def _sync_shard(self, sh: Shard) -> None:
        """Send the shard the difference between what it should carry and
        what the venue was told. Nothing to do until the connection's sid is
        known: the reconnect path subscribes the whole assigned set."""
        if sh.ws is None or sh.sid is None:
            return
        mono = asyncio.get_event_loop().time
        for action, tickers in (
            ("delete_markets", sh.subscribed - sh.assigned),
            ("add_markets", sh.assigned - sh.subscribed),
        ):
            if not tickers:
                continue
            cid = self._next_cmd()
            sh.pending[cid] = (action, set(tickers))
            try:
                await sh.ws.send(
                    kalshi_ws.update_subscription(sh.sid, sorted(tickers), action, cid)
                )
            except Exception as exc:  # the recv side fails too and reconnects
                _log(f"kalshi-{sh.label}: {action} send failed ({_short_err(exc)})")
                return
            b = self.hb.beat("kalshi", "books", sh.label, sh.idx)
            if action == "add_markets":
                sh.subscribed |= tickers
                b.n_markets = len(sh.subscribed)
                self.hb.sub(b, "update_add", None, _ticker_detail(tickers))
                due = mono() + SNAPSHOT_WAIT_S
                sh.awaiting.update(dict.fromkeys(tickers, due))
                self._count("books_added", len(tickers))
            else:
                sh.subscribed -= tickers
                b.n_markets = len(sh.subscribed)
                self.hb.sub(b, "update_delete", None, _ticker_detail(tickers))
                for t in tickers:
                    sh.awaiting.pop(t, None)
                self._count("books_removed", len(tickers))

    async def _request_snapshots(self, sh: Shard, now: float) -> None:
        late = sorted(t for t, due in sh.awaiting.items() if due <= now)
        if not late or sh.ws is None or sh.sid is None:
            return
        for t in late:
            del sh.awaiting[t]
        cid = self._next_cmd()
        sh.pending[cid] = ("get_snapshot", set(late))
        with contextlib.suppress(Exception):
            await sh.ws.send(kalshi_ws.update_subscription(sh.sid, late, "get_snapshot", cid))
            self._count("books_snap_requested", len(late))

    async def _on_control(self, channel: str, sh: Shard | None, frame: dict) -> None:
        """React to a protocol frame: learn a shard's sid, retire acknowledged
        commands, and handle rejections. Errors are logged on every channel --
        until 2026-10-20 a refused subscribe parsed to nothing and the
        connection idled into dead air."""
        typ, cid, sid, code = kalshi_ws.control_info(frame)
        label = sh.label if sh else channel
        if typ == "subscribed" and sh is not None:
            sh.sid = sid
            await self._sync_shard(sh)
        elif typ == "ok" and sh is not None and cid is not None:
            sh.pending.pop(cid, None)
        elif typ == "error":
            self._count(f"kalshi_{channel}_errors", 1)
            _log(f"kalshi-{label}: venue error {json.dumps(frame.get('msg'))[:200]} (cmd {cid})")
            if sh is None or self.books is None:
                return
            if cid == 1 and code == kalshi_ws.ERR_MARKET_LIMIT:
                # The SUBSCRIBE itself was over the per-subscription cap.
                self.books.split(sh)
                self._wake_books()
                raise ConnectionError("subscribe over the market limit; resubscribing halved")
            action, tickers = (
                sh.pending.pop(cid, (None, set())) if cid is not None else (None, set())
            )
            if action == "add_markets":
                if code == kalshi_ws.ERR_MARKET_LIMIT:
                    self.books.over_limit(sh, tickers)
                    _log(
                        f"kalshi-{label}: market limit at {len(sh.assigned)}; shard cap"
                        f" now {self.books.shard_max}, {len(tickers)} market(s) re-homed"
                    )
                    self._wake_books()
                else:
                    sh.subscribed -= tickers  # retried by the next sync

    def _store_frame(self, channel: str, sh: Shard | None, frame: dict, recv_ts, raw) -> None:
        """Parse one data frame into its table."""
        if channel == "lifecycle":
            row = kalshi_ws.parse_lifecycle(frame, recv_ts, raw)
            if row is None:
                return
            if self.books is not None and row.msg_type == "market_lifecycle_v2":
                mono = _time.monotonic()  # the clock BookCoverage's bars run on
                if self.books.on_lifecycle(row.market_id, row.event_type, row.open_ts, mono):
                    self._wake_books()
            if row.market_id.startswith(MVE_PREFIX) and not self._include_mve("lifecycle"):
                self._count("kalshi_lifecycle_mve_dropped", 1)
                return
            self.store.append_lifecycles([row])
            self._count("kalshi_lifecycle", 1)
            return
        if channel == "ticker":
            row = kalshi_ws.parse_ticker(frame, recv_ts)
            if row is None:
                return
            if row.market_id.startswith(MVE_PREFIX) and not self._include_mve("ticker"):
                self._count("kalshi_ticker_mve_dropped", 1)
                return
            self.store.append_tickers([row])
            self._count("kalshi_ticker", 1)
            return
        events, trades = kalshi_ws.parse_message(frame, recv_ts)
        if events:
            if sh is not None:
                if sh.idx:
                    off = sh.idx * SHARD_SID_STRIDE
                    for e in events:
                        if e.sid is not None:
                            e.sid += off
                if (
                    sh.awaiting
                    and frame.get("type") == "orderbook_snapshot"
                    and sh.awaiting.pop(events[0].market_id, None) is not None
                ):
                    self._count("books_snap_auto", 1)
            self.store.append_events(events)
            self._count(f"kalshi_{channel}_events", len(events))
        if trades:
            self.store.append_trades(trades)
            self._count("kalshi_trades", len(trades))

    async def _kalshi_loop(self, channel: str, make_subscribe, shard: Shard | None = None) -> None:
        """Shared connect/read/reconnect loop for every Kalshi connection.

        `channel` names the stream (gap rows, stats, raw-frame file); `shard`
        is set for a books connection, whose market set `kalshi_books` edits
        while it runs. A connection reconnects only on a real failure -- an
        exception, a seq jump, dead air -- never because its set changed."""
        if not (self.key_id and self.pem):
            _log(f"kalshi-{channel}: missing KALSHI_API_KEY_ID/KALSHI_PRIVATE_KEY_PATH; idle")
            return
        label = shard.label if shard is not None else channel
        dead_air = DEAD_AIR_BY_CHANNEL.get(channel, DEAD_AIR_SECS)
        backoff, last_recv, first = 1.0, None, True
        beat = self.hb.beat("kalshi", channel, label, shard.idx if shard is not None else None)
        # Bound for the first connection's seq_reset row: in-process
        # `last_recv` does not survive a restart (S-188 class 3), so read
        # the channel's last PERSISTED recv_ts once, up front — never in
        # the frame path, where a transient reader lock would cost the
        # frame in hand and force a reconnect. Best-effort: a failed read
        # only shortens the startup row, and the '*' daemon_start row
        # still marks the downtime coarsely. A books shard opened MID-RUN
        # skips it: its markets were covered by nothing before it, and the
        # channel's last frame came from another shard a moment ago.
        # Every gap row this loop writes is scoped to ITS connection: a
        # books shard's reconnect breaks coverage of its own markets only.
        sidx = shard.idx if shard is not None else None
        resume_since = None
        if shard is None or shard.at_boot:
            try:
                resume_since = await asyncio.to_thread(
                    self.store.last_recv_ts_once, "kalshi", channel
                )
            except Exception as exc:
                _log(f"kalshi-{label}: last_recv_ts unavailable ({type(exc).__name__}: {exc})")
        # EDG-153: which host, and what else rides on the connection. With no
        # key set the chooser always answers the general host, the headers
        # are signed exactly as before and `connect_kw` is empty, so the
        # upgrade request is the pre-EDG-153 one byte for byte (no `**kwargs`
        # into a connect call: tests/test_connect_discipline.py reads those as
        # a hidden `read_only` forward).
        feed = self.feed
        chooser = kalshi_ws.HostChooser(
            kalshi_ws.url_for_channel(channel, feed.md_url, feed.user_url, feed.md_channels),
            feed.primary_retry_s,
        )
        hold = self.rx_hold if feed.arrival_stamp else None
        while True:
            url = chooser.pick(_time.monotonic())
            opened = False
            pinger: asyncio.Task | None = None
            try:
                if url == kalshi_ws.WS_URL:
                    headers = kalshi_ws.auth_headers(self.key_id, self.pem)
                else:
                    headers = kalshi_ws.auth_headers(
                        self.key_id,
                        self.pem,
                        path=kalshi_ws.sign_path_for(url, feed.md_sign_path),
                    )
                if hold is None:
                    opening = websockets.connect(url, additional_headers=headers, max_size=2**23)
                else:
                    opening = websockets.connect(
                        url,
                        additional_headers=headers,
                        max_size=2**23,
                        create_connection=StampedClientConnection,
                    )
                async with opening as ws:
                    opened = True
                    chooser.opened(url)
                    if shard is not None:
                        shard.ws, shard.sid = ws, None
                        shard.subscribed = set(shard.assigned)
                        shard.pending.clear()
                        shard.awaiting.clear()
                    await ws.send(make_subscribe())
                    beat.up(_time.time())
                    beat.sid = None
                    beat.n_markets = len(shard.assigned) if shard is not None else None
                    self.hb.sub(beat, "connect", None if first else "reconnect")
                    if not first:
                        self._gap("kalshi", channel, last_recv, "reconnect", sidx)
                        if channel == "lifecycle":
                            # Lifecycle frames were missed: let REST catch
                            # the book set up now, not at the next period.
                            self._reconcile_now = True
                            self._wake_books()
                    first, backoff = False, 1.0
                    _log(f"kalshi-{label}: connected")
                    if chooser.configured:
                        kind = "configured" if url == chooser.primary else "general, fallback"
                        _log(f"kalshi-{label}: host {kalshi_ws.host_of(url)} ({kind})")
                    pinger = (
                        asyncio.create_task(
                            self._ws_pinger(ws, channel, feed.ping_s), name=f"ping-{label}"
                        )
                        if feed.ping_s
                        else None
                    )
                    arrivals = getattr(ws, "arrivals", None) if hold is not None else None
                    tracker = kalshi_ws.SeqTracker()
                    seeded = False  # first frame of THIS connection not yet seen
                    mono = asyncio.get_event_loop().time
                    last_frame = mono()
                    probe_due: float | None = None  # books: liveness probe sent
                    while True:
                        deadline = probe_due or (last_frame + dead_air)
                        if shard is not None and shard.awaiting:
                            deadline = min(deadline, min(shard.awaiting.values()))
                        try:
                            raw = await asyncio.wait_for(
                                ws.recv(), timeout=max(1.0, deadline - mono())
                            )
                        except TimeoutError:
                            now = mono()
                            if shard is not None:
                                await self._request_snapshots(shard, now)
                            silent = now - last_frame > dead_air
                            if silent and shard is not None and probe_due is None and shard.sid:
                                # A books shard can be legitimately quiet (a
                                # few illiquid markets overnight). Ask for one
                                # snapshot: an answer proves the subscription
                                # is alive, silence proves it is not.
                                probe = sorted(shard.assigned)[:1]
                                with contextlib.suppress(Exception):
                                    await ws.send(
                                        kalshi_ws.update_subscription(
                                            shard.sid, probe, "get_snapshot", self._next_cmd()
                                        )
                                    )
                                probe_due = now + PROBE_WAIT_S
                                self._count("books_probes", 1)
                                beat.probe_sent(_time.time())
                                continue
                            if silent and (probe_due is None or now >= probe_due):
                                self._gap("kalshi", channel, last_recv, "dead_air")
                                raise ConnectionError(
                                    f"no frames for {dead_air:.0f}s (dead air)"
                                ) from None
                            continue
                        if probe_due is not None:
                            beat.probe_ok(_time.time())  # any frame answers the probe
                        last_frame, probe_due = mono(), None
                        self.rx_gap.frames += 1
                        recv_ts = datetime.now(UTC)
                        if arrivals:
                            hold.note((_time.monotonic_ns() - arrivals.popleft()) / 1e9)
                        if self.raw is not None:
                            self.raw.put(channel, label, recv_ts, raw)
                        if not seeded:
                            # Every (re)connect resets the ws sequence, so
                            # anything between the last frame we archived and
                            # this connection's FIRST frame is unrecoverable.
                            # The reconnect row above ends at connect time and
                            # a process restart loses `last_recv` entirely
                            # (S-188 class 3) — bound the hole honestly:
                            # [last in-process recv, or last PERSISTED recv on
                            # a fresh process, -> first post-reset frame].
                            seeded = True
                            since = last_recv or resume_since
                            if since is not None:
                                self.store.append_gap(
                                    "kalshi", channel, since, recv_ts, "seq_reset", sidx
                                )
                                _log(f"kalshi/{label} GAP (seq_reset)")
                        self._clock_check("kalshi", channel, recv_ts, last_recv, sidx)
                        frame = json.loads(raw)
                        self.recv_lag.note(channel, recv_ts, frame.get("sending_ts_ms"))
                        typ = frame.get("type")
                        if typ in kalshi_ws.CONTROL_TYPES:
                            beat.control()
                            await self._on_control(channel, shard, frame)
                            sid, seq = frame.get("sid"), frame.get("seq")
                            if typ == "subscribed":
                                # The ARCHIVED sid: a books shard's wire sid plus its
                                # stride, as book_events stores it, so a heartbeat joins.
                                wire = kalshi_ws.control_info(frame)[2]
                                beat.sid = (
                                    wire + shard.idx * SHARD_SID_STRIDE
                                    if wire is not None and shard is not None and shard.idx
                                    else wire
                                )
                                self.hb.sub(beat, "subscribed")
                            elif typ == "error":
                                self.hb.sub(beat, "error", None, json.dumps(frame.get("msg")))
                            if typ == "ok" and seq is not None and tracker.last(sid) == seq:
                                # An update ack that REPEATS the sid's current
                                # seq consumed none: not a gap, not a row.
                                self._count(f"kalshi_{channel}_ok_seq_repeat", 1)
                                last_recv = recv_ts
                                continue
                        # Continuity check on the raw frame (sid/seq are
                        # frame-level); a jump means missed messages, so
                        # log the gap and reconnect to re-seed books.
                        if tracker.observe(frame.get("sid"), frame.get("seq")):
                            self._gap("kalshi", channel, last_recv, "seq_gap", sidx)
                            raise ConnectionError("seq gap; reconnecting to re-seed")
                        if frame.get("seq") is not None:
                            beat.last_seq = frame["seq"]  # update acks consume a seq too
                        self._store_frame(channel, shard, frame, recv_ts, raw)
                        if typ not in kalshi_ws.CONTROL_TYPES:
                            beat.frame(recv_ts, _time.time())
                        if shard is not None and shard.awaiting:
                            await self._request_snapshots(shard, mono())
                        last_recv = recv_ts
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                note = _venue_clock_note(exc, datetime.now(UTC))
                _log(f"kalshi-{label}: {type(exc).__name__}: {exc}{note}; retry in {backoff:.0f}s")
                if not opened and chooser.failed_to_open(url, _time.monotonic()):
                    _log(
                        f"kalshi-{label}: could not open {kalshi_ws.host_of(url)};"
                        f" falling back to {kalshi_ws.host_of(kalshi_ws.WS_URL)} for"
                        f" {feed.primary_retry_s:.0f}s"
                    )
                if beat.up_since is not None:
                    self.hb.down(beat)
                    self.hb.sub(beat, "disconnect", _disconnect_reason(exc), _short_err(exc))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            finally:
                if pinger is not None:
                    pinger.cancel()
                self.hb.down(beat)
                if shard is not None:
                    shard.ws, shard.sid = None, None

    def _poly_token_set(self) -> list[str]:
        """Watchlist pair tokens + the watchlist's BOOKS-ONLY markets + the
        top-volume markets' tokens (data-first: stream the busiest books even
        before any pair is hand-verified).

        `polymarket_book_markets` (2026-12-02) is the Polymarket twin of
        `kalshi_book_series`: condition ids whose books are held with no
        claim that anything pairs. It exists because the top-volume page
        stops at rank 50 and the December 2026 Fed-decision markets -- the
        other venue's side of `KXFEDDECISION-26DEC`, which IS streamed --
        ranked 64, 79, 81 and 88 a week before the meeting: a forward book
        that is not captured before the event cannot be captured after it.
        Condition ids, resolved to tokens here, because a token pair in the
        file says nothing a reader can check against the archive's
        `markets.market_id`.

        One `try` for both Gamma reads ON PURPOSE: the caller resubscribes
        to whatever set comes back, so a set built from one read that
        succeeded and one that failed would drop the other read's books
        until the next refresh. Both or neither.
        """
        pairs = self.watchlist.get("polymarket_pairs", [])
        assets = {tok for pair in pairs for tok in pair[1:3]}
        wanted = {str(c) for c in self.watchlist.get("polymarket_book_markets", [])}
        try:
            from collector.venues import polymarket as poly

            found: set[str] = set()
            fresh: set[str] = set()
            if wanted:
                rows = poly.get_gamma_markets(condition_ids=sorted(wanted), limit=len(wanted))
                for m in rows:
                    # Only a row that IS one of the ids asked for: a filter
                    # the API ignored returns its default page instead.
                    tp = poly.token_pair(m) if m.get("conditionId") in wanted else None
                    if tp and not m.get("closed"):
                        found.add(m["conditionId"])
                        fresh.update(tp)
            top = poly.iter_markets_by_volume(
                0.0, max_pages=1, want_top_n=True
            )  # one page, vol-desc: truncation IS the request here
            for m in top[:POLY_TOP_MARKETS]:
                tp = poly.token_pair(m)
                if tp:
                    fresh.update(tp)
            assets |= fresh
            if found != self._poly_book_found:
                # Said when it CHANGES (boot, a market closing), not hourly.
                missing = sorted(wanted - found)
                _log(
                    f"poly-books: {len(found)} of {len(wanted)} watchlist book market(s) open "
                    "and resolved to tokens"
                    + (
                        f"; not open or not served: {', '.join(c[:12] for c in missing)}"
                        if missing
                        else ""
                    )
                )
                self._poly_book_found = found
        except Exception as exc:
            _log(f"poly-books: top-volume refresh failed: {exc}")
        return sorted(assets)

    async def poly_books(self) -> None:
        # An empty initial set (watchlist empty AND Gamma unreachable at
        # boot) must not idle the task forever — retry until tokens exist.
        assets = await _fetch_until_nonempty(
            self._poly_token_set, "poly-books", "token set (watchlist empty, Gamma unreachable)"
        )
        _log(
            f"poly-books: {len(assets)} tokens (top {POLY_TOP_MARKETS} by volume + pairs + "
            f"{len(self._poly_book_found or ())} watchlist book market(s))"
        )
        backoff, last_recv, first = 1.0, None, True
        beat = self.hb.beat("polymarket", "market", "poly-books")
        while True:
            try:
                async with websockets.connect(polymarket_ws.WS_URL, max_size=2**23) as ws:
                    await ws.send(polymarket_ws.subscribe_market(assets))
                    beat.up(_time.time())
                    beat.n_markets = len(assets)
                    self.hb.sub(beat, "connect", None if first else "reconnect")
                    if not first:
                        self._gap("polymarket", "market", last_recv, "reconnect")
                    first, backoff = False, 1.0
                    _log(f"poly-books: connected ({len(assets)} tokens)")
                    next_refresh = asyncio.get_event_loop().time() + TICKER_REFRESH_SECS
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=POLY_PING_SECS)
                        except TimeoutError:
                            await ws.send("PING")  # idle keepalive
                            await self._poly_probe(ws, beat, assets)
                            if asyncio.get_event_loop().time() >= next_refresh:
                                next_refresh = asyncio.get_event_loop().time() + TICKER_REFRESH_SECS
                                new = await asyncio.to_thread(self._poly_token_set)
                                if new and new != assets:
                                    _log(
                                        f"poly-books: token set {len(assets)} -> {len(new)};"
                                        " reconnecting"
                                    )
                                    self.hb.sub(
                                        beat, "token_set", "refresh", f"{len(assets)}->{len(new)}"
                                    )
                                    self.hb.down(beat)
                                    assets = new
                                    break  # reconnect re-seeds via fresh books
                            continue
                        self.rx_gap.frames += 1
                        recv_ts = datetime.now(UTC)
                        if isinstance(raw, str) and raw.strip() == polymarket_ws.PROBE_HELD_REPLY:
                            # The subscription probe's "intact" answer. Not
                            # data, and not JSON: before the probe existed the
                            # venue never sent it, so it never reached the parser.
                            beat.probe_ok(_time.time())
                            beat.control()
                            continue
                        if isinstance(raw, str) and raw.strip() in polymarket_ws.KEEPALIVE_REPLIES:
                            beat.keepalive()
                        self._clock_check("polymarket", "market", recv_ts, last_recv)
                        events, trades = polymarket_ws.parse_message(raw, recv_ts)
                        if beat.probe_at is not None and (
                            any(e.kind == "snap" for e in events)
                            or (isinstance(raw, str) and raw.strip() == "[]")
                        ):
                            # The venue answered the probe by (re-)adding
                            # assets: a `book` each, or `[]` when the added
                            # assets have no book (resolved markets; staging
                            # 2026-11-03). Either way they were NOT held.
                            beat.probe_books += 1
                        if events or trades:
                            beat.frame(recv_ts, _time.time())
                            await self._poly_probe(ws, beat, assets)
                        if events:
                            self.store.append_events(events)
                            self._count("poly_events", len(events))
                            # Void rows are archived like any other event, but
                            # they are counted APART: folded into poly_events
                            # a frame type the parser stopped understanding
                            # reads as capture, which is the failure mode that
                            # hid #82 for 78 days. The 5-min stats line is the
                            # operator's fastest reader of a wire change; QA's
                            # void check is the slow one.
                            voids = sum(1 for e in events if e.kind == "void")
                            if voids:
                                self._count("poly_void", voids)
                        if trades:
                            self.store.append_trades(trades)
                            self._count("poly_trades", len(trades))
                        last_recv = recv_ts
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log(f"poly-books: {type(exc).__name__}: {exc}; retry in {backoff:.0f}s")
                if beat.up_since is not None:
                    self.hb.down(beat)
                    self.hb.sub(beat, "disconnect", _disconnect_reason(exc), _short_err(exc))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            finally:
                self.hb.down(beat)

    async def _poly_probe(self, ws, beat: ConnBeat, assets: list[str]) -> None:
        """Resolve an expired subscription probe, then send a new one if the
        connection has shown no life for POLY_PROBE_QUIET_S (EXP-2007). A
        dropped answer means the venue had lost assets and the probe itself
        re-added them (its books are archived as the re-seed they are); an
        unanswered probe is recorded, not acted on -- reconnecting on it
        would be a new dead-air policy, which is not this change."""
        if not self.hb.enabled:
            return
        now = _time.time()
        outcome = beat.probe_expired(now, POLY_PROBE_WAIT_S)
        if outcome is not None:
            self._count(f"poly_probe_{outcome}", 1)
            self.hb.sub(beat, f"probe_{outcome}", "probe")
        if beat.probe_at is None and now - beat.last_evidence >= POLY_PROBE_QUIET_S:
            await ws.send(polymarket_ws.probe_subscription(assets))
            beat.probe_sent(now)
            self._count("poly_probes", 1)

    # -- persistence -------------------------------------------------------

    async def flusher(self) -> None:
        last_stats = asyncio.get_event_loop().time()
        wait = FLUSH_SECS
        while True:
            await asyncio.sleep(wait)
            wait = FLUSH_SECS
            try:
                out = await asyncio.to_thread(self.store.flush_outcome)
            except Exception as exc:
                # pending size makes a wedged-reader buildup visible in
                # the journal long before it could OOM the daemon. Past
                # SPILL_CAP pending plateaus, so show sidecar growth too.
                n_pending = self.store.pending
                n_spilled = self.store.spilled
                sev = "CRITICAL " if n_pending > self.store.PENDING_ALARM else ""
                spill = f" (+{n_spilled} spilled to sidecar)" if n_spilled else ""
                # A REFUSAL BY A HOLDER gets one early retry per episode
                # (LOCK_RETRY_SECS): the holder is almost always a sub-second
                # reader, and a full period behind it is the whole cost of
                # the collision. Only the FIRST failure of an episode -- the
                # second one says the holder outlasted the retry, and the
                # loop goes back to its period. Any other error (disk, a
                # corrupt sidecar) keeps the period: nothing says it clears.
                quick = lock_refused(exc) and self.stalls.started is None
                if quick:
                    wait = LOCK_RETRY_SECS
                _log(
                    f"{sev}flush FAILED ({type(exc).__name__}: {exc});"
                    f" {n_pending} rows held for retry{spill}"
                    f"{f' in {LOCK_RETRY_SECS:g}s' if quick else ''}"
                )
                # The journal line above says a flush failed; the ledger says
                # how long the episode ran and how big it got. Written from
                # here because this is the only scope that sees BOTH ends.
                self.stalls.failed(
                    n_pending,
                    n_spilled,
                    exc,
                    datetime.now(UTC),
                    retry_s=LOCK_RETRY_SECS if quick else None,
                )
                continue
            # ONLY A FLUSH THAT OPENED THE FILE ENDS A STALL. `flush_outcome`
            # returns without attaching when there is nothing to write, and
            # that tick says nothing about whether the archive was writable:
            # closing an episode on it reports a recovery the daemon never
            # observed, mid-hold, while the reader still holds the lock
            # (EXP-1390, mistakes #103). An episode therefore ends at the
            # next flush with rows -- so its span understates a hold at the
            # FRONT too, by however long the buffer stayed empty, which is
            # not `period_s` and is not bounded by it.
            # A requested split or the weekly roll rode this flush's attach,
            # or failed to (the flush is committed either way): the store
            # prints nothing, so its one line is logged here.
            if out.layout:
                _log(f"archive layout: {out.layout}")
            if out.touched:
                self.stalls.ok(datetime.now(UTC))
            # A hold as long as the flush period means the file was never
            # free between two flushes: every reader's ladder meets a
            # writer. Its own line, with a clock time, because the stats
            # line's maximum says only which five minutes (mistakes #211).
            if (long := long_flush_line(out.held_s, out.rows)) is not None:
                _log(long)
            # A drain that skipped sidecar records is a real archive hole
            # (torn append from a host crash). The store no longer stalls on
            # it, so the journal is the only place it can surface (EXP-936).
            if self.store.spill_corrupt != self._spill_corrupt_seen:
                lost = self.store.spill_corrupt - self._spill_corrupt_seen
                self._spill_corrupt_seen = self.store.spill_corrupt
                _log(
                    f"CRITICAL sidecar drain skipped {lost} unreadable row(s)"
                    f" — archive hole (total {self.store.spill_corrupt})"
                )
            now = asyncio.get_event_loop().time()
            if now - last_stats >= STATS_SECS:
                sock, throttled = self.sock_throttle.note()
                holds = self.store.take_flush_holds()
                steps = self.store.take_flush_steps()
                lag = self.loop_lag.take()
                rx = self.rx_gap.take(now)
                tail = (sock, holds, steps, lag, rx, self.recv_lag.take())
                extras = self.feed_extras()  # EDG-153; None with every key off
                _log(stats_line("", self.report_stats(), out.rows, *tail, extras))
                if throttled:
                    # Its own line, so a grep for the word finds the PERIOD
                    # it landed in, not every stats line ever printed.
                    _log(
                        f"WARNING sock_throttled +{throttled} this period: the cgroup's"
                        " memory pressure clamped this daemon's sockets (reclaim with"
                        " a cost -- check the next GAP lines and the stall ledger)"
                    )
                last_stats = now

    async def loop_watch(self) -> None:
        """Ask the loop for a wake every `LOOP_TICK_S` and record how late it
        came (`LoopLagWatch`). Only counts and prints: it must never be the
        reason the daemon stops."""
        loop = asyncio.get_running_loop()
        while True:
            asked = loop.time()
            await asyncio.sleep(LOOP_TICK_S)
            lag = max(0.0, loop.time() - asked - LOOP_TICK_S)
            self.loop_beat = _time.monotonic()  # the stall sampler's heartbeat
            self.loop_lag.note(lag)
            self._drain_feed_lines()
            if (line := loop_stall_line(lag)) is not None:
                _log(line)
            if (line := rx_silence_line(self.rx_gap.note(loop.time()))) is not None:
                _log(line)

    async def heartbeat(self) -> None:
        """Close each UTC minute for every connection (collector.heartbeat).
        Only buffers rows; the flusher writes them with everything else."""
        while True:
            await asyncio.sleep(self.hb.secs_to_next_roll() + 0.05)
            self.hb.roll()

    def _install_stop(self) -> asyncio.Task | None:
        """Make SIGTERM reach the shutdown drain instead of killing the
        process on the spot.

        systemd stops this unit with SIGTERM, and Python's default
        disposition for SIGTERM is the OS one: terminate immediately, no
        `finally`, no drain. MEASURED 2026-09-12 on the live box — 4
        `starting (db=` lines in 14 days of `hyxlab-stream` journal and
        ZERO `shutdown; stats` lines. The final drain that exists so the
        daemon never loses what it saw had not run in production once; it
        was reachable only from Ctrl-C and from `--smoke`. Every
        `systemctl restart` (promote.sh does one whenever streamd changes)
        dropped the buffer instead — a flush interval normally, up to
        SPILL_CAP rows if a stall was in progress, which is the restart a
        wedged archive makes most likely.

        Returns None where the loop cannot take signal handlers (Windows,
        a non-main thread, an embedded loop in the suite): the daemon then
        behaves exactly as before rather than refusing to start.
        """
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        self._stop_signals = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, ValueError):
                continue
            self._stop_signals.append(sig)
        if not self._stop_signals:
            return None
        return asyncio.create_task(stop.wait(), name="stop")

    def _release_stop(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in getattr(self, "_stop_signals", []):
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
        self._stop_signals = []

    def _final_drain(self, elapsed: Callable[[], float] | None = None) -> None:
        """The last write of this process's life, and the one that must not
        raise.

        Four archive holes live here. (a) and (b) only open on the path
        where the archive is unreachable — which at shutdown is the LIKELY
        path, because a wedged archive is the usual reason a restart is
        happening. (c) opens on the OPPOSITE path: an archive that is
        reachable but has a wedge's worth of backlog queued behind it,
        where the flush runs past systemd's SIGKILL rather than failing.
        (a) `store.flush()` raising means every buffered row dies with the
        process; the sidecar exists exactly for that, so spill EVERYTHING
        rather than just the overflow above SPILL_CAP, which at shutdown
        protects nothing: there is no next flush for the rows it leaves in
        memory. (This once justified itself with "a sub-hour stall never
        reaches SPILL_CAP" — false, and refuted by the measurement recorded
        beside STALL_LOG above: two of the three ~30 min episodes DID reach
        the cap. The cap was ~27 min of firehose then (~8 min since 2026-10-23), not the ~1 h it was
        documented as; see `StreamStore.BUFFER_ROWS_PER_S`. The spill-all is
        right for the reason stated here, which does not depend on it.) (c) The
        drain is a race against the unit's `TimeoutStopSec` at a measured
        `StreamStore.FLUSH_ROWS_PER_S`, and LOSING that race is worse than not starting: a
        SIGKILL lands after `flush()` has moved the buffers into locals,
        skipping the `except BaseException` that would put them back and
        the `spill_all` that would have saved them. Refused above the row
        budget; see `DRAIN_BUDGET_S`. (b) The open stall episode
        would never be written: `ok()` is unreachable when the drain that
        would have ended the stall is the thing that failed, so the episode
        the restart interrupted is recorded as `open` — a lower bound.
        (d) The drain does not own this store alone: the periodic flush it
        races runs on an `asyncio.to_thread` worker that OUTLIVES the task
        cancellation in `run()`'s `finally` (measured). Two `flush()` calls
        archive the same sidecar twice, and a `spill_all` beside one lands
        in the file that flush unlinks after commit. Everything below is
        therefore under `store.exclusive`, and a wait it loses is declined
        rather than raced; see `DRAIN_LOCK_WAIT_S`.

        Nothing here propagates: this runs inside `run()`'s `finally`, where
        a raise would mask the exception that ended the daemon and skip the
        shutdown line.
        """
        now = datetime.now(UTC)
        t0 = _time.monotonic()
        if elapsed is None:

            def elapsed() -> float:
                return _time.monotonic() - t0

        with self.store.exclusive(DRAIN_LOCK_WAIT_S) as got:
            if not got:
                # (d) A periodic flush is still writing on its worker
                # thread, so touching the SIDECAR here is a hole: a flush
                # would archive it twice, a spill would be unlinked by the
                # commit in flight. What is at risk is only what arrived
                # since that flush swapped the buffers -- and until
                # 2026-10-14 this branch left exactly that to die with the
                # process (measured: a poweroff inside an outside hold,
                # 143,520 rows "left in memory"). The snapshot goes to a
                # FRESH file the in-flight flush cannot see, untrimmed, so
                # the next boot adopts it: duplicates possible, holes not.
                held = self.store.pending
                try:
                    moved, path = self.store.spill_snapshot(now)
                except Exception as snap_exc:
                    _log(
                        f"CRITICAL final drain SKIPPED: a flush still holds the store "
                        f"after {DRAIN_LOCK_WAIT_S:.0f}s and the snapshot refused "
                        f"({_short_err(snap_exc)}) -- {held} row(s) lost"
                    )
                    moved = 0
                else:
                    _log(
                        f"final drain SKIPPED: a flush still holds the store after "
                        f"{DRAIN_LOCK_WAIT_S:.0f}s; {moved} row(s) snapshotted to "
                        f"{path.name if path else 'nothing'} for the next boot to adopt "
                        f"(the in-flight flush keeps its own batch)"
                    )
                self.stalls.interrupted(now, handoff=moved, spilled=self.store.spilled)
                return
            self._drain_locked(now, elapsed)

    def _drain_locked(self, now: datetime, elapsed: Callable[[], float]) -> None:
        """The drain proper, under `store.exclusive`. Split out so the
        decision and the write it leads to cannot be reached without the
        lock they both depend on."""
        # What is left of the budget after the wait above -- SIGKILL lands
        # `TimeoutStopSec` after SIGTERM, not after the lock came free. The
        # charge is truncated to WHOLE seconds so an uncontended drain (the
        # normal case: microseconds to take a free lock) is charged nothing
        # and the boundary stays exactly where DRAIN_BUDGET_S puts it.
        # Sub-second resolution here would be false precision anyway --
        # FLUSH_ROWS_PER_S is a rounded-down measurement, and one second of
        # it is 100,000 rows.
        left = max(0.0, DRAIN_BUDGET_S - float(int(elapsed())))
        budget = int(left * self.store.FLUSH_ROWS_PER_S)
        est = self.store.drain_rows_estimate()
        if est > budget:
            # (c) The flush cannot finish before systemd's SIGKILL, so
            # starting it is how the rows are lost — see DRAIN_BUDGET_S.
            # Hand the tape to the sidecar instead and let the next boot
            # drain it. Note the estimate counts sidecar rows that are
            # ALREADY on disk, so `moved` here is only what left memory.
            moved = 0
            try:
                moved = self.store.spill_all()
            except Exception as spill_exc:
                _log(
                    f"CRITICAL drain of ~{est} row(s) exceeds the {left:.0f}s "
                    f"budget left and the sidecar refused the handoff "
                    f"({_short_err(spill_exc)}) — {self.store.pending} row(s) lost"
                )
            else:
                _log(
                    f"final drain DECLINED: ~{est} row(s) is "
                    f"~{est / self.store.FLUSH_ROWS_PER_S:.0f}s of flush against the "
                    f"{left:.0f}s left of a {DRAIN_BUDGET_S:.0f}s budget; "
                    f"{moved} row(s) moved to the sidecar "
                    f"for the next boot to drain"
                )
            # No flush failed here, so the episode is not closed and no
            # exception is accounted against it; `interrupted` is a no-op
            # unless a stall was already open, which is the only way a
            # sidecar this large gets built in the first place.
            self.stalls.interrupted(now, handoff=moved, spilled=self.store.spilled)
            return
        try:
            out = self.store.flush_outcome()
        except Exception as exc:
            held = self.store.pending
            try:
                moved = self.store.spill_all()
            except Exception as spill_exc:
                moved = 0
                _log(
                    f"CRITICAL final drain failed ({_short_err(exc)}) and the sidecar "
                    f"refused it ({_short_err(spill_exc)}) — {held} row(s) lost"
                )
            else:
                _log(
                    f"final drain FAILED ({_short_err(exc)}); {moved} row(s) moved to the "
                    f"sidecar for the next boot to drain"
                )
            self.stalls.observe(held, self.store.spilled, exc, now)
            self.stalls.interrupted(now, handoff=moved)
        else:
            # THE SAME RULE AS THE FLUSHER, ONE LEVEL DOWN (mistakes #103,
            # #97). `flush_outcome` returns without opening the archive when
            # there is nothing to write, and this branch used the count-only
            # `flush()` and reported `ok` unconditionally -- closing an open
            # episode on the strength of a call that never touched the file,
            # in the one path that runs while the daemon is dying and so is
            # the last thing the ledger ever says about that episode.
            #
            # Latent today, and only by an invariant nothing enforced: an
            # episode opens from a flush that RAISED, which cannot happen
            # unless there were rows or a sidecar, so `drain_rows_estimate`
            # is non-zero and the drain's own flush opens the file. That
            # invariant is asserted in `tests/test_stream_stalls.py` rather
            # than trusted -- `drain_rows_estimate` already reads an
            # unstattable sidecar as zero, so the arithmetic that protects
            # this line is one suppressed OSError wide.
            #
            # An untouched drain is not a recovery and is not a loss: the
            # episode simply outlives this process, which is what
            # `interrupted` says (and is a no-op when none is open).
            if out.layout:
                _log(f"archive layout: {out.layout}")
            if out.touched:
                self.stalls.ok(now)
            else:
                self.stalls.interrupted(now, handoff=0)

    async def run(self, duration: float | None = None) -> None:
        # Before any flush: a shutdown snapshot (see `_final_drain`, the
        # refused branch) is a sidecar the flusher does not know about until
        # it is folded in, and this is the one moment no flush can race it.
        adopted = self.store.adopt_snapshots()
        if adopted:
            _log(f"adopted {adopted} row(s) from shutdown snapshot(s) into the sidecar")
        swept, swept_b = self.store.sweep_staged()
        if swept:
            _log(
                f"removed {swept} staged CSV file(s) a killed run left beside the"
                f" archive ({swept_b / 1e6:.1f} MB)"
            )
        self.store.mark_startup_gap()
        self.stalls.arm(datetime.now(UTC))
        self._start_feed_watches()
        tasks = [
            asyncio.create_task(self.kalshi_trades(), name="kalshi-trades"),
            asyncio.create_task(self.kalshi_books(), name="kalshi-books"),
            asyncio.create_task(self.kalshi_lifecycle(), name="kalshi-lifecycle"),
            asyncio.create_task(self.kalshi_ticker(), name="kalshi-ticker"),
            asyncio.create_task(self.poly_books(), name="poly-books"),
            asyncio.create_task(self.flusher(), name="flusher"),
            asyncio.create_task(self.heartbeat(), name="heartbeat"),
            asyncio.create_task(self.loop_watch(), name="loop-watch"),
        ]
        stop = self._install_stop()
        running = asyncio.gather(*tasks)
        try:
            if duration:
                await asyncio.sleep(duration)
            elif stop is None:
                await running
            else:
                done, _ = await asyncio.wait({running, stop}, return_when=asyncio.FIRST_COMPLETED)
                # A task that died still has to surface with its traceback;
                # only the signal arm is a normal end.
                if running in done:
                    running.result()
        finally:
            self._release_stop()
            if stop is not None:
                stop.cancel()
            running.cancel()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # `running` gathers the same tasks, so its outcome is already
            # accounted for -- but an unretrieved cancelled gather prints a
            # bare traceback over the shutdown line at interpreter exit, and
            # the shutdown line is the one an operator reads. Consumed, never
            # awaited: this is a shutdown path and must not be able to block.
            if running.done():
                with contextlib.suppress(asyncio.CancelledError):
                    running.exception()
            # The stop minute's rows read connected_s < 60 -> alive FALSE:
            # the daemon is going down, which is exactly what they should say.
            self.hb.roll_partial()
            self._final_drain()
            holds = self.store.take_flush_holds()
            steps = self.store.take_flush_steps()
            lag = self.loop_lag.take()
            rx = self.rx_gap.take(asyncio.get_running_loop().time())
            tail = (holds, steps, lag, rx, self.recv_lag.take())
            extras = self.feed_extras()
            _log(stats_line("shutdown; ", self.report_stats(), None, None, *tail, extras))
            self._drain_feed_lines()
            self._stop_feed_watches()


def main() -> None:
    ap = argparse.ArgumentParser(description="hyxlab live stream daemon")
    ap.add_argument("--db", default="data/hyxstream.duckdb")
    ap.add_argument("--watchlist", default=None)
    ap.add_argument("--smoke", type=float, default=None, help="run N seconds, then exit")
    ap.add_argument(
        "--raw-frames",
        default="data/raw_frames",
        help="root for the raw Kalshi frame files; '' keeps none",
    )
    ap.add_argument(
        "--raw-retain-days",
        type=int,
        default=RAW_RETAIN_DAYS,
        help="raw-frame day directories kept (pruned hourly by the writer)",
    )
    ap.add_argument("--env", default=".env", help="KEY=VALUE file for the Kalshi credentials")
    args = ap.parse_args()

    # Own the stream archive before opening it. DuckDB's file lock is held
    # only for the duration of each flush, so between flushes it excludes
    # nothing: two daemons on one file interleave duplicate book_events and
    # stream_trades into tables that have no key and never dedupe, and a
    # duplicated DELTA corrupts every book replay downstream of it. The
    # data is unrecoverable — neither venue serves historical books — so
    # the second copy must never start.
    lock, why = db_owner_lock_or_reason(args.db)
    if lock is None:
        print(f"[streamd] {why}; not starting", flush=True)
        raise SystemExit(75)

    load_env(args.env)
    from hyxlab.watchlist import DEFAULT_WATCHLIST, load_watchlist

    watchlist = load_watchlist(args.watchlist or str(DEFAULT_WATCHLIST))
    store = StreamStore(args.db)
    raw = (
        RawFrameWriter(args.raw_frames, retain_days=args.raw_retain_days)
        if args.raw_frames
        else None
    )
    if raw is not None:
        raw.start()
    daemon = Daemon(store, watchlist, raw)
    _log(f"starting (db={args.db}, raw_frames={args.raw_frames or 'off'}, smoke={args.smoke})")
    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(daemon.run(duration=args.smoke))
    finally:
        if raw is not None and not raw.close(RAW_CLOSE_S):
            print(f"[streamd] raw frames: close timed out after {RAW_CLOSE_S:.0f}s", flush=True)
    print(f"[streamd] final counts: {store.counts()}", flush=True)


if __name__ == "__main__":
    main()
