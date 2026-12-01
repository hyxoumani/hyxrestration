"""Shadow harness (Tier 3): strategies run against the LIVE market with
ledger-only orders — the strongest no-lookahead tier that exists without
capital, because the future hasn't happened when decisions are made.

    python -m simulator.shadow [--latency 2.0] [--poll 20] [--duration N]

Architecture: the Simulator is already an online algorithm, so shadow =
a persistent Simulator instance fed by a live tail of the stream archive
(data/hyxstream.duckdb, read-only polls; the daemon flushes every ~15 s).
BookReplayer turns new events into ms-fidelity snapshots; sim.step()
executes with the same latency model as backtests — which makes shadow
runs directly comparable to sim replays over the same recorded window:
the divergence IS the fill-model calibration error.

The tail lag (one stream flush plus one poll: ~15–35 s behind the venue
at the default 20 s poll, ~15–75 s at the unit's 60 s) is wall-clock only.
The sim runs on EVENT time, so where a poll cuts the stream changes no
fill (test_where_the_poll_cuts_the_stream_does_not_change_a_fill); the
period is the price of the archive attach, a constant per poll. Fills/equity persist to data/hyxshadow.duckdb (own file — sim-side
writer, never touches the collection archives' locks).

v1 scope: taker scoring via the latency model. Maker queue-position
bounds (design note in simulation-honesty.md) are the next iteration.
Restart = fresh sim state (positions reset); each run gets a run_id.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from hyxlab.diskfloor import DiskFloorRefused, refuse_below_floor
from hyxlab.lockid import db_owner_lock_or_reason
from hyxlab.memcap import rss_anon_mb
from hyxlab.store import (
    attach_wait_block,
    charge_hold,
    connect_retry,
    held_duck,
    held_store,
    lock_holder,
    lock_refused,
    reset_attach_waits,
    spill_cap,
)
from hyxlab.streamstore import BookEvent
from hyxlab.watchlist import DEFAULT_WATCHLIST, load_watchlist
from simulator.bookreplay import (
    BOOK_GAPS,
    SEED_MAX_LOOKBACK_H,
    SERIES_PREDICATE,
    BookReplayer,
    replay_snapshots,
    seed_floor,
    stream_events,
)
from simulator.registry import build as build_strategies
from simulator.sim import Simulator

STREAM_DB = "data/hyxstream.duckdb"
#: The FILENAME, which is how an attach row names its database -- the scope
#: `shadow_stream_holds` is published under.
STREAM_DB_NAME = Path(STREAM_DB).name
SHADOW_DB = "data/hyxshadow.duckdb"
# The daemon runs under MemoryMax=1G, but DuckDB's default memory_limit
# scales with SYSTEM RAM — the seed-time ORDER BY over book_events blew
# through the cgroup cap and got the process kernel-OOM-killed at boot
# (2026-07-11 and 2026-07-12, both recovered only by systemd restart).
# Bound the engine well under the cap and let it spill to disk instead.
DUCK_MEM = "512MiB"
DUCK_THREADS = 2
# Spill LOCATION is not set here. It was one constant directory shared by
# every process that came through `stream_conn` — including
# `simulator.run_l2`, a by-hand CLI reading the same archive while this
# daemon is live. Two DuckDB processes spilling into one directory crash
# or misread each other's blocks (measured 2026-08-26, EXP-1373).
# `hyxlab.store` now gives every connection a process-private directory,
# so the override that made them share is gone rather than repointed.
# Metadata recency window (see _try_load_markets): a settled market stays
# loaded this many days past close so every poll between "result lands"
# and "falls out of the window" can consume it; _settle runs per poll
# (~20s), so the margin is enormous. Held markets are pinned regardless,
# so this window is a safety net, not a correctness requirement — the
# settled-within-window term DOMINATES the loaded dict: kalshi settles
# 25-55k markets/day (2026-08-08, hourly crypto brackets). Bounded by
# settle-rate x window, not archive age. Tightened 3 -> 1 on 2026-08-14
# after matured churn reached 63-65k closes/day and the reload line
# crossed the ~150k advisory ceiling (peak 154,933 at 17:43Z; the 3-day
# window steady-states near 15k unsettled + 3x64k ~ 207k). One day
# ~ 15k + 65k ~ 80k, comfortably in band. Held-market pinning
# (include=held) independently guarantees settlement visibility, so the
# window is a safety net, not a correctness requirement. Shipped with
# --defer=hyxlab-shadow.service: the running daemon keeps the 3-day
# window until its next NATURAL restart (never restart mid-run for
# this — that closes the live probe ledger).
MARKETS_ALIVE_DAYS = 1


def stream_conn(path: str) -> duckdb.DuckDBPyConnection:
    """Read-only stream-archive connection with the engine bounded
    below the unit's cgroup cap (see DUCK_MEM note above)."""
    conn = connect_retry(path)
    # Tuning failures CLOSE the connection before re-raising. `connect_retry`
    # has already opened the file by this point, so an exception escaping
    # here would leave a read attach on a daemon-owned archive with no
    # reference left to close it -- the exact harm `held_stream_conn` below
    # exists to measure, leaked by the measurement's own setup, and held
    # until the daemon exits rather than for the ~0.1s a poll needs.
    try:
        conn.execute(f"SET memory_limit = '{DUCK_MEM}'")
        conn.execute(f"SET threads = {DUCK_THREADS}")
        # Re-derive the spill bound AFTER the override. `connect_retry` runs
        # `spill_cap` at the chokepoint, but its input is
        # `current_setting('memory_limit')` — read one statement before this
        # one lowers it — so the cap this connection would otherwise carry is
        # a multiple of a limit it no longer has. Measured 2026-08-27 outside
        # a cgroup: `max_temp_directory_size` 344.1 GiB (the free-disk term,
        # from the host-RAM default) against the 4.0 GiB this yields. The
        # chokepoint's ORDER rule is the same rule; this is the one site that
        # moves the limit after passing through it.
        spill_cap(conn, path)
    except BaseException:
        conn.close()
        raise
    return conn


#: A poll that keeps failing reprints its reason every this many polls (an
#: hour at the 60 s period), so a permanent failure is not one line long.
POLL_FAIL_REPEAT = 60


class PollFailures:
    """Why a poll of the stream archive failed, said once per episode.

    `poll_once` swallowed every `duckdb.Error` under the comment "daemon
    mid-flush; next poll catches up" -- a cause nobody checked. The ledger
    counts an exhausted ladder (`exhausted_n`) and keeps no error, so after
    each stream restart the shadow lost one to three 28 s ladders (seven
    restarts 11-11..11-18, 4 min 37 s after the 11-18 cold boot) and
    nothing recorded WHO refused it; the stream's own flushes, once timed,
    held at most 2.5 s through one of them (mistakes #211). A query error
    after a schema change would have been swallowed the same way, forever.

    Pure but for the injected clock and holder lookup: `failed` returns the
    line to print (the episode's first failure, then every
    `POLL_FAIL_REPEAT`th), `ok` the recovery line with the episode's count
    and span. The holder is read at the FIRST failure because /proc can name
    it only while it is alive (`store.lock_holder`).
    """

    def __init__(self, clock=time.monotonic, holder=lock_holder) -> None:
        self._clock = clock
        self._holder = holder
        self.n = 0
        self._started = 0.0

    def failed(self, exc: BaseException) -> str | None:
        self.n += 1
        if self.n == 1:
            self._started = self._clock()
        elif self.n % POLL_FAIL_REPEAT:
            return None
        text = " ".join(str(exc).split())[:240]
        if lock_refused(exc):
            who = self._holder(exc) or "a holder no longer alive"
            why = f"refused by {who}"
        else:
            why = "NOT a lock refusal"
        return f"[shadow] poll FAILED x{self.n} ({why}; {type(exc).__name__}: {text})"

    def ok(self) -> str | None:
        if self.n == 0:
            return None
        n, span = self.n, self._clock() - self._started
        self.n = 0
        return f"[shadow] poll recovered after {n} failed poll(s) over {span:.0f}s"


def stats_line(prefix: str, stats: dict, fills_n: int, holds: dict | None) -> str:
    """The daemon's periodic / final journal line, rendered in ONE place.

    Two publishers (the 300s report and `done:`) render the same reading;
    a field added to one and not the other is a wrong number in the
    other (#95). `rss_anon_mb` is read at render time -- the line IS the
    sample.
    """
    rss = rss_anon_mb()
    rss_s = "None" if rss is None else f"{rss:.1f}"
    return (
        f"[shadow] {prefix}{stats} fills={fills_n} rss_anon_mb={rss_s}"
        f" stream_holds={json.dumps(holds)}"
    )


def stream_holds_block() -> dict | None:
    """The reading `shadow_stream_holds` is named after, in ONE place.

    `rows=False`: a day of polling is ~4,300 attaches and the per-attach
    sample would be the whole journal. The margin is the message, and the
    block's own totals are untrimmed regardless.

    `db=` IS LOAD-BEARING, and was not needed until 2026-09-28. This
    reading is named after one file -- what this daemon costs the archive
    a 24/7 writer owns -- and while `stream_conn` was the only ledgered
    attach in the process, an unscoped block WAS that file. It no longer
    is: `duck_connect` and `Store` record too, so unscoped this would
    fold in the daemon's own ledger (several writes per 20s poll, on a
    file nothing else wants) and the hourly markets read on the shared
    archive -- three files under a name that promises one, with the
    stream's own hold diluted into them.

    A FUNCTION, not two call sites, for the #95 reason: this daemon
    publishes the same reading twice (the 300s journal line and the
    end-of-run row) and a scope added to one of them is a wrong number
    in the other.
    """
    return attach_wait_block(rows=False, db=STREAM_DB_NAME)


@contextmanager
def held_stream_conn(path: str) -> Iterator[duckdb.DuckDBPyConnection]:
    """`stream_conn`, and the hold is measured and charged to the attach.

    `hyxstream.duckdb` is owned by a 24/7 writer, and a reader attached to
    it excludes that writer for every second it stays attached -- which is
    how a 45m45s divergence replay cost `collector.streamd` 387,856 rows
    to the torn-append sidecar while publishing a flawless `attach_wait`
    (mistakes #91). `stream_conn` cannot simply BE `held_attach`: it lowers
    `memory_limit` after the attach and re-derives the spill bound, so it
    owns the connection between the open and the caller. It borrows the
    hold seam instead.
    """
    conn = stream_conn(path)
    with charge_hold(conn.close):
        yield conn


#: EDG-164's key. Unset (or 0/false/off/no) is today's daemon, byte for byte:
#: no aligner is built, no stat is taken, no line is printed.
FLUSH_ALIGN_ENV = "HYXLAB_SHADOW_FLUSH_ALIGN"
#: `collector.streamd.FLUSH_SECS`. The daemon sleeps this long after each
#: flush RETURNS -- after the close that is the checkpoint -- so the archive
#: is free for at least this long after the file's last write. Copied, not
#: imported (simulator -> collector crosses the boundary); a test pins it.
ALIGN_GAP_S = 15.0
#: Wait this long past the file's last write before attaching: the close's
#: final write is followed by the WAL's unlink and the lock's release, ~20 ms
#: later on the live file (EDG-164, 150 s of `stat` samples).
ALIGN_SETTLE_S = 0.25
#: Slack between the end of our hold and the daemon's next open.
ALIGN_MARGIN_S = 2.0
#: Hold assumed before this run has measured one (the seed poll is excluded).
ALIGN_DEFAULT_HOLD_S = 3.0
#: The hold estimate is the longest of this many recent polls.
ALIGN_HOLD_WINDOW = 8
#: Never delay a poll by more than this; past it the poll goes ahead as it
#: does today (fail open). Longer than one flush cycle (~16.8 s) plus settle.
ALIGN_MAX_WAIT_S = 20.0
#: A file whose newest write is older than this has no flush cycle to avoid
#: (daemon stopped, or a WAL left by a crash): poll at once.
ALIGN_STALE_S = 45.0
ALIGN_STEP_S = 0.1


class FlushAligner:
    """Start each stream poll inside the daemon's quiet gap (EDG-164).

    `collector.streamd` opens `hyxstream.duckdb` once per flush and closes it
    again; the close is the checkpoint and the main file's last write, the
    WAL exists only between the flush's first commit and that close, and the
    daemon then sleeps `ALIGN_GAP_S` before its next open. So two `stat`
    calls -- the file's mtime and whether `<file>.wal` exists -- say where in
    the cycle we are, and no IPC is added and nothing is opened. Measured on
    the live file (150 s, stat only): a write burst every 16.6-17.0 s, end to
    end, ~0.6-0.8 s long, the WAL gone ~20 ms after the last write.

    A poll starts at once when the WAL is absent and the last write is
    between `settle_s` and `gap_s - margin_s - hold` seconds old, `hold` the
    longest of this run's last `ALIGN_HOLD_WINDOW` stream holds; otherwise it
    waits for the next flush to end. Fails open on every doubt: no file, a
    stale file, or `max_wait_s` reached. When the hold no longer fits the gap
    at all (`gap_s - margin_s - hold < settle_s`) no timing can avoid the next
    open, so it polls as soon as no flush is running and counts a `misfit` --
    the sign that the hold, not the timing, is the defect.

    Only WHEN a poll runs moves, never what it reads: the sim runs on event
    time (`test_where_the_poll_cuts_the_stream_does_not_change_a_fill`).
    """

    def __init__(
        self,
        path: str | Path,
        *,
        gap_s: float = ALIGN_GAP_S,
        settle_s: float = ALIGN_SETTLE_S,
        margin_s: float = ALIGN_MARGIN_S,
        default_hold_s: float = ALIGN_DEFAULT_HOLD_S,
        max_wait_s: float = ALIGN_MAX_WAIT_S,
        stale_s: float = ALIGN_STALE_S,
        step_s: float = ALIGN_STEP_S,
        wall=time.time,
        mono=time.monotonic,
        sleep=time.sleep,
        stat=os.stat,
    ) -> None:
        self.path = str(path)
        self.wal = self.path + ".wal"
        self.gap_s, self.settle_s, self.margin_s = gap_s, settle_s, margin_s
        self.default_hold_s, self.max_wait_s = default_hold_s, max_wait_s
        self.stale_s, self.step_s = stale_s, step_s
        self._wall, self._mono, self._sleep, self._stat = wall, mono, sleep, stat
        self._holds: deque[float] = deque(maxlen=ALIGN_HOLD_WINDOW)
        self.stats = {
            "n": 0,
            "in_gap_n": 0,
            "waited_n": 0,
            "waited_s_total": 0.0,
            "waited_s_max": 0.0,
            "timeout_n": 0,
            "misfit_n": 0,
            "open_n": 0,
        }

    def note_hold(self, held_s: float) -> None:
        self._holds.append(held_s)

    def hold_estimate(self) -> float:
        return max(self._holds) if self._holds else self.default_hold_s

    def _mtime(self, path: str) -> float | None:
        try:
            return self._stat(path).st_mtime
        except OSError:
            return None

    def wait(self) -> str:
        """Block until a poll may attach; returns why it may (the outcome
        counted in `stats`): in_gap, waited, timeout, misfit, open."""
        self.stats["n"] += 1
        t0 = self._mono()
        hi = self.gap_s - self.margin_s - self.hold_estimate()
        misfit = hi < self.settle_s
        outcome = "in_gap"
        while True:
            main = self._mtime(self.path)
            wal = self._mtime(self.wal)
            if main is None:
                outcome = "open"
                break
            now = self._wall()
            age = now - main
            newest_age = now - max(main, wal if wal is not None else main)
            if newest_age > self.stale_s:
                outcome = "open"
                break
            if wal is None and age >= self.settle_s and (misfit or age <= hi):
                if misfit:
                    outcome = "misfit"
                break
            waited = self._mono() - t0
            if waited >= self.max_wait_s:
                outcome = "timeout"
                break
            outcome = "waited"
            self._sleep(min(self.step_s, self.max_wait_s - waited))
        waited = self._mono() - t0
        key = {"in_gap": "in_gap_n", "waited": "waited_n", "timeout": "timeout_n"}.get(
            outcome, f"{outcome}_n"
        )
        self.stats[key] += 1
        if outcome != "in_gap":
            self.stats["waited_s_total"] += waited
            self.stats["waited_s_max"] = max(self.stats["waited_s_max"], waited)
        return outcome

    def line(self) -> str:
        s = dict(self.stats)
        s["waited_s_total"] = round(s["waited_s_total"], 3)
        s["waited_s_max"] = round(s["waited_s_max"], 3)
        s["hold_est_s"] = round(self.hold_estimate(), 3)
        return f"[shadow] flush_align {json.dumps(s)}"


_ALIGN_ON = {"1", "true", "on", "yes"}
_ALIGN_OFF = {"", "0", "false", "off", "no"}


def flush_aligner_from_env(environ, path: str | Path) -> tuple[FlushAligner | None, str | None]:
    """`(aligner or None, journal line or None)` from `FLUSH_ALIGN_ENV`.
    Unset/off -> (None, None). A value it cannot read is OFF, said once;
    it never raises (the daemon must start whatever the drop-in says)."""
    raw = environ.get(FLUSH_ALIGN_ENV)
    if raw is None:
        return None, None
    val = raw.strip().lower()
    if val in _ALIGN_OFF:
        return None, None
    if val not in _ALIGN_ON:
        return None, f"[shadow] flush align: {FLUSH_ALIGN_ENV}={raw!r} not understood; off"
    return FlushAligner(path), (
        f"[shadow] flush align (EDG-164): on -- polls start {ALIGN_SETTLE_S:g}s after"
        f" a flush's last write, inside {ALIGN_GAP_S:g}s - {ALIGN_MARGIN_S:g}s - hold;"
        f" at most {ALIGN_MAX_WAIT_S:g}s late"
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_runs (
    run_id     VARCHAR PRIMARY KEY,
    started_at TIMESTAMP,
    latency_s  DOUBLE,
    strategies VARCHAR,
    anchor     TIMESTAMP
);
CREATE TABLE IF NOT EXISTS shadow_fills (
    run_id    VARCHAR NOT NULL,
    strategy  VARCHAR NOT NULL,
    venue     VARCHAR NOT NULL,
    market_id VARCHAR NOT NULL,
    side      VARCHAR NOT NULL,
    qty       DOUBLE NOT NULL,
    price     DOUBLE NOT NULL,
    fee       DOUBLE NOT NULL,
    maker     BOOLEAN,
    ts        TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow_settlements (
    run_id    VARCHAR NOT NULL,
    strategy  VARCHAR NOT NULL,
    venue     VARCHAR NOT NULL,
    market_id VARCHAR NOT NULL,
    side      VARCHAR NOT NULL,
    qty       DOUBLE NOT NULL,
    result    VARCHAR NOT NULL,
    payout    DOUBLE NOT NULL,
    ts        TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow_equity (
    run_id VARCHAR NOT NULL,
    ts     TIMESTAMP NOT NULL,
    equity DOUBLE NOT NULL
);
-- What this daemon's reads COST the writer that owns hyxstream.duckdb.
-- Shadow is not a report: it has no artifact to carry an `attach_wait`
-- block, and that absence is why `tests/test_hold_discipline.py` could
-- not see the largest unmeasured hold in the repo (mistakes #91's
-- written limit). This table is the artifact.
--
-- EVERY COLUMN IS CUMULATIVE SINCE PROCESS START, not per-interval.
-- Deliberate, and the reason `run_id` is on the row: a max is the only
-- honest home for the BOOT SEED, which attaches once and holds the
-- archive across a replay measured at 2,084,503 rows (2026-07-31
-- promote) while every later poll holds it for milliseconds. Per-interval
-- rows would put that hold in one row of ~4,300/day and every query that
-- averaged or sampled them would miss it. Difference two rows for an
-- interval; read the last row of a run_id for the run's whole bill.
CREATE TABLE IF NOT EXISTS shadow_stream_holds (
    run_id         VARCHAR NOT NULL,
    ts             TIMESTAMP NOT NULL,
    attaches       BIGINT NOT NULL,
    held_n         BIGINT NOT NULL,
    held_unknown_n BIGINT NOT NULL,
    held_s_total   DOUBLE NOT NULL,
    held_s_max     DOUBLE NOT NULL,
    contended_n    BIGINT NOT NULL,
    exhausted_n    BIGINT NOT NULL
);
"""


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


class ShadowLedger:
    def __init__(self, path: str | Path = SHADOW_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with held_duck(str(self.path)) as conn:
            conn.execute(_SCHEMA)
            # pre-anchor DBs: add the column in place
            conn.execute("ALTER TABLE shadow_runs ADD COLUMN IF NOT EXISTS anchor TIMESTAMP")
            conn.execute("ALTER TABLE shadow_runs ADD COLUMN IF NOT EXISTS seed_floor TIMESTAMP")

    def start_run(self, run_id: str, latency: float, strategies: list[str]) -> None:
        with held_duck(str(self.path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO shadow_runs"
                " (run_id, started_at, latency_s, strategies, anchor) VALUES (?,?,?,?,NULL)",
                [run_id, datetime.now(UTC).replace(tzinfo=None), latency, ",".join(strategies)],
            )

    def set_anchor(self, run_id: str, anchor: datetime, seed_floor: datetime | None = None) -> None:
        """Record where trading actually starts (cursor at first poll) and
        where the book seed STARTED — the divergence replay reproduces the
        run, so it needs the exact window and must seed from where the run
        did. Runs before 2026-11-14 seeded from the newest gap row of any
        shard (`seed_floor` NULL), and a replay that seeded them wider
        would trade books the shadow never knew (mistakes #196)."""
        with held_duck(str(self.path)) as conn:
            conn.execute(
                "UPDATE shadow_runs SET anchor=?, seed_floor=? WHERE run_id=?",
                [_naive(anchor), _naive(seed_floor) if seed_floor is not None else None, run_id],
            )

    def record_holds(self, run_id: str, block: dict | None) -> None:
        """Persist one cumulative `attach_wait` reading for `run_id`.

        `None` when nothing attached through the retry helpers -- written as
        no row rather than a row of zeros, for the reason the block itself
        is `None` there: zeros read as "attached instantly and held
        nothing", which is the claim an unmeasured holder must not get to
        make (mistakes #91).
        """
        if block is None:
            return
        refuse_below_floor(str(self.path))
        with held_duck(str(self.path)) as conn:
            conn.execute(
                "INSERT INTO shadow_stream_holds VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    run_id,
                    datetime.now(UTC).replace(tzinfo=None),
                    block["n"],
                    block["held_n"],
                    block["held_unknown_n"],
                    block["held_s_total"],
                    block["held_s_max"],
                    block["contended_n"],
                    block["exhausted_n"],
                ],
            )

    def persist(
        self,
        run_id: str,
        fills: list,
        equity: tuple[datetime, float] | None,
        settlements: list | None = None,
    ) -> None:
        if not fills and equity is None and not settlements:
            return
        # Refused BEFORE the attach under the disk floor (`hyxlab.diskfloor`,
        # mistakes #257): the commit's checkpoint rewrites a metadata block
        # in place and a kernel ENOSPC inside it can tear the file. The
        # caller holds the rows exactly as it does for a lock refusal.
        refuse_below_floor(str(self.path))
        with held_duck(str(self.path)) as conn:
            # ONE transaction. The caller advances its persisted-counters
            # only when this returns and re-sends the same fills when it
            # raises, which is correct only if a raise wrote nothing: as
            # three autocommits, a failure on the settlements or the equity
            # point left the fills committed and the retry doubled them. An
            # exception leaves the transaction open and the `with` closes
            # the connection, which rolls it back.
            conn.execute("BEGIN")
            if fills:
                conn.executemany(
                    "INSERT INTO shadow_fills VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            run_id,
                            f.strategy,
                            f.venue,
                            f.market_id,
                            f.side,
                            f.qty,
                            f.price,
                            f.fee,
                            f.maker,
                            _naive(f.ts),
                        )
                        for f in fills
                    ],
                )
            if settlements:
                conn.executemany(
                    "INSERT INTO shadow_settlements VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            run_id,
                            s.strategy,
                            s.venue,
                            s.market_id,
                            s.side,
                            s.qty,
                            s.result,
                            s.payout,
                            _naive(s.ts),
                        )
                        for s in settlements
                    ],
                )
            if equity is not None:
                conn.execute(
                    "INSERT INTO shadow_equity VALUES (?,?,?)",
                    [run_id, _naive(equity[0]), equity[1]],
                )
            conn.execute("COMMIT")


class ShadowRunner:
    def __init__(
        self,
        strategies: list,
        latency: float = 2.0,
        stream_db: str = STREAM_DB,
        archive_db: str = "data/hyxlab.duckdb",
        ledger: ShadowLedger | None = None,
        series: list[str] | None = None,
        aligner: FlushAligner | None = None,
    ) -> None:
        self.stream_db = stream_db
        # EDG-164: None (the default) polls whenever the loop comes round, as
        # before; an aligner moves the attach into the daemon's flush gap.
        self.aligner = aligner
        # Seconds the last tail poll held the stream file, open to close
        # (None after a seed poll or a failure): the aligner's hold input.
        self.last_hold_s: float | None = None
        # The Kalshi series whose books this runner reads -- pushed into
        # every book_events query (seed and poll) so rows of other series
        # are never fetched. None reads every series (the test harness's
        # synthetic markets have no series). The daemon passes
        # `shadow_universe()`; see there for why.
        self.series = sorted(series) if series is not None else None
        self.archive_db = archive_db
        self.ledger = ledger or ShadowLedger()
        self.run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%S}"
        # The archive may be writer-locked for minutes (sweep/backfills).
        # Market metadata only gates settlement/expiry, so shadow starts
        # without it and keeps retrying from the poll loop.
        markets = self._try_load_markets() or {}
        self.sim = Simulator(markets, strategies, latency=latency)
        self.replayer = BookReplayer()
        self.cursor: datetime | None = None  # start from NOW (first poll sets it)
        self.gap_cursor: datetime | None = None
        self._n_fills_persisted = 0
        self._n_settlements_persisted = 0
        self._markets_loaded_at = time.monotonic() if markets else float("-inf")
        self.ledger.start_run(self.run_id, latency, [s.name for s in strategies])
        self.stats = {"snapshots": 0, "events": 0, "polls": 0}
        self.poll_failures = PollFailures()

    def _try_load_markets(self) -> dict | None:
        # The unfiltered markets dict is ~430MB and grows ~13k rows/day
        # (2026-08-07) — the hourly reload transiently double-holds it,
        # which walked this daemon to within ~35MB of its 1G cgroup cap.
        # Shadow trades the live kalshi stream only, so load kalshi
        # markets that are unsettled or recently closed (measured
        # 2026-08-08: ~101k rows ~90MB — see MARKETS_ALIVE_DAYS for the
        # breakdown), and PIN whatever the sim still holds: a held market
        # that settles after the recency window (the weeks-out macro
        # cohorts) must stay visible to _settle or its payout is never
        # credited.
        held: set[tuple[str, str]] = set()
        sim = getattr(self, "sim", None)
        if sim is not None:
            held.update((v, m) for (_, v, m, _), q in sim.ctx._positions.items() if q)
            held.update(sim._resting.keys())
        # `held_store`, not a bare `Store`: this is a read attach on
        # `data/hyxlab.duckdb` -- the file the 5-minute collector writes --
        # held across a ~101k-row markets query every hour, for the
        # daemon's whole life, and charged to nobody until `Store` became a
        # ledgered attach. A hold here is a dropped capture cycle.
        try:
            with held_store(self.archive_db, read_only=True) as store:
                return store.markets(venue="kalshi", alive_days=MARKETS_ALIVE_DAYS, include=held)
        except duckdb.Error:
            return None

    def _seed(self, conn) -> None:
        """Replay the archive since the seed floor into the replayer, up to
        the anchor `self.cursor`; prints the seed line. Raises on any error
        with the replayer possibly half-seeded -- the caller drops it."""
        if self.cursor is None:
            return
        # The EARLIEST of each connection's last break, with
        # the later breaks replayed inside the seed -- not the
        # newest gap row, which since per-shard rows (11-02) is
        # one connection's reconnect and leaves every other
        # shard's books unknown until it too reconnects
        # (`bookreplay.seed_floor`, mistakes #196).
        sf = seed_floor(conn, self.cursor)
        floor = sf.floor
        self.ledger.set_anchor(self.run_id, self.cursor, floor)
        # Seed through `bookreplay.stream_events` — THE ONE
        # walk over book_events — rather than a fourth
        # hand-rolled query. That module's docstring already
        # says the duplication is why its memory fix reached
        # only one caller, and this was the caller it missed:
        # measured 2026-08-27 (EXP-1375) on the live archive,
        # an UNSLICED sort of this shape DIES at a 24h window
        # (10.4M rows) under the 512MiB DUCK_MEM limit, while
        # the sliced walk does 72h / 26.0M rows spilling
        # 45 MiB. The seed window is "since the last book
        # gap", whose size is decided by a RACE: promote.sh
        # restarts hyxlab-stream and hyxlab-shadow together,
        # so if shadow reads the floor before stream writes
        # its `daemon_start` gap row it seeds from the
        # PREVIOUS break instead. Measured at the 2026-07-31
        # 20:34 promote: 2,084,503 rows against the 21,419
        # the winning ordering gives — a 97x swing on a race,
        # kernel-OOM-killed at boot. 2.08M rows still fit;
        # 10.4M do not, and nothing bounds which side of that
        # the race lands on. Slicing removes the tail.
        #
        # BOUNDED ABOVE AT THE ANCHOR, which the hand-rolled
        # query was not. `self.cursor` was read from a live
        # archive a daemon is still writing, so rows can land
        # between that read and this walk. An unbounded seed
        # APPLIES them, and the first real poll (`recv_ts >
        # cursor`) applies them AGAIN — a delta counted twice
        # is a book that never existed. `stream_events` is
        # half-open `(lo, hi]` and the poll is `> cursor`, so
        # the row at exactly the anchor belongs to the seed
        # and to nothing else.
        #
        # The floor is INCLUSIVE (see `lo_inclusive`): it is
        # a gap's `ended_at`, and a seq_reset gap ends at the
        # recv_ts of the reconnect image that re-seeds books.
        n_rows = 0

        def _seed_events():
            nonlocal n_rows
            for e in stream_events(
                conn,
                floor or datetime.min,
                self.cursor,
                series=self.series,
                lo_inclusive=True,
            ):
                n_rows += 1
                yield e

        seeded = 0
        for _ in replay_snapshots(_seed_events(), gaps=sf.gaps, replayer=self.replayer):
            seeded += 1
        capped = (
            f"; shard(s) {list(sf.capped_shards)} last re-imaged over"
            f" {SEED_MAX_LOOKBACK_H:g}h ago, unknown until they reconnect"
            if sf.capped_shards
            else ""
        )
        print(
            f"[shadow] seeded books from {n_rows} archived events"
            f" since {floor} ({seeded} top states, {sf.shards} shard(s),"
            f" {len(sf.gaps)} gap row(s) replayed{capped};"
            f" trading starts at {self.cursor})",
            flush=True,
        )

    def _read_new(self) -> tuple[list[BookEvent], list[tuple]]:
        self.last_hold_s = None
        with held_stream_conn(self.stream_db) as conn:
            t_open = time.monotonic()
            if self.cursor is None:
                # First poll anchors at the newest archived event: shadow
                # trades the FUTURE only. But book state must be SEEDED
                # from history (snapshot images arrive at daemon connect,
                # hours ago; post-anchor events are deltas an unseeded
                # replayer rightly refuses). Replay the archive since the
                # last coverage break into the replayer WITHOUT stepping
                # the sim — state derivation, not decision-making.
                self.cursor = conn.execute("SELECT max(recv_ts) FROM book_events").fetchone()[0]
                self.gap_cursor = self.cursor
                try:
                    self._seed(conn)
                except BaseException:
                    # A seed that raised has NOT seeded, and the cursor is
                    # what says "first poll done": left set, the next poll
                    # goes straight to trading deltas over books it never
                    # imaged, for the life of the run, with no seed line
                    # and one `poll FAILED` that reads as a lock refusal's
                    # cousin. Measured 2026-11-23 17:41:14Z (mistakes #238):
                    # a DuckDB INTERNAL error inside the seed walk at boot,
                    # anchor and floor already in the ledger, and the run
                    # traded on -- whole only because that window happened
                    # to hold zero Kalshi book events. Forget the anchor and
                    # any half-applied state; the next poll re-anchors.
                    self.cursor = None
                    self.gap_cursor = None
                    self.replayer = BookReplayer()
                    print(
                        "[shadow] seed FAILED before it finished; anchor dropped,"
                        " the next poll re-anchors and seeds again",
                        flush=True,
                    )
                    raise
                return [], []
            only = f" AND {SERIES_PREDICATE}" if self.series is not None else ""
            rows = conn.execute(
                "SELECT venue, market_id, recv_ts, src_ts, sid, seq, kind, side, price, qty"
                f" FROM book_events WHERE recv_ts > ? AND venue = 'kalshi'{only}"
                " ORDER BY recv_ts, seq",
                [self.cursor] + ([self.series] if self.series is not None else []),
            ).fetchall()
            gaps = conn.execute(
                "SELECT started_at, ended_at, shard FROM stream_gaps"
                f" WHERE ended_at > ? AND {BOOK_GAPS}",
                [self.gap_cursor],
            ).fetchall()
        self.last_hold_s = time.monotonic() - t_open
        if rows:
            self.cursor = rows[-1][2]
        if gaps:
            self.gap_cursor = max(g[1] for g in gaps)
        return [BookEvent(*r) for r in rows], gaps

    def poll_once(self) -> int:
        # Refresh metadata hourly, not just when empty: on a multi-day
        # run, markets listed after start otherwise have no close_time
        # (resting orders never expire) and no settlement results.
        now_mono = time.monotonic()
        if not self.sim.markets or now_mono - self._markets_loaded_at > 3600:
            markets = self._try_load_markets()
            if markets:
                self.sim.markets = markets
                self.sim.ctx._markets = markets  # Context holds its own ref
                self._markets_loaded_at = now_mono
                print(f"[shadow] market metadata loaded ({len(markets)})", flush=True)
        if self.aligner is not None:
            self.aligner.wait()
        try:
            events, gaps = self._read_new()
        except duckdb.Error as exc:
            # Usually the stream daemon mid-flush past the whole ladder, and
            # the next poll catches up -- but SAID, with the holder, since
            # "usually" was never checked (`PollFailures`).
            if (line := self.poll_failures.failed(exc)) is not None:
                print(line, flush=True)
            return 0
        if (line := self.poll_failures.ok()) is not None:
            print(line, flush=True)
        if self.aligner is not None and self.last_hold_s is not None:
            self.aligner.note_hold(self.last_hold_s)
        n = 0
        for snap in replay_snapshots(events, gaps=gaps, replayer=self.replayer):
            self.sim.step(snap)
            n += 1
        self.stats["snapshots"] += n
        self.stats["events"] += len(events)
        self.stats["polls"] += 1
        # Settle every poll. `_settle` is otherwise reached ONLY from
        # `finalize()`, which sits after the `while` in main() — and the
        # unit runs with no --duration, so that loop is `while True` and
        # finalize is unreachable in production. Without this call the
        # daemon never credits a payout, never retires a settled contract
        # and never produces a settlement record, no matter how long it
        # lives: at 100% unobserved outcome coverage that was invisible,
        # but it is a separate and PRIOR cause. Cheap (a scan of open
        # positions) and idempotent by the qty > 0 guard in `_settle`, so
        # per-poll needs no extra bookkeeping. Guarded on the sim clock
        # because a settlement record is stamped from it.
        if self.sim._last_ts is not None:
            self.sim._settle()
        # Persist newly produced fills + settlements + one equity point.
        # The ledger is a separate DuckDB file and ad-hoc readers can
        # briefly writer-lock it; a persist decline must hold the rows
        # for retry (counters advance only on success), never kill the
        # daemon — an unhandled IOException here ended run
        # 20260808T063109 at 1d20h (2026-08-10 02:16 UTC).
        new_fills = self.sim.result.fills[self._n_fills_persisted :]
        new_settlements = self.sim.result.settlements[self._n_settlements_persisted :]
        equity = self.sim.result.equity_curve[-1] if self.sim.result.equity_curve else None
        try:
            self.ledger.persist(self.run_id, new_fills, equity, new_settlements)
            self._n_fills_persisted = len(self.sim.result.fills)
            self._n_settlements_persisted = len(self.sim.result.settlements)
        except (duckdb.Error, DiskFloorRefused) as e:
            print(f"[shadow] ledger persist declined ({e!r}); held for retry", flush=True)
        # The sim appends one equity point PER SNAPSHOT (~2.3M/day at
        # stream rates) and shadow runs forever: the curve grew to ~800MB
        # in 2.3 days and got the daemon kernel-OOM-killed mid-run at the
        # unit's 1G cap (2026-07-18 22:03 UTC). The full curve is already
        # persisted per-poll to shadow_equity, and max_drawdown is a
        # running stat in the sim — keep only the latest point in memory.
        del self.sim.result.equity_curve[:-1]
        return n


def shadow_universe(watchlist: str | Path = DEFAULT_WATCHLIST) -> list[str]:
    """The series the daemon trades: the watchlist's `kalshi_series`.

    Until the 2026-10-20 coverage expansion that was every series in
    `book_events`, so reading the whole table and reading this universe were
    the same thing. The expansion adds books for `kalshi_book_series` (crypto
    15-minute, sports, more weather; ~290M book rows/day at staging against
    ~16M before), and shadow's seed walks "since the last book gap" -- a
    shadow-only restart days after a stream restart would sort hundreds of
    millions of rows under a 1G cap (EXP-1375: an unsliced 24h seed died at
    10.4M rows). Pinning the universe keeps its input exactly what it was."""
    return list(load_watchlist(watchlist).get("kalshi_series", []))


#: Seconds between looks at the disk while a start waits for it.
DISK_WAIT_POLL_S = 60.0


def wait_for_disk(db: str, *, sleep=time.sleep, poll_s: float = DISK_WAIT_POLL_S) -> float:
    """Block a START until the ledger's disk is over the write floor; returns
    the seconds waited.

    A run's first acts are ledger writes (`ShadowLedger.__init__`'s schema,
    `start_run`, `set_anchor`), and booted onto a full disk the daemon died
    on the first commit and was restarted by systemd: 28 starts in 14 min on
    2026-11-30 22:05Z, each a failed WAL write on `hyxshadow.duckdb`. Waiting
    here, with the owner lock already held, is one line going in and one
    coming out instead of a restart every 30 s -- and no commit attempted on
    a disk that can refuse it halfway (mistakes #257)."""
    waited = 0.0
    while True:
        try:
            refuse_below_floor(db)
        except DiskFloorRefused as e:
            if waited == 0.0:
                print(f"[shadow] start WAITING: ledger disk FULL ({e}); no run started", flush=True)
            sleep(poll_s)
            waited += poll_s
            continue
        if waited:
            print(
                f"[shadow] disk is over the floor again after {waited:.0f}s; starting", flush=True
            )
        return waited


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="hyxlab shadow harness (ledger-only live trading)")
    ap.add_argument("--latency", type=float, default=2.0)
    ap.add_argument("--poll", type=float, default=20.0)
    ap.add_argument("--duration", type=float, default=None, help="seconds; default forever")
    ap.add_argument(
        "--strategy",
        default="probe",
        help="comma-separated simulator.registry names (default 'probe' — the"
        " deployed unit passes no args and must behave exactly as before)",
    )
    return ap


def main() -> None:
    args = build_parser().parse_args()

    # Own the ledger before trading into it. ShadowLedger opens the file
    # per write (~one per poll) and closes it again, so DuckDB's file lock
    # excludes a second runner only during those milliseconds: two shadow
    # processes coexist, each anchoring its own run_id off the same stream
    # head, doubling the read-attach rate on hyxstream.duckdb that the
    # stream daemon has to flush around.
    lock, why = db_owner_lock_or_reason(SHADOW_DB)
    if lock is None:
        print(f"[shadow] {why}; not starting", flush=True)
        raise SystemExit(75)

    wait_for_disk(SHADOW_DB)
    # So the block describes THIS run's attaches and not an import's.
    reset_attach_waits()
    strategies = build_strategies(args.strategy.split(","))
    aligner, align_line = flush_aligner_from_env(os.environ, STREAM_DB)
    if align_line is not None:
        print(align_line, flush=True)
    runner = ShadowRunner(
        strategies, latency=args.latency, series=shadow_universe(), aligner=aligner
    )
    print(
        f"[shadow] run {runner.run_id} strategies={args.strategy}"
        f" latency={args.latency}s poll={args.poll}s "
        f"(ledger-only; anchored at stream head)",
        flush=True,
    )
    t0 = time.monotonic()
    last_report = t0
    while args.duration is None or time.monotonic() - t0 < args.duration:
        runner.poll_once()
        if time.monotonic() - last_report >= 300:
            holds = stream_holds_block()
            print(stats_line("", runner.stats, len(runner.sim.result.fills), holds), flush=True)
            if aligner is not None:
                print(aligner.line(), flush=True)
            # Journals rotate; a daemon's bill for the archive must outlive
            # that. Declined exactly like `persist` -- an ad-hoc reader
            # writer-locking the ledger must never kill the run (the
            # 20260808T063109 lesson), and a dropped instrument reading is
            # the cheapest thing in this loop to lose.
            try:
                runner.ledger.record_holds(runner.run_id, holds)
            except (duckdb.Error, DiskFloorRefused) as e:
                print(f"[shadow] hold record declined ({e!r})", flush=True)
            last_report = time.monotonic()
        time.sleep(args.poll)
    result = runner.sim.finalize()
    # The run's whole bill for the archive, recorded once more at the end so
    # a bounded run leaves it behind even if it never reached a 300s report.
    holds = stream_holds_block()
    try:
        runner.ledger.record_holds(runner.run_id, holds)
    except (duckdb.Error, DiskFloorRefused) as e:
        print(f"[shadow] hold record declined ({e!r})", flush=True)
    print(stats_line("done: ", runner.stats, len(result.fills), holds), flush=True)
    print(json.dumps(result.metrics, default=str), flush=True)


if __name__ == "__main__":
    main()
