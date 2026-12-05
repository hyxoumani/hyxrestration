"""Daily data-quality checks over both archives (scheduled: hyxlab-qa.timer).

    python -m collector.qa [--hours 26]

Read-only. Every check prints PASS/FAIL; any FAIL makes the exit code 1
so the failure lands loudly in the journal. Promoted from the one-off
2026-07-07 stream audit — the archives are now big enough that silent
rot (a wedged daemon, a schema drift, a purge racing ahead of the tape)
is the main operational threat, and each of these checks watches a
failure mode that has either happened or provably can.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

from collector import rawsizes, spool
from collector.backup import DBS, backup_one
from collector.poly_sweep import TAIL_STOP_CLASSES
from collector.rawframes import RETAIN_DAYS as RAW_RETAIN_DAYS
from collector.rawframes import held_day_dirs as raw_held_day_dirs
from collector.venues import alfred, iem
from hyxlab.atomicio import write_text_atomic
from hyxlab.journalscope import user_scope
from hyxlab.reportdir import shared_reports
from hyxlab.shadowruns import latest_complete_run, run_completed_at
from hyxlab.store import (
    SCHEMA_VERSION,
    attach_wait_block,
    attach_wait_line,
    charge_hold,
    duck_connect,
    lock_holder,
    reset_attach_waits,
)

ARCHIVE = "data/hyxlab.duckdb"
STREAM = "data/hyxstream.duckdb"
SHADOW = "data/hyxshadow.duckdb"
# Shared with `hyxlab-divergence`, which WRITES what this check READS from
# the other worktree -- hence rooted, not cwd-relative (hyxlab.reportdir).
DIVERGENCE_REPORTS = shared_reports("shadow_divergence")

# Per-section completion record, so a skip can be BOUNDED. Without it a
# locked archive skips silently forever and the journal still reads green.
# Deliberately cwd-RELATIVE, unlike DIVERGENCE_REPORTS above: this is a log
# of what THIS checkout did, not an artifact derived from the shared
# archive, and the dev tree must not inherit the stable tree's record (or
# vice versa). See CLAUDE.md and tests/test_health_digest.py.
STATE = Path("reports/qa/sections.json")
SKIP_MAX_AGE_H = 36.0  # matches the "sweep ran in last 36h" tolerance

# --- Kalshi's weekly maintenance window, and the capture-gap budget. --------
#
# `stream_gaps` rows are read all over this repo -- by the seq-contiguity
# check above, by the book reconstruction, by `simulator.shadow`,
# `run_l2`, `divergence` and `queuescore` -- and in EVERY one of those
# readers a gap is an EXCUSE: it suppresses a hole, skips a market, or
# bounds a replay window. Until this check nothing read their VOLUME, so
# degrading capture made every downstream check QUIETER rather than
# louder. That is the whole failure mode: the excuse channel had no
# budget.
#
# Measured 2026-09-17 over the full 71-day stream retention (07-07 ->
# 09-17), every kalshi gap minute above the noise floor falls in exactly
# one of three places:
#   * the Thursday maintenance storm below -- on ALL 11 Thursdays in the
#     record, not merely "since 08-13" (its magnitude grew ~50 min on
#     07-09 to ~450 min on 08-27, which is why the recent ones were the
#     ones that got noticed);
#   * one 4.3h streamd outage, 08-20 21:33Z -> 08-21 01:53Z, which also
#     wrote a daemon_start row and is DELIBERATELY not excused here;
#   * one genuine multi-hour degradation, 07-20 04:00Z -> 10:00Z, 63.5
#     books / 69.7 trades minutes -- the event this check exists to catch.
# Outside the maintenance window the per-channel daily load is 0.0-5.6
# minutes over all 71 days.
#
#: The venue's PUBLISHED weekly closure (`GET /trade-api/v2/exchange/schedule`,
#: read 2026-10-15 and again 2026-11-12): Thursday `standard_hours` are two
#: sessions, 00:00-03:00 and 05:00-24:00, in US EASTERN time. So the closure
#: is 07:00-09:00Z under EDT and 08:00-10:00Z under EST, and the window is
#: anchored to that zone, never to UTC hours: through 2026-11-05 this was a
#: constant Thursday 06-10Z -- the RECORD's bounds over 11 summer Thursdays --
#: which after the 11-01 fall-back excused an hour of open market before the
#: closure and stopped at the instant it reopens (mistakes #182). The journal
#: shows the storm moving with the zone: 10-29 gaps in hours 07-08Z only,
#: 11-05 in 08-09Z with the reopen bleed in hour 10.
KALSHI_MAINT_TZ = ZoneInfo("America/New_York")
KALSHI_MAINT_DOW = 3  # Thursday (Python `weekday()`), in KALSHI_MAINT_TZ
KALSHI_CLOSE_LOCAL_H = 3
KALSHI_REOPEN_LOCAL_H = 5
#: What QA EXCUSES is the closure plus an hour each side, which is what the
#: record-derived 06-10Z was under EDT: storms begin in the hour before the
#: close on some Thursdays, and the single latest-bleeding one (07-30) opened
#: its last gap in the hour after the reopen. Excusing four hours a week is
#: the cost of not alarming weekly on something we cannot fix; the minutes
#: inside the window are still REPORTED in the detail line every run, so the
#: storm's own drift stays visible even though it is not budgeted.
KALSHI_MAINT_PAD_H = 1


def kalshi_closure_windows(
    start: datetime, end: datetime, pad_h: float = KALSHI_MAINT_PAD_H
) -> list[tuple[datetime, datetime]]:
    """Every weekly closure touching [start, end), as naive-UTC (open, close)
    pairs widened by `pad_h` hours each side. `pad_h=0` is the venue's
    published closure itself; the default is the span QA excuses."""
    out: list[tuple[datetime, datetime]] = []
    day = start.date() - timedelta(days=1)
    while day <= end.date() + timedelta(days=1):
        if day.weekday() == KALSHI_MAINT_DOW:
            # `datetime.min.time()`, not `datetime.time()`: qa.py imports the
            # `time` MODULE, and shadowing it here breaks the lock-retry sleep.
            local = datetime.combine(day, datetime.min.time(), tzinfo=KALSHI_MAINT_TZ)
            w0, w1 = (
                (local + timedelta(hours=h)).astimezone(UTC).replace(tzinfo=None)
                for h in (KALSHI_CLOSE_LOCAL_H - pad_h, KALSHI_REOPEN_LOCAL_H + pad_h)
            )
            if w1 > start and w0 < end:
                out.append((w0, w1))
        day += timedelta(days=1)
    return out


#: Ceiling on kalshi capture-gap minutes per QA window, per channel, outside
#: that window. Calibrated by REPLAYING this check over all 71 historical
#: 10:00Z slots (2026-09-17, read-only): it fails 3 of 71, and all three are
#: genuine capture loss -- 07-09 (the 60-min 07-08 21Z bring-up hole), 07-20
#: (57.3, the degradation above) and 08-21 (266.4, the streamd outage). It
#: false-alarms on NONE of the 11 Thursday storms. The worst benign window in
#: the mature record is 12.2 minutes (08-28), which is the 08-27 storm's last
#: gaps bleeding past the window's 10:00Z edge -- so 30 sits 2.5x above the
#: worst benign reading and 1.9x below the incident it exists to catch.
#: The quantity is bounded -- minutes of a fixed-length window -- so a
#: constant is the bound this failure mode earns (the #29 test), unlike the
#: clock-offset threshold that mistakes #25-27 retired for chasing an
#: unbounded drift.
#:
#: RE-REPLAYED 2026-09-22 after `_capture_gap_minutes` learned to merge
#: overlapping rows (76 slots): the calibration above was read off a SUM that
#: counted every post-08-18 outage 2-3x. On the merged measure the same three
#: incidents fail (60.2, 57.3, 263.0) plus 09-22 (the host OOM storm, 34.9
#: books / 37.9 trades -- genuine loss), and the worst benign mature window
#: is 6.4 (08-28), not 12.2. The "creep with the subscribed universe" this
#: comment used to report (0.6 -> 3.8 min/day) was the duplicate rows: the
#: merged non-incident mean is flat, 2.6 / 2.2 / 2.3 min for Jul / Aug / Sep.
#: 30 is kept unchanged -- it still separates every incident from every
#: benign window; tightening it now would be tuning to the new reading.
#:
#: RE-REPLAYED 2026-09-28 after the same function learned that a coverage-wide
#: `daemon_start` row is capture loss too (EXP-1387, 83 slots). Everything
#: above was read off a population with the DAEMON'S OWN DEATH filtered out.
#: Corrected, 5 of 83 windows fail and all five are incidents: 07-21
#: (1,029.6 / 1,036.2 -- the 17h outage that used to read 9.5 / 16.1 and
#: PASS), 07-09 (469.7 / 409.5, was 60.2 / 0.0), 08-21 (263.0 / 259.6),
#: 07-20 (123.2 / 122.4) and 09-22 (34.9 / 37.9). The worst benign window in
#: the mature record is still 6.4 (08-28) -- unchanged, because a healthy
#: restart is seconds -- so 30 keeps its 4.7x margin above benign and 1.26x
#: below the smallest incident. The two worst benign windows in the WHOLE
#: record are now 22.4 (07-10) and 21.7 (07-15), both July bring-up restart
#: storms, which is what a restart storm should cost: it is real blindness.
#: 30 is kept unchanged for the third time.
CAPTURE_GAP_BUDGET_MIN = 30.0

#: Polymarket delta-replay floor. The void check catches a frame this parser
#: stopped UNDERSTANDING; nothing catches a frame it understands WRONGLY.
#: That is not hypothetical here — mistakes #82's third claim was exactly a
#: choice between two readings of the same field (absolute-replace vs
#: signed-add), both of which archive plausible rows, both of which pass void
#: and pass the seq check, and one of which is wrong. Polymarket is the only
#: venue where an exact oracle for that class is free: streamd re-seeds each
#: token with a full `book` frame ~35x/day, so every consecutive snapshot pair
#: is a stated end state to replay the intervening deltas against.
#: Measured 2026-09-24, the first 5.6h of capture after #82 went live (the
#: whole history there is — the table held ZERO deltas before it): 446
#: gap-free intervals over 100 tokens, 48,102 levels, **2 disagree**, 444
#: intervals exact. The 8 further mismatches the raw query showed were all
#: reconnect-spanning and the gap exclusion drops them. The two survivors are
#: the venue's own snapshot/delta race — polymarket carries no sequence
#: number, so `recv_ts` is the only ordering available and a frame in flight
#: at the snapshot's own instant cannot be placed. 0.99 is three orders of
#: magnitude below the measured 0.99996 and two above the reading the WRONG
#: parse gives: the same discriminating probe scored signed-add at 0.1456.
#: A floor between those cannot be tuned to noise.
#:
#: The class sweep this implies was run and came back NEGATIVE, which is worth
#: writing down so the next pass does not re-ask: kalshi cannot have this
#: check. It re-seeds a book only on SUBSCRIBE, so every consecutive snapshot
#: pair spans a reconnect by construction -- measured over the same 24h, 4,266
#: pairs carry deltas and **zero** of them are gap-free. The oracle is not
#: missing there, it is unavailable. What kalshi has instead is a sequence
#: number (the seq check reads loss directly) and signed deltas (whose
#: non-negativity check reads over-subtraction); polymarket has NEITHER, which
#: is why the venue with no seq is the one that gets the replay oracle.
POLY_REPLAY_MIN_AGREE = 0.99

#: Band on the median `recv_ts - src_ts` of kalshi trades (box clock vs venue).
#: The CEILING used to be 60s, chosen because a fast clock only costs the sim
#: near-close data. That missed the fast clock's other cost: Kalshi rejects a
#: WS handshake whose signed timestamp is too far off, so past some offset
#: every RECONNECT fails. An existing connection never re-authenticates, so
#: nothing shows until the next one. Measured 2026-10-05: the offset sat at
#: +29.9s through 10-04 with every reconnect authenticating. The box came back
#: from its 6h21m shutdown at +41.3s (the size of the step timesyncd applied),
#: and both kalshi channels got HTTP 401 on every attempt for 56 minutes
#: (09:01Z -> 09:58Z, both boots). They connected within seconds of the step,
#: while polymarket (unsigned) flowed the whole time. So the venue's tolerance
#: is somewhere in (29.9, 41.3]s. The old ceiling sat above the failure point
#: and called the box healthy 0.1s from a total kalshi outage. 10s leaves
#: room for an 11.4s boot step (the one measured) under the lower bracket.
#: NTP has been active since the user enabled it at 2026-10-05 09:58Z (median
#: offset 0.02s since), so this now watches for NTP dying, not for
#: drift NTP was never there to stop. The floor is unchanged: a SLOW clock
#: stamps post-close data as pre-close, which is lookahead for the sim.
CLOCK_OFFSET_FLOOR_S = -2.0
CLOCK_OFFSET_CEIL_S = 10.0

# Lock-wait budget. Measured 2026-08-02: `hyxlab-collect` is OnCalendar
# `*:0/5` and `hyxlab-qa` is `07:00:00 UTC` — a 5-minute boundary — so the
# two start in the SAME SECOND every day, by construction. The collector
# holds the archive write lock for ~11s per cycle (02:00:00 → 02:00:11 on
# 08-02). The old budget was 5 attempts x 2s ≈ 10s, so QA gave up ~1s
# before the release and skipped the whole archive half on 10 of the 14
# runs Jul 20 – Aug 02. 60s clears the collector cycle ~5x over. It does
# NOT clear the poly sweep (13.7–15.8h wall clock, measured over 8 runs) —
# no budget could, which is why the skip must also be bounded by STATE.
LOCK_WAIT_S = 60.0
RETRY_SLEEP_S = 2.0

# Skipped-collection journal (written by collector.collect when it cannot
# get the writer lock within its budget). 288 cycles/day, so 3 tolerates
# occasional contention and trips on a pattern — the measured starvation
# was 12-38 skips/day. Deliberately NOT read from the archive: a cycle
# skips precisely because the archive was unopenable, so this is the one
# check that cannot be silenced by the failure it watches.
COLLECT_SKIP_LOG = "data/collect_skips.jsonl"
COLLECT_SKIP_MAX_24H = 3

# EXP-943 — the INDEPENDENT witness that makes an absent sidecar decidable.
# `collector.collect.main()` exits 75/EX_TEMPFAIL on exactly the path that
# calls `record_skip()`, and systemd journals that exit whether or not python
# ever got far enough to write the file. So the two disagree in precisely one
# case: the producer is not running. Verified live 2026-08-03 — three exit-75
# events at 12:54/12:59/13:04Z and three matching sidecar rows.
COLLECT_UNIT = "hyxlab-collect.service"
COLLECT_SKIP_EXIT = 75

# EXP-1360 — econ-vintage ingest, split into the two questions the old
# `econ vintages fresh (< 8 days)` was adding together and losing both.
#
# (a) THE NUISANCE TERM. `knowable_at` is not an ingest time: ALFRED
# vintages are date-granular, so `alfred.pessimistic_knowable_at` stamps
# the vintage date's 23:59 US/Eastern (= vintage_date+1 03:59 UTC), a
# deliberately LATE stamp so no backtest can see a print before a live
# trader could. It therefore leads the fetch by up to ~28h, and
# `now - max(knowable_at)` is (ingest staleness − pessimism margin). On
# 2026-08-24 that check printed "age -0.6d" and PASSED. A freshness
# measure that can go negative is not measuring freshness. Recovering the
# vintage DATE from the stamp cancels the nuisance exactly, because the
# stamp is a deterministic function of it.
KNOWABLE_AT_STAMP_OFFSET_H = 4  # 23:59 ET -> next-day 03:59 UTC; see alfred.py
# (b) POOLING. A max over seven series whose print cadences run from daily
# to monthly is set by the fastest one, always. The daily Fed-target pair
# refreshes it every day, so CPIAUCSL/CPILFESL/PAYEMS/UNRATE could stop
# arriving forever and this check would stay green — and on 2026-08-24 it
# WAS green while four of the seven series sat 10.2d, 10.2d, 15.2d and
# 15.2d stale, i.e. past the check's own 8-day budget. Pooling is right for
# exactly one question ("did the pull bring anything home"), so that is the
# only question this check now asks; per-series coverage moves to
# `qa_signals_fetch`, which reads a witness that can tell "not published
# yet" apart from "not fetched".
#
# Budget measured over the 44 distinct vintage dates ingested 2026-07-11 ..
# 2026-08-24 (45 calendar days): the pull lands daily and the ONLY gap
# above one day in that history is a single 2-day gap at 07-13. 4 days =
# 2x the worst observed gap.
ECON_PULL_GAP_BUDGET_D = 4

# EXP-1360 — per-series ALFRED fetch outcomes (`collector.signals.record_fetch`).
# The pull is daily, so a series not SUCCESSFULLY fetched within the same
# budget as the pull itself has been dropped, whatever its print cadence.
SIGNALS_FETCH_LOG = "data/signals_fetch.jsonl"
_SIGNALS_FETCH_SECTION = "signals-fetch"

# The one section that is SKIPPED on a HEALTHY box, and the only one whose skip
# is deliberately not aged by `_skip_age_h` (see `qa_collect_skips`): it reports
# UNVERIFIED whenever no collector cycle happened to wait out the archive lock
# in the window, and weeks without lock contention is a healthy system, not a
# defect. Every OTHER skip name means something could not be MEASURED --
# `fade-window` and `batch-run-budget` need a readable journal, `poly-universe`
# and `signals-fetch` escalate to FAIL after SKIP_MAX_AGE_H -- so their presence
# is news and this one's is not.
#
# Named as a set, and exported, because a READER of qa's record cannot make that
# distinction from the record alone: `collector.health` printed "NOT a full pass"
# every night forever on a green box, and a genuinely new skip changed only the
# contents of a list nobody could see change. One definition, so a rename cannot
# desync the producer from its reader.
COLLECT_SKIP_SECTION = "collect-skips"
#: Section name for `qa_collect_source_errors` (mistakes #133).
COLLECT_SOURCE_ERR_SECTION = "collect-source-errors"
#: How many of a day's ~288 cycles ONE source (a Kalshi series, an NWS
#: station, the Polymarket book pull) may fail before QA fails. Measured
#: 2026-10-14..10-22 on the live journal: the benign band is ONE line per
#: source per day (a ReadTimeout, a ConnectionError); the two episodes it
#: exists to catch were 9 per series (the 10-22 Thursday-closure 503 storm,
#: 07:12-08:00Z) and 21 (NWS AUS null temperature, 18:45-20:35Z). 5 sits 5x
#: above benign and under both.
COLLECT_SOURCE_ERR_MAX_24H = 5
#: Set by `_archive_checks` on every run: the per-source error map read from
#: `collect_cycles` (`read_archive_collect_source_errors`), or None when the
#: table is younger than the window -- an archive from before the table
#: shipped (2026-10-23) or its first day -- in which case the journal scrape
#: stays the witness. Reset at the top of `qa_archive`, so a run whose
#: archive attach failed falls back to the journal rather than a stale map.
_archive_source_errors: dict[str, dict[str, int]] | None = None
STANDING_SKIPS: frozenset[str] = frozenset({COLLECT_SKIP_SECTION})

# The RECOVERY half of the same hole. A skipped cycle stopped being an
# unrecoverable one on 2026-09-10: the rows are fetched before the lock is
# reached for, so `collector.spool` writes them beside the archive and the
# next successful cycle drains them. `qa_collect_skips` above still counts
# the contention (that is a real signal about the box); this check asks the
# different question of whether the recovery actually happened.
# EXP-1381 — the streamd flush-stall ledger (`collector.streamd.FlushStalls`).
# Same sidecar shape as the two logs below and for the same reason: a stall IS
# the archive being unwritable, so nothing read out of the stream archive can
# report on one.
#
# WHY THERE IS A BUDGET AT ALL. Until 2026-09-11 the backlog was the one
# measured-by-nobody quantity in the daemon: the journal carries a line per
# failed flush, so an operator could see a stall in progress but nothing
# aggregated them and nothing recorded the END. Measured off 7 days of
# journal (2026-09-04..11, 101 episodes): 76 were a single 15s flush, the
# median 15s, and the tail three ran 1756-1876s. TWO of those three hit
# `StreamStore.SPILL_CAP` and moved rows to the JSONL sidecar (34,691 and
# 286). So the harmful end of this distribution is not hypothetical, it is
# twice a week.
STREAM_STALL_LOG = "data/stream_stalls.jsonl"

#: Hours the newest archived polymarket TAIL print may lag `now` before the
#: daily sweep is read as not archiving trades. The sweep starts 04:15Z and
#: fetches the open segment first, flushing as it goes, so at the 10:00Z QA
#: a clean day's newest print is 1.5-6h old; the run that archived nothing
#: leaves YESTERDAY's newest print, ~25.5h old. 36h was the first value and
#: PASSED the 2026-11-03 dead run at 25.6h -- a budget wider than one
#: cadence reads a dead run a day late. See the check in `_price_checks`.
#: Since 2026-12-04 QA runs at 17:10Z: the same two readings are 8.7-13.2h
#: and ~32.7h, and 20h still sits between them (7h above the clean edge).
#: A QA slot later than ~00:00Z would put a clean day past this budget.
POLY_TRADE_TAIL_FRESH_H = 20.0
STREAM_UNIT = "hyxlab-stream.service"
_STREAM_STALL_SECTION = "stream-stalls"
# The threshold is NOT a number picked here: a spill means the daemon's own
# declared cap was reached, and past it rows leave memory for a file whose
# torn-append path is a real archive-hole class (`spill_corrupt`, EXP-936).
# Duration alone is deliberately not a failure -- the box has legitimate
# multi-hour writers (the poly sweep runs ~7h) and a stall that stays inside
# the buffer loses nothing, so failing on minutes would manufacture exactly
# the alarm fatigue `qa_collect_skips` refuses to. The duration IS reported,
# on the pass line, so the distribution stays visible as it drifts.
STREAM_STALL_REPORT_S = 600.0  # episodes at least this long are named on the line
# The journal line the ledger's producer prints one statement before it
# appends. One definition, so a reword of the daemon's log cannot silently
# turn the witness into a permanent zero (`tests/test_stream_stalls.py`
# pins it against the real format string).
STREAM_FLUSH_FAIL_MARK = "flush FAILED"
# `streamd.STALL_HEARTBEAT_S` (300s) + two flush intervals. An episode
# younger than this has journalled failures and may legitimately have no
# ledger record yet, so the witness must not see it; see
# `journal_stream_flush_fails`.
STREAM_STALL_GRACE_S = 330.0

COLLECT_SPOOL_LOG = "data/collect_spool.jsonl"
COLLECT_SPOOL_DIR = "data/collect_spool"
# A spooled cycle drains on the NEXT successful cycle, i.e. within ~5 min.
# 2h is 24 consecutive failures to drain -- by then the spool is at its cap
# and dropping data, so a budget larger than the cap's own horizon would
# announce the loss after it happened.
COLLECT_SPOOL_STALE_H = 2.0
# THE INERT-PRODUCER WITNESS, and why it is a date. Every skip row and every
# `spooled` event are written by the same branch of `collect.main`, one line
# apart, so a skip in the window with no spool event beside it means the
# spool is not running (or its write failed, which prints "cycle LOST" and
# is the same finding). The 17 skip rows already on disk predate the spool,
# so the comparison starts here. The constant is load-bearing for exactly
# one window's width and then INERT BY CONSTRUCTION -- once it falls out of
# the `hours` window it can no longer exclude anything -- which is the only
# form of hardcoded date this file will take.
COLLECT_SPOOL_ARMED_AT = datetime(2026, 9, 10, 20, 0, tzinfo=UTC)

# EXP-1381 — the poly enumeration tripwire's own liveness. Its guard reads a
# WINDOWED slice of poly_market_stats, so it stops being emitted at all on
# exactly the input a dead stats writer produces (see qa_archive). The floor
# below is what makes a shrink RATIO meaningful, and it is the sharper half of
# the same defect: a universe that collapsed under it would silence the check
# written to catch a collapse.
_POLY_UNIVERSE_SECTION = "poly-universe"
POLY_UNIVERSE_MIN_PRIOR = 500

# EXP-960 — the fade window, in UTC hours. Live trading reads the snapshot
# tape 23:00-04:00Z (research/lowt-window-structure: KXLOWT candidates appear
# almost exclusively then), so a capture hole inside it is worth strictly more
# than the same hole at noon. `qa_collect_skips` above is DAY-WIDE and blind to
# that: its budget of 3 skips/24h passes cleanly on a night that loses three
# consecutive fade-window cycles.
FADE_WINDOW_START_H = 23
FADE_WINDOW_END_H = 4
# One lost cycle in a 60-cycle window is a transient; the measured harm event
# (2026-07-29) was 4. Every other measured night 07-27..08-02 lost ZERO, so the
# budget sits one above the observed-clean floor rather than being fitted to
# the breach.
FADE_WINDOW_MAX_HOLES = 1
FADE_WINDOW_NIGHTS = 7
SWEEP_UNIT = "hyxlab-poly-sweep.service"

#: The collector timer's cadence, and so the number of cycles a fade window is
#: OWED: 60 in five hours. The expected count has to come from the cadence
#: rather than from the activations the journal happens to hold, because
#: `starts - completions` can only see a cycle that STARTED -- a slot where the
#: timer never fired at all cancels out of both terms and renders as a clean
#: night.
#:
#: MEASURED CONSEQUENCE, EXP-1385 (queried 2026-09-28, read-only, against
#: `snapshots`): the 2026-08-20 outage left ONE 265.0-minute hole in the
#: archive, 21:30Z -> 01:55Z. That covers 23:00-01:55Z of the 08-20 fade
#: window -- 35 of its 60 slots -- and the check called that night clean,
#: because the 25 cycles that did run all completed. It is the largest capture
#: hole this archive has recorded, it is the exact event this check exists to
#: name, and the check's own denominator hid it.
#:
#: Injected as a constant rather than read off the timer so a retuned cadence
#: must be restated here, which is mistakes #93's discipline one detector over:
#: a detector that learns an absence from a periodic event names the period.
FADE_WINDOW_CADENCE_MIN = 5
#: How far past both window edges the journal is read, so a cycle STRADDLING an
#: edge is PAIRED with its own completion instead of differenced against
#: somebody else's. One cadence.
#:
#: The far edge overcounts: a cycle starting 03:55Z and finishing after 04:00Z
#: is a hole that never was. The near edge UNDERCOUNTS, which is worse -- a
#: 22:5xZ cycle finishing after 23:00Z contributes a completion with no start,
#: and `max(0, starts - completions)` then clamps one REAL hole to zero. Against
#: a budget of one hole per window, either arm is the whole verdict.
#:
#: Both arms need a cycle longer than 291s (the timer fires at :09 past each
#: 5-min mark -- measured 2026-09-28) and are today bounded away by
#: `collector.collect.LOCK_WAIT_S = 240.0`, which since EXP-957 is a
#: WHOLE-cycle budget. That is this check's correctness resting on a constant in
#: another module, which is exactly the coupling nobody writes down; pairing
#: makes it not matter.
FADE_WINDOW_PAIR_GRACE_S = FADE_WINDOW_CADENCE_MIN * 60

#: Worst COMPLETED wall clock measured from the systemd journal, per Kalshi-
#: facing batch unit. Keyed by TIMER because its first consumer is
#: `tests/test_systemd_units.py`, which reads the timer's OnCalendar and
#: asserts start + budget lands clear of FADE_WINDOW_START_H (EXP-959); the
#: second consumer is `qa_batch_run_budget` below, which measures the same
#: units against the same numbers in production. The test alone was not
#: enough — see EXP-961 in that function's docstring.
#:
#: These are measured intervals (Starting -> `Consumed ... over N`), never a
#: duration inferred from a running process's age.
#:
#:   hyxlab-sweep      41m51s / 1h12m / 1h10m / 57m48s / 1h26m / 54m55s /
#:                     25m15s over 2026-07-27..08-02, then 2026-08-03:
#:                     11:10:00Z -> 21:16:38Z, **10h06m38s** — the first full
#:                     pass after Crypto entered sweep.DEFAULT_CATEGORIES on
#:                     08-02, a 24x step over the day before. 10.5 was that
#:                     measurement plus ~0.4h; the open question then (one-time
#:                     backlog or steady state?) was ANSWERED by 08-06..08-12:
#:                     steady state settled at 7h52m-9h26m (one 11h29m outlier
#:                     on 08-07), comfortably inside 10.5. Then EXP-1275
#:                     (2026-08-12) deliberately raised the crypto per-series
#:                     candle budget to 8k, and the first pass under it
#:                     (2026-08-13, 06:10Z -> 18:18:51Z) measured **12h08m51s**
#:                     — the same shape as the 08-03 step: a capacity change
#:                     moved the worst case, not drift. 12.5 is that
#:                     measurement plus ~0.35h. Whether 12h09m is the 8k-budget
#:                     backlog or its steady state was UNKNOWN then; answered
#:                     2026-10-15 over 14 healthy runs 09-27..10-14: wall_min =
#:                     97 + 8.4 per 1k markets swept (0.50 s/market = the
#:                     0.35s candles pause + latency, r 0.89), so the budget
#:                     is a claim that Kalshi lists under ~77.8k markets in
#:                     the swept categories; 10-14 swept 74,681 in 12h28m.
#:                     Re-read 2026-10-30 (data-pipeline.md, OPEN-MARKET
#:                     COUNT): residuals -11..+46 min on every healthy
#:                     line 10-14..10-29; `577c59a` (10-25) cut the
#:                     sweep's CPU and writer holds 25% through the shared
#:                     `insert_new`, wall/market only ~3% -- refit 63 +
#:                     8.88/1k, ceiling ~77.4k. Constant unchanged.
#:                     A healthy breach means the listing count grew, and
#:                     the answer is per-market cost, not a bigger constant
#:                     (docs/wiki/data-pipeline.md, "OPEN-MARKET COUNT").
#:   hyxlab-tradepass  up to 2h51m (see QA_CLEARANCE_H in the unit tests);
#:                     4.0h allowed.
#:
#:   hyxlab-poly-sweep 930.2-1042.1 min over the 11 done lines 10-06..10-16
#:                     (995/971/1028/930/989/998/958/1014/989/991; median
#:                     ~990), 15.5-17.4h; 17.5h allowed, the max rounded up
#:                     to the half hour as the sweep's is. Added 2026-10-17:
#:                     until then the band lived in prose (.claude/rules/
#:                     ops.md) and NOTHING read a done line against it -- a
#:                     17h unit with no TimeoutStartSec, whose growth is
#:                     owned by Polymarket's listing count and the tail
#:                     cadence, had no drift detector at all. Its wall is a
#:                     claim about the box exactly as the sweep's is.
#:                     10-18 ran 1,049.8 min / 17.57h unit wall (FAIL, as
#:                     pre-registered). 2026-10-19: the sweep now skips the
#:                     two fetches for a market a PRIOR run archived as
#:                     resolved (`Store.poly_resolved_complete`; 12,458 of
#:                     18,496 markets, 74% of the run's ~93k requests, 0
#:                     new rows) -- the budget was NOT re-measured on that
#:                     change until its done lines existed. 2026-10-21:
#:                     three skip-era done lines -- 10-19 463.1 min, 10-20
#:                     419.9, 10-21 452.2 (unit walls 7.72 / 7.00 / 7.61h;
#:                     the 10-21 line carries 393 fetch errors from a CLOB
#:                     500 incident, each a wasted request plus a 2s
#:                     sleep) -- so 8.0h, the max rounded up to the half
#:                     hour. The 10-18 17.57h line keeps FAILING until it
#:                     ages out on 10-25; that is the same reading it gave
#:                     against 17.5h, not a regression of this constant.
#:                     The open segment (6,168 markets, ~228 min) is the
#:                     part that grows with Polymarket's listings; a
#:                     healthy breach reads as the sweep's does.
#:
#: The FADE arm is a different set. Only Kalshi-facing units spend the
#: quota the fade window protects (EXP-958), so overlap is judged for
#: KALSHI_BATCH_UNITS alone and the poly sweep is DELIBERATELY ABSENT from
#: it: it talks to POLYMARKET, its rivalry with the collector is
#: `data/writer.lock` only, and it is unfixable by scheduling anyway (a
#: 14-24h job on a 24h cadence has a 57-100% duty cycle, so no start time
#: clears a 5h window -- 2026-07-29 ran 1d 0h21m, fully spanning that
#: night's window). Its lever is wall clock, not OnCalendar: do NOT "fix"
#: an overlap by moving its timer. Being in the budget dict and out of this
#: set is the whole point of there being two names.
BATCH_RUN_BUDGET_H = {
    "hyxlab-sweep.timer": 12.5,
    "hyxlab-tradepass.timer": 4.0,
    "hyxlab-poly-sweep.timer": 8.0,
}
KALSHI_BATCH_UNITS: frozenset[str] = frozenset({"hyxlab-sweep.timer", "hyxlab-tradepass.timer"})
#: Journald on this box holds ~16M / ~2 days, so this is a ceiling on the
#: lookback, not a promise of one. Unreachable days read UNMEASURED.
BATCH_RUN_LOOKBACK_DAYS = 7
#: Extra days `read_batch_runs` reads BEHIND the lookback so the run before
#: the oldest in-window run is visible as a catch-up witness. Two covers a
#: daily unit whose prior run started the day before and ran past its budget.
BATCH_RUN_CONTEXT_DAYS = 2

# EXP-1359 — the freshness checks are INSTANTANEOUS, so an outage that heals
# before the next daily QA run is structurally invisible to them. The
# 2026-08-20 box outage (21:33:37Z -> 2026-08-21 01:52:56Z, 4h19m, all three
# writers down together) fell entirely between two 10:00Z runs and entered the
# wiki as an "unexplained shadow silence" rather than an alarm. This bounds the
# collector's cadence RETROSPECTIVELY over the window instead.
#
# Measured over 21 days / 6,040 collector cycles on the live archive:
# p50 300.0s (the 5-min timer, exactly), p99 314.0s, p99.9 600.0s (one skipped
# cycle). The largest gap in those 21 days that was NOT the 08-20 outage is
# 25.0 min; the outage is 264.8 min, i.e. 10.6x the worst benign gap. 60 min is
# that benign worst case plus 2.4x headroom, and still 4.4x under the event it
# exists to catch. A gap here is (real downtime + writer-lock skips) — the skips
# are NOT subtracted, because subtracting them is how a lock-starved collector
# would go quiet forever and still read green (mistakes #25-27).
COLLECTION_GAP_BUDGET_S = 3600.0

# THE CADENCE THE CHECK ABOVE SAMPLES AT -- and the reason its number is a
# SPAN and not a downtime (mistakes #92, one instrument over).
#
# `_largest_gap` learns the writer stopped only by the absence of a cycle, and
# cycles land every `cadence_s`. So the widest interval it can report for a
# writer that never missed a beat is one cadence, not zero: the calibration
# above says so in its own numbers -- p50 300.0s IS the timer, and the p99.9
# "one skipped cycle" IS 600.0s. A gap of G means the cycles due at
# t0+c ... t1-c did not land, so the outage began before t0+c and ended after
# t1-c, i.e. downtime is in [max(0, G - 2c), G]. Both G = c (healthy) and
# G = 2c (one skip) prove NOTHING about downtime, and the 2026-08-20 outage
# this check was built for measured 4h19m of downtime and reported a 264.8 min
# span -- one cadence wide of it.
#
# Printing a bare "largest gap 25.0 min" invites every reader to difference it
# as downtime, which is exactly what #92's stall ledger did at the short end.
# The verdict stays on the SPAN: the budget was cut against spans (p99.9, the
# 25.0 min benign worst case, the 264.8 min event), and a span is the
# conservative side of the bound -- it alarms early, never late. Only the
# PRINTING changes.
#
# INJECTED at every call site rather than read here, for #92's other reason: a
# record's -- or a line's -- resolution is whatever the writer's cadence
# actually was, so the fifth writer of this archive must NAME its cadence to
# use this helper instead of inheriting the first four's by default.
CYCLE_CADENCE_S = 300.0

# The instantaneous half of the pair: "is this writer running NOW". Shared by
# every 5-min writer of the archive for the same reason _check_continuity is
# (2026-09-04) — three writers now cycle on `*:0/5` (collect -> snapshots,
# breadth -> breadth_snapshots, and the NWS pull inside the collect cycle ->
# nws_forecasts), and a per-writer literal is how the fourth ships with a
# quietly different tolerance than the first three.
CYCLE_FRESH_S = 1200.0

# EXP-962 — a draining backfill is not rot. 2026-08-04: the tape-coverage
# check reported "3 traded markets unswept" while collector.trades_backfill
# was live and landing 1.4k-9.3k markets/hour; the count fell 3 -> 2 during
# the very QA pass that read it. The check had no notion of "a sweeper is
# currently draining this", so it rendered a healthy tail exactly as it
# renders rot. The discriminator is per-market PERSISTENCE, judged from the
# archive (what LANDED, never what is presumed to be running): tradepass is
# daily, so a genuinely queued market clears within one cycle. Grace is that
# cycle plus slack, measured from when QA first OBSERVED the market unswept.
TAPE_DRAIN_GRACE_H = 30.0
# If NOTHING has landed in trades_swept for this long, the draining story has
# no evidence at all — the sweeper itself is dead, and that is rot regardless
# of how young the uncovered set is. 26h clears the daily tradepass with the
# same tolerance the freshness checks use.
TAPE_SWEEP_STALL_H = 26.0

# A polymarket tail stop is re-fetched by the NEXT poly sweep, and that sweep
# is daily but SLOW: measured elapsed 895.9 min on 2026-09-24 and 898.3 on
# 09-23, so a market truncated near the end of one run is not re-visited until
# ~15h into the next. 48h is two full cycles -- the first one the absorber
# needs, the second so a single skipped or aborted run is not read as rot.
POLY_TAIL_ABSORB_GRACE_H = 48.0
#: The tail-stop status classes the #81 absorber was MEASURED on: every one
#: of the 3,418 stops over 2026-09-06..11-02 carried 429 or 408 (measured
#: 2026-11-04 02:25Z). A class outside this set has a different remedy, which
#: is why `trades_tail` records the status instead of only logging it -- and
#: until this check nothing read the column: on 2026-11-03 all 7,871 stops
#: carried 410 (Data API v1 retired, mistakes #154) and the run filed
#: `errors: 0`.
POLY_TAIL_STOP_CLASSES = TAIL_STOP_CLASSES
#: Stops per sweep day the absorber's evidence covers: the worst clean day in
#: the same window was 446 (2026-10-01), median ~25. Above this the daily
#: re-fetch argument is unmeasured -- this is the edge of the evidence, not
#: a loss model; the 11-03 retirement would have read 7,871.
POLY_TAIL_STOP_BUDGET = 1000
#: A tighter edge for a class whose evidence is thinner than the shared band's.
#: 500 was licensed on 2026-11-15 from two runs carrying 7 and 4 stops (of
#: ~6.6k tails fetched a run): 50 is ~7x the worst of them, the edge of what
#: was measured and not a loss model. The Data API answering 500 by the
#: hundred is an incident on their side, read here before the shared 1,000.
POLY_TAIL_STOP_CLASS_BUDGET = {500: 50}
#: One sweep cadence: at the 10:00Z QA the prior day's stops are 25h+ old.
POLY_TAIL_STOP_WINDOW_H = 24.0

_failures: list[str] = []
_skipped: list[str] = []
#: Every check name this run actually EXECUTED, pass or fail. A SKIPPED section
#: never calls `check()` at all, so its names appear in neither `_failures` nor
#: here -- and that absence is the only evidence in the process that separates
#: "went green" from "was not looked at". `qa_prior_run` is the reader; see the
#: healed-set derivation there for what went wrong without it.
_ran: list[str] = []
#: Names that reached a MEASURED but deliberately non-failing verdict this run
#: -- see `watch()`. Kept apart from `_ran` because the healed arm reads `_ran`
#: as "green today", and a watched name is the opposite of green: its condition
#: was found, and found still there.
_watched: list[str] = []
_passes = 0
_lock_holder: str | None = None  # set by _connect_ro when a live writer holds the file


def check(name: str, ok: bool, detail: str = "") -> None:
    global _passes
    line = f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
    print(line, flush=True)
    _ran.append(name)  # executed, whatever the verdict — see `_ran`
    if ok:
        _passes += 1
    else:
        _failures.append(name)


def watch(name: str, detail: str) -> None:
    """A check that MEASURED its condition, found it still present, and
    deliberately does not fail on it — an already-reported hole, an abort
    already on the books, a drain still inside its grace.

    This is a THIRD outcome, and collapsing it into either neighbour states
    something false about today (measured 2026-09-18 in production, mistakes
    #60). It is not `check(name, True)`: the condition is there, and calling it
    a pass is the free-banked all-clear of mistakes #28. It is not silence
    either: `qa_prior_run` reads the absence of a name as "the section did not
    run, so neither healed nor still-failing can be claimed", and about a name
    that just printed a measured line one paragraph above, that sentence is
    simply untrue — still-failing is exactly what can be claimed, and it is the
    strongest thing on the record.

    So the name lands HERE rather than in `_ran`: not in the healed set (it did
    not heal), not in the unwatched set (it ran), but in `still` — open today,
    and reported by its own line directly above.

    NOT for the UNMEASURED WATCH (no shadow run to measure, no cycles in the
    window, no `breadth_cycles` table). Those reach no verdict about the
    condition at all, and "did not run" is the true thing to say about them;
    they stay plain `print` for that reason.
    """
    print(f"WATCH {name} — {detail}", flush=True)
    _watched.append(name)


def _load_state(path: Path | None = None) -> dict:
    """The record, or {} if it is absent or unreadable. `path` is a parameter
    because STATE is RELATIVE to the working directory and the dev tree and the
    stable worktree therefore keep SEPARATE records (measured 2026-09-06: the
    dev copy read 09-05T20:25Z from a hand run while production's read
    09-06T10:00Z). A reader outside this process must be able to name the one
    the timer actually writes; see `collector.health`."""
    # Resolved at CALL time, never as a default argument: STATE is monkeypatched
    # by the suite and a default would bind the module-load value forever.
    try:
        return json.loads((STATE if path is None else path).read_text())
    except (OSError, ValueError):
        return {}


_state_unwritable = False


def _save_state(state: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        # Whole or not at all: `write_text` truncates first, and on a full
        # disk that leaves an empty or torn record `_load_state` reads as {}
        # -- every section clock and the prior run gone (mistakes #206).
        write_text_atomic(STATE, json.dumps(state, indent=1, sort_keys=True))
    except OSError as exc:
        # QA is read-only by contract; losing the UPDATE must not fail the
        # run -- but it is said, once per run: the next run reads a record
        # one run stale and nothing else would tell it why.
        global _state_unwritable
        if not _state_unwritable:
            _state_unwritable = True
            print(f"WARNING qa record unwritable, {STATE} left as it was ({exc})", flush=True)


def _note_seen(section: str, now: datetime) -> None:
    """Start a section's clock the first time QA ever observes it — on a
    SKIP as much as on a success. Otherwise a section locked from the very
    first run has no reference point and can never go stale."""
    state = _load_state()
    entry = state.setdefault(section, {})
    entry.setdefault("first_seen", now.isoformat())
    _save_state(state)


def _record_ok(section: str, now: datetime) -> None:
    state = _load_state()
    entry = state.setdefault(section, {})
    entry.setdefault("first_seen", now.isoformat())
    entry["last_ok"] = now.isoformat()
    _save_state(state)


def _last_ok(section: str) -> datetime | None:
    """When this section last COMPLETED (a real measurement), or None. Unlike
    `_skip_age_h` it does NOT fall back to `first_seen`: "first observed" is
    not "last measured", and conflating them is how an untested producer
    would borrow a date it never earned."""
    ref = (_load_state().get(section) or {}).get("last_ok")
    if not ref:
        return None
    try:
        return datetime.fromisoformat(ref)
    except ValueError:
        return None


def _skip_age_h(section: str, now: datetime) -> float | None:
    """Hours since this section last COMPLETED, falling back to when it was
    first observed if it never has."""
    entry = _load_state().get(section) or {}
    ref = entry.get("last_ok") or entry.get("first_seen")
    if not ref:
        return None
    try:
        return (now - datetime.fromisoformat(ref)).total_seconds() / 3600.0
    except ValueError:
        return None


def _connect_ro(path: str, wait_s: float = LOCK_WAIT_S) -> duckdb.DuckDBPyConnection | None:
    """read-only connect with retry. Distinguishes a live writer holding
    the lock (normal: poly sweep holds it for hours) from a genuinely
    unreachable file — alarm fatigue trains people to ignore QA."""
    global _lock_holder
    _lock_holder = None
    attempts = max(1, int(wait_s / RETRY_SLEEP_S))
    for attempt in range(attempts):
        try:
            return duck_connect(path, read_only=True)
        except duckdb.Error as exc:
            _lock_holder = lock_holder(exc) or _lock_holder
            if attempt == attempts - 1:
                return None
            time.sleep(RETRY_SLEEP_S)  # writer burst (collector/tradepass flush)
    return None


@contextmanager
def _held_ro(path: str, wait_s: float = LOCK_WAIT_S):
    """`_connect_ro`, with the hold measured and charged to the attach.

    QA IS A READER OF TWO FILES A 24/7 DAEMON WRITES, AND IT MEASURED
    NOTHING. Every section here attaches read-only and keeps the connection
    for the whole section -- and DuckDB's lock is taken by the OPEN, so an
    idle connection excludes the writer exactly as hard as a busy one
    (mistakes #91). `hyxstream.duckdb` is `collector.streamd`'s file and
    `hyxlab.duckdb` is the 5-minute collector's, where a hold is a DROPPED
    capture cycle rather than a delayed report. The seconds were bounded
    only by the section's own length, which nothing published: QA's attaches
    have recorded ledger rows since `duck_connect` became ledgered
    (2026-09-28) and were exactly the `held_unknown_n` debt that field
    exists to count.

    `None` yields `None` and charges nothing: a refused ladder never opened
    the file, so there is no hold -- the same distinction `held_unknown_n`
    draws for `exhausted_n` (mistakes #94). The section reports the skip.
    """
    conn = _connect_ro(path, wait_s)
    if conn is None:
        yield None
        return
    with charge_hold(conn.close):
        yield conn


def _reachable(conn, name: str, section: str, now: datetime) -> bool:
    """Emit the reachability line. A lock held by a live writer SKIPS the
    section — it is not a data defect and must not alarm — but a skip is
    NOT a pass: it is reported as SKIP, tracked separately, and bounded by
    how long the section has gone without actually completing."""
    if conn is not None:
        return True
    if _lock_holder:
        print(f"SKIP  {name} — live writer holds lock ({_lock_holder})", flush=True)
        _skipped.append(section)
        _note_seen(section, now)
        age = _skip_age_h(section, now)
        check(
            f"{section} checks completed within {SKIP_MAX_AGE_H:.0f}h",
            age is not None and age <= SKIP_MAX_AGE_H,
            f"last completed {age:.1f}h ago" if age is not None else "no completion on record",
        )
    else:
        check(name, False, "unreachable and no live writer holds the lock")
    return False


def maintenance_overlap_s(start: datetime, end: datetime) -> float:
    """Seconds of [start, end) that fall inside a Kalshi maintenance window.

    Computed by intersection rather than by testing the gap's own weekday:
    a gap that OPENS at 05:58Z Thursday, or one that runs from Wednesday
    into Thursday morning, must contribute only its in-window part. Testing
    `start.weekday()` would excuse the whole of the first and none of the
    second.
    """
    if end <= start:
        return 0.0
    return sum(
        max(0.0, (min(end, w1) - max(start, w0)).total_seconds())
        for w0, w1 in kalshi_closure_windows(start, end)
    )


CAPTURE_GAP_CHECK = "kalshi capture gaps within budget outside venue maintenance"


#: Channels the capture-gap budget is measured for. A row scoped to a single
#: channel lands in that one; a COVERAGE-WIDE row (`venue='*'`) lands in every
#: one of them, because it says the archive was blind, not that one connection
#: was.
_GAP_CHANNELS = ("books", "trades")


def _merge(spans: list[list[datetime]]) -> list[list[datetime]]:
    """Union of half-open intervals, sorted. Rows are NOT disjoint (see
    `_capture_gap_minutes`), so every minutes figure here merges first."""
    out: list[list[datetime]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _outside_maint_min(spans: list[list[datetime]]) -> float:
    """Minutes of `spans` (already merged) outside Kalshi's maintenance window."""
    total = sum((b - a).total_seconds() for a, b in spans)
    maint = sum(maintenance_overlap_s(a, b) for a, b in spans)
    return max(0.0, total - maint) / 60


def _capture_gap_minutes(
    conn, now: datetime, hours: float
) -> dict[str, tuple[float, float, float]]:
    """Per channel, (budgeted minutes, maintenance minutes, downtime minutes)
    inside the window.

    Gaps are CLIPPED to the window first: a gap that started before it
    otherwise contributes its whole length to a window it only partly
    overlaps, which is how a single old outage would keep failing a rolling
    check long after it ended.

    Then MERGED per channel, because the rows are not disjoint. One outage
    writes a `reconnect` row, a `seq_reset` row over the same span (since
    2026-08-18, ffcbc06) and, when it began as dead air, a `dead_air` row
    too (since 08-10) -- each correct for its excusing readers, which only
    ask "is t inside a gap?". Summed, those rows counted every outage 2-3x.
    Measured 2026-09-22: the 04:11-04:53Z host OOM storm read 83.8 books /
    75.8 trades minutes against a true 34.9 / 37.9.

    COVERAGE-WIDE ROWS (`venue='*'`) ARE IN THE POPULATION, and leaving them
    out was this check's #98 defect (EXP-1387, measured 2026-09-28). The rows
    it read -- `reconnect`, `seq_reset`, `dead_air` -- are all written by a
    LIVING daemon about one of its own connections. The row that says the
    daemon was DEAD is `mark_startup_gap`'s `daemon_start`, written at the
    next boot under `venue='*', channel='*'`, and the `channel IN (...)`
    filter dropped it -- so the check whose entire subject is the VOLUME of
    capture loss could not see the largest kind. The seq check twenty lines
    up already excuses on `OR venue = '*'`, so the rows were known to mean
    all-channels here and only this reader disagreed.

    Replayed over all 83 daily 10:00Z slots in the stream retention:
    **2026-07-21 reported books 9.5 / trades 16.1 -- a clean PASS -- across a
    17-hour streamd outage** (10:24Z 07-20 -> 03:23Z 07-21, 1,019.7 min),
    truly 1,029.6 / 1,036.2, i.e. 34x the budget. 2026-07-09 reported trades
    0.0 against a true 409.5. The 08-21 outage DID fail at 263.0, which is
    what made this invisible: a daemon killed and restarted in a loop (the
    host OOM storm) also emits channel-scoped rows, so the check caught the
    outages whose daemon happened to log on the way down and missed the ones
    that died cleanly. That is the class exactly -- the evidence population
    was the events the dying process managed to emit.

    `downtime` is the share of those budgeted minutes the coverage-wide rows
    account for -- merged and maintenance-excluded on their own terms, which
    is exact rather than an upper bound because a wide span is by
    construction inside every channel's spans. It is reported because the two
    are different repairs: a degraded connection is a venue or network
    problem, a dead daemon is ours.
    """
    lo = now - timedelta(hours=hours)
    rows = conn.execute(
        "SELECT channel, started_at, ended_at FROM stream_gaps"
        " WHERE ((venue = 'kalshi' AND channel IN ('books', 'trades')) OR venue = '*')"
        " AND ended_at > ? AND started_at < ?"
        " ORDER BY started_at",
        [lo, now],
    ).fetchall()
    per: dict[str, list[list[datetime]]] = {c: [] for c in _GAP_CHANNELS}
    down: list[list[datetime]] = []
    for channel, g0, g1 in rows:
        a, b = max(g0, lo), min(g1, now)
        if b <= a:
            continue
        wide = channel not in per
        for c in _GAP_CHANNELS if wide else (channel,):
            per[c].append([a, b])
        if wide:
            down.append([a, b])
    downtime_min = _outside_maint_min(_merge(down))
    out: dict[str, tuple[float, float, float]] = {}
    for channel, spans in per.items():
        merged = _merge(spans)
        maint = sum(maintenance_overlap_s(a, b) for a, b in merged)
        total = sum((b - a).total_seconds() for a, b in merged)
        out[channel] = (max(0.0, total - maint) / 60, maint / 60, downtime_min)
    return out


def _books_shard_split(
    conn, now: datetime, hours: float
) -> tuple[float, float, int, float, int] | None:
    """The books figure of `_capture_gap_minutes`, split by how much of the
    channel was out: `(minutes with ONE shard out alone, minutes with two or
    more shards or the whole channel out, worst shard, its own minutes,
    shards that logged a gap)`, all outside venue maintenance; None when no
    shard-scoped row is in the window.

    The budgeted figure is a UNION over every books connection (a gap row
    from any shard says channel='books'), so it grows with the shard count
    at the same per-connection health, and it cannot tell one connection
    resnapshotting all night from the channel being dark. Measured on the
    2026-11-22 10:00Z window, the first FAIL of this check on the starved
    WiFi path: `books 62.1 min` was 45.4 min with exactly one of 22 shards
    out, 16.6 min with two or more (7.5 of them every shard at once), and
    the worst shard, 5, carried 26.4 min of its own -- 244.9 shard-minutes,
    11 min of the channel by coverage. The two parts sum to the budgeted
    figure by construction.

    No mean per shard is published: the shards that logged NO gap write no
    row, so a denominator taken from this table would be the events that
    happened (mistakes #98). The count is named as what it is.

    A books row with no shard (written before 2026-10-20, or by a path that
    names none) and a coverage-wide row are the whole channel."""
    lo = now - timedelta(hours=hours)
    rows = conn.execute(
        "SELECT venue, shard, started_at, ended_at FROM stream_gaps"
        " WHERE ((venue = 'kalshi' AND channel = 'books') OR venue = '*')"
        " AND ended_at > ? AND started_at < ?",
        [lo, now],
    ).fetchall()
    per: dict[int, list[list[datetime]]] = {}
    whole: list[list[datetime]] = []
    for venue, shard, g0, g1 in rows:
        a, b = max(g0, lo), min(g1, now)
        if b <= a:
            continue
        if venue == "*" or shard is None:
            whole.append([a, b])
        else:
            per.setdefault(shard, []).append([a, b])
    if not per:
        return None
    merged = {k: _merge(v) for k, v in per.items()}
    # Depth sweep: a whole-channel span counts as two, so it can never read
    # as "one shard alone" however few shards overlap it.
    edges: list[tuple[datetime, int]] = []
    for spans in merged.values():
        for a, b in spans:
            edges += [(a, 1), (b, -1)]
    for a, b in _merge(whole):
        edges += [(a, 2), (b, -2)]
    edges.sort()
    alone: list[list[datetime]] = []
    depth, last = 0, edges[0][0]
    for t, d in edges:
        if depth == 1 and t > last:
            alone.append([last, t])
        depth += d
        last = t
    alone_min = _outside_maint_min(_merge(alone))
    union_min = _outside_maint_min(_merge([s for v in merged.values() for s in v] + whole))
    own = {k: _outside_maint_min(v) for k, v in merged.items()}
    worst = max(own, key=lambda k: (own[k], -k))
    return alone_min, max(0.0, union_min - alone_min), worst, own[worst], len(own)


def books_shard_clause(split: tuple[float, float, int, float, int] | None) -> str:
    if split is None:
        return ""
    alone, together, worst, worst_min, n = split
    return (
        f" [by shard: {alone:.1f} min with one shard out alone, {together:.1f} min with"
        f" two or more or the whole channel; worst kalshi-books-{worst} {worst_min:.1f} min"
        f" of its own; {n} shard(s) logged a gap]"
    )


#: `qa_stream` reads a reflink SNAPSHOT of the stream archive, not the live
#: file. The section's cost is the seq walk over the window's `book_events`,
#: and that cost is bounded by the WINDOW'S INPUT, not by anything in this
#: module: QA's own ledger read the hold at 28-52s through 2026-10-23, 174s on
#: 10-24 and 872.3s on 10-25 as the 10-23 coverage expansion filled the 26h
#: window (CPU 54m55s over a 14m36s wall, 12G peak == the unit's cap), while
#: `collector.streamd` buffered 1,035,757 rows past PENDING_ALARM, flushed
#: them under its 4G cap and took 8,789 socket throttles (mistakes #141; #102
#: scoped the same hold to the section a month ago, and the section
#: grew). The locked leg of `collector.backup` reflinks the 68 GB file in
#: ~0.4s (measured 2026-10-26 03:11Z: hold 0.373s, 0 exclusive bytes, the
#: copy attaches read-only in 0.39s), so the walk runs against a file nobody
#: else wants, charged there by name, and the live hold IS the copy. The
#: snapshot sits BESIDE the source so it shares the filesystem (a copy to
#: another device is a full 68 GB transfer -- the first rehearsal pointed at
#: /tmp and hit the quota), and a `tmp_path` test therefore snapshots into
#: its own tmp_path. Any failure to snapshot falls back to the live file, the
#: pessimistic arm, and says so on the journal.
STREAM_SNAPSHOT_DIRNAME = "qa-snapshot"
STREAM_SNAPSHOT_RETRIES = 15  # x 2.0s: the writer's flush holds ~1s every 15s


def _rm_tree(p: Path) -> None:
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


def _tree_bytes(p: Path) -> int:
    """Apparent bytes under `p` (`st_size`): a reflinked snapshot reads at the
    source's full size here whatever it holds exclusively (mistakes #139)."""
    try:
        if p.is_dir() and not p.is_symlink():
            return sum(_tree_bytes(c) for c in p.iterdir())
        return p.lstat().st_size
    except OSError:
        return 0


def clear_stream_snapshot(path: str = STREAM) -> tuple[int, int]:
    """Empty the snapshot directory beside `path`; (entries removed, apparent
    bytes). The unit's `ExecStopPost` calls this (`--clear-snapshot`) because
    `_stream_snapshot`'s `finally` is not a cleanup a KILL reaches: the
    2026-11-15 10:03Z run was OOM-killed at its cgroup cap inside the seq
    check and left its copy of the stream archive, with DuckDB's spill
    directory, in `data/qa-snapshot` -- found only because a pass re-ran QA by
    hand 12 minutes later. Unattended it stays until the next day's run,
    pinning every block the live file rewrites in between on a disk already
    past the kubelet's threshold (ops rule: cleanup that must survive SIGKILL
    belongs with the supervisor, not in a handler)."""
    snap_dir = Path(path).parent / STREAM_SNAPSHOT_DIRNAME
    if not snap_dir.is_dir():
        return 0, 0
    n = size = 0
    for stale in snap_dir.iterdir():
        size += _tree_bytes(stale)
        _rm_tree(stale)
        n += 1
    return n, size


@contextmanager
def _stream_snapshot(path: str):
    """Yield (path to attach, snapshotted?) for the stream section.

    The snapshot directory is emptied first -- a run that died mid-section
    leaves its copy, and that copy grows by every block the live file has
    rewritten since -- and emptied again in `finally`, DuckDB's per-attach
    spill directory (`<db>.tmp`, hyxlab.store.private_spill) included.
    """
    src = Path(path)
    snap_dir = src.parent / STREAM_SNAPSHOT_DIRNAME
    result = None
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        for stale in snap_dir.iterdir():
            _rm_tree(stale)
        result = backup_one(src, snap_dir, retries=STREAM_SNAPSHOT_RETRIES)
    except Exception as exc:  # the live file is the fallback, never a crash
        print(
            f"[qa] stream snapshot FAILED ({type(exc).__name__}: {exc});"
            " attaching the live file for the section",
            flush=True,
        )
        result = None
    if result is None:
        yield path, False
        return
    print(
        f"[qa] stream snapshot {result.path.name}: live file held"
        f" {result.hold_s:.2f}s, copy {result.total_s:.2f}s",
        flush=True,
    )
    try:
        yield str(result.path), True
    finally:
        for p in snap_dir.iterdir():
            _rm_tree(p)


def qa_stream(hours: float, path: str = STREAM) -> None:
    """The stream-archive section. The checks live in `_stream_checks` so the
    hold has a scope: `_held_ro` releases the file when this function
    returns, and the seconds are charged to the attach whatever the body did
    (`charge_hold` records in `finally`). Since 2026-10-26 that file is a
    reflink SNAPSHOT (`_stream_snapshot`, #141): the live archive is held for
    the copy only, and the snapshot carries the section's seconds under its
    own name on the attach_wait line."""
    now = datetime.now(UTC).replace(tzinfo=None)
    with _stream_snapshot(path) as (attach_path, _snapshotted), _held_ro(attach_path) as conn:
        if not _reachable(conn, "stream archive reachable", "stream", now):
            return
        _stream_checks(conn, hours, now)
    # AFTER the release, exactly as the hand-written `conn.close()` /
    # `_record_ok` order had it: the section-completion sidecar is a file
    # write and does not need the archive locked while it happens.
    _record_ok("stream", now)


# The replay below, ONE TIME SLICE AT A TIME. Measured 2026-10-26 03:14Z as a
# 12G transient unit on a reflink snapshot of the archive: the whole-window
# form was cgroup-OOM-killed at anon-rss 12.47G with 7.8 GB spilled, 4m17s
# in, on a 26h window carrying the Sunday evening (`poly_events` ~280k/min).
# DuckDB's limit was 6G (DUCK_SHARE 0.5) and the process ran 2x past it:
# the ASOF/aggregate pipeline overran its buffer manager rather than
# refusing, so the only bound that held was the cgroup's, and the unit's cap
# rationale ("an OutOfMemoryException, one red check naming itself") was
# false for this check (mistakes #142). Each slice replays only the
# intervals that CLOSE inside it. The frames are the slice's own snapshot
# timestamps plus ONE carry row per market: the last frame the walk has
# seen for it, so the interval that opened in an earlier slice and closes
# in this one is formed exactly as the whole-window lead() formed it. The
# deltas read are bounded below by the earliest of those intervals' opens
# and above by the slice edge; a delta whose own interval closes in a LATER
# slice is matched by ASOF to an earlier interval and dropped by `< c.b`,
# precisely as a gap-excused one is, and is replayed when its interval's
# slice comes. Every number the check reports is a sum over disjoint
# intervals, so the slice sums are the whole-window numbers;
# `tests/test_poly_replay_asof.py` pins that against the range-join oracle
# at several slice widths.
_POLY_REPLAY_SLICE = """
        WITH frame AS (
          SELECT DISTINCT market_id, recv_ts FROM book_events
          WHERE venue='polymarket' AND kind='snap'
            AND recv_ts > ? AND recv_ts <= ?
          UNION ALL
          SELECT market_id, recv_ts FROM pcarry
        ), iv AS (
          SELECT market_id, recv_ts AS a,
                 lead(recv_ts) OVER (PARTITION BY market_id ORDER BY recv_ts) AS b
          FROM frame QUALIFY b IS NOT NULL
        ), clean AS (
          SELECT * FROM iv WHERE NOT EXISTS (
            SELECT 1 FROM stream_gaps g
            WHERE g.venue IN ('polymarket', '*') AND g.channel IN ('market', '*')
              AND g.started_at <= iv.b AND coalesce(g.ended_at, iv.b) >= iv.a)
        ), delta AS (
          SELECT market_id, side, price, qty, recv_ts FROM book_events
          WHERE venue='polymarket' AND kind='delta'
            AND recv_ts > (SELECT min(a) FROM iv) AND recv_ts <= ?
        ), src AS (
          SELECT c.market_id, c.a, c.b, e.side, e.price, e.qty, e.recv_ts, e.kind
          FROM clean c JOIN book_events e
            ON e.venue='polymarket' AND e.market_id = c.market_id
           AND e.kind='snap' AND e.recv_ts = c.a
          UNION ALL
          SELECT c.market_id, c.a, c.b, d.side, d.price, d.qty, d.recv_ts, 'delta'
          FROM delta d ASOF JOIN clean c
            ON d.market_id = c.market_id AND d.recv_ts > c.a
          WHERE d.recv_ts < c.b
        ), tested AS (
          SELECT market_id, a, b FROM src WHERE kind='delta' GROUP BY 1, 2, 3
        ), recon AS (
          SELECT s.market_id, s.a, s.side, s.price, arg_max(s.qty, s.recv_ts) AS qty
          FROM src s JOIN tested t USING (market_id, a, b)
          GROUP BY 1, 2, 3, 4
        ), truth AS (
          SELECT t.market_id, t.a, e.side, e.price, e.qty
          FROM tested t JOIN book_events e
            ON e.venue='polymarket' AND e.market_id = t.market_id
           AND e.kind='snap' AND e.recv_ts = t.b
        ), cmp AS (
          SELECT coalesce(r.market_id, u.market_id) AS market_id,
                 coalesce(r.a, u.a) AS a,
                 CASE WHEN abs(coalesce(r.qty, 0) - coalesce(u.qty, 0)) < 1e-6
                      THEN 1 ELSE 0 END AS ok
          FROM (SELECT * FROM recon WHERE qty > 0) r
          FULL OUTER JOIN (SELECT * FROM truth WHERE qty > 0) u
            ON r.market_id = u.market_id AND r.a = u.a AND r.side = u.side
           AND round(r.price, 6) = round(u.price, 6)
        ), hit AS (
          SELECT DISTINCT iv.market_id, iv.a
          FROM delta d ASOF JOIN iv
            ON d.market_id = iv.market_id AND d.recv_ts > iv.a
          WHERE d.recv_ts < iv.b
        )
        SELECT count(*), coalesce(sum(ok), 0), count(DISTINCT (market_id, a)),
               count(DISTINCT CASE WHEN ok = 0 THEN (market_id, a) END),
               (SELECT count(*) FROM hit)
        FROM cmp
"""
#: Width of one poly-replay slice. The 26h whole-window form fit 12G on a
#: Saturday-into-Sunday window (31s) and died on the Sunday-evening one
#: (~2x); an hour is 1/26 of either.
POLY_SLICE_HOURS = 1
#: Rows (polymarket snap + delta) in the busiest slice this width has been
#: MEASURED at under the unit's 12G cap. 2026-11-15, 12G transient unit on
#: the 03:30Z backup slot, DuckDB limit 6G: the busiest hour of the 26 h
#: before it (11-14 16Z, 904,611 rows; the day's hours sit at 0.66-0.90M on
#: a fixed 100-market universe) peaked at 3.5 GB anon, and one 3 h slice of
#: 2.01M rows at 5.1 GB. `slice walks inside their measured input` fails
#: past this -- the alarm the 2 h seq slice never had (mistakes #199).
POLY_SLICE_MEASURED_ROWS = 2_000_000


def _note_busiest(stats: dict | None, conn, where: str, lo: datetime, hi: datetime) -> None:
    """Record the walk's busiest slice into `stats` (`rows`, `lo`). One
    bounded count per slice (the whole 26 h of them: 2.2 s on the 2026-11-15
    backup slot), and only for a caller that asked."""
    if stats is None:
        return
    n = conn.execute(
        f"SELECT count(*) FROM book_events WHERE recv_ts > ? AND recv_ts <= ? AND {where}",
        [lo, hi],
    ).fetchone()[0]
    if n > stats.get("rows", -1):
        stats["rows"], stats["lo"] = n, lo


def _poly_replay(
    conn, now: datetime, hours: float, stats: dict | None = None
) -> tuple[int, int, int, int, int, int]:
    """Polymarket delta replay against the venue's next snapshot; returns
    (levels, agreeing levels, gap-free intervals tested, inexact intervals,
    deltas in window, snapshot pairs carrying a delta). Walked in
    POLY_SLICE_HOURS slices with a per-market frame carry (see above).

    EVERY DELTA FINDS ITS INTERVAL BY ASOF JOIN, NEVER BY A RANGE PREDICATE.
    The first version joined `book_events` to the intervals on `market_id`
    and filtered `recv_ts > a AND recv_ts < b`, which DuckDB runs as a hash
    join on the market and a filter -- cost sum(intervals_m x rows_m),
    quadratic in any one market's snapshot rate. It ran ~30s a day until a
    single token pair started pushing a full-book snapshot every ~1s (from
    streamd's 2026-10-06 20:20Z restart: 35,453 frames in 10h against <=112
    for every other market). The 2026-10-07 run then took 62 minutes, 22h
    of CPU and 12G, holding streamd's archive throughout: 1.69M rows went to
    the sidecar, and draining them OOM-looped the daemon for 1h53m (mistakes
    #112). The ASOF form maps each delta to the latest CLEAN interval opening
    strictly before it, then keeps it only if it also lands strictly before
    that interval's close -- if the containing interval was gap-excused, the
    match is an earlier one whose close has passed, so the delta drops,
    exactly as the range predicate dropped it. `tests/test_poly_replay_asof.py`
    holds the range form as an oracle and asserts the six numbers agree.

    The level comparison joins on the price ROUNDED TO 6 DP, not on the
    old `abs(r.price - u.price) < 1e-9`. A FULL OUTER JOIN with a non-equi
    residual tested every price of a frame's side against every other one:
    24.7s for one hour of the 1 Hz market (288k levels), and still 24.5s with
    the rounded key added BESIDE the residual -- the residual itself is the
    slow path. Pure equality: 0.04s. The two forms differ only for prices
    1e-9..5e-7 apart, below the venue's 0.001 tick by three orders of
    magnitude, and both sides parse the same decimal strings.

    A window carrying deltas but not one snapshot PAIR to replay them into
    is NOT a pass: that is what a stream which stopped re-seeding looks
    like, and the oracle is gone without a single check going red -- the
    vacuous-green this check exists to refuse. Pairs are counted BEFORE the
    gap exclusion on purpose. Losing every interval to reconnects is a
    window this check cannot speak about (say so on the line), while losing
    every PAIR is the seeding itself failing.
    """
    if now.tzinfo is not None:  # recv_ts is a naive UTC TIMESTAMP; so is the walk
        now = now.astimezone(UTC).replace(tzinfo=None)
    lo = now - timedelta(hours=int(hours))
    poly_deltas = conn.execute(
        "SELECT count(*) FROM book_events WHERE venue='polymarket' AND kind='delta'"
        " AND recv_ts > ?",
        [lo],
    ).fetchone()[0]
    levels = agree = ivals = bad_ivals = pairs = 0
    carry: dict[str, datetime] = {}
    while lo < now:
        hi = lo + timedelta(hours=POLY_SLICE_HOURS)
        if hi >= now:
            # The whole-window form had no upper bound: rows the daemon
            # flushes while QA runs belong to the window too.
            hi = datetime.max
        conn.execute("CREATE OR REPLACE TEMP TABLE pcarry (market_id VARCHAR, recv_ts TIMESTAMP)")
        if carry:
            conn.executemany("INSERT INTO pcarry VALUES (?, ?)", list(carry.items()))
        _note_busiest(stats, conn, "venue='polymarket'", lo, hi)
        lv, ag, iv, bad, hit = conn.execute(_POLY_REPLAY_SLICE, [lo, hi, hi]).fetchone()
        levels += lv
        agree += ag
        ivals += iv
        bad_ivals += bad
        pairs += hit
        # The carry is each market's LAST frame so far: the open end of the
        # interval the next slice may close.
        for market_id, ts in conn.execute(
            "SELECT market_id, max(recv_ts) FROM book_events"
            " WHERE venue='polymarket' AND kind='snap' AND recv_ts > ? AND recv_ts <= ?"
            " GROUP BY market_id",
            [lo, hi],
        ).fetchall():
            carry[market_id] = ts
        lo = hi
    conn.execute("DROP TABLE IF EXISTS pcarry")
    return levels, agree, ivals, bad_ivals, poly_deltas, pairs


#: Days of book rows the non-negative-levels reconstruction reads back for
#: the markets active in the QA window (see the check). One week of Kalshi's
#: Thursday closure, which re-snapshots every book, plus a day of margin.
NEG_LOOKBACK_DAYS = 8

# The seq query below, ONE TIME SLICE AT A TIME. Measured 2026-10-23 on a
# temp DB at the coverage expansion's staging rate (~290M kalshi book
# rows/day): the whole-window form was cgroup-OOM-killed under the QA
# unit's 12G cap (DuckDB limit 6G) -- the DISTINCT and three window passes
# over ~315M rows do not stay inside the buffer manager -- and so was a
# per-sid split once one sid held ~97M rows. Each slice reads only its own
# rows plus ONE carry row per sid: the last (seq, recv_ts) the previous
# slice saw. That is all the windows need to continue across the boundary,
# because within a run seq never decreases in time order (a decrease IS the
# run break), so "previous row by (recv_ts, seq)" and "previous seq in the
# run" are the same row, and both are the carry. Holes straddling a
# boundary are found from the carry; a reset straddling one starts a new
# run exactly as before, and the carry's recv_ts is the first sighting of
# its seq in its trailing run, so the hole after it starts where the
# whole-window query started it. `tests/test_qa_bounded_stream_checks.py`
# pins the result against that query as an oracle.
_SEQ_HOLES_SLICE = """
        WITH ev AS (
          SELECT DISTINCT sid, seq, recv_ts FROM book_events
          WHERE recv_ts > ? AND recv_ts <= ?
            AND sid IS NOT NULL AND seq IS NOT NULL
          UNION ALL
          SELECT * FROM carry
        ), marked AS (
          SELECT sid, seq, recv_ts, CASE WHEN seq < lag(seq)
                   OVER (PARTITION BY sid ORDER BY recv_ts, seq)
                 THEN 1 ELSE 0 END AS reset
          FROM ev
        ), runs AS (
          SELECT sid, seq, recv_ts, sum(reset) OVER (
                   PARTITION BY sid ORDER BY recv_ts, seq
                   ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS run
          FROM marked
        ), uniq AS (
          SELECT sid, run, seq, min(recv_ts) AS recv_ts
          FROM runs GROUP BY sid, run, seq
        )
        SELECT seq - lag(seq) OVER w - 1 AS missing,
               lag(recv_ts) OVER w AS t0, recv_ts AS t1
        FROM uniq WINDOW w AS (PARTITION BY sid, run ORDER BY seq)
        QUALIFY missing > 0
"""
#: Width of one seq-check slice, sized on ROWS at the busiest hours and not
#: on the average: 2 h was "~24M rows at the expansion's measured rate" and
#: is 80-95M on a Saturday evening (2026-11-14 18Z..11-15 04Z; the widest
#: sid 19.4M in one slice). The 11-08 run passed at 65-78M; the 11-15 run was
#: cgroup-killed inside this check at anon 12.54G of the 12G cap, three
#: minutes in, and every check after it went unread. Measured on that run's
#: own snapshot at a 6G limit: 0.5 h walks the same 26 h window in 192 s at
#: an anon peak of 6.97 GB. A slice is bounded in time, so its rows follow
#: the venue's traffic -- re-measure when a busiest slice passes ~25M rows.
SEQ_SLICE_HOURS = 0.5
#: Rows in the busiest slice above which this width is past its evidence.
#: Counted 2026-11-15 on the 03:30Z backup slot: the busiest 0.5 h slice of
#: the 26 h before it was 27.07M rows (11-15 01:30Z; the "~25M" above was
#: already behind). Measured there in a 12G transient unit, 6G limit, over
#: 11-15 01:30Z..03:30Z: 0.5 h slices (<= 27.1M rows) peak at 4.7 GB anon,
#: 1 h slices (53.4M and 48.4M rows) at 7.8 GB, both complete. A whole 26 h
#: walk ran ~2.3 GB above the short one at 0.5 h (6.97 vs 4.7), so 53M would
#: sit near 10 GB of the 12: the alarm is set at 40M, 1.48x today's busiest
#: and 25% under the largest slice measured.
SEQ_SLICE_MEASURED_ROWS = 40_000_000


def _seq_holes(conn, hours: float, now: datetime, stats: dict | None = None) -> list[tuple]:
    """(missing, t0, t1) for every seq hole in the window, all sids, walked
    in SEQ_SLICE_HOURS slices with a per-sid carry (see above)."""
    lo = now - timedelta(hours=int(hours))
    holes: list[tuple] = []
    carry: dict[int, tuple[int, datetime]] = {}
    while lo < now:
        hi = lo + timedelta(hours=SEQ_SLICE_HOURS)
        if hi >= now:
            # The whole-window form had no upper bound: rows the daemon
            # flushes while QA runs belong to the window too.
            hi = datetime.max
        rows = [(sid, seq, ts) for sid, (seq, ts) in carry.items()]
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE carry (sid BIGINT, seq BIGINT, recv_ts TIMESTAMP)"
        )
        if rows:
            conn.executemany("INSERT INTO carry VALUES (?, ?, ?)", rows)
        _note_busiest(stats, conn, "sid IS NOT NULL AND seq IS NOT NULL", lo, hi)
        holes += conn.execute(_SEQ_HOLES_SLICE, [lo, hi]).fetchall()
        # The carry is the slice's LAST row per sid and the FIRST sighting of
        # its seq in the trailing run of that seq -- uniq's min(recv_ts) for
        # it. "Trailing" matters: the same seq number recurs in an earlier run
        # after a reset, and a slice-wide min would date the next hole to it.
        for sid, seq, ts, only_seq in conn.execute(
            """
            WITH s AS (
              SELECT sid, seq, recv_ts FROM book_events
              WHERE recv_ts > ? AND recv_ts <= ? AND sid IS NOT NULL AND seq IS NOT NULL
            ), last AS (
              SELECT sid, arg_max(seq, (recv_ts, seq)) AS seq FROM s GROUP BY sid
            ), other AS (
              SELECT s.sid, max(s.recv_ts) AS t FROM s JOIN last USING (sid)
              WHERE s.seq <> last.seq GROUP BY s.sid
            )
            SELECT last.sid, last.seq, min(s.recv_ts), any_value(other.t IS NULL)
            FROM last JOIN s ON s.sid = last.sid AND s.seq = last.seq
            LEFT JOIN other ON other.sid = last.sid
            WHERE other.t IS NULL OR s.recv_ts > other.t
            GROUP BY last.sid, last.seq
            """,
            [lo, hi],
        ).fetchall():
            prev = carry.get(sid)
            if only_seq and prev is not None and prev[0] == seq:
                ts = prev[1]  # the trailing run of this seq began in an earlier slice
            carry[sid] = (seq, ts)
        lo = hi
    conn.execute("DROP TABLE IF EXISTS carry")
    return holes


def slice_walk_check(walks: list[tuple[str, float, dict, int]]) -> None:
    """Each sliced walk's busiest slice against the rows its width was
    measured at. A slice is bounded in TIME, so its rows follow the venue's
    traffic and the stream's coverage; the 2 h seq slice was sized as "~24M
    rows", carried 80-95M on a Saturday evening, and the first reading of
    that was the kernel's (2026-11-15 10:03Z, mistakes #199) -- which also
    cost every check after it. This fails the day a slice passes what was
    MEASURED, while the run can still say so."""
    parts, past = [], []
    for name, width_h, stats, measured in walks:
        if "rows" not in stats:
            parts.append(f"{name}: no slice walked")
            continue
        over = stats["rows"] > measured
        parts.append(
            f"{name} busiest {width_h:g} h slice {stats['rows'] / 1e6:.2f}M rows"
            f" from {stats['lo']:%m-%d %H:%MZ} (measured to {measured / 1e6:g}M)"
        )
        if over:
            past.append(name)
    check(
        "slice walks inside their measured input",
        not past,
        "; ".join(parts)
        + (
            f" -- {', '.join(past)} PAST the measured input: re-measure the anon peak at this"
            " width against the unit's cap, or narrow the slice, before the kernel reads it"
            if past
            else ""
        ),
    )


def _stream_checks(conn, hours: float, now: datetime) -> None:
    age = conn.execute("SELECT epoch(? - max(recv_ts)) FROM stream_trades", [now]).fetchone()[0]
    check(
        "stream fresh (trades < 5 min old)",
        age is not None and age < 300,
        f"age {age:.0f}s" if age is not None else "no trades",
    )

    bad = conn.execute(
        "SELECT count(*) FROM stream_trades WHERE recv_ts > ? - INTERVAL 1 HOUR *"
        " CAST(? AS INTEGER) AND (price <= 0 OR price >= 1 OR qty <= 0)",
        [now, int(hours)],
    ).fetchone()[0]
    check("trade price/qty domains", bad == 0, f"{bad} bad rows in window")

    # Seq continuity. seq is CONNECTION-scoped and restarts at 1 on every
    # reconnect, while Kalshi hands out the same sid (1) to the first
    # subscription of each new connection — so grouping by sid alone welds
    # every connection in the window into one min..max range and reports the
    # interleaving as holes (measured 2026-07-29: 8 reconnects in a 26h
    # window, a garbage count that swung 0 <-> 1.4M on where the window cut).
    # Segment into connection runs first: ordered by time, a seq that goes
    # BACKWARDS starts a new run. Holes are then measured strictly inside a
    # run. A hole is then excused only by a gap row overlapping THE HOLE's own
    # interval — not the run's. Run-scoped excusal (2026-07-29 → 07-30) was
    # still vacuous: every completed run ends in a logged reconnect, whose gap
    # row touches the run's endpoint and so excused every hole in it however
    # far away (measured: 22 holes at 17:55 excused by a 21:29 reconnect). Only
    # the currently-OPEN run, which has no terminating gap yet, could ever
    # fail — which is exactly the false alarm the 07-30 07:00 run emitted and
    # that self-cleared an hour later. Gap rows are also scoped to the channel
    # that owns these runs: a polymarket or kalshi-trades reconnect says
    # nothing about the kalshi books connection.
    seq_slice: dict = {}
    holes = _seq_holes(conn, hours, now, seq_slice)
    gap_spans = conn.execute(
        "SELECT started_at, ended_at FROM stream_gaps WHERE ended_at > ?"
        " - INTERVAL 1 HOUR * CAST(? AS INTEGER)"
        " AND ((venue = 'kalshi' AND channel = 'books') OR venue = '*')",
        [now, int(hours)],
    ).fetchall()
    unexcused = [
        (m, t0, t1) for m, t0, t1 in holes if not any(g0 <= t1 and g1 >= t0 for g0, g1 in gap_spans)
    ]
    check(
        "book seq contiguous or gap-marked",
        not unexcused,
        f"{sum(m for m, _, _ in holes)} missing seq in {len(holes)} hole events, "
        f"{len(gap_spans)} own-channel gap rows, "
        f"{len(unexcused)} unexcused ({sum(m for m, _, _ in unexcused)} seq)",
    )

    # Void-frame attribution. The seq check above is now BLIND to a Kalshi
    # schema change by construction: a frame type this parser does not
    # recognise archives no book level, and since 2026-07-30 it writes a
    # kind='void' row that CLOSES the seq hole it would otherwise leave. So
    # the very event the seq check used to catch (an unrecognised frame
    # thinning book capture) now reads green there. Nothing read the void
    # rows until this check, which is why that fix silently traded a
    # detectable failure for an invisible one. Alarm on any void frame type
    # outside the known-benign set: an empty-ladder orderbook_snapshot
    # (markets with no resting book — measured 2026-07-30, the only mid-run
    # producer) plus the sequenced control acks. Legacy void rows carry ''
    # in `side` (written before the frame type was recorded) and are
    # unattributable, so they are counted but cannot trip the check; they
    # roll out of the window on their own.
    voids = conn.execute(
        "SELECT venue, side, count(*) FROM book_events"
        " WHERE kind = 'void'"
        " AND recv_ts > ? - INTERVAL 1 HOUR * CAST(? AS INTEGER)"
        " GROUP BY venue, side ORDER BY 3 DESC",
        [now, int(hours)],
    ).fetchall()
    # `unsubscribed` is a control ack too, and the SERVER sends it: streamd
    # never unsubscribes. The only one on record (09-17 07:34Z, books) fell in
    # Kalshi's Thursday 07-09Z maintenance, whose dead-air storm every Thursday
    # since 08-13 shows. The capture it costs is already the channel's
    # dead-air gap row; this check exists to catch a DATA frame nobody parses.
    #
    # The benign set is PER VENUE and the two are not alike. Scoping this
    # query to kalshi was itself a hole: polymarket gained void rows only
    # with #82, and a check that cannot see them leaves the venue in the
    # exact state kalshi was in before 2026-07-30. For polymarket only an
    # empty-ladder `book` is benign (a real state: no resting orders).
    # `price_change` is deliberately NOT benign -- a delta frame that
    # archives no level is what a renamed wire key looks like, and that is
    # the failure this check exists to make loud. `tick_size_change` carries
    # no book level by design.
    BENIGN = {
        "kalshi": {
            "orderbook_snapshot",
            "subscribed",
            "unsubscribed",
            "ok",
            "error",
            "heartbeat",
            "pong",
        },
        "polymarket": {"book", "tick_size_change"},
    }
    unknown = [(v, t, n) for v, t, n in voids if t and t not in BENIGN.get(v, set())]
    legacy = sum(n for _, t, n in voids if not t)
    check(
        "void frames are known types",
        not unknown,
        f"{sum(n for _, _, n in voids)} void frames"
        + (f" ({legacy} legacy unattributed)" if legacy else "")
        + (
            "; UNKNOWN " + ", ".join(f"{v}/{t}x{n}" for v, t, n in unknown)
            if unknown
            else "; all known"
        ),
    )

    # Capture-gap budget. The seq check above and the reconstruction below
    # both treat a gap row as an EXCUSE; this is the only reader of how much
    # is being excused. See CAPTURE_GAP_BUDGET_MIN.
    load = _capture_gap_minutes(conn, now, hours)
    over = {c: m for c, (m, _, _) in load.items() if m > CAPTURE_GAP_BUDGET_MIN}
    check(
        CAPTURE_GAP_CHECK,
        not over,
        "; ".join(
            f"{c} {m:.1f} min budgeted (+{mt:.1f} maintenance, {dn:.1f} daemon downtime)"
            + (books_shard_clause(_books_shard_split(conn, now, hours)) if c == "books" else "")
            for c, (m, mt, dn) in sorted(load.items())
        )
        + f"; budget {CAPTURE_GAP_BUDGET_MIN:.0f} min/{hours:.0f}h"
        + ("; OVER " + ", ".join(sorted(over)) if over else ""),
    )

    # Reconstruct each Kalshi book from its time-latest snapshot image
    # (an image is one WS frame, so its rows share recv_ts) plus the
    # signed deltas received after it. seq is NOT usable as an ordering
    # key here: it is subscription-scoped and resets on every reconnect.
    # Pairs whose delta window a coverage gap intersects are skipped —
    # the book is legitimately unknown until the next snapshot re-seeds.
    # (Polymarket deltas carry absolute sizes, never negative; excluded.)
    #
    # BOUNDED SINCE 2026-10-23 (coverage expansion, ~290M kalshi book
    # rows/day). This read the WHOLE table every day -- linear in archive
    # age, ~1.4B rows on the day it changed and heading for tens of billions.
    # A market's verdict can only change if it has a row the last run did
    # not see, so the check now covers the markets with any row in the QA
    # window, reconstructed from rows since NEG_LOOKBACK_DAYS ago: Kalshi's
    # weekly Thursday closure reconnects every connection, so every live book
    # re-snapshots at least weekly. A market whose newest image is older
    # than that has no snapshot in range and is skipped, exactly as a market
    # with no snapshot at all always was. Pass/fail and the detail line are
    # unchanged.
    active = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT market_id FROM book_events WHERE venue='kalshi'"
            " AND recv_ts > ? - INTERVAL 1 HOUR * CAST(? AS INTEGER)",
            [now, int(hours)],
        ).fetchall()
    ]
    neg = conn.execute(
        """
        WITH recent AS NOT MATERIALIZED (
          SELECT market_id, recv_ts, kind, side, price, qty FROM book_events
          WHERE venue='kalshi' AND recv_ts > ? - INTERVAL 1 DAY * CAST(? AS INTEGER)
            AND list_contains(?, market_id)
        ), pair AS (
          -- One snapshot frame carries BOTH sides, so the baseline is
          -- keyed per market: a side legitimately empty in the newest
          -- image must not stay anchored to an older image's rows.
          SELECT market_id,
                 max(recv_ts) FILTER (kind='snap') AS snap_ts,
                 max(recv_ts) AS last_ts
          FROM recent GROUP BY market_id
        ), eligible AS (
          SELECT market_id, snap_ts FROM pair
          WHERE snap_ts IS NOT NULL
            AND NOT EXISTS (
              SELECT 1 FROM stream_gaps g
              WHERE g.venue IN ('kalshi', '*') AND g.channel IN ('books', '*')
                AND g.started_at > pair.snap_ts AND g.started_at <= pair.last_ts)
        ), levels AS (
          SELECT e.market_id, e.side, e.price,
                 sum(CASE WHEN e.kind='snap' AND e.recv_ts = el.snap_ts THEN e.qty
                          WHEN e.kind='delta' AND e.recv_ts > el.snap_ts THEN e.qty
                          ELSE 0 END) AS qty
          FROM recent e
          JOIN eligible el ON el.market_id = e.market_id
          GROUP BY e.market_id, e.side, e.price
        )
        -- Kalshi quotes qty as two-decimal fixed point (`count_fp`/`delta_fp`),
        -- stored as DOUBLE: thousands of deltas on one level sum to +/-1e-9 of
        -- round-off, which is not an overdraw. A real one is at least -0.01.
        -- 2026-10-24: 7 levels at -1.0e-9..-3.3e-9 with 1,108-6,791 deltas each.
        SELECT count(*) FROM levels WHERE round(qty, 2) < 0
        """,
        [now, NEG_LOOKBACK_DAYS, active],
    ).fetchone()[0]
    check("reconstructed book levels non-negative", neg == 0, f"{neg} negative levels")

    # Polymarket delta replay against the venue's own next snapshot. The check
    # above is signed-delta arithmetic and says nothing here (poly sizes are
    # absolute and never negative, so it excludes the venue by construction) --
    # which left polymarket with NO reconstruction check at all, the third
    # silencer of mistakes #82 repeating one line down from where it was fixed.
    # Replay is "last write wins per (side, price)": seed from the snapshot
    # frame at `a`, apply every delta strictly inside (a, b), compare the
    # non-empty levels to the snapshot frame at `b`. Intervals a coverage gap
    # touches are skipped for the same reason the kalshi query skips them --
    # the deltas that would close the book were never received. Intervals
    # carrying no delta are skipped too: they assert only that a snapshot
    # equals itself, and counting them would let a dead delta feed hold the
    # agreement ratio at 1.0. See POLY_REPLAY_MIN_AGREE.
    poly_slice: dict = {}
    levels, agree, ivals, bad_ivals, poly_deltas, pairs = _poly_replay(conn, now, hours, poly_slice)
    frac = agree / levels if levels else 0.0
    check(
        "poly deltas replay to the next snapshot",
        (frac >= POLY_REPLAY_MIN_AGREE) if ivals else (poly_deltas == 0 or pairs > 0),
        f"{ivals}/{pairs} gap-free intervals ({bad_ivals} inexact), {levels} levels,"
        f" {frac:.5f} agree, floor {POLY_REPLAY_MIN_AGREE}"
        + (
            f"; {poly_deltas} deltas, "
            + ("every interval gap-excused" if pairs else "NO snapshot pair to replay into")
            if not ivals
            else ""
        ),
    )
    slice_walk_check(
        [
            ("seq", SEQ_SLICE_HOURS, seq_slice, SEQ_SLICE_MEASURED_ROWS),
            ("poly replay", POLY_SLICE_HOURS, poly_slice, POLY_SLICE_MEASURED_ROWS),
        ]
    )

    # `recv_ts - src_ts` is NOT latency: it is (box clock offset + transport
    # latency), and the offset dominates by two orders of magnitude. Measured
    # 2026-08-23 over 12.6M kalshi trades in 24h, p01 25.55s / p50 25.71s /
    # p99 25.89s — the WHOLE distribution is a 0.34s band sitting at +25.7s.
    # The old single check `-2 < p99 < 25` therefore watched the clock, not
    # the stream, and went permanently red when the offset drifted past its
    # own ceiling. A threshold cannot absorb an unbounded drift (mistakes
    # #25-27), so the two quantities are separated and each gets the bound
    # its own failure mode earns.
    lat = conn.execute(
        "SELECT quantile_cont(epoch(recv_ts - src_ts), 0.50),"
        "       quantile_cont(epoch(recv_ts - src_ts), 0.99)"
        " FROM stream_trades"
        " WHERE src_ts IS NOT NULL AND recv_ts > ? - INTERVAL 1 HOUR * CAST(? AS INTEGER)",
        [now, int(hours)],
    ).fetchone()
    p50, p99 = lat if lat else (None, None)

    # (a) Transport latency, offset-invariant: a constant clock error cancels
    # in a difference of two quantiles of the same window, so this is the only
    # part that actually watches the stream (backpressure, reconnect storms).
    # Measured 0.03-0.18s; 5s is ~30x the observed spread.
    disp = None if p50 is None or p99 is None else p99 - p50
    check(
        "trade latency dispersion sane",
        disp is not None and disp < 5.0,
        f"p99-p50 {disp if disp is None else round(disp, 3)}s"
        + ("" if p99 is None else f" (p99 {round(p99, 2)}s raw)"),
    )

    # (b) The offset itself, named for what it is. The bound is ASYMMETRIC
    # because the two directions cost different things. A FAST box clock is
    # conservative: `sim._maker_check_and_expire` drops any snapshot with
    # `snap.ts >= close_time`, so a fast clock only discards data near the
    # close — and it currently discards none, measured 2026-08-23 over 7 days
    # of kalshi snapshots: ZERO of 1,141,594 pre-close snapshots land in the
    # final 26s, and only 1,061 in the final 5 min. That is the cost of the
    # present +25.7s offset to the sim: zero. A SLOW clock is the dangerous
    # side — it stamps post-close snapshots as pre-close and feeds the sim
    # genuine lookahead — hence the tight floor. The ceiling is NOT set by the
    # sim's discard cost: the fast side also breaks kalshi WS auth, measured
    # between 29.9s and 41.3s (see CLOCK_OFFSET_CEIL_S).
    check(
        "box clock offset within tolerance",
        p50 is not None and CLOCK_OFFSET_FLOOR_S < p50 < CLOCK_OFFSET_CEIL_S,
        f"median recv-src {p50 if p50 is None else round(p50, 2)}s"
        f" (box clock vs venue; band {CLOCK_OFFSET_FLOOR_S:g}..{CLOCK_OFFSET_CEIL_S:g}s,"
        " kalshi auth fails somewhere in 29.9..41.3s)",
    )


# ---------------------------------------------------------------------------
# The shadow-vs-replay calibration haircut, given a consumer.
#
# `simulator.divergence` is the report that decides whether Tier-3 shadow and
# Tier-2 replay are still ONE semantics -- the number every backtest verdict
# rests on. Until 2026-09-10 it was written to a JSON file that NOTHING read.
# Mistake #46 is what that costs: the report defaulted to a run that had ended
# three weeks earlier, was launched, printed its subject on line one, and the
# line scrolled past unread. Fixing the default fixed the SELECT; it did not
# give the measurement a reader, and an unread measurement is not one.
#
# This is the reader. It cannot re-run the report (30 min, 4G peak on the
# 08-29 run -- `hyxlab-divergence.timer` runs it daily), so it asserts the
# only two things a reader can: that the newest measurable run HAS been
# measured, and that what the measurement says is still inside the bounds the
# equivalence claim needs.
#
# It cannot pin itself to an unrepairable past, which is the property that
# distinguishes it from the checks retired as mistakes #29 and #45. Its
# subject is `latest_complete_run`, which always advances to the NEWEST
# finished run: a run that becomes permanently unmeasurable (its stream window
# aged out of the archive) stops being the subject the moment the shadow
# daemon restarts, so the check goes green on the next run rather than staying
# red on the lost one.

#: Hours a finished shadow run may go unmeasured. `hyxlab-divergence.timer` is
#: daily, so consecutive attempts sit 24h apart and one missed slot is 48h; 36h
#: trips on a single miss with 12h of slack, the same arithmetic (and the same
#: number) as QA_RUN_GAP_BUDGET_H and the sweep's 36h tolerance. The clock
#: starts when the run became MEASURABLE -- the successor's start -- not when
#: it last wrote, so a daemon that stays down owes nothing.
DIVERGENCE_GAP_BUDGET_H = 36.0

#: Floor on the exact-tier fill match rate, both directions. MEASURED against
#: the whole post-matcher-v2 record (07-13 onward): 0.9982, 0.9984, 0.9927,
#: 0.9992 and eight runs at 1.0 exactly. The worst benign shortfall is 0.0073,
#: so a 0.01 budget carries ~1.4x headroom over the worst window the machinery
#: has actually produced -- and the failure it exists to catch is not a nudge
#: past that, it is the pre-fix 2026-07-09 regime at 0.6943/0.9337, which this
#: clears by 45x. A rate in [0, 1] is not a monotone series, so a constant is
#: the bound this failure mode earns (the #29 test).
DIVERGENCE_MATCH_FLOOR = 0.99

#: Ceiling on mean |price delta| over MATCHED fills, in dollars. Kalshi prices
#: in whole cents, so this is 0.1% of fills disagreeing by a full tick -- a
#: systematic fill-model mispricing, not a stray. Observed maximum over the
#: entire record, broken era included, is 7e-6: 140x under. Deliberately the
#: coarse arm; the match rate above carries the sensitivity, because a fill the
#: replay never produced has no price delta to contribute at all.
DIVERGENCE_PRICE_DELTA_MAX = 1e-3

DIVERGENCE_FRESH_CHECK = "shadow-vs-replay divergence measured on the newest complete run"


def _divergence_report(run_id: str, reports: Path) -> dict | None:
    """`run_id`'s report, or None. Unparseable reads as absent, so the day a
    truncated write lands is a "not measured" (repairable by re-running) and
    not a crash inside QA."""
    path = reports / f"{run_id}.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def qa_divergence(
    now: datetime | None = None, path: str = SHADOW, reports: Path = DIVERGENCE_REPORTS
) -> None:
    now = now or datetime.now(UTC).replace(tzinfo=None)
    # The `with` is exactly the two queries this section asks of the shadow
    # daemon's own ledger -- the close was already hand-written here, and
    # `_held_ro` makes the seconds it bounds readable rather than implicit.
    with _held_ro(path) as conn:
        if not _reachable(conn, "shadow ledger reachable", "divergence", now):
            return

        run_id = latest_complete_run(conn)
        if run_id is None:
            # One live run, or none. Nothing is measurable yet, and a free
            # pass here is how the section would read green on an empty
            # ledger forever (mistakes #28) -- say so instead of banking it.
            print(
                "WATCH "
                + DIVERGENCE_FRESH_CHECK
                + " — no finished shadow run with fills to measure",
                flush=True,
            )
            return
        completed = run_completed_at(conn, run_id)

    report = _divergence_report(run_id, reports)
    if report is None:
        have = sorted(p.stem for p in reports.glob("*.json")) if reports.is_dir() else []
        # run_ids are UTC stamps, so lexical order IS chronological.
        newest = have[-1] if have else "none"
        age_h = (now - completed).total_seconds() / 3600.0 if completed else 0.0
        check(
            DIVERGENCE_FRESH_CHECK,
            age_h <= DIVERGENCE_GAP_BUDGET_H,
            f"run {run_id} finished {age_h:.1f}h ago, unmeasured (budget"
            f" {DIVERGENCE_GAP_BUDGET_H:.0f}h); newest report on file is {newest}."
            " Repair: `python -m simulator.divergence` (~30 min), or read why"
            " hyxlab-divergence.service last failed",
        )
        _record_ok("divergence", now)
        return

    check(
        DIVERGENCE_FRESH_CHECK,
        True,
        f"run {run_id} measured {report.get('generated_at')}",
    )

    rates = [report.get("match_rate_vs_shadow"), report.get("match_rate_vs_replay")]
    check(
        "shadow-vs-replay fill match rate",
        all(r is not None and r >= DIVERGENCE_MATCH_FLOOR for r in rates),
        f"{rates[0]} vs shadow, {rates[1]} vs replay (floor {DIVERGENCE_MATCH_FLOOR}),"
        f" unexplained {report.get('unmatched_shadow_by_cause', {}).get('unexplained')}"
        f"/{report.get('unmatched_replay_by_cause', {}).get('unexplained')}"
        f" of {report.get('shadow_fills')}/{report.get('replay_fills')} fills",
    )
    delta = report.get("price_delta_abs_mean")
    check(
        "shadow-vs-replay fill price agreement",
        delta is not None and abs(delta) <= DIVERGENCE_PRICE_DELTA_MAX,
        f"mean |price delta| {delta} (max {DIVERGENCE_PRICE_DELTA_MAX:g})",
    )
    _record_ok("divergence", now)


# ---------------------------------------------------------------------------
# Disk headroom. The predecessor was `stream disk under 20 GB` — a CONSTANT
# ceiling on a monotonically increasing quantity, which is mistake #29's exact
# defect sitting three lines below the comment that named it. It crossed on
# 2026-09-09 at 20.31 GB and could never go green again, and a check that can
# only be red is not a signal: it masked the breadth failure that cleared in
# the same run, because the digest says `hyxlab-qa FAILED` either way.
#
# It was also watching the wrong 8% of the thing it was named for. The stream
# file is 20.3 GB of a 262 GB `data/`, because `collector.backup` keeps a
# SEVEN-slot rotation of every archive on the same filesystem: each byte the
# tape gains is eventually paid for eight times. Measured from the rotation's
# own slots, 2026-09-02 → 09-08: stream +353 MB/day, hyxlab +249 MB/day,
# shadow +0.2 MB/day — ~0.6 GB/day live, ~4.8 GB/day of disk. Against 1.216 TB
# free that is ~250 days, so 20 GB was never the number and free space was
# never in question.
#
# And it was INSIDE `qa_stream`, which returns early when the stream archive
# is unreachable — so the disk signal vanished exactly when the box was in
# trouble. This section touches no database on purpose.
BACKUP_DIR = "data/backups"
# `collector.backup` names each slot `<stem>.<%a>.duckdb`, so the rotation is
# exactly one week deep. Read off that format, not chosen here.
ROTATION_SLOTS = 7
HEADROOM_MIN_DAYS = 90.0
#: The filesystem's own free-space reading, one line per QA run. The rotation
#: rate below is a MODEL of one tenant's files -- x8 for slots that are btrfs
#: reflinks and cost nothing like a full copy, blind to `data/raw_frames`, to
#: the backups' real churn and to every other tenant of the disk, and a 6-day
#: slot average that dilutes a step in the burn (the 2026-10-23 coverage
#: expansion took the stream archive from 0.8 to ~12 GB/day; the model read
#: 2.24 GB/day live the next morning). This series is the measurement, and
#: once it holds a sample a day old it is the burn. It describes the SHARED
#: filesystem, not this checkout, so unlike `STATE` it is rooted through
#: `shared_reports` (`tests/test_shared_reports.py`).
DISK_SERIES = shared_reports("qa") / "disk_free.jsonl"
#: Oldest sample a rate is taken against. Older ones describe a disk that no
#: longer exists (retention plateaus, deletions, a tenant that moved).
DISK_SERIES_WINDOW_D = 14.0
#: Where `collector.streamd --raw-frames` keeps the wire (its default); day
#: directories pruned past `RAW_RETAIN_DAYS`, so a PLATEAU once the window is
#: full and a day's frames of growth per day until then. Measured 2026-10-25:
#: 13-17 GB/day, 3 of 14 days held -- the model's largest term and, until
#: this pass, absent from it (mistakes #139). The window is FULL at
#: `held_day_dirs(RAW_RETAIN_DAYS)` = 15 directories, not 14: the prune's
#: cutoff is exclusive, so the running day stands beside 14 closed ones
#: (read 2026-11-05 with 14 held and the model saying plateau, one day's
#: ~15 GB before the first production prune on 11-07).
RAW_FRAMES_DIR = "data/raw_frames"
#: How long the slot-sharing measurement may take before the model falls back
#: to full copies. Measured 2026-10-25 on 14 slots / 534 GB nominal: seconds.
SLOT_DU_TIMEOUT_S = 120.0


def _slot_exclusive_bytes(backup_dir: Path) -> tuple[int, int] | None:
    """`(exclusive, nominal)` bytes of everything under `backup_dir` as the
    filesystem actually holds it, or None when that cannot be measured.

    `collector.backup` copies through `os.copy_file_range`, which on btrfs
    REFLINKS: a slot shares every extent the live file has not rewritten
    since, and costs the disk only its exclusive ones. MEASURED 2026-10-25
    (`btrfs filesystem du -s --raw data/backups`): 534.5 GB nominal across 14
    slots, 3.03 GB exclusive -- 0.57%. Seven full copies would have been
    x8 on every live byte; the real rotation is ~x1.006. Only the filesystem
    can say which, because `stat` reports a reflinked file at full size, so
    this asks it and admits when it cannot (no btrfs tool, a foreign
    filesystem, a timeout): an unmeasured sharing is reported as full copies,
    the pessimistic side, never as free.
    """
    try:
        res = subprocess.run(
            ["btrfs", "filesystem", "du", "-s", "--raw", str(backup_dir)],
            capture_output=True,
            text=True,
            timeout=SLOT_DU_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    rows = [ln.split() for ln in res.stdout.splitlines() if ln.strip()]
    # Header `Total Exclusive Set shared Filename`, then the summary row.
    if len(rows) < 2:
        return None
    try:
        nominal, exclusive = int(rows[-1][0]), int(rows[-1][1])
    except (ValueError, IndexError):
        return None
    if nominal <= 0 or exclusive < 0 or exclusive > nominal:
        return None
    return exclusive, nominal


def _raw_frames_linked(day_dir: Path) -> int:
    """Files under `day_dir` with a second hard link (`st_nlink > 1`). The
    prune UNLINKS; a byte the lake has linked stays on the disk."""
    n = 0
    for f in day_dir.iterdir():
        try:
            if f.is_file() and f.stat().st_nlink > 1:
                n += 1
        except OSError:
            continue
    return n


def _raw_frames_growth(
    raw_dir: Path, retain_days: int, now: datetime | None = None
) -> tuple[float, int, int]:
    """Bytes/day `raw_dir` is still ADDING, the number of day directories it
    holds, and how many files of the OLDEST held day are hard-linked
    elsewhere. Zero once `retain_days` are held (the prune makes it a
    plateau) -- UNLESS the day the prune drops next is hard-linked, when the
    unlink frees nothing and the newest complete day's bytes stay the rate.
    MEASURED 2026-11-06 20:30Z: every file of `raw_frames/2026-10-23` (48 of
    48) has `st_nlink` 2 -- the sibling's lake links each raw file into its
    archive -- so the 11-07 first prune drops 6 GB of links and 0 B of disk,
    while the model printed `0.00 raw_frames (15 of 15 day dirs held,
    plateau)` against a ~17 GB/day writer (mistakes #164). Until the window
    is full the rate is the largest of the newest `RAW_RATE_DAYS` COMPLETE
    days as written (a short day is an outage, mistakes #239), or the running
    day's as a floor when no day has closed yet -- a partial day
    understates, and the label says so through the held count."""
    if not raw_dir.is_dir():
        return 0.0, 0, 0
    days = sorted(p for p in raw_dir.iterdir() if p.is_dir())
    if not days:
        return 0.0, 0, 0
    held = len(days)
    linked = _raw_frames_linked(days[0])
    if held >= (raw_held_day_dirs(retain_days) or 0) and not linked:
        return 0.0, held, 0
    rated = _raw_rate_days(raw_dir, now)
    return float(max(size for _, size in rated)), held, linked


#: The raw-frame term of the burn model is the LARGEST of this many newest
#: complete days, not the newest one. A day's bytes can only be LOWERED by
#: the writer being down or yielding the disk (`rawframes.DISK_YIELD_BYTES`),
#: and both happen exactly when the disk is tight: the 2026-11-24 run rated
#: raw frames at 1.54 GB/day off 11-23 (21 h of host outage and yield) against
#: a ~14 GB/day writer and printed `4 d to full` 1.3 d from it (mistakes
#: #239). The price is a real step DOWN in traffic read this many days late,
#: which is the conservative side of a headroom check.
RAW_RATE_DAYS = 3


def _raw_day_written(day: Path, sizes: dict) -> int:
    """Bytes of `day` AS THE WRITER LEFT IT: the sibling's recompressor
    rewrites closed files in place at about half the bytes (mistakes #188),
    and a day caught mid-rewrite would otherwise read anywhere between the
    two. As written is the conservative side; what a day costs at rest is
    `_raw_frames_at_rest`, printed beside it."""
    size = 0
    for f in day.iterdir():
        try:
            if f.is_file():
                m = rawsizes.RAW_FILE_RE.match(f.name)
                key = (day.name, m.group(1), m.group(2)) if m else None
                if key in sizes and rawsizes.is_rewritten(f):
                    size += sizes[key]
                else:
                    size += f.stat().st_size
        except OSError:
            continue
    return size


def _raw_rate_days(raw_dir: Path, now: datetime | None = None) -> list[tuple[str, int]]:
    """`(day, bytes as written)` for the newest `RAW_RATE_DAYS` complete day
    directories, NEWEST FIRST -- or the running day alone, as a floor, when
    no day has closed yet. Empty when there is no day directory."""
    if not raw_dir.is_dir():
        return []
    days = sorted(p for p in raw_dir.iterdir() if p.is_dir())
    if not days:
        return []
    today = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    complete = [p for p in days if p.name < today]
    picked = complete[-RAW_RATE_DAYS:] if complete else days[-1:]
    sizes = rawsizes.load()
    return [(p.name, _raw_day_written(p, sizes)) for p in reversed(picked)]


def _raw_short_day_note(rated: list[tuple[str, int]]) -> str:
    """Says so when the rate is NOT the newest complete day's: which day was
    short, by how much, and which day's bytes stand in for it. Empty when the
    newest day is the largest -- the ordinary line stays the ordinary line."""
    if len(rated) < 2:
        return ""
    newest_day, newest = rated[0]
    used_day, used = max(rated, key=lambda r: r[1])
    if used_day == newest_day:
        return ""
    return (
        f"; the newest complete day {newest_day[5:]} wrote {newest / 1e9:.2f} GB, the rate is"
        f" {used_day[5:]}'s -- the largest of the newest {len(rated)}, since a short day is"
        " the writer down or yielding the disk, not the wire"
    )


def _raw_frames_at_rest(raw_dir: Path) -> tuple[float, int] | None:
    """(bytes at rest / bytes as written, files) over every held raw frame
    file that has been rewritten in place AND has a ledgered as-written size;
    None when there is no such file. Measured, never assumed: the ratio is
    the sibling job's, and it moves with the channel mix."""
    sizes = rawsizes.load()
    if not sizes or not raw_dir.is_dir():
        return None
    at_rest = written = n = 0
    for d in raw_dir.iterdir():
        if not d.is_dir():
            continue
        for f in d.iterdir():
            m = rawsizes.RAW_FILE_RE.match(f.name)
            key = (d.name, m.group(1), m.group(2)) if m else None
            if key not in sizes or not rawsizes.is_rewritten(f):
                continue
            try:
                at_rest += f.stat().st_size
            except OSError:
                continue
            written += sizes[key]
            n += 1
    if not written:
        return None
    return at_rest / written, n


def _record_free(series: Path, now: datetime, free: int) -> None:
    """Append today's sample. Never raises: this runs INSIDE the disk check,
    ahead of its verdict, and a full disk refuses the append -- rehearsed
    2026-11-17 on a full tmpfs, `OSError 28` here took the run down before
    the headroom line, the eleven sections after it and the run record
    (mistakes #207). The check must outlive the condition it reports."""
    try:
        series.parent.mkdir(parents=True, exist_ok=True)
        with series.open("a") as fh:
            fh.write(json.dumps({"ts": now.isoformat(), "free": int(free)}) + "\n")
    except OSError as exc:
        print(
            f"[qa] WARNING free-space series unwritable ({type(exc).__name__}: {exc});"
            " today's sample is lost, the verdict below stands",
            flush=True,
        )


#: A sample-to-sample RISE in free space larger than this share of the
#: earlier sample resets the series: everything older describes a disk that no
#: longer exists. The burn is the WORST rate over the window, so without the
#: reset a deletion inside the window is netted into every older sample's rate
#: and the check prints the optimistic number for as long as the window is
#: (measured 2026-11-05: the user freed 339 GB at 14:25Z, 241 -> 572 GB; the
#: 11-06 run would have read ~30 GB/day over 12 d against a ~70 GB/day burn
#: on both sides of the step). The 11-02 -> 11-03 kubelet image GC (+24 GB,
#: +6.7%) is noise under this, and the next day's rate read the same either way.
DISK_RISE_RESET_FRAC = 0.10
#: Two samples a day apart by the clock are a few seconds either side of 1.0 d
#: by the run's own start time, and `age < 1.0` dropped the youngest one on
#: the early side (the 11-03 line read its live pace "over 2.0d" with a day-old
#: sample present). A day old is a day old to within the timer's jitter.
SAMPLE_DAY_SLACK_D = 300.0 / 86400.0


def _fs_samples(
    series: Path, now: datetime, free: int, window_d: float = DISK_SERIES_WINDOW_D
) -> list[tuple[float, int]]:
    """`(age_days, free)` for every sample inside the window, oldest first,
    truncated to the samples at or after the youngest reset rise
    (`DISK_RISE_RESET_FRAC`). The live reading `free` is the series' youngest
    point for the reset -- it is recorded only AFTER the rate is taken, so a
    rise since the last sample is otherwise invisible on the very day it
    matters. Empty when the series does not exist."""
    rows = _fs_rows(series, now, window_d)
    reset = _fs_reset_index(rows + [(0.0, free)])
    return rows[reset:]


def _fs_rows(series: Path, now: datetime, window_d: float) -> list[tuple[float, int]]:
    """Every parseable `(age_days, free)` inside the window, oldest first."""
    rows: list[tuple[float, int]] = []
    if not series.exists():
        return rows
    for line in series.read_text().splitlines():
        try:
            rec = json.loads(line)
            ts = datetime.fromisoformat(rec["ts"])
            then_free = int(rec["free"])
        except (ValueError, KeyError, TypeError):
            continue
        age = (now - ts).total_seconds() / 86400.0
        if age <= 0 or age > window_d:
            continue
        rows.append((age, then_free))
    rows.sort(key=lambda r: -r[0])
    return rows


def _fs_reset_index(rows: list[tuple[float, int]]) -> int:
    """Index of the first sample AFTER the youngest reset rise, 0 if none."""
    idx = 0
    for i in range(1, len(rows)):
        prev, cur = rows[i - 1][1], rows[i][1]
        if prev > 0 and cur - prev > DISK_RISE_RESET_FRAC * prev:
            idx = i
    return idx


def _fs_reset(
    series: Path, now: datetime, free: int, window_d: float = DISK_SERIES_WINDOW_D
) -> tuple[int, float] | None:
    """`(rise_bytes, age_days)` of the youngest reset rise inside the window --
    the age is the first post-rise point's, 0.0 when that is the live reading
    `free` -- or None when there is none."""
    rows = _fs_rows(series, now, window_d) + [(0.0, free)]
    i = _fs_reset_index(rows)
    if not i:
        return None
    return rows[i][1] - rows[i - 1][1], rows[i][0]


def _fs_burn(
    series: Path, now: datetime, free: int, window_d: float = DISK_SERIES_WINDOW_D
) -> tuple[float | None, float]:
    """Bytes/day the FILESYSTEM is losing, from its own free-space series, as
    `(rate, span_days)`.

    The rate is the WORST over every sample at least a day old inside the
    window, not the average over the window: a step in the burn must show
    from its first day, and an average over 14 quiet days hides it for two
    weeks. The mirror case is a step in FREE SPACE: a deletion nets into every
    older sample's rate, so the series restarts at a reset rise
    (`DISK_RISE_RESET_FRAC`) and older samples do not vote. `None` when no
    retained sample is a day old yet -- a sub-day delta is the sampling period
    wearing the quantity's name (mistakes #92) -- with the oldest retained age
    as the span, so the caller can say how young.
    """
    best: float | None = None
    span = 0.0
    for age, then_free in _fs_samples(series, now, free, window_d):
        span = max(span, age)
        if age < 1.0 - SAMPLE_DAY_SLACK_D:
            continue
        rate = (then_free - free) / age
        best = rate if best is None else max(best, rate)
    return best, span


def _fs_burn_latest(
    series: Path, now: datetime, free: int, window_d: float = DISK_SERIES_WINDOW_D
) -> tuple[float | None, float]:
    """Bytes/day over the YOUNGEST sample at least a day old, as `(rate, age_days)`.

    `_fs_burn` is a max, so a one-day step stays the printed burn until it
    leaves the window (14 d); this is the live pace beside it, so a reader can
    see whether the worst day is still the current one without differencing
    the series by hand (2026-10-27 and -28 both did). `(None, 0.0)` when no
    sample is a day old -- the same sub-day rule as `_fs_burn`.
    """
    best_age: float | None = None
    rate: float | None = None
    for age, then_free in _fs_samples(series, now, free, window_d):
        if age < 1.0 - SAMPLE_DAY_SLACK_D:
            continue
        if best_age is None or age < best_age:
            best_age = age
            rate = (then_free - free) / age
    return rate, (best_age or 0.0)


def _rotation_growth(live: list[Path], backup_dir: Path) -> tuple[float | None, float]:
    """Bytes/day the LIVE archives are gaining, measured from the backup
    rotation's own slot series, with the span it was measured over.

    The rotation is the only growth history that already exists on disk, so
    this costs no new state. Returns `(None, span)` when ANY live archive
    lacks a two-slot series spanning a day: a partial sum would UNDERSTATE
    the burn rate, and understating it is the optimistic direction — the one
    that turns a headroom check into a reassurance.
    """
    total = 0.0
    span = 0.0
    for db in live:
        slots = []
        for p in backup_dir.glob(f"{db.stem}.*.duckdb"):
            try:
                st = p.stat()
            except OSError:
                continue
            slots.append((st.st_mtime, st.st_size))
        slots.sort()
        days = 0.0 if len(slots) < 2 else (slots[-1][0] - slots[0][0]) / 86400.0
        if days < 1.0:
            return None, span
        total += (slots[-1][1] - slots[0][1]) / days
        span = max(span, days)
    return total, span


#: Two slots closer together than this are not a day's growth: the 11-23
#: boot slot and the 11-24 03:30Z one are 0.41 d apart across the evening
#: peak and read 13.3 GB/day where whole days read 10.9-12.9.
ROTATION_PAIR_MIN_D = 0.9


def _rotation_peak_growth(live: list[Path], backup_dir: Path) -> float | None:
    """Bytes/day the live archives gain on their BUSIEST slot-to-slot day:
    per archive, the largest rate between adjacent slots at least
    `ROTATION_PAIR_MIN_D` apart, summed. None when any archive has no such
    pair. The first-to-last mean of `_rotation_growth` nets every hour the
    writer was down into the rate -- measured 2026-11-24, `10.00 live ...
    over 6.0d` across the 26.4 h host outage and 1.5 d of full disk, where
    the four whole days in the same slots read 10.9-12.9 (mistakes #239). An
    outage can only LOWER a day's growth, so the busiest day is the sample
    with the least outage in it."""
    total = 0.0
    for db in live:
        slots = []
        for p in backup_dir.glob(f"{db.stem}.*.duckdb"):
            try:
                st = p.stat()
            except OSError:
                continue
            slots.append((st.st_mtime, st.st_size))
        slots.sort()
        rates = [
            (b[1] - a[1]) / ((b[0] - a[0]) / 86400.0)
            for a, b in zip(slots, slots[1:], strict=False)
            if (b[0] - a[0]) / 86400.0 >= ROTATION_PAIR_MIN_D
        ]
        if not rates:
            return None
        total += max(rates)
    return total


def qa_disk_headroom(
    dbs: list[str] | None = None,
    backup_dir: str | Path | None = None,
    min_days: float = HEADROOM_MIN_DAYS,
    series: str | Path | None = None,
    raw_dir: str | Path | None = None,
    kubelet_cfg: str | Path | None = None,
) -> None:
    """Will the filesystem holding the archives still be there in `min_days`?

    "There" is bounded by the TIGHTEST tenant of the shared filesystem, not by
    its last byte: the kubelet evicts pods on `ephemeral-storage` once usage
    crosses its configured image-GC high threshold (85% here, ~300 GB free on
    a 2 TB device), and it crossed on 2026-11-04 while this check's horizon
    counted days to FULL (mistakes #156, #165). The horizon is therefore the
    nearer of days-to-full and days-to-that-threshold, read from the
    kubelet's config file (`kubelet_cfg`; the digest's source, #163). No
    readable config is no kubelet, so the horizon is to full and the line
    says so.

    Bounded as a HORIZON rather than a level, so it tracks the failure it is
    named for and can go green again. A rate also catches the shape a constant
    cannot: the tape's growth follows market activity, so a quiet 250-day
    horizon can become a 30-day one without any file size looking unusual.

    Every branch below assigns `(ok, detail)` and the check is emitted ONCE, at
    the end. A verdict computed in four places and printed in four places is
    four chances for one of them to stop printing on the input it exists to
    notice (`test_qa_silent_guards`); printed in one place it cannot.
    """
    live = [Path(p) for p in (DBS if dbs is None else dbs)]
    live = [p for p in live if p.exists()]
    if backup_dir is None:
        backup_dir = os.environ.get("HYXLAB_BACKUP_DIR", BACKUP_DIR)
    backup_dir = Path(backup_dir)

    if not live:
        ok, detail = False, "no archive present to measure"
    else:
        root = live[0].parent
        usage = shutil.disk_usage(root)
        free = usage.free
        footprint = sum(p.stat().st_size for p in live)
        kube_high, kube_above = _kubelet_headroom(usage.total, free, kubelet_cfg)

        # The rotation costs the burn ONLY while it shares the filesystem it
        # would exhaust. Off-box -- the standing user item -- it costs this
        # disk nothing, so the same archive has two different honest horizons
        # and the check must not assume the pessimistic one is always right.
        # On-box, what a slot costs is what the filesystem says it holds
        # exclusively (reflinked: ~nothing), and only when the filesystem
        # will not say is a slot charged as a full copy.
        try:
            same_fs = backup_dir.stat().st_dev == root.stat().st_dev
        except OSError:
            same_fs = False

        rate, span = _rotation_growth(live, backup_dir)
        raw_rate, raw_held, raw_linked = _raw_frames_growth(
            Path(RAW_FRAMES_DIR if raw_dir is None else raw_dir), RAW_RETAIN_DAYS
        )
        if raw_linked:
            # The prune drops a LINK; the lake keeps the bytes (mistakes #164).
            # A FILE count, worded as one: `x96` read as a link count of 96.
            raw_state = f"oldest day has {raw_linked} hard-linked file(s), the prune frees nothing"
        else:
            raw_state = "filling" if raw_rate > 0 else "plateau"
        rest = _raw_frames_at_rest(Path(RAW_FRAMES_DIR if raw_dir is None else raw_dir))
        if rest is not None:
            raw_state += (
                f"; as written -- {rest[1]} file(s) rewritten in place by the sibling"
                f" hold x{rest[0]:.2f} of that at rest"
            )
        if raw_rate > 0:
            raw_state += _raw_short_day_note(
                _raw_rate_days(Path(RAW_FRAMES_DIR if raw_dir is None else raw_dir))
            )
        raw_how = (
            f"{raw_rate / 1e9:.2f} raw_frames"
            f" ({raw_held} of {raw_held_day_dirs(RAW_RETAIN_DAYS)} day dirs held"
            f", {raw_state})"
        )
        model = None
        model_how = ""
        if rate is not None:
            if not same_fs:
                slots_rate, slots_how = 0.0, "backups off-box"
            else:
                measured = _slot_exclusive_bytes(backup_dir)
                if measured is not None and span > 0:
                    exclusive, nominal = measured
                    slots_rate = exclusive / span
                    slots_how = (
                        f"{slots_rate / 1e9:.2f} backups"
                        f" ({exclusive / 1e9:.1f} GB exclusive of"
                        f" {nominal / 1e9:.0f} GB nominal, reflinked,"
                        f" over {span:.1f}d)"
                    )
                else:
                    slots_rate = rate * ROTATION_SLOTS
                    slots_how = (
                        f"{slots_rate / 1e9:.2f} backups"
                        f" (x{ROTATION_SLOTS} full copies, sharing unmeasured)"
                    )
            # The busiest slot-to-slot day outranks the mean when an outage
            # sits inside the span (mistakes #239); a steady archive reads
            # the same either way and keeps the plain label.
            peak = _rotation_peak_growth(live, backup_dir)
            live_rate, live_how = rate, f"{rate / 1e9:.2f} live"
            if peak is not None and peak > rate * 1.05:
                live_rate = peak
                live_how = (
                    f"{peak / 1e9:.2f} live (the busiest slot-to-slot day;"
                    f" {rate / 1e9:.2f} mean over {span:.1f}d nets in any outage)"
                )
            model = live_rate + slots_rate + raw_rate
            model_how = f"{live_how} + {slots_how} + {raw_how}"

        # The filesystem's own series outranks the model the moment it can
        # speak; the model is printed beside it so the two stay comparable.
        now = datetime.now(UTC)
        series = Path(DISK_SERIES if series is None else series)
        fs_rate, fs_span = _fs_burn(series, now, free)
        latest_rate, latest_age = _fs_burn_latest(series, now, free)
        reset = _fs_reset(series, now, free)
        reset_how = (
            f"; series reset by a +{reset[0] / 1e9:.0f} GB rise {reset[1]:.1f}d ago"
            if reset is not None
            else ""
        )
        _record_free(series, now, free)
        if fs_rate is not None:
            burn = fs_rate
            # The max is the verdict's burn; the youngest day-old sample is
            # the live pace, printed so a step that has aged is legible as one.
            latest = (
                f" (latest {latest_rate / 1e9:.2f} GB/day over {latest_age:.1f}d)"
                if latest_rate is not None
                else ""
            )
            source = (
                f" measured on the filesystem over {fs_span:.1f}d{latest}{reset_how}"
                f" (rotation model {model / 1e9:.2f} GB/day = {model_how})"
                if model is not None
                else f" measured on the filesystem over {fs_span:.1f}d{latest}{reset_how}"
                " (no rotation model)"
            )
        else:
            burn = model
            source = (
                f" = {model_how}, measured over {span:.1f}d;"
                f" free-space series {fs_span:.1f}d young, not yet a rate{reset_how}"
                if model is not None
                else ""
            )
        if burn is None:
            # No history, so no projection. Fall back to the one property that
            # needs none and is still not a constant: can this disk hold one
            # more full copy of what it is already carrying? Labelled
            # UNPROJECTED so it is never read as the horizon it is not.
            ok = free > footprint
            detail = (
                f"UNPROJECTED (no 2-slot rotation series in {backup_dir}) —"
                f" free {free / 1e9:.0f} GB vs {footprint / 1e9:.0f} GB live"
            )
        elif burn <= 0:
            # A disk not filling is still failing if it is already past the
            # tightest tenant's threshold: the kubelet evicts on the LEVEL.
            ok = kube_above is None or kube_above > 0
            detail = (
                f"free {free / 1e9:.0f} GB; filesystem not filling over {fs_span:.1f}d"
                if fs_rate is not None
                else f"free {free / 1e9:.0f} GB; archives not growing over {span:.1f}d"
            ) + _kubelet_clause(kube_high, kube_above, None)
        else:
            days = free / burn
            kube_days = None if kube_above is None else max(0.0, kube_above / burn)
            horizon = days if kube_days is None else min(days, kube_days)
            ok = horizon > min_days
            detail = (
                f"{days:.0f} d to full{_kubelet_clause(kube_high, kube_above, kube_days)}"
                f" (floor {min_days:.0f}) —"
                f" free {free / 1e9:.0f} GB, burn {burn / 1e9:.2f} GB/day{source}"
            )
    check("archive disk headroom", ok, detail)


def _kubelet_headroom(
    total: int, free: int, cfg: str | Path | None
) -> tuple[int | None, float | None]:
    """`(high_pct, bytes_above_threshold)` for the kubelet's image-GC high
    threshold on a filesystem of `total` bytes with `free` free; `(None,
    None)` when no kubelet config is readable (no kubelet here, or not ours
    to read) -- no claim, never a default. `bytes_above` is signed: negative
    means usage is already past the threshold and the kubelet is evicting.
    The config is the source, not the kubelet's journal, which names the
    threshold only while usage is above it (mistakes #163)."""
    # Local import: `collector.health` imports this module for the digest.
    from collector.health import KUBELET_CONFIG_PATH, read_kubelet_config

    thresholds = read_kubelet_config(str(KUBELET_CONFIG_PATH if cfg is None else cfg))
    if thresholds is None or total <= 0:
        return None, None
    high = thresholds[0]
    threshold_free = total * (100 - high) / 100.0
    return high, free - threshold_free


def _kubelet_clause(high: int | None, above: float | None, days: float | None) -> str:
    """The kubelet half of the headroom line, in ONE place for both branches:
    the days to its threshold (when a burn exists) and the signed distance,
    or the absence of a kubelet. Never empty -- a reader must see which
    bound the horizon is against."""
    if high is None or above is None:
        return ", no kubelet config (horizon to full only)"
    side = "above" if above > 0 else "PAST"
    dist = f"{abs(above) / 1e9:.0f} GB {side} the kubelet's {high}% eviction threshold"
    if days is None:
        return f"; {dist}"
    return f", {days:.0f} d to the kubelet's {high}% threshold ({abs(above) / 1e9:.0f} GB {side})"


def _largest_gap(conn, table: str, col: str, lo: datetime) -> tuple | None:
    """Widest interval between consecutive cycles of `table`.`col` since `lo`, as
    (resumed_at, seconds), or None when the window holds fewer than two
    cycles.

    Anchors on the newest cycle at or BEFORE the window, so an outage
    straddling the left edge is measured rather than lost with its
    predecessor. Without it the first in-window cycle has no lag at all.
    """
    return conn.execute(
        f"""
        WITH cyc AS (
            SELECT DISTINCT {col} AS ts FROM {table} WHERE {col} >= ?
            UNION ALL
            SELECT max({col}) FROM {table} WHERE {col} < ? AND {col} IS NOT NULL
        ),
        lagged AS (SELECT ts, ts - lag(ts) OVER (ORDER BY ts) AS d FROM cyc)
        SELECT ts, epoch(d) FROM lagged WHERE d IS NOT NULL ORDER BY d DESC LIMIT 1
        """,
        [lo, lo],
    ).fetchone()


def _check_freshness(conn, name: str, table: str, col: str, now: datetime, noun: str) -> None:
    """ "Is this writer running NOW", for one 5-min writer of the archive.

    The instantaneous half of the pair `_check_continuity` completes: this
    one cannot see an outage that HEALED before QA looked, and that one
    cannot see a writer that stopped inside the last 24h window and stayed
    stopped for less than the gap budget. Neither is sufficient alone.
    """
    age = conn.execute(f"SELECT epoch(? - max({col})) FROM {table}", [now]).fetchone()[0]
    check(
        name,
        age is not None and age < CYCLE_FRESH_S,
        f"age {age:.0f}s" if age is not None else f"no {noun}",
    )


def _check_nws_stations(conn, now: datetime) -> None:
    """Per-station freshness for the NWS pull: the two table-wide checks
    above read `max(fetched_at)` over ALL stations, and the collector pulls
    each station under its own try/except (`collect.py`, `[collect] nws
    {station}: ...`), so ONE station failing on every tick leaves the table
    fresh and continuous. Measured 2026-10-22 (mistakes #133): NWS served
    AUS's running period with `temperature: null`, the parser raised on it,
    and AUS pulled nothing for 19 consecutive ticks (`forecasts` 35 -> 28,
    1.5h+) while both table-wide checks would have read green.

    The owed set is the stations that pulled inside the last 24h -- QA does
    not load the watchlist, and a station REMOVED from it is a deliberate
    act that ages out of this check after a day rather than failing it
    forever. The blind spot that leaves (mistakes #98's shape) is a station
    silent for longer than 24h, which the table-wide checks are equally
    blind to; a station added and never pulled is unowed here. Every stale
    station is named with its age, so the line says which pull to read in
    the journal.
    """
    rows = conn.execute(
        "SELECT station, epoch(? - max(fetched_at)) FROM nws_forecasts"
        " WHERE fetched_at > ? - INTERVAL 24 HOUR GROUP BY station ORDER BY station",
        [now, now],
    ).fetchall()
    stale = [(st, age) for st, age in rows if age >= CYCLE_FRESH_S]
    check(
        "nws stations each fresh (< 20 min old)",
        not stale and bool(rows),
        (
            f"{len(rows)} station(s) pulled in 24h, "
            + (
                "all fresh"
                if not stale
                else "STALE " + ", ".join(f"{st} {age / 60.0:.0f} min" for st, age in stale)
            )
        )
        if rows
        else "no station pulled in 24h",
    )


#: Days the newest observed high may trail today (UTC) before QA fails. The
#: daily pull (`collector.signals`, 04:40Z) stores through today - 2
#: (`signals.CLI_SETTLE_DAYS`: the final climate report for local day D is
#: issued ~06:30Z on D+1, measured 2026-11-27), so a healthy 10:00Z read is
#: 2, one missed pull is 3, and 4 is two pulls in a row with no row.
OBS_HIGH_MAX_AGE_DAYS = 3


def _check_observed_highs(conn, now: datetime, stations: tuple[str, ...] | None = None) -> None:
    """Per-station age of the settlement truth for the weather series.

    `observations` had no live writer from 2026-07-06 to 2026-11-27: the
    5-min collector archived forecasts for 144 days with no observed high
    to score one against, and both coverage tests carried the table as a
    DECLARED exemption ("a freshness check would fail forever about a
    table nothing fills") for twelve weeks -- a correct description of a
    debt, standing in for the writer (mistakes #251).

    The owed set is the station map the pull walks (`iem.STATION_ICAO`),
    not the stations that happen to have rows: a station that never
    landed a row is named `never`, not absent (#98's rule). Per station,
    never pooled -- one max() over five stations reports the freshest.
    """
    owed = stations if stations is not None else tuple(iem.STATION_ICAO)
    newest = dict(
        conn.execute(
            "SELECT station, max(obs_date) FROM observations"
            " WHERE high_f IS NOT NULL GROUP BY station"
        ).fetchall()
    )
    today = now.date()
    ages = {st: ((today - newest[st]).days if st in newest else None) for st in owed}
    stale = [st for st, age in ages.items() if age is None or age > OBS_HIGH_MAX_AGE_DAYS]
    check(
        f"observed highs each fresh (<= {OBS_HIGH_MAX_AGE_DAYS} d old)",
        not stale and bool(owed),
        f"{len(owed)} station(s) owed: "
        + ", ".join(
            f"{st} never" if age is None else f"{st} {newest[st]:%m-%d} ({age} d)"
            for st, age in sorted(ages.items())
        )
        + (f" -- STALE {', '.join(sorted(stale))}" if stale else ""),
    )


def _downtime_phrase(gap_s: float, cadence_s: float) -> str:
    """`downtime >= N min` for a gap of `gap_s`, or the reason there is no such
    number.

    The bound the samples prove, and nothing wider: see `CYCLE_CADENCE_S`. A
    gap of one or two cadences is what a healthy writer and a single skipped
    cycle look like, so it yields 0.0 and this says "unresolved" rather than
    printing a zero a reader would take for a measurement.
    """
    lower = max(0.0, gap_s - 2.0 * cadence_s)
    if lower <= 0:
        return f"downtime <= that and unresolved below the {cadence_s / 60.0:.0f}-min cadence"
    return f"downtime >= {lower / 60.0:.1f} min"


def _check_continuity(
    conn, name: str, table: str, col: str, now: datetime, noun: str, cadence_s: float
) -> None:
    """Retrospective cadence check over the last 24h. Shared by every 5-min
    writer of the archive, so a second one cannot ship with a subtly
    different window, anchor or budget than the first.

    `cadence_s` is the interval the writer is SUPPOSED to cycle at. It is the
    resolution of the number this check reports, so it is a required argument
    and not a default: a writer on a different timer prints a differently
    bounded line, and must say which.
    """
    gap = _largest_gap(conn, table, col, now - timedelta(hours=24))
    if gap is None:
        # One cycle cannot exhibit a gap. That is UNMEASURED, not healthy —
        # say so out loud rather than banking a free pass (mistakes #28).
        print(f"WATCH {name} — fewer than 2 {noun} cycles in window", flush=True)
        return
    resumed, gap_s = gap
    check(
        name,
        gap_s <= COLLECTION_GAP_BUDGET_S,
        f"largest gap {gap_s / 60.0:.1f} min span (resumed {resumed:%Y-%m-%d %H:%M}Z),"
        f" {_downtime_phrase(gap_s, cadence_s)};"
        f" span budget {COLLECTION_GAP_BUDGET_S / 60.0:.0f} min"
        f" at a {cadence_s / 60.0:.0f}-min cadence",
    )


BREADTH_TRUNCATION_CHECK = "breadth universe enumerated exhaustively over last 24h"


def _check_breadth_truncation(conn, now: datetime) -> None:
    """Did the breadth walk actually SEE the universe it claims to rank?

    THE CHECK THE 2026-09-06 EVENT NEEDED AND NOBODY HAD. Between 23:32Z
    on 09-06 and 14:00Z on 09-07 `breadth_snapshots` fell from ~990 to as
    low as 3 rows per cycle — a ~97% loss of the archive's only
    exchange-wide quote history — and BOTH existing breadth checks stayed
    green the whole time, necessarily: cycles kept landing every 5 minutes
    exactly on schedule, so freshness passed and 24h-continuity passed.
    They measure CADENCE. Nothing measured CONTENT. The one failure that
    did fire was an accident of arithmetic — a 65-minute stretch where the
    count was exactly zero tripped the gap budget — and had the flood been
    5% smaller it would never have fired at all.

    Row COUNT is deliberately not the signal here. A genuinely quiet hour
    has few volume-bearing markets, so a count threshold is a guess that
    either misses the event or cries wolf on a Sunday — the alarm fatigue
    `STANDING_SKIPS` exists to prevent. Truncation is not a guess: the
    cursor was live when the page budget ran out, which is a fact about the
    walk, and it makes every ranking claim in the window unsound whatever
    the counts look like.

    Reported per cycle rather than as a rate, because ONE truncated cycle
    is already a ranking that cannot be trusted.
    """
    # QA connects READ-ONLY, so it cannot create the table it reads: the
    # schema lands only when a WRITER next opens the archive. Between
    # promoting this code and breadth's next 5-min cycle the table does not
    # exist, and an unguarded query raises CatalogException and takes the
    # whole QA run down with it — a new check that can abort every OTHER
    # check is a worse fault than the one it was added to catch.
    exists = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'breadth_cycles'"
    ).fetchone()[0]
    if not exists:
        print(
            f"WATCH {BREADTH_TRUNCATION_CHECK} — no breadth_cycles table in this archive",
            flush=True,
        )
        return

    row = conn.execute(
        "SELECT count(*), sum(CASE WHEN truncated THEN 1 ELSE 0 END), max(universe)"
        " FROM breadth_cycles WHERE ts >= ?",
        [now - timedelta(hours=24)],
    ).fetchone()
    cycles, n_trunc, widest = row[0], row[1] or 0, row[2]
    if not cycles:
        # `breadth_cycles` landed 2026-09-07, after breadth_snapshots. An
        # archive with breadth rows but no cycle records predates it and has
        # NOT been measured — say so rather than banking a free pass
        # (mistakes #28, the idiom _check_continuity uses).
        print(f"WATCH {BREADTH_TRUNCATION_CHECK} — no breadth cycle records in window", flush=True)
        return
    check(
        BREADTH_TRUNCATION_CHECK,
        n_trunc == 0,
        f"{n_trunc}/{cycles} cycles truncated, widest universe {widest}",
    )


#: Slack before an aborted run's journal start inside which a stats group
#: still belongs to it: the group's `ts` is the walk's own start stamp and the
#: journal start is `end - wall` from systemd's accounting, seconds apart.
POLY_CUT_START_SLACK = timedelta(minutes=5)


def _split_cut_runs(
    runs: list[tuple], cut_runs: Sequence[BatchRun]
) -> tuple[list[tuple], list[tuple]]:
    """`(runs kept, [(ts, count, aborted run)])`: stats groups stamped inside an aborted run."""
    kept, cut = [], []
    for ts, n in runs:
        at = ts.replace(tzinfo=UTC)
        hit = next(
            (r for r in cut_runs if r.start - POLY_CUT_START_SLACK <= at <= r.end),
            None,
        )
        if hit is None:
            kept.append((ts, n))
        else:
            cut.append((ts, n, hit))
    return kept, cut


def qa_archive(hours: float, path: str = ARCHIVE, poly_cut: Sequence[BatchRun] = ()) -> int | None:
    """Returns the econ pull's age in days (see `qa_econ_pull_live`), or
    None when the archive was unreachable or has never been pulled — the
    witness `qa_signals_fetch` needs, and None means "cannot decide".

    `poly_cut` is the poly sweep's ABORTED runs (`poly_cut_runs`), read from
    the journal by the caller BEFORE the hold: the universe tripwire leaves
    their partial stats groups out (mistakes #255)."""
    global _archive_source_errors, _sweep_truncations
    _archive_source_errors = None
    _sweep_truncations = None
    with _held_ro(path) as conn:
        now = datetime.now(UTC).replace(tzinfo=None)
        if not _reachable(conn, "main archive reachable", "archive", now):
            return None
        # The checks are a separate function for the hold's sake -- see
        # `qa_stream`. This is the collector's own file: the hold here is
        # measured in dropped capture cycles.
        pull_age_d = _archive_checks(conn, hours, now, poly_cut)
    _record_ok("archive", now)  # after the release, as above
    # Outside the `with`, so the file is released before the caller resumes --
    # and so the emitter stands on this return's path where
    # `tests/test_qa_early_returns.py` can see it, rather than inside the
    # returned call where an exit printing forty lines reads as silent.
    return pull_age_d


def _archive_checks(
    conn, hours: float, now: datetime, poly_cut: Sequence[BatchRun] = ()
) -> int | None:
    _check_freshness(
        conn, "collector fresh (snapshots < 20 min old)", "snapshots", "ts", now, "snapshots"
    )

    # The freshness check above answers "is it collecting NOW". This answers
    # "has it been collecting ALL DAY" — the question no instantaneous check
    # can reach, because QA runs once and an outage that healed is over by the
    # time it looks. See COLLECTION_GAP_BUDGET_S.
    _check_continuity(
        conn,
        "collection continuous over last 24h",
        "snapshots",
        "ts",
        now,
        "collector",
        CYCLE_CADENCE_S,
    )

    # The collect cycle's own per-source account (mistakes #133). Read here,
    # inside the one hold, and JUDGED later by `qa_collect_source_errors`,
    # which runs journal-side and takes this map in preference to the scrape.
    global _archive_source_errors, _sweep_truncations
    _archive_source_errors = read_archive_collect_source_errors(conn, now)
    # The sweep's truncated frontiers, for the journal-side budget check's
    # catch-up arm (`_catch_up_carried`): a few dozen rows of a small table.
    _sweep_truncations = read_sweep_truncations(conn, now)

    # EXP-928 breadth is the FOURTH writer of this archive (measured
    # 2026-09-03) and the only exchange-wide quote history: the 5-min collect
    # cycle snapshots the 23-series watchlist, so a series family we have
    # never studied can be evaluated retrospectively ONLY out of this table.
    # Nothing watched it until 2026-09-04 — its death would have stayed
    # invisible until someone tried to study a family and found the hole,
    # which is the one moment the data can no longer be recovered.
    #
    # Guarded on non-empty, the poly_prices/news_items idiom below: breadth is
    # DEFAULT DISABLED and installing the timer IS the enabling act, so an
    # archive that never ran it must stay green rather than alarm about a
    # deliberate choice.
    #
    # It reuses the collector's budgets, and that reuse is MEASURED rather
    # than assumed: over 32 days / 9,150 cycles on the live archive breadth
    # runs p50 300.0s (its 5-min timer, exactly) and p99 314.7s, and its worst
    # benign gap is 20.0 min. Its ONLY gap past 30 min is 264.8 min — the same
    # 2026-08-20 box outage COLLECTION_GAP_BUDGET_S was cut against, all
    # writers down together. So 60 min sits 3x above breadth's benign worst
    # and 4.4x under the event it exists to catch, exactly as for snapshots.
    n_breadth = conn.execute("SELECT count(*) FROM breadth_snapshots").fetchone()[0]
    if n_breadth:
        _check_freshness(
            conn,
            "breadth fresh (snapshots < 20 min old)",
            "breadth_snapshots",
            "ts",
            now,
            "breadth snapshots",
        )
        _check_continuity(
            conn,
            "breadth continuous over last 24h",
            "breadth_snapshots",
            "ts",
            now,
            "breadth",
            CYCLE_CADENCE_S,
        )
        _check_breadth_truncation(conn, now)

    # THE SECOND UNWATCHED LIVE WRITER, found 2026-09-04 by the derived
    # coverage test (tests/test_qa_table_coverage.py) rather than by hand —
    # which is the whole point of deriving it. `nws_forecasts` had 580,270
    # rows and was being written in the same 5-min cycle as `snapshots`, and
    # qa.py did not name it ONCE. It is the ground truth `strategies.WeatherNWS`
    # trades against, and forecasts are unrecoverable after the fact: NWS
    # publishes the CURRENT forecast, so a pull missed at 14:15Z is gone.
    #
    # `snapshots` freshness is NOT a witness for it, and that is the reason
    # this needs its own check rather than riding the collector's. The pull
    # sits inside the same cycle but under a per-station try/except
    # (`collect.py`: `print(f"[collect] nws {station}: ...")`), so an NWS
    # outage, a DNS failure or a station rename drops forecasts silently while
    # snapshots keep flowing and every existing archive check reads green.
    #
    # Budgets are the collector's, and the reuse is MEASURED, not assumed:
    # over 32 days on the live archive the minute-bucketed cycle gap runs p50
    # 300.0s and p99 300.0s (the `*:0/5` timer, exactly), the worst benign gap
    # is 25.0 min, and the ONLY gap past 30 min is 265.0 min — the same
    # 2026-08-20 box outage COLLECTION_GAP_BUDGET_S was cut against, all
    # writers down together. So 60 min sits 2.4x above the benign worst and
    # 4.4x under the event, exactly as it does for snapshots and breadth.
    #
    # Guarded on non-empty, the breadth/poly_prices/news_items idiom: the
    # station list is watchlist-driven (`nws_stations`), so a deployment that
    # pulls no weather must be told NEITHER that it is broken nor that it is
    # fine.
    n_nws = conn.execute("SELECT count(*) FROM nws_forecasts").fetchone()[0]
    if n_nws:
        _check_freshness(
            conn,
            "nws forecasts fresh (< 20 min old)",
            "nws_forecasts",
            "fetched_at",
            now,
            "nws forecasts",
        )
        _check_continuity(
            conn,
            "nws forecasts continuous over last 24h",
            "nws_forecasts",
            "fetched_at",
            now,
            "nws pull",
            CYCLE_CADENCE_S,
        )
        _check_nws_stations(conn, now)
        _check_observed_highs(conn, now)

    ok_sweeps = conn.execute(
        "SELECT count(*) FROM sweep_log WHERE status='ok' AND swept_at > ? - INTERVAL 36 HOUR",
        [now],
    ).fetchone()[0]
    check("sweep ran in last 36h", ok_sweeps > 0, f"{ok_sweeps} ok entries")

    # `candles` is the ONE archive table with no ingest stamp — end_ts is the
    # candle's period end, and the sweep walks settled history, so max(end_ts)
    # legitimately moves BACKWARDS and cannot answer "is candle ingest alive".
    # Found 2026-09-04 by tests/test_qa_staleness_coverage.py, which derives
    # exactly that question per table; `candles` was the only live-written
    # table with neither its own age check nor a witness.
    #
    # THE FAILURE THIS EXISTS FOR, and why "sweep ran in last 36h" is not it:
    # sweep.py logs status='ok' on the row COUNT of markets, not of candles,
    # so a candlestick endpoint that starts returning `{"candlesticks": []}`
    # under HTTP 200 (a renamed field, a dropped period_interval) inserts
    # nothing while the trade tape riding in the same loop keeps landing.
    # sweep_log fills with ok entries, trades_swept stays fresh, and every
    # existing check reads green while the archive stops gaining candles —
    # the nws shape exactly: two payloads in one loop, one silent failure.
    #
    # The writer's own log carries the stamp the table lacks, so ask it, over
    # the same 36h window as the sweep check above. > 0 is deliberately a
    # DEATH threshold, not a degradation one, and the measurement says it can
    # be no tighter: over 30 days of hourly-stepped 36h windows on the live
    # archive the sum runs median 312,296 and min 5,726 (the 2026-08-20 box
    # outage), a 55x benign spread. Any percentile budget across that would
    # fire on a quiet day; ingest going to zero is unambiguous.
    #
    # Nested under ok_sweeps rather than guarded on non-empty: with no sweep
    # in the window there is no candle to expect, and the failure is already
    # named once above. Two red lines for one cause is noise, not coverage.
    if ok_sweeps:
        landed = conn.execute(
            "SELECT coalesce(sum(n_candles), 0) FROM sweep_log WHERE swept_at > ? - INTERVAL"
            " 36 HOUR",
            [now],
        ).fetchone()[0]
        check(
            "candle ingest landing (36h)",
            landed > 0,
            f"{landed} candles inserted by {ok_sweeps} ok sweep(s) in the window",
        )

    # promote.sh installs code; it does not migrate the archive, and nothing
    # asserts the version at open — so a shipped migration can sit unapplied
    # indefinitely while every read silently uses the pre-migration
    # convention. Make that visible instead (2026-08-23, migration_2).
    sv = conn.execute("SELECT max(version) FROM schema_meta").fetchone()[0] or 0
    check(
        "archive schema at current version",
        sv >= SCHEMA_VERSION,
        f"archive at v{sv}, code expects v{SCHEMA_VERSION}"
        " — run `python -m hyxlab.migrate` when no writer holds the lock",
    )

    mv = conn.execute(
        "SELECT count(*) FROM snapshots WHERE venue='kalshi' AND ("
        " (no_ask IS NOT NULL AND yes_bid IS NOT NULL AND abs(no_ask - (1-yes_bid)) > 0.005)"
        " OR (no_bid IS NOT NULL AND yes_ask IS NOT NULL AND abs(no_bid - (1-yes_ask)) > 0.005))"
    ).fetchone()[0]
    check("kalshi mirror invariant", mv == 0, f"{mv} violations")

    # Polymarket price capture: once the poly sweep has ever run, its
    # daily cadence must hold (retention rolls off at ~60d).
    n_poly = conn.execute("SELECT count(*) FROM poly_prices").fetchone()[0]
    if n_poly:
        page = conn.execute("SELECT epoch(? - max(ts)) / 3600 FROM poly_prices", [now]).fetchone()[
            0
        ]
        check("poly prices fresh (< 30h old)", page < 30, f"age {page:.1f}h")

        # The trade TAIL is a separate endpoint with its own failure mode,
        # and the sweep's own totals cannot see it: on 2026-11-03 Data API
        # v1 was retired (HTTP 410 on every request), every one of 7,871
        # tails stopped at 0 prints, the run archived 0 trades against
        # 860,606 the day before, and the done line said `errors: 0` -- a
        # stop is recorded, never counted as an error, by the #81 decision.
        # The newest archived print on a clean day lags the run's start by a
        # few hours (the open segment is fetched first and flushed as it
        # goes: 11-02's run started 04:15Z and its newest print is 08:31Z),
        # so a healthy reading at the 10:00Z QA is 1.5-6h; one dead run
        # reads ~25.5h (measured 2026-11-03 10:03Z: 25.6h, and the first
        # 36h budget PASSED it). The stream's poly trades are a different
        # table (`stream_trades`), so this is the sweep's tail alone.
        n_poly_trades = conn.execute(
            "SELECT count(*) FROM trades WHERE venue='polymarket'"
        ).fetchone()[0]
        if n_poly_trades:
            age = conn.execute(
                "SELECT epoch(? - max(ts)) / 3600 FROM trades WHERE venue='polymarket'", [now]
            ).fetchone()[0]
            check(
                "poly trade tail fresh (< 20h old)",
                age < POLY_TRADE_TAIL_FRESH_H,
                f"age {age:.1f}h, budget {POLY_TRADE_TAIL_FRESH_H}h",
            )

        # Enumeration-shrink tripwire: the 2026-07-08 Gamma offset cap
        # silently dropped the swept universe from ~4600 to ~2000 markets
        # and was caught by a lucky dead probe, not by QA.
        #
        # It reads poly_market_stats, NOT poly_prices. poly_prices.ts is a
        # CLOB print time, so "distinct markets on day D" counts markets that
        # TRADED that day and keeps growing for days afterwards as later
        # sweeps backfill history — the newest complete day is always the
        # least-filled one. That made the ratio decay to ~0.57 of the
        # prior-week peak by construction (measured 2026-08-23: 10,984 nine
        # days back against 6,302 yesterday, with nothing wrong), i.e. a
        # check sitting just above its own floor for a structural reason and
        # blind to the drop it was written for. poly_market_stats instead
        # holds one row per market per sweep RUN stamped with that run's
        # start, so a run is a `ts` group and the count is the enumeration.
        # Grouping by the exact instant also needs no day alignment.
        #
        # RUN_SETTLE_H: the walk takes up to ~15h, so the newest group is
        # normally still in flight and its partial count is not a datum.
        # 20h clears it while leaving yesterday's run (~30h old at the 10:00Z
        # QA) well inside.
        RUN_SETTLE_H = 20
        runs = conn.execute(
            """
            SELECT ts, count(DISTINCT market_id) AS cnt
            FROM poly_market_stats
            WHERE ts > ? - INTERVAL 10 DAY AND ts <= ?
            GROUP BY ts ORDER BY ts DESC
            """,
            [now, now - timedelta(hours=RUN_SETTLE_H)],
        ).fetchall()
        # 0.75, not the old 0.5: on a clean enumeration signal the nine runs
        # to 2026-08-22 spanned 16,391-16,952, a 3.4% band, so 0.5 could only
        # ever catch a halving. 0.75 catches a quarter of the universe going
        # missing and still sits far outside the observed spread.
        #
        # THE ELSE BRANCH IS THE POINT (EXP-1381). Until 2026-09-05 this guard
        # had none, and it is the one guard in qa.py computed from a WINDOWED
        # read: `n_poly`, `n_breadth`, `n_nws`, `n_news` gate on a whole-table
        # count that only ever goes up (nothing in this codebase deletes from
        # an archive table), so they can be false only on a deployment that
        # never enabled the writer. `runs` is the last 10 days, so it empties
        # on precisely the input this check exists to notice — and then the
        # tripwire disappeared from the output entirely, with no line to miss.
        # Two ways in, both silent before today:
        #   (a) the stats half of the walk goes inert (a renamed column, a
        #       raised insert) while the CLOB prices half keeps landing, so
        #       `poly prices fresh` stays green and `runs` empties;
        #   (b) the universe collapses BELOW the floor and stays there ten
        #       days, so the guard that exists to make the ratio meaningful
        #       consumes the collapse it was protecting against.
        # `poly prices fresh (< 30h old)` above is the independent witness
        # that decides the skip, the qa_signals_fetch shape exactly: the same
        # sweep writes both tables, so prices fresh + no settled runs = the
        # stats writer is inert (FAIL, once a cycle has had time to run);
        # prices stale = the sweep is stopped, already named once above, and a
        # second red line for one cause is noise (SKIP).
        #
        # 36h of grace is SKIP_MAX_AGE_H, and it is loose on the measurement:
        # over the 30 days to 2026-09-05 the trailing-10d window held median 9
        # and minimum 9 settled runs at every one of 721 hourly steps — it was
        # never once below the 2 this guard needs — and the widest gap between
        # consecutive run starts across all 64 runs is 26.4h.
        #
        # A SETTLED GROUP IS NOT A COMPLETED RUN (mistakes #255). The stats
        # rows land in the walk's mid-series flushes, so a run the unit did
        # not finish leaves a group as large as it got: the 11-28 04:15Z run,
        # TERMed by a poweroff 1h50m in, is 2,400 markets of an enumeration
        # of 19,359, and the 11-29 QA printed it as `last completed sweep ...
        # enumerated 2400` -- a collapse to 12% the venue never had. The
        # archive has no completion marker; the journal does (the unit's
        # failure result), so the caller hands the aborted runs in and a
        # group stamped inside one votes on neither side of the ratio. Every
        # run aborting empties `runs` and lands in the escalating branch
        # below, so leaving them out cannot silence a sweep that never ends.
        runs, cut = _split_cut_runs(runs, poly_cut)
        cut_clause = (
            f"; {len(cut)} cut run(s) left out, a partial walk is not an enumeration ("
            + ", ".join(
                f"{ts:%m-%d %H:%MZ} {n} markets, unit aborted {r.wall_h:.2f}h in"
                for ts, n, r in cut
            )
            + ")"
            if cut
            else ""
        )
        prior = max((c for _, c in runs[1:]), default=0)
        if len(runs) >= 2 and prior > POLY_UNIVERSE_MIN_PRIOR:
            last_ts, last = runs[0]
            check(
                "poly swept universe not shrinking",
                last >= 0.75 * prior,
                f"last completed sweep {last_ts:%Y-%m-%d %H:%MZ} enumerated {last}"
                f" markets vs prior-10d peak {prior}{cut_clause}",
            )
            _record_ok(_POLY_UNIVERSE_SECTION, now)
        else:
            name = "poly swept universe not shrinking"
            why = (
                f"only {len(runs)} settled sweep run(s) in the last 10 days"
                f" (need 2, {RUN_SETTLE_H}h settle)"
                if len(runs) < 2
                else f"the prior-10d peak is {prior} markets, under the"
                f" {POLY_UNIVERSE_MIN_PRIOR} floor a shrink ratio needs"
            )
            waited = _skip_age_h(_POLY_UNIVERSE_SECTION, now)
            if page < 30 and waited is not None and waited >= SKIP_MAX_AGE_H:
                check(
                    name,
                    False,
                    f"TRIPWIRE INERT: {why}, while poly_prices is {page:.1f}h old so the"
                    f" sweep IS running — poly_market_stats is not being written, and the"
                    f" enumeration-shrink tripwire has measured nothing for {waited:.1f}h"
                    f" (max {SKIP_MAX_AGE_H:g}h)",
                )
            else:
                _note_seen(_POLY_UNIVERSE_SECTION, now)
                print(
                    f"SKIP  {name} — UNVERIFIED: {why}"
                    + (
                        f"; poly_prices is {page:.1f}h old so the sweep looks stopped too and"
                        " that is already reported above"
                        if page >= 30
                        else f"; the sweep IS running (poly_prices {page:.1f}h old), so this"
                        f" escalates to FAIL if no run settles within {SKIP_MAX_AGE_H:g}h"
                        + (f" (waiting {waited:.1f}h)" if waited is not None else "")
                    ),
                    flush=True,
                )
                _skipped.append(_POLY_UNIVERSE_SECTION)

    # Signal feeds (B4): once a feed has ever pulled, its cadence must
    # hold. Guarded on non-empty so pre-first-pull archives stay green.
    pull_age_d = qa_econ_pull_live(conn, now)
    n_news = conn.execute("SELECT count(*) FROM news_items WHERE source='gdelt'").fetchone()[0]
    if n_news:
        age_h = conn.execute(
            "SELECT epoch(? - max(knowable_at)) / 3600 FROM news_items WHERE source='gdelt'",
            [now],
        ).fetchone()[0]
        check("gdelt news fresh (< 30h)", age_h < 30, f"age {age_h:.1f}h")

    qa_tape_coverage(conn, now)
    qa_sweep_frontier(conn, now)
    qa_poly_tail_absorbed(conn, now)
    qa_poly_tail_stop_classes(conn, now)
    qa_econ_resolution(conn, now)
    return pull_age_d


#: A series whose nightly sweep stops at its budget EVERY run is not "resuming
#: next run" -- it is resuming a frontier that falls further behind each day.
#: Window and streak for calling that: a week of runs, the newest three all
#: truncated. One or two truncated runs are a catch-up day (2026-11-10: KXETH,
#: KXETHD and KXSOLD after the 11-09 DNS deferral, 14 h behind and closing).
FRONTIER_WINDOW_D = 7
FRONTIER_MIN_STREAK = 3
#: Below this lag a truncating series is still inside what one generous run
#: recovers; above it and still growing, the budget is under the density.
FRONTIER_LAG_FLOOR_H = 48.0


def qa_sweep_frontier(conn, now: datetime) -> None:
    """A truncated kalshi series must be CATCHING UP, not falling behind.

    `sweep_series` stops at the per-series budget, logs `truncated` and
    prints "resumes next run" -- true, and for a series that lists more
    markets a day than the budget delivers it is true every day while the
    frontier (`max_close`, where the next run resumes) recedes. Measured
    2026-11-10 from `sweep_log`: KXHYPE and KXHYPED truncated on every run
    since 09-20 (52 days), each run delivering 10 h of close-time (~3,000
    markets at ~300 listed/hour) per 24 h elapsed, so the frontier fell
    behind 14 h/day to 690 h and 717 h -- 29 and 30 days -- with nothing
    reading it: the done line counts `truncated: 2`, and no check read the
    lag. Past `sweep.PURGE_HORIZON_DAYS` the resume floor clamps forward and
    the difference is lost for good, ~58% of every day (the EXP-1275 shape,
    fixed in August for six series by name; these two were listed after).

    Lag is `swept_at - max_close` on the series' own rows, so it needs no
    clock but the writer's. Repair passes never move the watermark and are
    not frontier readings. FAIL per series (never one pooled maximum) when
    the newest `FRONTIER_MIN_STREAK` runs all truncated, the lag grew across
    the streak and stands above `FRONTIER_LAG_FLOOR_H`; it keeps failing
    until the budget is raised or the series is excluded on purpose.
    """
    from collector.sweep import PURGE_HORIZON_DAYS  # local: sweep is a heavy import

    name = "kalshi sweep frontiers keep up with their series"
    rows = conn.execute(
        """
        SELECT series, swept_at, max_close, status FROM sweep_log
        WHERE swept_at > ? - INTERVAL (?) DAY AND max_close IS NOT NULL
          AND coalesce(note, '') NOT LIKE 'repair pass%'
        ORDER BY series, swept_at
        """,
        [now, FRONTIER_WINDOW_D],
    ).fetchall()
    by_series: dict[str, list[tuple[datetime, float, str]]] = {}
    for series, swept_at, max_close, status in rows:
        lag_h = (swept_at - max_close).total_seconds() / 3600
        by_series.setdefault(series, []).append((swept_at, lag_h, status))

    horizon_h = PURGE_HORIZON_DAYS * 24.0
    receding: list[str] = []
    truncating: list[str] = []
    for series, runs in sorted(by_series.items()):
        streak = 0
        for _, _, status in reversed(runs):
            if status != "truncated":
                break
            streak += 1
        if not streak:
            continue
        first_at, first_lag, _ = runs[-streak]
        last_at, last_lag, _ = runs[-1]
        days = (last_at - first_at).total_seconds() / 86400
        rate = (last_lag - first_lag) / days if days > 0 else 0.0
        if streak < FRONTIER_MIN_STREAK or rate <= 0 or last_lag <= FRONTIER_LAG_FLOOR_H:
            truncating.append(f"{series} {last_lag:.0f}h behind after {streak} truncated run(s)")
            continue
        if last_lag >= horizon_h:
            fate = (
                f"PINNED at the {PURGE_HORIZON_DAYS} d purge horizon,"
                f" losing {rate:.1f} h of every day"
            )
        else:
            fate = f"reaches the {PURGE_HORIZON_DAYS} d purge horizon in {(horizon_h - last_lag) / rate:.0f} d"
        receding.append(
            f"{series} {last_lag:.0f}h behind, +{rate:.1f} h/day over {streak} truncated run(s), {fate}"
        )

    if receding:
        check(
            name,
            False,
            f"{len(receding)} series falling behind their own listings: "
            + "; ".join(receding)
            + (f" | truncated but not receding: {'; '.join(truncating)}" if truncating else "")
            + " — raise `sweep.SERIES_MAX_MARKETS` past the series' daily listing count,"
            " or exclude it by name",
        )
        return
    check(
        name,
        True,
        f"{len(by_series)} series swept in {FRONTIER_WINDOW_D} d, none receding"
        + (
            f"; truncated: {'; '.join(truncating)}"
            if truncating
            else "; none truncated on its last run"
        ),
    )


def qa_poly_tail_absorbed(conn, now: datetime) -> None:
    """Every polymarket tail that stopped early must have been out-fetched by
    a later sweep — either the archive holds MORE prints than the truncated
    pass returned, or a later sweep RUN re-visited the market and found the
    same tape.

    `trades_tail` has no retry ladder by decision (see the ledger at the top
    of `collector/venues/polymarket.py`): ~80 stops a run, 429s and 408s,
    absorbed because the next daily sweep re-fetches the same tail from
    offset 0. That decision is only as good as the absorber, and the absorber
    is a claim about DEPTH per market that the published count cannot test.
    This tests it.

    DEPTH ALONE CANNOT TEST IT, WHICH IS WHY THE RE-VISIT ORACLE IS HERE.
    The truncated pass archives the prints it did get, and nothing in this
    repo ever deletes from `trades`, so `archived >= worst` holds
    STRUCTURALLY — the only reading depth can ever produce is equality, and
    equality is ambiguous between the two cases that matter:

      * the tape really ends at the truncation boundary (`prints` is always a
        multiple of the 500-row page, so a tape of exactly 500 stops there
        and the offset-500 request that would have confirmed the end got a
        429 instead) — nothing was lost; or
      * the tape was longer and no pass ever completed it — those prints are
        gone for good.

    `poly_market_stats` separates them and was already in the archive:
    `poly_sweep` writes one row per ENUMERATED market per run, sharing that
    run's start instant, appended before the tail fetch. A row whose `ts` is
    after this market's LAST stop is therefore a run that re-visited the
    market and did NOT truncate it — if it had, that stop would be the last
    one. The comparison must be against the last stop and not the run that
    produced it: a sweep takes ~15h, so a stop's wall clock is always HOURS
    AFTER its own run's start instant, and `ts > last_stop` is what excludes
    the containing run.

    Measured over the whole recorded population on 2026-09-25 (1,299 markets,
    2026-09-06..24): 1,184 deeper and re-visited, 112 deeper on markets that
    closed and aged out of the sweep's window, 3 exactly equal and ALL THREE
    re-visited by later runs that found the same 500 prints, 0 shallower. The
    depth-only reading this replaces called those 3 a hole.

    A stop younger than POLY_TAIL_ABSORB_GRACE_H is EXCLUDED, not passed: the
    next sweep has not run yet, so the archive holds no evidence either way
    and calling that green would make the check loudest exactly when it knows
    least.
    """
    name = "polymarket truncated tails absorbed by a later sweep"
    n_stops = conn.execute("SELECT count(*) FROM poly_tail_stops").fetchone()[0]
    if not n_stops:
        # The poly_prices/news_items idiom: the table fills only once a sweep
        # runs with the recorder, so an archive that predates it stays green
        # rather than alarming about its own age.
        check(name, True, "no tail stops recorded yet")
        return

    rows = conn.execute(
        """
        WITH stopped AS (
            SELECT market_id, max(prints) AS worst, max(stopped_at) AS last_stop
            FROM poly_tail_stops
            WHERE stopped_at < ? - INTERVAL (?) HOUR
            GROUP BY market_id
        ), tape AS (
            SELECT market_id, count(*) AS n FROM trades WHERE venue='polymarket' GROUP BY 1
        )
        SELECT s.market_id, s.worst, COALESCE(t.n, 0) AS archived,
               (SELECT count(*) FROM poly_market_stats p
                 WHERE p.market_id = s.market_id AND p.ts > s.last_stop) AS later_runs
        FROM stopped s LEFT JOIN tape t ON t.market_id = s.market_id
        """,
        [now, POLY_TAIL_ABSORB_GRACE_H],
    ).fetchall()
    if not rows:
        check(name, True, f"{n_stops} stop(s) recorded, all inside the re-sweep grace")
        return

    # Shallower than the deepest truncated pass: impossible while nothing
    # deletes from `trades`, so it is an invariant breach and not a hole —
    # named apart because the remedy is different (something pruned the tape).
    shallower = [r for r in rows if r[2] < r[1]]
    # Equal AND never re-visited: the one reachable hole. The sweep stopped
    # coming back, so whether the tape ended at the boundary is now unknowable
    # and any prints past it are lost.
    stranded = [r for r in rows if r[2] == r[1] and not r[3]]
    if shallower or stranded:
        bits = []
        if stranded:
            worst = ", ".join(
                f"{r[0][:16]} {r[2]}={r[1]} prints, 0 later runs" for r in stranded[:4]
            )
            bits.append(
                f"{len(stranded)} of {len(rows)} truncated market(s) hold no more prints "
                f"than their deepest truncated pass returned AND were never re-visited "
                f"by a later sweep run: {worst}"
            )
        if shallower:
            bits.append(
                f"{len(shallower)} market(s) hold FEWER prints than a truncated pass "
                f"already returned, which nothing in this repo can do: "
                + ", ".join(f"{r[0][:16]} {r[2]}<{r[1]}" for r in shallower[:4])
            )
        check(name, False, "; ".join(bits))
        return

    deeper = [r for r in rows if r[2] > r[1]]
    revisited = [r for r in rows if r[2] == r[1] and r[3]]
    deepest = min((r[2] - r[1] for r in deeper), default=0)
    check(
        name,
        True,
        f"{len(rows)} truncated market(s) past the {POLY_TAIL_ABSORB_GRACE_H:g}h grace "
        f"all absorbed — {len(deeper)} out-fetched (thinnest margin +{deepest} prints), "
        f"{len(revisited)} re-visited by a later run at the same depth",
    )


def qa_poly_tail_stop_classes(conn, now: datetime) -> None:
    """The stop ledger's STATUS column, read: the #81 absorber (next sweep
    re-fetches a truncated tail) is licensed only for the classes it was
    measured on and at the rate it was measured at. A new class is a new
    failure with its own remedy (#154: 410 on every tail, 0 trades, errors
    0); the absorbed classes past the measured band are the absorber
    being asked for something nobody checked it can do. Both FAIL and the
    detail names the class. `qa_poly_tail_absorbed` cannot see either: it
    waits out a grace and then reads depth, and an endpoint-wide failure
    re-visits every market at the same (zero) depth (#98)."""
    name = "polymarket tail stops in the absorbed classes and band"
    rows = conn.execute(
        """
        SELECT status, count(*) FROM poly_tail_stops
        WHERE stopped_at >= ? - INTERVAL (?) HOUR
        GROUP BY status ORDER BY 2 DESC
        """,
        [now, POLY_TAIL_STOP_WINDOW_H],
    ).fetchall()
    total = sum(n for _, n in rows)
    by_class = ", ".join(f"{s if s is not None else 'none'} x{n}" for s, n in rows)
    foreign = [(s, n) for s, n in rows if s not in POLY_TAIL_STOP_CLASSES]
    if foreign:
        check(
            name,
            False,
            f"{sum(n for _, n in foreign)} of {total} stop(s) in the last "
            f"{POLY_TAIL_STOP_WINDOW_H:g}h carry a status outside the absorbed "
            f"classes {sorted(POLY_TAIL_STOP_CLASSES)}: {by_class} -- a class the "
            f"next-sweep re-fetch was never measured to absorb",
        )
        return
    over = [(s, n) for s, n in rows if n > POLY_TAIL_STOP_CLASS_BUDGET.get(s, total)]
    if over:
        check(
            name,
            False,
            f"{total} stop(s) in the last {POLY_TAIL_STOP_WINDOW_H:g}h ({by_class}): "
            + ", ".join(
                f"{s} x{n} against that class's own {POLY_TAIL_STOP_CLASS_BUDGET[s]} band edge"
                for s, n in over
            )
            + " -- the absorber is unmeasured for the class at this rate",
        )
        return
    if total > POLY_TAIL_STOP_BUDGET:
        check(
            name,
            False,
            f"{total} stop(s) in the last {POLY_TAIL_STOP_WINDOW_H:g}h ({by_class}) "
            f"against a {POLY_TAIL_STOP_BUDGET} band edge (worst measured clean day "
            f"446) -- the absorber is unmeasured at this rate",
        )
        return
    check(
        name,
        True,
        f"{total} stop(s) in the last {POLY_TAIL_STOP_WINDOW_H:g}h"
        + (f" ({by_class})" if rows else "")
        + f", budget {POLY_TAIL_STOP_BUDGET}",
    )


def read_signals_fetch(path: str) -> tuple[dict[str, datetime], datetime | None, int]:
    """Read the per-series ALFRED fetch sidecar: (last SUCCESSFUL fetch per
    series, newest run's stamp, malformed row count). Timestamps come back
    tz-aware; a naive one in the file is read as UTC, which is what
    `record_fetch` writes.

    Shared by `qa_signals_fetch` and `qa_econ_pull_live` on purpose — the two
    decide opposite questions against this one file (is a series being
    dropped / is the ingest landing at all), and a second parser is a second
    opinion about what the file says.
    """
    last_ok: dict[str, datetime] = {}
    newest_run: datetime | None = None
    malformed = 0
    p = Path(path)
    if p.exists():
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row["at"])
                outcomes = row["series"]
                if not isinstance(outcomes, dict):
                    raise ValueError("series")
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                malformed += 1
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
            newest_run = at if newest_run is None else max(newest_run, at)
            for sid, outcome in outcomes.items():
                if isinstance(outcome, dict) and outcome.get("ok"):
                    prev = last_ok.get(sid)
                    if prev is None or at > prev:
                        last_ok[sid] = at
    return last_ok, newest_run, malformed


def qa_econ_pull_live(conn, now: datetime, fetch_log: str = SIGNALS_FETCH_LOG) -> int | None:
    """Is the ALFRED pull still bringing vintages home at all?

    Returns the age in whole days of the newest ingested VINTAGE DATE, or
    None if nothing has ever been ingested — `qa_signals_fetch` uses it as
    the independent witness that decides an absent sidecar.

    Two deliberate choices, both explained at ECON_PULL_GAP_BUDGET_D:
    the age is measured on the vintage date recovered from `knowable_at`
    rather than on `knowable_at` itself (the stamp is pessimistically in
    the FUTURE, which is what made the old check print a negative age and
    pass), and it pools all series ON PURPOSE, because "did anything
    arrive" is the one question pooling answers honestly. It cannot see a
    single series being dropped; nothing archive-side can, which is why
    the sidecar exists.
    """
    name = "econ pull live (any series, last vintage date)"
    if not conn.execute("SELECT count(*) FROM econ_vintages").fetchone()[0]:
        # An empty table is MONOTONE (nothing in this repo deletes archive
        # rows — tests/test_qa_silent_guards.py derives that), so on a
        # deployment that never enabled the pull this early return is silent
        # on purpose: "was this feed ever turned on" is a deliberate choice.
        #
        # It is NOT silent when the pull is demonstrably running. The sidecar
        # is written by `record_fetch`, which `signals.main` calls BEFORE the
        # locked DuckDB write, so a fetch that succeeds and a write that never
        # lands leaves exactly this state — ok series in the sidecar, nothing
        # in the table — and `diff_vintages` cannot explain it, because on an
        # empty table every fetched observation is new. Then the silence would
        # hide the pull failing from the day it was installed, with no line to
        # miss: the archive-age witness is not available on a young deployment
        # and every econ check downstream reads "cannot decide" (EXP-1382).
        last_ok, newest_run, _ = read_signals_fetch(fetch_log)
        aware = now if now.tzinfo else now.replace(tzinfo=UTC)
        run_age_d = None if newest_run is None else (aware - newest_run).total_seconds() / 86400.0
        if last_ok and run_age_d is not None and run_age_d <= ECON_PULL_GAP_BUDGET_D:
            check(
                name,
                False,
                f"INGEST NEVER LANDED: econ_vintages is empty, but {fetch_log} records"
                f" {len(last_ok)} series fetched OK {run_age_d:.1f}d ago — the fetch half of"
                " the pull works and the archive write does not, so nothing econ-side has"
                " ever had anything to measure",
            )
        return None  # pre-first-pull archive: nothing to hold to a cadence
    # INTERVAL takes no placeholder in DuckDB; the offset is an int constant.
    last_vd = conn.execute(
        "SELECT max(cast(knowable_at - INTERVAL "
        f"{KNOWABLE_AT_STAMP_OFFSET_H:d} HOUR AS DATE)) FROM econ_vintages"
    ).fetchone()[0]
    age_d = (now.date() - last_vd).days
    check(
        name,
        age_d <= ECON_PULL_GAP_BUDGET_D,
        f"newest vintage date {last_vd:%Y-%m-%d}, {age_d}d ago, budget {ECON_PULL_GAP_BUDGET_D}d",
    )
    return age_d


def qa_signals_fetch(
    pull_age_d: int | None,
    path: str = SIGNALS_FETCH_LOG,
    series: list[str] | None = None,
    now: datetime | None = None,
) -> None:
    """Fail when an individual econ series has stopped being fetched.

    This is the question `econ pull live` structurally cannot reach.
    `collector.signals.fetch_alfred` retries three times and then moves on
    with the series simply absent from its result, so a series ALFRED has
    dropped (or whose CSV header changed, which makes `parse_vintage_csv`
    raise) produces no rows and no archive-visible trace. And no
    archive-side rule can recover it, because `econ_vintages` only gains a
    row when a value CHANGES: a monthly series that died and a monthly
    series that has not printed yet are the same table for a month.

    So the witness is the pull's own per-series outcome record, and an
    absent record is DECIDED rather than trusted — the same shape as
    `qa_collect_skips`, against a different witness:

      sidecar absent/stale, archive says the pull IS running  -> FAIL
                                                                (producer inert)
      sidecar absent/stale, archive says the pull is NOT
      running (or is unreadable)                              -> UNVERIFIED
      sidecar current                                         -> the per-series
                                                                 age check
    """
    now = now or datetime.now(UTC)
    naive_now = now.replace(tzinfo=None)
    name = "econ series all fetched, not just the fast ones"
    expected = series if series is not None else list(alfred.SERIES)
    # last successful fetch per series, over every run the sidecar holds
    last_ok, newest_run, malformed = read_signals_fetch(path)
    p = Path(path)
    tail = f", {malformed} malformed rows" if malformed else ""

    run_age_d = None if newest_run is None else (now - newest_run).total_seconds() / 86400.0
    producer_quiet = run_age_d is None or run_age_d > ECON_PULL_GAP_BUDGET_D
    if producer_quiet:
        # The archive is the independent witness: it is written by the same
        # run, through a different path (the DuckDB insert), so the two
        # disagree in exactly one case — the recorder is not running.
        if pull_age_d is not None and pull_age_d <= ECON_PULL_GAP_BUDGET_D:
            # A sidecar that has NEVER held a run is genuinely undecidable on
            # sight: "record_fetch is dead" and "record_fetch shipped an hour
            # ago and the 04:40Z pull has not fired yet" are the same file. So
            # the never-produced case gets the bounded-SKIP treatment (clock
            # starts at first observation, escalates once a pull cycle has
            # provably had time to run) rather than a red that is guaranteed
            # for the first day of its own life. A sidecar that HAS produced
            # and then went quiet needs no such grace.
            grace_h = _skip_age_h(_SIGNALS_FETCH_SECTION, naive_now)
            if run_age_d is None and (grace_h is None or grace_h < SKIP_MAX_AGE_H):
                _note_seen(_SIGNALS_FETCH_SECTION, naive_now)
                print(
                    f"SKIP  {name} — UNVERIFIED: {path} holds no run"
                    + ("" if p.exists() else " and does not exist")
                    + f"; the pull IS running (archive vintage {pull_age_d}d old), so this"
                    f" escalates to FAIL if no run is recorded within {SKIP_MAX_AGE_H:g}h"
                    + (f" (waiting {grace_h:.1f}h)" if grace_h is not None else "")
                    + tail,
                    flush=True,
                )
                _skipped.append(_SIGNALS_FETCH_SECTION)
                return
            check(
                name,
                False,
                f"PRODUCER INERT: the archive holds a vintage from {pull_age_d}d ago so the"
                f" pull IS running, but {path} holds"
                + (" no run" if run_age_d is None else f" nothing newer than {run_age_d:.1f}d")
                + ("" if p.exists() else " and does not exist")
                + f". record_fetch() is not running, so this check reads a file nothing"
                f" writes{tail}",
            )
            return
        print(
            f"SKIP  {name} — UNVERIFIED: {path} holds"
            + (" no run" if run_age_d is None else f" nothing newer than {run_age_d:.1f}d")
            + ("" if p.exists() else " (file absent)")
            + (
                " and the archive shows no econ vintages either, so the pull is neither"
                " proven alive nor proven dead"
                if pull_age_d is None
                else f" and the archive's newest vintage is {pull_age_d}d old, so the pull"
                " looks stopped too — nothing here is measured"
            )
            + tail,
            flush=True,
        )
        _skipped.append(_SIGNALS_FETCH_SECTION)
        return

    stale = sorted(
        (
            (sid, None if sid not in last_ok else (now - last_ok[sid]).total_seconds() / 86400.0)
            for sid in expected
        ),
        key=lambda t: (t[1] is not None, t[1]),
    )
    _record_ok(_SIGNALS_FETCH_SECTION, naive_now)
    bad = [(sid, a) for sid, a in stale if a is None or a > ECON_PULL_GAP_BUDGET_D]
    worst = "never" if stale[0][1] is None else f"{stale[0][1]:.1f}d"
    check(
        name,
        not bad,
        (
            f"{len(expected) - len(bad)}/{len(expected)} series fetched within"
            f" {ECON_PULL_GAP_BUDGET_D}d; oldest {stale[0][0]} {worst}"
            + (
                "; STALE "
                + ", ".join(f"{s}={'never' if a is None else f'{a:.1f}d'}" for s, a in bad)
                if bad
                else ""
            )
            + tail
        ),
    )


# An econ market and the vintage series it settles on: the offset from the
# market's close date back to the observation date the print reports, and
# the multiplier from `floor_strike` to the series' own unit (ALFRED holds
# both claims series in persons).
# KXJOBLESSCLAIMS closes Thursday 12:25Z, five minutes before the 12:30Z
# print of the week ending the previous Saturday (close - 5 days); strikes
# in persons.
# KXCONTCLAIMS closes Thursday 12:29Z before the same print, which reports
# continuing claims for the week ending the Saturday BEFORE that one (close
# - 12 days; measured from every title, "week ending Oct 3" on the 10-15
# close). Strikes are in THOUSANDS from 09-03 on (`T1660` = 1,660K); the
# 08-27 event was quoted in millions (`T1.75`), which is what the unit
# guard below exists to name -- a naive compare in persons is always true.
ECON_RESOLUTION_PAIRS: tuple[tuple[str, str, int, float], ...] = (
    ("KXJOBLESSCLAIMS", "ICSA", 5, 1.0),
    ("KXCONTCLAIMS", "CCSA", 12, 1000.0),
)
# A scaled strike further than this factor from the print is in the wrong
# UNIT (1.75 "million" scaled as thousands reads 1,750 against 1,716,000),
# and its result compare means nothing: it is reported as a unit failure,
# never as a settlement verdict either way. Weekly claims never move 2x.
ECON_STRIKE_UNIT_FACTOR = 2.0
# A first print is "captured" when its earliest vintage landed within this
# many days of the market's close. The next revision lands 7 days later, so
# anything inside this window IS the first print; the 9 events that settled
# before the pull existed carry only the revised value and are excluded by
# it (4 of those 9 would otherwise read as one crossed strike each).
ECON_FIRST_PRINT_WINDOW_D = 6


def qa_econ_resolution(conn, now: datetime) -> None:
    """Does the market settle on the FIRST print, as the vintage table holds it?

    Measured 2026-10-14 on the 10-13 backup (strategy-verdicts item 2): for
    every KXJOBLESSCLAIMS event whose first ICSA print the pull captured, the
    result equals `first_print >= floor_strike` on all 143 strikes. The 9
    pre-pull events, where only the REVISED value exists, show 4 with
    exactly one crossed strike -- the signature of an upward revision
    through a strike (13 of 13 captured first prints were revised up 1-3k
    the following week). So a latest-vintage join misgrades ~4 of 9 events,
    and the pre-registration queued for ~26 quoted events rests on this
    invariant holding. It fails on three things nothing else here watches:
    Kalshi changing its settlement source, the strike parse breaking, and
    the pull capturing a revised value as the first one.

    Per pair, the events reach the verdict only when their first print was
    captured; none captured is UNVERIFIED (watch), never a pass. A strike
    whose scaled value is not within `ECON_STRIKE_UNIT_FACTOR` of the print
    is a UNIT failure (the strike parse or the venue's quoting changed) and
    is kept out of the settlement compare, whose answer it would fake.
    """
    for series, series_id, offset_d, unit in ECON_RESOLUTION_PAIRS:
        name = f"econ market settles on the first print ({series} vs {series_id})"
        rows = conn.execute(
            f"""
            WITH ev AS (
                SELECT CAST(close_time AS DATE) AS d,
                       CAST(CAST(close_time AS DATE) - INTERVAL {offset_d:d} DAY AS DATE) AS obs
                FROM markets
                WHERE venue = 'kalshi' AND series = ? AND result IN ('yes', 'no')
                      AND strike_type = 'greater_or_equal'
                GROUP BY 1, 2
            ),
            fv AS (
                SELECT obs_date, arg_min(value, knowable_at) AS v0, min(knowable_at) AS k0
                FROM econ_vintages WHERE series_id = ? GROUP BY 1
            )
            SELECT ev.d, fv.v0,
                   (SELECT count(*) FROM markets m
                     WHERE m.venue = 'kalshi' AND m.series = ? AND m.result IN ('yes', 'no')
                       AND m.strike_type = 'greater_or_equal'
                       AND CAST(m.close_time AS DATE) = ev.d) AS strikes,
                   (SELECT count(*) FROM markets m
                     WHERE m.venue = 'kalshi' AND m.series = ? AND m.result IN ('yes', 'no')
                       AND m.strike_type = 'greater_or_equal'
                       AND CAST(m.close_time AS DATE) = ev.d
                       AND m.floor_strike * ? BETWEEN fv.v0 / ? AND fv.v0 * ?
                       AND ((m.result = 'yes') <> (fv.v0 >= m.floor_strike * ?))) AS mism,
                   (SELECT count(*) FROM markets m
                     WHERE m.venue = 'kalshi' AND m.series = ? AND m.result IN ('yes', 'no')
                       AND m.strike_type = 'greater_or_equal'
                       AND CAST(m.close_time AS DATE) = ev.d
                       AND NOT (m.floor_strike * ? BETWEEN fv.v0 / ? AND fv.v0 * ?)) AS unit_bad
            FROM ev JOIN fv ON fv.obs_date = ev.obs
            WHERE CAST(fv.k0 AS DATE) <= ev.d + INTERVAL {ECON_FIRST_PRINT_WINDOW_D:d} DAY
            ORDER BY ev.d
            """,
            [
                series,
                series_id,
                series,
                series,
                unit,
                ECON_STRIKE_UNIT_FACTOR,
                ECON_STRIKE_UNIT_FACTOR,
                unit,
                series,
                unit,
                ECON_STRIKE_UNIT_FACTOR,
                ECON_STRIKE_UNIT_FACTOR,
            ],
        ).fetchall()
        if not rows:
            # UNMEASURED, so a plain print (see `watch`): no event reached a
            # verdict, and "did not run" is the true thing to say.
            print(
                f"WATCH {name} — UNVERIFIED: no settled event whose first print the"
                f" vintage pull captured (within {ECON_FIRST_PRINT_WINDOW_D}d of the"
                " close) -- nothing to hold the rule to yet",
                flush=True,
            )
            continue
        strikes = sum(r[2] for r in rows)
        bad = [(r[0], r[1], r[3]) for r in rows if r[3]]
        unit_bad = [(r[0], r[1], r[4]) for r in rows if r[4]]
        check(
            name,
            not bad and not unit_bad,
            f"{len(rows)} event(s) / {strikes} strike(s) verified against the first print"
            + (
                "; MISMATCH on "
                + ", ".join(f"{d:%Y-%m-%d} (print {v:g}, {m} strike(s))" for d, v, m in bad)
                if bad
                else ", 0 mismatches"
            )
            + (
                "; UNIT (strike x"
                + f"{unit:g} not within {ECON_STRIKE_UNIT_FACTOR:g}x of the print) on "
                + ", ".join(f"{d:%Y-%m-%d} (print {v:g}, {u} strike(s))" for d, v, u in unit_bad)
                if unit_bad
                else ""
            ),
        )


def qa_tape_coverage(conn, now: datetime) -> None:
    """Settled+traded markets inside the retention window (~64d, use 55 to
    stay ahead of the boundary) must have a tape sweep — but a tail the
    sweeper is actively draining is WATCH, not FAIL (EXP-962). Three
    renderings, kept distinct:

      nothing unswept                             -> PASS
      unswept, sweeps landing, all inside grace   -> WATCH (draining tail)
      no sweep landed for > 26h, or any market
      unswept past its 30h grace                  -> FAIL (rot / stuck)

    Both FAILs are repairable (run the backfill; unstick the market), so
    unlike a capture hole they keep failing until repaired.
    """
    name = "trade tape covers retention window"
    uncovered = sorted(
        r[0]
        for r in conn.execute(
            """
            SELECT m.market_id FROM markets m
            WHERE m.venue='kalshi' AND m.result != ''
              AND m.close_time > ? - INTERVAL 55 DAY AND m.close_time < ? - INTERVAL 1 DAY
              AND EXISTS (SELECT 1 FROM candles c WHERE c.market_id = m.market_id AND c.volume > 0)
              AND NOT EXISTS (SELECT 1 FROM trades_swept s WHERE s.market_id = m.market_id)
            """,
            [now, now],
        ).fetchall()
    )

    # First-seen ledger. Age runs from when QA first OBSERVED the market
    # unswept, not from close_time — close_time would start the clock while
    # the market was still legitimately queued behind older work.
    state = _load_state()
    entry = state.setdefault("tape-coverage", {})
    seen = {m: t for m, t in (entry.get("first_seen") or {}).items() if m in set(uncovered)}
    for m in uncovered:
        seen.setdefault(m, now.isoformat())
    entry["first_seen"] = seen
    _save_state(state)

    if not uncovered:
        check(name, True, "0 traded markets unswept")
        return

    landed_age_h = conn.execute(
        "SELECT epoch(? - max(swept_at)) / 3600 FROM trades_swept", [now]
    ).fetchone()[0]

    def age_h(m: str) -> float:
        t = datetime.fromisoformat(seen[m])
        if t.tzinfo is not None:  # qa_archive's clock is naive UTC
            t = t.astimezone(UTC).replace(tzinfo=None)
        return (now - t).total_seconds() / 3600

    stuck = [m for m in uncovered if age_h(m) >= TAPE_DRAIN_GRACE_H]
    if landed_age_h is None or landed_age_h > TAPE_SWEEP_STALL_H:
        since = "never" if landed_age_h is None else f"{landed_age_h:.1f}h ago"
        check(
            name,
            False,
            f"{len(uncovered)} traded market(s) unswept and the last tape sweep landed "
            f"{since} (> {TAPE_SWEEP_STALL_H:g}h): the sweeper is not draining anything",
        )
    elif stuck:
        check(
            name,
            False,
            f"{len(stuck)} of {len(uncovered)} unswept market(s) sat past the "
            f"{TAPE_DRAIN_GRACE_H:g}h drain grace despite sweeps landing "
            f"{landed_age_h:.1f}h ago — stuck, not draining: " + ", ".join(stuck[:5]),
        )
    else:
        oldest = max(age_h(m) for m in uncovered)
        watch(
            name,
            f"{len(uncovered)} unswept but sweeps landed "
            f"{landed_age_h:.1f}h ago and the oldest has waited {oldest:.1f}h "
            f"(grace {TAPE_DRAIN_GRACE_H:g}h); draining tail, not rot",
        )


def journal_skip_exits(hours: float = 24.0, unit: str = COLLECT_UNIT) -> int | None:
    """How many cycles systemd saw exit 75 in the window; None if unreadable.

    None and 0 are DIFFERENT answers and the caller must keep them apart: an
    unreadable journal cannot testify that nothing skipped.
    """
    try:
        p = subprocess.run(
            [
                "journalctl",
                *user_scope(
                    [
                        "-u",
                        unit,
                        "--since",
                        f"{hours:g} hours ago",
                        "--grep",
                        r"Main process exited",
                        "-o",
                        "cat",
                        "--output-fields=MESSAGE",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # journalctl exits 1 with empty output when the filter matched nothing;
    # that is a real zero. Any other nonzero is an unreadable journal.
    if p.returncode not in (0, 1) or (p.returncode == 1 and p.stdout.strip()):
        return None
    return len(re.findall(rf"status={COLLECT_SKIP_EXIT}\b", p.stdout))


#: Sentinel: `journal_skips=None` must be able to MEAN "the journal was
#: unreadable", so it cannot double as "not supplied".
_QUERY_JOURNAL = object()


def qa_collect_spool(
    hours: float = 24.0,
    log_path: str = COLLECT_SPOOL_LOG,
    spool_dir: str = COLLECT_SPOOL_DIR,
    skip_path: str = COLLECT_SKIP_LOG,
    now: datetime | None = None,
) -> None:
    """Fail when a skipped cycle's rows were NOT recovered.

    `qa_collect_skips` counts the contention and always will. This counts
    the DATA, and the two answers differ: on 2026-09-10 seven cycles
    skipped between 07:08 and 07:36Z while the daily sweep held the
    archive, and all seven discarded a complete, correctly stamped fetch
    (426 Kalshi snapshots + 5,649 infos + 35 forecasts each) that a drain
    would have written minutes later.

    Four ways the recovery can be broken, and each is a FAILURE rather
    than a warning because each one means rows are gone:

      inert    a skip in the window with no `spooled` event beside it --
               `collector.spool` is not running, or its write failed and
               the cycle was lost at the source
      stuck    the oldest spooled cycle is older than
               COLLECT_SPOOL_STALE_H -- nothing is draining, and the cap
               will start dropping cycles
      dropped  the spool hit its cap and threw the oldest away
      bad      a payload could not be decoded against the live models and
               was quarantined (see collector/spool.py on why a partial
               apply is not offered)

    A quiet box passes cleanly and says so: an empty spool with no skips
    is the correct state, and unlike `qa_collect_skips` this check needs
    no UNVERIFIED rung, because the inert arm above decides the producer
    against a witness that a dead producer cannot write.
    """
    now = now or datetime.now(UTC)
    name = "skipped collector cycles are recovered from the spool"
    cutoff = now - timedelta(hours=hours)

    events = []
    malformed = 0
    lp = Path(log_path)
    if lp.exists():
        for line in lp.read_text().splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                at = datetime.fromisoformat(rec["at"])
            except (ValueError, KeyError, json.JSONDecodeError):
                malformed += 1
                continue
            if at >= cutoff:
                events.append((at, rec.get("event"), rec))
    tail = f", {malformed} malformed rows" if malformed else ""

    n = {e: sum(1 for _, ev, _ in events if ev == e) for e in ("spooled", "drained", "dropped")}

    # Skips are counted only from the moment the spool shipped; see
    # COLLECT_SPOOL_ARMED_AT for why that bound expires on its own.
    armed_cutoff = max(cutoff, COLLECT_SPOOL_ARMED_AT)
    skips = 0
    sp = Path(skip_path)
    if sp.exists():
        for line in sp.read_text().splitlines():
            if not line.strip():
                continue
            try:
                at = datetime.fromisoformat(json.loads(line)["at"])
            except (ValueError, KeyError, json.JSONDecodeError):
                continue
            if at >= armed_cutoff:
                skips += 1

    d = Path(spool_dir)
    # The spool's own listing: it names every payload form the drain reads.
    pending = spool.spooled(spool_dir)
    quarantined = sorted(d.glob("*.bad")) if d.is_dir() else []
    oldest_age_h = None
    if pending:
        try:
            oldest_age_h = (now.timestamp() - pending[0].stat().st_mtime) / 3600
        except OSError:
            oldest_age_h = None

    problems = []
    if skips > n["spooled"]:
        problems.append(
            f"PRODUCER INERT: {skips} skipped cycle(s) recorded in {skip_path} since "
            f"the spool shipped but only {n['spooled']} spooled event(s) in {log_path}"
            + ("" if lp.exists() else f" ({log_path} does not exist)")
        )
    if n["dropped"]:
        problems.append(f"{n['dropped']} cycle(s) DROPPED at the spool cap -- rows lost")
    if quarantined:
        problems.append(
            f"{len(quarantined)} unreadable payload(s) quarantined: "
            f"{', '.join(f.name for f in quarantined[:3])}"
        )
    if oldest_age_h is not None and oldest_age_h > COLLECT_SPOOL_STALE_H:
        problems.append(
            f"oldest spooled cycle is {oldest_age_h:.1f}h old (budget "
            f"{COLLECT_SPOOL_STALE_H:g}h) -- nothing is draining"
        )

    detail = (
        "; ".join(problems)
        if problems
        else (
            f"{n['spooled']} spooled / {n['drained']} drained in {hours:g}h, {len(pending)} pending"
        )
    )
    check(name, not problems, detail + tail)


def qa_collect_skips(
    hours: float = 24.0,
    path: str = COLLECT_SKIP_LOG,
    journal_skips: int | None | object = _QUERY_JOURNAL,
) -> None:
    """Fail when 5-min capture cycles are being dropped for the writer lock.

    Each skipped cycle is a hole in the snapshot tape AT THE TIME IT FELL --
    since 2026-09-10 a recoverable one (`collector.spool` buffers the fetched
    rows and the next cycle drains them), which changes nothing about this
    check: contention is a fact about the box worth failing on whether or not
    the rows were later replayed. Whether they WERE is `qa_collect_spool`. Over
    the 14 days to 2026-08-02 the collector's `flock -n` wrapper dropped
    421 of 3,706 cycles (11.4%) while the daily sweep held the lock across
    its whole multi-hour run, and NOTHING recorded it: the wrapper failed
    before python started, so no archive-reading instrument could see it.

    EXP-943 — AND THAT IS ALSO WHY THIS CHECK COULD NOT FIRE. The version
    written on 2026-08-02 treated an absent sidecar as a PASS ("no skips
    recorded"), which is the same rendering a genuinely quiet day gets. Those
    are not the same fact: for 14 days the file was absent because
    `record_skip()` never ran, and on 2026-08-03 it was absent because no
    cycle had needed to wait. An alarm whose producer is dead is strictly
    WORSE than no alarm, because the green line is then read as health.

    So absence is now DECIDED against an independent witness — systemd's own
    count of exit-75 cycles, which is journalled whether or not python ever
    reached `record_skip()`:

      journal says N>0 skipped, sidecar has fewer  -> FAIL: producer inert
      journal says 0, sidecar empty/absent         -> UNVERIFIED (a SKIP, not
                                                      a pass: neither witness
                                                      saw anything, so nothing
                                                      was measured)
      journal unreadable, sidecar empty/absent     -> UNVERIFIED
      sidecar has rows                             -> the RATE check, as before

    Pass `journal_skips` to inject the witness (tests); the default queries
    journalctl, and `None` means "could not read it", never "zero".
    """
    now = datetime.now(UTC)
    name = "collector cycles are not skipped for the lock"
    p = Path(path)
    recent = 0
    malformed = 0
    if p.exists():
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            try:
                at = datetime.fromisoformat(json.loads(line)["at"])
            except (ValueError, KeyError, json.JSONDecodeError):
                malformed += 1
                continue
            if (now - at).total_seconds() <= hours * 3600:
                recent += 1
    tail = f", {malformed} malformed rows" if malformed else ""

    witness = journal_skip_exits(hours) if journal_skips is _QUERY_JOURNAL else journal_skips
    if witness is not None and witness > recent:
        check(
            name,
            False,
            f"PRODUCER INERT: systemd journalled {witness} exit-{COLLECT_SKIP_EXIT} "
            f"(skipped) cycle(s) of {COLLECT_UNIT} in {hours:g}h but {path} holds "
            f"{recent}"
            + ("" if p.exists() else " and does not exist")
            + f". record_skip() is not running, so this check reads a file nothing "
            f"writes{tail}",
        )
        return
    if recent == 0:
        # Nothing was measured. Reporting that as a pass is the defect above.
        detail = (
            f"UNVERIFIED: no skip recorded in {path}"
            + ("" if p.exists() else " (file absent)")
            + (
                f" and the {COLLECT_UNIT} journal is unreadable, so the sidecar's "
                "producer is neither proven alive nor proven dead"
                if witness is None
                else f" and systemd journalled 0 exit-{COLLECT_SKIP_EXIT} cycles — "
                "consistent, but no cycle needed to wait out the lock, so "
                "production is untested"
            )
            + tail
        )
        # Deliberately NOT bounded by `_skip_age_h`: a system with no lock
        # contention for weeks is healthy, so ageing this SKIP into a failure
        # would manufacture the alarm fatigue the check exists to avoid. The
        # journal witness above is what catches a dead producer, and it does so
        # on the first cycle that actually skips.
        #
        # What the reader DOES get is the last time production was measured
        # (the rate check ran on a real row), so "untested" carries a date:
        # 26 days of this line after 08-07 could not say whether the producer
        # had been proven once or never. `scripts/probe_collect_skip.py`
        # forces one in-window lock-wait to refresh it.
        last = _last_ok(COLLECT_SKIP_SECTION)
        detail += (
            f"; production last measured {(now - last).total_seconds() / 3600:.0f}h ago "
            f"({last.isoformat(timespec='minutes')})"
            if last
            else "; production has never been measured on this host"
        )
        _skipped.append(COLLECT_SKIP_SECTION)
        print(f"SKIP  {name} — {detail}", flush=True)
        return
    check(
        name,
        recent <= COLLECT_SKIP_MAX_24H,
        f"{recent} skipped cycles in {hours:g}h (max {COLLECT_SKIP_MAX_24H})"
        + (
            f", producer proven alive against {witness} journalled exit-"
            f"{COLLECT_SKIP_EXIT} cycle(s)"
            if witness is not None
            else ""
        )
        + tail,
    )
    if recent <= COLLECT_SKIP_MAX_24H:
        _record_ok(COLLECT_SKIP_SECTION, now)


#: `collect.py`'s three per-source except branches print exactly these:
#: `[collect] kalshi {series}: {Exc}: ...`, `[collect] nws {station}: ...`,
#: `[collect] polymarket books: ...`. The source is the key; the exception
#: class is kept so the FAIL line says WHAT failed, not only how often.
_COLLECT_SOURCE_ERR_RE = re.compile(
    r"\[collect\] (kalshi \S+|nws \S+|polymarket books): ([A-Za-z_]\w*):"
)


def read_collect_source_errors(
    since: datetime, until: datetime
) -> dict[str, dict[str, int]] | None:
    """{source: {exception class: cycles}} from the collector's journal over
    [since, until), or None when the journal could not be read."""
    text = _journal(COLLECT_UNIT, since, until)
    if text is None:
        return None
    out: dict[str, dict[str, int]] = {}
    for ln in _journal_records(text):
        m = _COLLECT_SOURCE_ERR_RE.search(ln)
        if m:
            per = out.setdefault(m.group(1), {})
            per[m.group(2)] = per.get(m.group(2), 0) + 1
    return out


def read_archive_collect_source_errors(
    conn, now: datetime, hours: float = 24.0
) -> dict[str, dict[str, int]] | None:
    """{source: {exception class: cycles}} from `collect_cycles` over the last
    `hours`, keyed exactly as the journal reader keys it (`nws AUS`,
    `kalshi KXLOWTNYC`, `polymarket books`) so the two are interchangeable.

    None unless the table is OLDER than the window (its first row at or
    before `since`) -- not an empty dict, because a table born inside the
    window covers only part of it, and a map over part of a window read as
    the whole would pass the day the table shipped over an episode the
    journal still holds (the 10-22 AUS 21 would have read as PASS on 10-23).
    The witness has to cover the window it is asked about; until it does,
    the journal stays the witness. A source with rows and no error is a
    quiet source and is absent from the map; that absence is the whole
    reason the table exists (a series with no open market is NOT a failure).
    """
    since = now - timedelta(hours=hours)
    first = conn.execute("SELECT min(ts) FROM collect_cycles").fetchone()[0]
    if first is None or first > since:
        return None
    rows = conn.execute(
        "SELECT source || ' ' || name, error, count(*) FROM collect_cycles"
        " WHERE ts >= ? AND error IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2",
        [since],
    ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for src, exc, c in rows:
        out.setdefault(src, {})[exc] = c
    return out


def qa_collect_source_errors(
    hours: float = 24.0,
    now: datetime | None = None,
    errors: dict[str, dict[str, int]] | None = None,
) -> None:
    """One source of the collect cycle failing on every tick is invisible to
    every archive check (mistakes #133, 2026-10-22): the cycle fetches each
    Kalshi series, each NWS station and the Polymarket books under its OWN
    except, exits 0, and the tables stay fresh off the sources that worked.
    NWS AUS pulled nothing for 21 consecutive ticks and the only witness was
    `'errors': 1` on the cycle line, read by hand. The per-station NWS check
    in `_archive_checks` closes that one table; this closes the CLASS, for
    every source the except branches name, from the lines they print.

    Since 2026-10-23 the cycle writes its own account to `collect_cycles`
    (one row per source per cycle, the exception class on failure), read by
    `_archive_checks` into `_archive_source_errors`; this check prefers that
    map and falls back to the journal scrape only for a window the table
    does not cover. An unreadable journal on the fallback path is a SKIP,
    never a pass (`read_batch_runs`' rule).
    """
    now = now or datetime.now(UTC)
    name = f"collect sources each failing <= {COLLECT_SOURCE_ERR_MAX_24H} cycles in {hours:g}h"
    # The archive's own account first (`collect_cycles`, read by
    # `_archive_checks` under its hold); the journal scrape only for a
    # window the table does not cover. The line names which one it read.
    witness = "given"
    if errors is None and _archive_source_errors is not None:
        errors, witness = _archive_source_errors, "archive"
    if errors is None:
        errors = read_collect_source_errors(now - timedelta(hours=hours), now)
        witness = "journal"
    if errors is None:
        _skipped.append(COLLECT_SOURCE_ERR_SECTION)
        print(f"SKIP  {name} — {COLLECT_UNIT} journal unreadable", flush=True)
        return
    totals = {src: sum(per.values()) for src, per in errors.items()}
    over = sorted(
        (src for src, n in totals.items() if n > COLLECT_SOURCE_ERR_MAX_24H),
        key=lambda src: -totals[src],
    )
    if over:
        detail = "FAILING " + ", ".join(
            f"{src} {totals[src]} cycle(s) ({'/'.join(sorted(errors[src]))})" for src in over
        )
    else:
        detail = (
            f"{len(totals)} source(s) errored at all, worst {max(totals.values())} cycle(s)"
            if totals
            else "no source error line"
        )
    check(name, not over, f"{detail} [{witness}]")
    if not over:
        _record_ok(COLLECT_SOURCE_ERR_SECTION, now)


def journal_stream_flush_fails(
    since: datetime,
    now: datetime,
    grace_s: float = STREAM_STALL_GRACE_S,
    unit: str = STREAM_UNIT,
) -> int | None:
    """Failed-flush LINES the daemon journalled in the window; None if the
    journal could not be read.

    The independent witness that makes an EMPTY ledger decidable, exactly as
    `journal_skip_exits` does for the skip sidecar: the `flush FAILED` line is
    printed one statement before the ledger is appended, so the two disagree in
    precisely one case -- the ledger's producer is not running.

    **THE TWO COUNTS ARE IN DIFFERENT NAMESPACES AND ARE NEVER COMPARED BY
    SIZE.** This counts FAILED FLUSHES; the ledger counts EPISODES, and one
    episode of a 30-minute stall is 120 of these lines. Only the zero/non-zero
    split carries information across the two, which is the same mistake class
    as #53 (a name absent from one set for two opposite reasons).

    `grace_s` ends the window EARLY, because an episode in progress has
    journalled its failures and cannot yet have written a closed record. Once
    it passes `streamd.STALL_HEARTBEAT_S` it writes an `open` one, so a grace
    of that plus a flush interval makes "journalled but not in the ledger"
    mean inert and nothing else.

    `since` is the caller's, not a window computed here, because the honest
    start is the LATER of the window and the ledger's own epoch (see
    `stall_epoch`). A failure the daemon journalled before it armed is not
    evidence about a producer that did not yet exist.
    """
    text = _journal(unit, since, now - timedelta(seconds=grace_s))
    if text is None:
        return None
    return text.count(STREAM_FLUSH_FAIL_MARK)


def read_stall_episodes(path: str, hours: float, now: datetime) -> tuple[list[dict], int]:
    """In-window episodes (longest record per episode) and a malformed count.

    Keyed on `started`, taking the LONGEST record: an episode that outran
    `STALL_HEARTBEAT_S` wrote one or more `open` records before its `closed`
    one, and all of them describe the same stall. Taking the longest rather
    than the last is deliberate -- it is correct for the episode whose closed
    record never arrived (daemon killed mid-stall), where the heartbeats are
    all the evidence there will ever be.
    """
    p = Path(path)
    if not p.exists():
        return [], 0
    best: dict[str, dict] = {}
    malformed = 0
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            at = datetime.fromisoformat(rec["at"])
            if rec.get("state") == "armed":
                continue  # an epoch mark, not an episode; see `stall_epoch`
            key = str(rec["started"])
            dur = float(rec["duration_s"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            malformed += 1
            continue
        if (now - at).total_seconds() > hours * 3600:
            continue
        prev = best.get(key)
        if prev is None or dur > float(prev["duration_s"]):
            best[key] = rec
    return sorted(best.values(), key=lambda r: str(r["started"])), malformed


def stall_arm_times(path: str) -> list[datetime]:
    """Every instant the ledger's producer announced itself, oldest first.

    One `armed` record per daemon START, so this is also the ledger's own
    list of restarts -- the only thing in the file that says an episode's
    writer stopped existing (see `stall_died_open`).

    Read across the WHOLE file, never the reader's window: a daemon that has
    been up for 30 days armed once, 30 days ago, and that is exactly the case
    where the epoch matters least and a windowed lookup would lose it.
    """
    p = Path(path)
    if not p.exists():
        return []
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return []
    arms: list[datetime] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if rec.get("state") != "armed":
                continue
            arms.append(datetime.fromisoformat(rec["at"]))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
    return sorted(arms)


def stall_epoch(path: str) -> datetime | None:
    """When the ledger's producer last announced itself, or None."""
    arms = stall_arm_times(path)
    return arms[-1] if arms else None


def stall_died_open(episodes: list[dict], arms: list[datetime]) -> list[dict]:
    """The episodes whose daemon DIED inside them, taking its buffer along.

    Three things end an episode and the ledger tells them apart by what the
    daemon lived to write:

      a flush landed          `closed`
      a shutdown ran          `open` with `interrupted` and a `handoff` count
                              (the SIGTERM path: `streamd._final_drain`)
      the process was killed  NOTHING. A cgroup OOM kill, SIGKILL or a host
                              reset runs no handler, so the last thing on
                              disk is the newest 300 s heartbeat -- a plain
                              `open` record -- and then the next boot's
                              `armed`.

    So a plain `open` record with a daemon start after it is a buffer that
    never reached the archive, the sidecar or a snapshot: at least
    `peak_pending` rows as of that heartbeat (a stalled buffer only grows,
    or sits at SPILL_CAP), plus whatever arrived between the heartbeat and
    the kill, which nothing counted.

    WHY THIS HAD TO BE WRITTEN DOWN. The verdict was on `spilled` alone, on
    the premise that a stall inside the buffer loses nothing -- true only
    while the daemon outlives the stall. On 2026-12-01 the disk went under
    the write floor, where the flush is refused BEFORE the write and the
    buffer is deliberately not spilled (there is no disk to spill to); it
    grew to the 4G cgroup cap and the kernel killed the daemon, 26 times in
    9 h 37 min, 5.2M-7.7M rows held at each last heartbeat. `spilled` was 0
    in every record, and the 12-02 run printed PASS with `26 never recorded
    an end` in a subordinate clause (mistakes #266). The row that says the
    daemon was dead is the one the dead daemon cannot write -- #100's shape,
    one ledger over.

    An `open` record with NO later start is not judged here: the stall may
    simply still be running. That daemon is either alive (and will close or
    heartbeat it) or down now, which `stream fresh` reports.

    RESOLUTION: the first heartbeat is written `streamd.STALL_HEARTBEAT_S`
    (300 s) into an episode, so a daemon killed inside the first 300 s of a
    stall leaves no episode at all and is invisible here. Its lost minutes
    are still in `stream_gaps` as `daemon_start` downtime.
    """
    died = []
    for e in episodes:
        if e.get("state") != "open" or e.get("interrupted"):
            continue
        at = datetime.fromisoformat(e["at"])
        if any(a > at for a in arms):
            died.append(e)
    return died


def qa_stream_stalls(
    hours: float = 24.0,
    path: str | None = None,
    journal_fails: int | None | object = _QUERY_JOURNAL,
    now: datetime | None = None,
) -> None:
    """Fail when a streamd flush stall pushed rows out of memory to the sidecar.

    A stall is the stream archive being unwritable while the firehose keeps
    arriving (~250 rows/s into the buffer -- books AND trades, see
    `StreamStore.BUFFER_ROWS_PER_S`; the ~105 ev/s once quoted here is the
    trade channel alone), i.e. the daemon holding the tape in RAM. Until the
    ledger landed, the ONLY record of one was a journal line per failed flush:
    no end time, no aggregate, and gone at the host's retention. Seven days of
    it (2026-09-04..11) measured the distribution this check now watches -- 101
    episodes, median 15s, tail 1756-1876s, and two episodes at the spill cap.

    THAT MEDIAN IS THE INSTRUMENT, NOT THE ARCHIVE. 15s is `FLUSH_SECS`: the
    ledger sees a hold only by attempting a flush, so a median episode is one
    failed attempt and its span is the sampling period. Which is harmless for
    the verdict below -- it is on the SPILL -- and is why every duration this
    check PRINTS carries `_hold_phrase`. Do not compare short durations, here
    or across passes; the holder's `attach_wait.held_s` is the only number
    with resolution at that end (mistakes #91, #92).

    The verdict is on what LEFT MEMORY UNSAFELY, not the duration: rows moved
    to the sidecar at SPILL_CAP, and -- since 2026-12-02 -- a buffer that died
    with a killed daemon (`stall_died_open`). A stall inside the buffer that
    the daemon OUTLIVES
    loses nothing and is a normal consequence of a legitimate long reader (the
    poly sweep runs ~7h; a duckdb READ-ONLY handle takes a shared lock the
    writer cannot get past, so every long reader is a candidate). Past
    `SPILL_CAP` the oldest rows move to a JSONL sidecar whose torn-append path
    is a known archive-hole class, and that boundary is the daemon's own
    declared one, not a number invented by this check.

    A SHUTDOWN HANDOFF is not that. When the final drain fails or is declined,
    streamd moves the WHOLE buffer to the sidecar -- or, when a flush still
    holds the store, to a fresh snapshot file the next boot adopts into it
    (2026-10-14, mistakes #119) -- so a restart landing mid-stall does not
    drop it (before 2026-09-12 it did, silently, on every `systemctl
    restart` -- SIGTERM never reached the drain at all). Those rows carry a
    `handoff` count and are reported, never failed on: the alarm would fire
    exactly when the safety net held, which is the alarm-fatigue trap
    `qa_collect_skips` refuses to set. The cap arm still sees a capped episode
    that a restart interrupted, because `handoff` is SUBTRACTED from `spilled`
    rather than replacing it.
    """
    now = now or datetime.now(UTC)
    name = "streamd flush stalls stay inside the buffer"
    ledger = path or STREAM_STALL_LOG
    episodes, malformed = read_stall_episodes(ledger, hours, now)
    tail = f", {malformed} malformed rows" if malformed else ""
    # The window the WITNESS may testify about: never earlier than the epoch,
    # so a restart (or a promote that has not restarted the daemon yet) cannot
    # make yesterday's journalled failures indict today's producer.
    #
    # THE EPOCH BOUNDS THE LIVENESS ARM ONLY, NEVER THE REPORT. Until
    # 2026-10-14 the episode list itself was cut at the epoch, and a restart
    # is exactly what writes the records this check exists to read: a
    # shutdown `handoff` is written at SIGTERM and the next boot's `armed`
    # record lands seconds later, so every handoff in this ledger's history
    # sat BEFORE the epoch and the "rescued, not lost" clause below was
    # unreachable in production (the test that covered it fed a ledger with
    # no `armed` record at all). Measured 2026-10-14 10:00Z: the 03:06Z
    # poweroff handoff and a 03:33Z episode at 95% of SPILL_CAP, both before
    # the 09:05Z promote restart, and the run printed "2 episode(s) in 24h"
    # (mistakes #120). The producer question is "did the daemon that is
    # running now write what it journalled", and that is what the epoch is
    # for; what the archive lost is a fact about the archive, whichever
    # incarnation lost it, and is reported over the whole window.
    arms = stall_arm_times(ledger)
    epoch = arms[-1] if arms else None
    since = now - timedelta(hours=hours)
    if epoch is not None and epoch > since:
        since = epoch
    recent = [e for e in episodes if epoch is None or datetime.fromisoformat(e["at"]) >= epoch]
    witness = (
        journal_stream_flush_fails(since, now) if journal_fails is _QUERY_JOURNAL else journal_fails
    )

    if not recent and (witness or not episodes):
        if witness:
            check(
                name,
                False,
                f"PRODUCER INERT: {STREAM_UNIT} journalled {witness} failed flush(es) since "
                f"{since:%m-%d %H:%M}Z but {ledger} holds no episode"
                + (
                    f" (producer armed {epoch:%m-%d %H:%M}Z)"
                    if epoch
                    else " and has never been armed — the running daemon predates the ledger"
                )
                + f". This check reads a file nothing writes{tail}",
            )
            return
        detail = (
            f"UNVERIFIED: no stall episode recorded in {ledger}"
            + (
                " and the daemon's journal is unreadable, so the ledger's producer is "
                "neither proven alive nor proven dead"
                if witness is None
                else " and the daemon journalled no failed flush — consistent, but no "
                "flush lost the archive lock in the window, so production is untested"
            )
            + tail
        )
        _note_seen(_STREAM_STALL_SECTION, now)
        _skipped.append(_STREAM_STALL_SECTION)
        print(f"SKIP  {name} — {detail}", flush=True)
        return

    def _cap_rows(e: dict) -> int:
        return int(e.get("spilled") or 0) - int(e.get("handoff") or 0)

    def _held_by(eps: list[dict], sep: str) -> str:
        """`<sep>held by <unit>, <unit>` over `eps`, or "" when none is named.

        Empty rather than "unknown" for an episode written before the daemon
        resolved holders (2026-09-25) and for one whose error named no live
        PID: both are absence of evidence, and a check that printed "held by
        unknown" would read as a finding about the holder instead of about
        the record. Distinct across the episodes, first-seen order kept --
        the ledger's own order is the order they arrived in.
        """
        seen: list[str] = []
        for e in eps:
            for h in e.get("holders") or []:
                if h not in seen:
                    seen.append(h)
        return f"{sep}held by {', '.join(seen)}" if seen else ""

    def _hold_phrase(e: dict) -> str:
        """`, hold >= Ns` / the reason there is no such number, for `e`.

        An episode's `duration_s` is the SPAN between the failed flush that
        opened it and the success that closed it, and streamd learns the
        archive is unwritable only by attempting a flush. So the span is the
        hold rounded up to the next sampling point, and for a single-fail
        episode it is a constant that carries no hold at all: measured
        2026-09-27, 254 of this ledger's 275 closed episodes span 18.56s
        +/- 1.63s, and three holds of ~0.1s, 7.141s and ~0.1s that morning
        were indistinguishable here. Printing that as "longest 19s" invites
        the reading that the archive was unwritable for 19 seconds.

        AND THE SPAN IS NOT AN UPPER BOUND ON THE HOLD EITHER -- #92 said it
        was. A flush with an empty buffer does not open the file at all, so
        it neither opens an episode nor (since EXP-1390) closes one: an
        episode BEGINS at the first flush that had rows to write, however
        long after the lock was taken that is. The 2026-09-29 02:29Z QA run
        held `hyxstream.duckdb` 819.0s by its own clock and this ledger
        recorded a 592.5s span. Only the holder measures a hold.

        The resolution to difference against is `sample_gap_max_s`, MEASURED
        per episode, not `period_s`, which is only what the flusher sleeps
        (measured 2026-09-29: 15.2s to 93.0s observed against a 15.0s
        constant). Records before 2026-09-29 carry only the constant and are
        said to be nominal.

        `hold_lower_s` absent means the record predates the field (2026-09-27)
        -- said so explicitly rather than derived from `fails`, because the
        period it would have to be multiplied by is exactly what those records
        do not carry. Absent is unknown, never 0.0: mistakes #91, one ledger
        over.
        """
        lower = e.get("hold_lower_s")
        if lower is None:
            return ", hold unresolved (record predates the bound)"
        if float(lower) <= 0:
            gap = e.get("sample_gap_max_s")
            period = e.get("period_s")
            retry = e.get("retry_s")
            if gap:
                res = f"{float(gap):.0f}s measured sampling gap"
            elif retry:
                # A single refusal the flusher retried early (EXP-1391,
                # `streamd.LOCK_RETRY_SECS`): the floor under this span is
                # the retry delay, not the period the record also carries.
                res = f"{float(retry):g}s lock retry"
            elif period:
                res = f"{float(period):.0f}s nominal flush period"
            else:
                res = "flush period"
            return f", hold unresolved below the {res}"
        return f", hold >= {float(lower):.0f}s"

    spilled = [e for e in episodes if _cap_rows(e) > 0]
    handoff = [e for e in episodes if int(e.get("handoff") or 0) > 0]
    longest = max(episodes, key=lambda e: float(e["duration_s"]))
    peak = max(int(e.get("peak_pending") or 0) for e in episodes)
    open_n = sum(1 for e in episodes if e.get("state") == "open")
    died = stall_died_open(episodes, arms)
    shut_n = sum(1 for e in episodes if e.get("state") == "open" and e.get("interrupted"))
    # The three ways an episode goes unclosed, as counts that PARTITION
    # `open_n` -- one bare number here read as a footnote on the day it was
    # 26 dead buffers.
    open_split = (
        f" ({len(died)} with the daemon dead inside it, {shut_n} at a shutdown that "
        f"wrote its handoff, {open_n - len(died) - shut_n} with no restart after it)"
    )
    shape = (
        f"{len(episodes)} episode(s) in {hours:g}h; longest {float(longest['duration_s']):.0f}s span "
        f"({longest['started'][:16]}Z"
        + (", still open when last written" if longest.get("state") == "open" else "")
        + _held_by([longest], ", ")
        + _hold_phrase(longest)
        + f"), peak {peak} rows held"
        + (f", {open_n} never recorded an end{open_split}" if open_n else "")
        + (
            f", {sum(1 for e in episodes if float(e['duration_s']) >= STREAM_STALL_REPORT_S)} over "
            f"{STREAM_STALL_REPORT_S:.0f}s"
            if any(float(e["duration_s"]) >= STREAM_STALL_REPORT_S for e in episodes)
            else ""
        )
        + (
            f", {len(handoff)} shutdown handoff(s) carrying "
            f"{sum(int(e['handoff']) for e in handoff)} row(s) to the sidecar for the "
            "next boot (rescued, not lost)"
            if handoff
            else ""
        )
        + tail
    )
    problems: list[str] = []
    if died:
        lost = sum(int(e.get("peak_pending") or 0) for e in died)
        first, last = died[0], died[-1]
        problems.append(
            f"{len(died)} episode(s) ended in the daemon's DEATH with no handoff: at least "
            f"{lost} buffered row(s) died with it (each episode's last heartbeat; rows that "
            f"arrived after it are uncounted), {first['started'][:16]}Z"
            + (f"..{last['started'][:16]}Z" if len(died) > 1 else "")
            + _held_by(died, " — ")
        )
    if spilled:
        rows = sum(_cap_rows(e) for e in spilled)
        problems.append(
            f"{len(spilled)} episode(s) hit SPILL_CAP and moved {rows} row(s) out of memory "
            f"to the sidecar{_held_by(spilled, ' — ')}"
        )
    if problems:
        check(name, False, "; ".join(problems) + f" — {shape}")
        return
    check(name, True, shape)
    _record_ok(_STREAM_STALL_SECTION, now)


@dataclass
class NightCapture:
    """One 23:00-04:00Z fade window's capture record.

    `starts`/`completions` are None when the journal could not testify about
    that night at all. None is NOT zero: a night nobody watched must not be
    rendered as a clean night, which is the same defect EXP-943 closed for the
    skip sidecar.
    """

    date: str  # date of the 23:00Z edge, UTC
    starts: int | None
    completions: int | None
    sweep_in_window: bool | None = None  # was the poly sweep still running?
    #: Cycles the CADENCE owes this window (60), or None when journald no
    #: longer retains the window's opening minutes -- in which case a slot with
    #: no activation cannot be told from a slot nobody kept the record of, and
    #: this record makes no claim about non-activation at all. None is again NOT
    #: zero, for the same reason as above.
    slots: int | None = None

    @property
    def measured(self) -> bool:
        return self.starts is not None and self.completions is not None and self.starts > 0

    @property
    def holes(self) -> int:
        """Cycles that STARTED and never emitted their payload line."""
        if not self.measured:
            return 0
        return max(0, int(self.starts) - int(self.completions))

    @property
    def missed(self) -> int:
        """Slots the timer never fired in at all -- the term `starts -
        completions` cannot carry, because such a slot is absent from both."""
        if not self.measured or self.slots is None:
            return 0
        return max(0, self.slots - int(self.starts))

    @property
    def lost(self) -> int:
        """Every cycle this window was owed and did not archive."""
        return self.holes + self.missed

    @property
    def expected(self) -> int:
        """The denominator to publish: the cadence's count when it is known,
        and otherwise the activations -- never a silent mix of the two."""
        return self.slots if self.slots is not None else int(self.starts or 0)


def _journal(unit: str | None, since: datetime, until: datetime) -> str | None:
    """Raw journal text for `unit` in [since, until), or None if unreadable.

    `unit=None` asks the whole user journal, which is a different question and
    has one caller: RETENTION. Unit-scoped silence cannot separate a unit that
    did not run from an interval journald has rotated away, and those two must
    never read the same.
    """
    try:
        p = subprocess.run(
            [
                "journalctl",
                *user_scope(
                    [
                        *(() if unit is None else ("-u", unit)),
                        "--since",
                        since.strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "--until",
                        until.strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "-o",
                        "short-iso",
                        "--no-pager",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode not in (0, 1):
        return None
    return p.stdout


#: `-o short-iso` puts the record's own timestamp first, with an offset. Kept
#: separate from the two content patterns below so a line that is not a journal
#: record at all (a `-- No entries --`, a boot marker) is skipped rather than
#: mis-timed.
_JOURNAL_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d))\s")
_COLLECT_START_RE = re.compile(r"Starting hyxlab 5-min collector")
#: A cycle counts as CAPTURED only when its python emitted this payload line.
#: The marker predates and survives the `flock -n` wrapper removal, so a window
#: is comparable across both eras; counting exit codes instead would silently
#: stop working when the failure mode changes.
_COLLECT_DONE_RE = re.compile(r"\[collect\] \d{4}-\d\d-\d\dT")


def _journal_records(text: str) -> list[str]:
    """The lines of `text` that are actually journal RECORDS.

    Because `journalctl -o short-iso` writes the human sentinel
    `-- No entries --` to STDOUT when it matched nothing, so a truthiness test
    on its output reads an empty journal as content. MEASURED, EXP-1386: the
    fade-window check's sweep attribution (`bool(sweep.strip())`) was therefore
    True for every window ever examined -- seven QA runs 09-21..09-27 each
    printed `hyxlab-poly-sweep.service was still running inside 7 window(s)`
    while `journalctl -o cat` over those same windows returns ZERO lines. 7 of 7
    every single day is the signature of a constant, and on a breach night it
    would have appended `while the poly sweep was still running` to a hole the
    sweep had nothing to do with: a false ATTRIBUTION, which is worse than a
    missing one.

    One predicate, because the same sentinel defeats every yes/no question asked
    of this output. Counting callers are immune and stay as they are.
    """
    return [ln for ln in text.splitlines() if _JOURNAL_TS_RE.match(ln)]


def _pair_collect_cycles(text: str, start: datetime, end: datetime) -> tuple[int, int]:
    """(started, completed) for the cycles BELONGING to [start, end).

    Paired in journal order rather than counted separately, because the two
    counts have different edges the moment a cycle straddles one. A cycle
    belongs to the window that its ACTIVATION falls in -- one owner, so no
    cycle is counted twice and none is dropped -- and its payload line is
    accepted wherever it lands, which is what `FADE_WINDOW_PAIR_GRACE_S` buys.

    A `Starting` line arriving while a cycle is still open closes the previous
    one unpaired: that is a cycle which ran and emitted no payload, i.e. exactly
    the hole this function is here to count.
    """
    started = completed = 0
    open_inside: bool | None = None  # None = no cycle open
    for line in text.splitlines():
        m = _JOURNAL_TS_RE.match(line)
        if m is None:
            continue
        if _COLLECT_START_RE.search(line):
            open_inside = start <= _parse_journal_ts(m.group(1)) < end
            started += open_inside
        elif _COLLECT_DONE_RE.search(line) and open_inside is not None:
            completed += open_inside
            open_inside = None
    return started, completed


def _parse_journal_ts(text: str) -> datetime:
    """A `short-iso` stamp as UTC. journald renders local time with an offset."""
    return datetime.fromisoformat(text.replace(",", ".")).astimezone(UTC)


def _journal_retains(since: datetime, until: datetime) -> bool | None:
    """Does journald still hold ANY record in [since, until)?

    The discriminator that makes a missing activation reportable. A fade window
    whose opening minutes have rotated out of the journal cannot distinguish a
    timer that did not fire from a record nobody kept, so such a window claims
    nothing about non-activation (`slots=None`) instead of inventing 60 losses.
    Asked of the whole user journal because retention is journald's property,
    not a unit's, and this box's daemons log continuously; and asked at the
    window's FRONT because rotation trims the oldest end, so coverage there
    implies coverage throughout.
    """
    text = _journal(None, since, until)
    return None if text is None else bool(_journal_records(text))


def read_fade_windows(nights: int = FADE_WINDOW_NIGHTS, now: datetime | None = None) -> list:
    """Measure the last `nights` fade windows from systemd's journal.

    Counted from the journal rather than the archive on purpose: a cycle that
    loses the writer lock writes NOTHING, so the archive cannot report its own
    holes, and the archive is exactly what the sweep has locked.

    Three numbers per window, and they answer three different questions --
    which is the point, because the original two collapsed two of them:

      `slots`       what the CADENCE owed the window (60), or None where
                    journald no longer retains it. A slot with no activation
                    at all is invisible to `starts - completions`.
      `starts`      activations whose cycle BELONGS to this window, paired
                    across both edges (`_pair_collect_cycles`).
      `completions` those that emitted their `[collect] <iso> {...}` payload.

    The journal is read one cadence wide of each edge so the pairing can see a
    straddling cycle's other end; window membership is still decided by the
    activation, so no cycle belongs to two windows.
    """
    now = now or datetime.now(UTC)
    cadence = timedelta(minutes=FADE_WINDOW_CADENCE_MIN)
    grace = timedelta(seconds=FADE_WINDOW_PAIR_GRACE_S)
    out = []
    for i in range(nights, 0, -1):
        start = (now - timedelta(days=i)).replace(
            hour=FADE_WINDOW_START_H, minute=0, second=0, microsecond=0
        )
        end = (start + timedelta(days=1)).replace(hour=FADE_WINDOW_END_H)
        if end > now:
            continue
        text = _journal(COLLECT_UNIT, start - grace, end + grace)
        if text is None:
            out.append(NightCapture(f"{start:%Y-%m-%d}", None, None, None))
            continue
        starts, done = _pair_collect_cycles(text, start, end)
        sweep = _journal(SWEEP_UNIT, start, end)
        retained = _journal_retains(start, start + cadence)
        out.append(
            NightCapture(
                f"{start:%Y-%m-%d}",
                starts,
                done,
                None if sweep is None else bool(_journal_records(sweep)),
                int((end - start) / cadence) if retained else None,
            )
        )
    return out


def qa_fade_window_capture(
    nights: int = FADE_WINDOW_NIGHTS,
    records: list | None = None,
    now: datetime | None = None,
) -> None:
    """Fail when the 23:00-04:00Z snapshot tape loses cycles.

    EXP-960. `hyxlab-poly-sweep` is a ~14h oneshot on a 24h cadence: over the
    14 runs journalled 07-20..08-02 the eleven clean ones took 13.685-15.771h
    (median 14.44h, sd 0.64h) from 05:00Z, ending 18:42-20:47Z — 2.2 to 4.3h
    clear of the fade window. But the right tail is FAT, not drifting (OLS over
    the eleven: -0.055 h/run, r=-0.27 — if anything shortening): on 2026-07-29
    a run of Polymarket API stalls (measured gaps between progress lines of
    9,314s / 6,440s / 6,062s with the price counter frozen) stretched it to
    24h21m, ending 05:22Z — straight through the whole window.

    MEASURED CONSEQUENCE, and it is why the alarm is here and not on the
    duration: the sweep does NOT hold the lock while it runs. Sampled from
    /proc/locks (no flock taken, so the sampler cannot starve what it
    measures), `hyxlab-poly-sweep` takes the writer lock in 6.75-11.72s bursts
    at ~11% duty. So an overrun does not stop capture; it makes capture
    LOSE A DIE ROLL more often. On the 07-29 breach 4 of 60 cycles were lost
    (23:10, 23:45, 02:05, 02:10Z); on the six other nights 07-27..08-02, 0 of
    60 each. A duration alarm would therefore be the wrong instrument twice
    over — it fires on runs that cost nothing, and it cannot fire on a hole
    caused by anything other than the sweep.

    EXP-1385, 2026-09-28 -- WHAT "HOLES" HAS TO MEAN. A hole was
    `starts - completions`, which can only see a cycle that STARTED: a slot the
    timer never fired in is absent from both terms, cancels, and reads as a
    clean night. That is not hypothetical. The 2026-08-20 outage left ONE
    265.0-minute gap in `snapshots` (21:30Z -> 01:55Z, queried read-only
    2026-09-28), i.e. 35 of that night's 60 slots, and the 25 cycles that did
    run all completed -- so this check, the one instrument with a verdict on
    this window, called the largest capture hole in the archive clean. The
    expected count now comes from `FADE_WINDOW_CADENCE_MIN`, the losses are
    reported in their two distinct kinds, and a window journald no longer
    retains says so instead of fabricating 60.

    EXP-1386, same day -- AND THE ATTRIBUTION WAS A CONSTANT. `journalctl
    -o short-iso` prints `-- No entries --` to stdout on an empty read, so
    `bool(sweep_text.strip())` was True for every window ever examined: seven
    consecutive QA runs announced the sweep inside 7 of 7 windows while the same
    spans hold zero records. It cost nothing on a clean night (a WATCH line) and
    would have appended `while the poly sweep was still running` to the next
    real hole. See `_journal_records`.

    So: alarm on the LOST cycles, over a multi-night window, and report the
    overrun only as attribution. Three renderings, kept distinct:

      no night measurable                -> UNVERIFIED (a SKIP, never a pass)
      holes > budget on a NEW night      -> FAIL
      holes > budget, already reported   -> WATCH, non-failing

    The last of those is deliberate. A capture hole is unrecoverable — it
    cannot be fixed, only noticed — so a permanent FAIL for a night already
    on the record is pure noise, and noise is what trains an operator to stop
    reading QA. Escalation is on CHANGE: a night not previously reported.
    """
    now = now or datetime.now(UTC)
    name = f"fade window ({FADE_WINDOW_START_H:02d}:00-{FADE_WINDOW_END_H:02d}:00Z) capture"
    recs = read_fade_windows(nights, now) if records is None else records
    measured = [r for r in recs if r.measured]

    if not measured:
        _skipped.append("fade-window")
        print(
            f"SKIP  {name} — UNVERIFIED: none of the last {nights} fade windows could be "
            f"counted from the {COLLECT_UNIT} journal ({len(recs)} window(s) examined), so "
            "capture in the window is neither proven whole nor proven holed",
            flush=True,
        )
        return

    holed = [r for r in measured if r.lost > FADE_WINDOW_MAX_HOLES]
    state = _load_state()
    entry = state.setdefault("fade-window", {})
    reported = set(entry.get("reported") or [])
    fresh = [r for r in holed if r.date not in reported]
    entry["reported"] = sorted({r.date for r in holed} | (reported & {r.date for r in measured}))
    entry.setdefault("first_seen", now.isoformat())
    _save_state(state)

    detail = (
        f"{sum(r.lost for r in measured)} lost cycle(s) over {len(measured)} measured "
        f"window(s) of {len(recs)} (budget {FADE_WINDOW_MAX_HOLES}/window)"
    )
    if holed:
        detail += "; " + ", ".join(
            f"{r.date} lost {r.lost}/{r.expected}"
            # Split only when BOTH terms are non-zero: the two are different
            # failures -- a cycle that ran and lost its data, versus a slot the
            # timer never fired in -- and one number cannot be read as either.
            + (
                f" ({r.holes} after starting, {r.missed} never started)"
                if r.holes and r.missed
                else ""
            )
            + (" — none of them started" if r.missed and not r.holes else "")
            + (" while the poly sweep was still running" if r.sweep_in_window else "")
            for r in holed
        )
    if len(measured) < len(recs):
        detail += f"; {len(recs) - len(measured)} window(s) UNMEASURED"
    # A window whose cadence count is None is measured for holes and blind to
    # non-activation. Saying so is the whole discipline: it is the state the old
    # code was in permanently and never printed.
    uncounted = [r for r in measured if r.slots is None]
    if uncounted:
        detail += (
            f"; {len(uncounted)} window(s) rotated out of journald at the 23:00Z edge, so "
            "non-activation is unresolved there (holes still counted)"
        )

    if fresh:
        check(name, False, detail)
        return
    if holed:
        # Known and already journalled once. Still say it out loud, but do not
        # keep failing the run for a hole nobody can now repair.
        watch(name, f"{detail} (already reported)")
        return
    overrun = [r for r in measured if r.sweep_in_window]
    if overrun:
        print(
            f"WATCH {name} — {SWEEP_UNIT} was still running inside "
            f"{len(overrun)} window(s) ({', '.join(r.date for r in overrun)}) but cost no "
            "cycles; leading indicator only",
            flush=True,
        )
    check(name, True, detail)
    _record_ok("fade-window", now)


#: systemd renders durations as "1d 0h21min", "10h 6min 38.768s", "25min
#: 14.784s", "1.5s", "704ms". Tokenised rather than pattern-matched whole, so
#: an unseen combination degrades to a partial sum instead of a None.
_DUR_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(d|h|min|ms|us|s)\b")
_DUR_UNIT_S = {"d": 86400.0, "h": 3600.0, "min": 60.0, "s": 1.0, "ms": 1e-3, "us": 1e-6}

#: The line systemd writes when a oneshot's cgroup is released. Anchored on
#: " over " because the SAME line carries CPU time first, and CPU time is the
#: smaller and wronger number: the 2026-08-03 sweep reads "Consumed 1h 12min
#: CPU time over 10h 6min wall clock time".
_CONSUMED_RE = re.compile(r"^(\S+)\s.*?:\s*(\S+\.service): Consumed .*? over (.+?) wall clock time")
#: systemd's two ways of saying a run did not finish its work. The `status=`
#: form is matched with an explicit non-zero test because `status=0/SUCCESS`
#: rides the same sentence on a clean stop.
_FAILED_RE = re.compile(r"Failed with result|Main process exited, code=\w+, status=(?!0/)")
#: systemd's start announcement. It carries the unit's Description, not its
#: name, so it is only meaningful inside a `-u <unit>` read -- which is the
#: only read `read_batch_runs` makes.
_STARTING_RE = re.compile(r"\ssystemd\[\d+\]: Starting ")
#: The sweep's own done line, a JSON object after `done: `. Its `segments`
#: say WHICH part of the wall grew, which the `Consumed` line cannot: the
#: 2026-10-22 poly run breached 8.0h by 10 min and the breach lived entirely
#: in `closed_fetched` (1,604 markets vs 1,056-1,225 on the three prior
#: lines: 322 of them a one-day repair re-fetch, mistakes #131), with the
#: open segment and the flush on their bands. Read bare, the breach line
#: says "stale budget" for a day the budget was right; the decomposition is
#: what separates universe growth (open), backlog or repair (closed_fetched)
#: and archive contention (flush), and it has to ride the breach line
#: itself, or every reader re-derives it from the journal by hand.
#: The Kalshi sweep prints the same line as a Python dict repr (single
#: quotes, tuples in `slowest`), decomposed by `by_class` with `wall_s`
#: rather than `segments` with `wall_min`; both shapes are read, so the
#: 12.5h budget's breach line carries ladder / dense / small the same way.
_DONE_RE = re.compile(r"\]: \[\w+\] done: (\{.*\})\s*$")


def parse_systemd_duration(text: str) -> float | None:
    """Seconds in a systemd duration string, or None if it holds no token."""
    total = None
    for value, unit in _DUR_TOKEN_RE.findall(text):
        total = (total or 0.0) + float(value) * _DUR_UNIT_S[unit]
    return total


@dataclass(frozen=True)
class BatchRun:
    """One run of a batch unit that TERMINATED, as the journal recorded it.

    `ok` is the difference between a unit that finished its work and one that
    stopped early, and it is not decoration: systemd emits the `Consumed ...
    over ...` line for both, so wall clock alone cannot separate them, and the
    confusion is asymmetric. An abort TRUNCATES wall clock, so a unit that dies
    reads as further INSIDE its budget than one that does the work (EXP-1351).
    """

    unit: str  # timer name, so it keys BATCH_RUN_BUDGET_H
    end: datetime  # UTC instant the cgroup was released
    wall_h: float
    ok: bool = True  # exited 0; False for any of systemd's failure results
    #: The run's own `done:` decomposition as a rendered clause, "" when the
    #: unit prints none (the Kalshi sweep, the tradepass) or the line was
    #: unreadable. Carried as text so the dataclass stays hashable/frozen and
    #: an archived journal line renders the same way forever.
    segments: str = ""
    #: What the run left unswept, from `sweep_log` (`run_backlog`): the series
    #: it cut at their budget, and the close-time those frontiers still owed,
    #: summed over them. None when the archive was not read or the unit keeps
    #: no such log -- never 0, which is the claim that nothing was left.
    truncated: int | None = None
    backlog_h: float | None = None

    @property
    def start(self) -> datetime:
        return self.end - timedelta(hours=self.wall_h)


def _segments_clause(done: dict) -> str:
    """`segments`/`flush_min` of a sweep's done line as one bracketed clause.

    Each segment is `<name> <markets> mkts <wall> min`; the flush, which has
    no market count, is `flush <wall> min`. Any segment whose fields are
    missing or non-numeric is left out rather than guessed, and a done line
    with nothing renderable yields "", so a breach line never carries an
    empty pair of brackets.
    """
    parts = []
    for name, seg in (done.get("segments") or {}).items():
        if not isinstance(seg, dict):
            continue
        n, wall = seg.get("markets"), seg.get("wall_min")
        if isinstance(n, int | float) and isinstance(wall, int | float):
            parts.append(f"{name} {int(n):,} mkts {wall:.1f} min")
    flush = done.get("flush_min")
    if isinstance(flush, int | float):
        lock = done.get("flush_lock_min")
        queued = f" (lock {lock:.1f} min)" if isinstance(lock, int | float) else ""
        # The burst's own statements, largest first (mistakes #209): a flush
        # over its band says whether it was the dedup, the insert or the
        # checkpoint without a replay on a backup slot.
        steps = done.get("flush_steps_min")
        split = ""
        if isinstance(steps, dict):
            shown = sorted(
                ((v, k) for k, v in steps.items() if isinstance(v, int | float) and v >= 0.05),
                reverse=True,
            )
            if shown:
                split = " = " + ", ".join(f"{k} {v:.1f}" for v, k in shown)
        parts.append(f"flush {flush:.1f} min{queued}{split}")
    for name, cls in (done.get("by_class") or {}).items():
        if not isinstance(cls, dict):
            continue
        n, mk, wall = cls.get("n"), cls.get("markets"), cls.get("wall_s")
        if all(isinstance(v, int | float) for v in (n, mk, wall)):
            # The wall of a class is its market count times a per-market
            # rate, and only the RATE says whether the unit got slower: the
            # Kalshi ladder ran 0.442-0.477 s/mkt across 14 done lines
            # 10-20..11-03 while its wall swung 582-744 min with the
            # enumeration (53,953-71,112 ladder markets). A breach at the
            # band's rate is growth; a breach above it is the API or the
            # host. A class with no markets has no rate.
            rate = f" ({wall / mk:.3f} s/mkt)" if mk > 0 else ""
            parts.append(f"{name} {int(n):,} series/{int(mk):,} mkts {wall / 60:.1f} min{rate}")
    # The Kalshi sweep's queue on `data/writer.lock`, which sits inside every
    # class's wall and in no attach ledger (mistakes #208): a breach whose
    # classes ran at their band's rate plus this many minutes is the OTHER
    # writer's holds, not this unit's work.
    lw = done.get("lock_wait")
    if isinstance(lw, dict):
        q, worst = lw.get("min"), lw.get("worst_s")
        if isinstance(q, int | float) and isinstance(worst, int | float):
            parts.append(f"writer-lock queue {q:.1f} min (worst {worst:.1f} s)")
    return f" [{'; '.join(parts)}]" if parts else ""


def _parse_done(text: str) -> dict | None:
    """The done line's mapping, whichever of the two sweeps printed it."""
    try:
        obj = json.loads(text)
    except ValueError:
        try:
            obj = ast.literal_eval(text)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return None
    return obj if isinstance(obj, dict) else None


#: Hours of the poly sweep's journal the since-walk audit reads. The newest
#: done line is today's (04:15Z start, done by ~09Z, QA at 17:10Z) and
#: yesterday's is ~32 h old by then: outside on purpose, so a day with no
#: done line reads UNVERIFIED and never as yesterday's clean audit.
POLY_SINCE_AUDIT_LOOKBACK_H = 30.0
#: Share of the walked markets a run may send back to their own full tail
#: before the walk is not walking. A fallback loses nothing -- it is the
#: fetch as it was before 2026-12-05 -- so this is a COST alarm: past half,
#: the merged request is being refused and the run is back on its old wall
#: with nothing but this line to say so.
POLY_SINCE_FALLBACK_FRAC = 0.5
#: Batched tokens past which a run with NO audited token is a silent witness:
#: one market in seven is on its rotation day, so 100 tokens (50 markets)
#: with none audited is a 1-in-2,000 day by chance, and a smoke run of a few
#: markets is not judged.
POLY_PRICE_AUDIT_MIN_TOKENS = 100
_POLY_SINCE_SECTION = "poly-since-audit"


def poly_since_blocks(text: str) -> list[tuple[datetime | None, dict]]:
    """Every `tail_since` block on a poly done line in `text`, oldest first,
    with the line's own instant. A done line from before the since-walk
    carries none and is not in the list."""
    out: list[tuple[datetime | None, dict]] = []
    for line in text.splitlines():
        d = _DONE_RE.search(line)
        done = _parse_done(d.group(1)) if d else None
        blk = done.get("tail_since") if done else None
        if isinstance(blk, dict) and isinstance(blk.get("markets"), dict):
            out.append((_record_ts(line), blk))
    return out


def poly_price_block(text: str) -> dict | None:
    """The `prices_batch` block of the newest poly done line that carries a
    `tail_since` block -- the line `qa_poly_since_audit` judges -- or None
    when that run asked every token singly (`poly_sweep.PRICES_BATCH` off)."""
    blk = None
    for line in text.splitlines():
        d = _DONE_RE.search(line)
        done = _parse_done(d.group(1)) if d else None
        since = done.get("tail_since") if done else None
        if isinstance(since, dict) and isinstance(since.get("markets"), dict):
            got = done.get("prices_batch")
            blk = got if isinstance(got, dict) else None
    return blk


def _price_batch_faults(blk: dict) -> tuple[list[str], str]:
    """`(faults, detail)` for a run's `prices_batch` block: the price plan's
    own rotation-day audit (a token asked in a batch AND singly), read the
    way the tail's is. A point the batch dropped sits below the next run's
    watermark, so nothing re-reads it: `audit_missed` is the only witness."""

    def n(key: str) -> int:
        v = blk.get(key)
        return int(v) if isinstance(v, int | float) else 0

    faults = []
    if n("audit_missed"):
        faults.append(
            f"{n('audit_missed')} of {n('audit_points'):,} price point(s) the single request"
            f" returned were NOT in the batch's answer ({n('audit_tokens'):,} token(s) audited):"
            " the batch is dropping points -- set `poly_sweep.PRICES_BATCH = False` and promote"
        )
    if n("planned_tokens") and n("fallback_tokens") > POLY_SINCE_FALLBACK_FRAC * n(
        "planned_tokens"
    ):
        faults.append(
            f"{n('fallback_tokens'):,} of {n('planned_tokens'):,} planned token(s) fell back to"
            f" single requests ({n('fallback_batches')} batch(es) refused): the run costs what"
            " it did before the price plan (nothing is lost)"
        )
    if n("batched_tokens") >= POLY_PRICE_AUDIT_MIN_TOKENS and not n("audit_tokens"):
        faults.append(
            f"{n('batched_tokens'):,} token(s) served from batches and none audited:"
            " the witness is silent"
        )
    # `requests` since 2026-12-05: a first-seen batch is a request per
    # 14-day chunk. A line from before it asked one request a batch.
    detail = (
        f"prices: {n('batched_tokens'):,} of {n('planned_tokens'):,} planned token(s)"
        f" ({n('first_tokens'):,} first seen) from {n('requests') or n('batches'):,} batch"
        f" request(s), {n('single_tokens'):,} asked singly; audit"
        f" {n('audit_tokens'):,} token(s), {n('audit_points'):,} point(s),"
        f" {n('audit_missed')} missed"
    )
    return faults, detail


def qa_poly_since_audit(text: str | None = None, now: datetime | None = None) -> None:
    """Fail when the poly sweep's since-walk lost a print its own audit saw.

    Since 2026-12-05 the sweep fetches an open market's prints SINCE the run
    that last fetched it, 20 markets to a merged request, instead of the
    whole tail (mistakes #278). A client-side stop on a merged feed is a
    claim about the venue -- that the feed is complete and newest-first under
    its cursor -- and the claim was measured once, on a rehearsal. The sweep
    re-measures it daily: each market takes its full tail one day in seven
    and is walked as well that day, and `audit_missed` counts the tail's
    prints inside the walked window that the walk did not return. Nothing
    read that count but a pass that happened to open the journal; this does.

    Since the price plan (`poly_sweep.PRICES_BATCH`), a done line that
    carries `prices_batch` is judged on that plan's own audit as well
    (`_price_batch_faults`); a line without the block asked every token
    singly and has nothing to judge.

    Three more readings ride the same line. `foreign_rows`: the feed served a
    market the request did not name. A majority of walked markets sent back
    to their own tails: no loss, but the run costs what it did before and
    says so nowhere else. Rotation-day markets with none audited: the
    witness is silent, which is not the same as clean.
    """
    now = now or datetime.now(UTC)
    name = "polymarket since-walk audited clean"
    if text is None:
        since = now - timedelta(hours=POLY_SINCE_AUDIT_LOOKBACK_H)
        text = _journal("hyxlab-poly-sweep.service", since, now)
    blocks = poly_since_blocks(text) if text else []
    if not blocks:
        _skipped.append(_POLY_SINCE_SECTION)
        why = (
            "the poly sweep's journal is unreadable"
            if text is None
            else f"no done line carrying `tail_since` in the last {POLY_SINCE_AUDIT_LOOKBACK_H:g}h"
        )
        print(
            f"SKIP  {name} — UNVERIFIED: {why}, so the walk is neither confirmed nor refuted",
            flush=True,
        )
        return
    at, blk = blocks[-1]

    def n(key: str, of: dict = blk) -> int:
        v = of.get(key)
        return int(v) if isinstance(v, int | float) else 0

    modes = blk["markets"]
    since_n, rotation = n("since", modes), n("full_rotation", modes)
    walked = since_n + rotation
    faults = []
    if n("audit_missed"):
        faults.append(
            f"{n('audit_missed')} of {n('audit_prints'):,} print(s) inside the walked window"
            f" were in a market's full tail and NOT in its merged walk"
            f" ({n('audit_markets'):,} market(s) audited): the walk is losing prints --"
            " set `poly_sweep.SINCE_WALK = False` and promote"
        )
    if n("foreign_rows"):
        faults.append(f"{n('foreign_rows'):,} row(s) of a market the merged request did not name")
    if walked and n("fallback_markets") > POLY_SINCE_FALLBACK_FRAC * walked:
        faults.append(
            f"{n('fallback_markets'):,} of {walked:,} walked market(s) fell back to their own"
            f" full tail ({n('fallback_stopped')} batch(es) stopped, {n('fallback_deep')} too"
            " deep): the merged request is being refused and the run costs what it did"
            " before the walk (nothing is lost)"
        )
    if rotation and since_n and not n("audit_markets") and n("fallback_markets") < walked:
        faults.append(
            f"{rotation:,} market(s) on their full-tail day and none audited: the witness is silent"
        )
    when = f"{at:%m-%d %H:%MZ} run" if at else "newest run"
    detail = (
        f"{when}: {since_n:,} walked + {rotation:,} on their full-tail day in"
        f" {n('batches'):,} batch(es) / {n('requests'):,} request(s), {n('prints'):,} print(s)"
        f" fetched; audit {n('audit_markets'):,} market(s), {n('audit_prints'):,} print(s),"
        f" {n('audit_missed')} missed; {n('fallback_markets'):,} fell back; full tail for"
        f" {n('full_new', modes):,} new, {n('full_owed', modes):,} owed,"
        f" {n('full_resolved', modes):,} resolved"
    )
    # The same done line's price plan (`poly_sweep.PRICES_BATCH`), when the
    # run had one: its rotation-day audit is read here for the reason the
    # tail's is -- nothing else would.
    prices = poly_price_block(text)
    if prices is not None:
        price_faults, price_detail = _price_batch_faults(prices)
        faults.extend(price_faults)
        detail = f"{detail}; {price_detail}"
    check(name, not faults, "; ".join([*faults, detail]))


#: The Kalshi sweep's daily slot, UTC (`scripts/systemd/hyxlab-sweep.timer`;
#: a test reads the unit and fails if they part). The late-settler reader
#: takes the sweep's journal from the newest slot on, so a day whose sweep is
#: still running reads UNVERIFIED and never as yesterday's audit. A fixed
#: lookback cannot do that: the first cut read 20 h, and the done lines of
#: 12-02 and 12-03 landed at 21:58Z and 21:44Z -- inside 20 h of the next
#: day's 17:10Z QA, with that day's sweep still running both times.
KALSHI_SWEEP_SLOT_UTC = (6, 10)
_KALSHI_SETTLED_SECTION = "kalshi-settled-audit"


def kalshi_sweep_slot(now: datetime) -> datetime:
    """The newest daily start of the Kalshi sweep at or before `now`."""
    h, m = KALSHI_SWEEP_SLOT_UTC
    slot = now.astimezone(UTC).replace(hour=h, minute=m, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def kalshi_settled_blocks(text: str) -> list[tuple[datetime | None, dict]]:
    """Every `settled_audit` block on a Kalshi sweep done line in `text`,
    oldest first, with the line's own instant. A line from before the step,
    or from a targeted run, carries none and is not in the list."""
    out: list[tuple[datetime | None, dict]] = []
    for line in text.splitlines():
        d = _DONE_RE.search(line)
        done = _parse_done(d.group(1)) if d else None
        blk = done.get("settled_audit") if done else None
        if isinstance(blk, dict) and isinstance(blk.get("status"), str):
            out.append((_record_ts(line), blk))
    return out


def qa_kalshi_settled_audit(text: str | None = None, now: datetime | None = None) -> None:
    """Fail when the Kalshi sweep's own late-settler audit left a hole.

    The per-series sweep lists by close time from a watermark and steps over
    a market that settles after a later-closing sibling was swept (mistakes
    #282: 7,437 never-listed markets in 14 days, whole families settled a day
    or two late in one batch). Since 2026-12-06 the sweep walks everything
    that settled since its last audited run, repairs each hole and reads the
    repair back; the block is on its done line and this is its reader.

    The verdict follows the block's `status`, which is a five-way answer and
    not a count: `clean` / `repaired` pass; `unrepaired` (a market still has
    no row, or carried no close time to ask by),
    `incomplete` (a repair range raised or the range budget ran out) and
    `error` (the walk or the read raised: nothing was judged) fail; `not_run`
    (the sweep aborted) and no block at all are UNVERIFIED, never green. A
    window clipped at the step's maximum fails too: the hours before it were
    settled and not audited.
    """
    now = now or datetime.now(UTC)
    name = "kalshi late settlers audited and repaired"
    slot = kalshi_sweep_slot(now)
    if text is None:
        text = _journal("hyxlab-sweep.service", slot, now)
    # By the line's own instant as well: a line printed before today's slot
    # is yesterday's run however the text was come by.
    blocks = [
        (at, blk)
        for at, blk in (kalshi_settled_blocks(text) if text else [])
        if at is None or at >= slot
    ]
    why = None
    if not blocks:
        why = (
            "the Kalshi sweep's journal is unreadable"
            if text is None
            else f"no done line carrying `settled_audit` since the sweep's {slot:%m-%d %H:%MZ}"
            " slot (the sweep is still running, did not run, or ran with the step off)"
        )
    elif blocks[-1][1]["status"] == "not_run":
        why = f"the newest run did not audit ({blocks[-1][1].get('error') or 'no reason given'})"
    if why is not None:
        _skipped.append(_KALSHI_SETTLED_SECTION)
        print(
            f"SKIP  {name} — UNVERIFIED: {why}; what settled late is neither found nor"
            " repaired until a run audits, and that run's window reaches back to here",
            flush=True,
        )
        return
    at, blk = blocks[-1]

    def n(key: str) -> int:
        v = blk.get(key)
        return int(v) if isinstance(v, int | float) else 0

    status = blk["status"]
    faults = []
    if status == "error":
        faults.append(
            f"the audit did not run to its end ({blk.get('error') or 'no error text'}): nothing"
            " was judged; the next run's window starts where this one's did"
        )
    elif status == "incomplete":
        faults.append(
            f"{n('ranges') - n('repaired_ranges')} of {n('ranges'):,} repair range(s) not"
            f" repaired ({n('failed_ranges')} raised; last: {blk.get('error') or 'none'}): the"
            " next run's window reaches back over them"
        )
    elif status not in ("clean", "repaired", "unrepaired"):
        faults.append(f"a status this reader does not know: {status!r}")
    if n("unrepaired"):
        eg = ", ".join(str(t) for t in (blk.get("unrepaired_eg") or [])[:3])
        faults.append(
            f"{n('unrepaired')} missed market(s) still have no row after their repair range was"
            f" asked (e.g. {eg}): the sweep's close-time listing does not return them"
        )
    if n("no_close"):
        faults.append(
            f"{n('no_close')} missed market(s) carried no close time on the settled listing and"
            " could not be asked for by one"
        )
    if blk.get("clipped") is True:
        faults.append(
            f"the window was clipped at {blk.get('window_h')} h: settlements before it were not"
            " audited (`python -m collector.settled_audit --hours N --commit`, sweeps idle)"
        )
    when = f"{at:%m-%d %H:%MZ} run" if at else "newest run"
    detail = (
        f"{when}: {n('listed'):,} market(s) settled in {blk.get('window_h')} h"
        f" ({n('requests'):,} request(s), {blk.get('wall_s')} s); {n('missed'):,} never listed in"
        f" {n('missed_series')} series ({n('missed_traded')} traded), {n('repaired_markets'):,}"
        f" market(s) landed from {n('repaired_ranges')} of {n('ranges')} range(s),"
        f" {n('unrepaired')} left; {n('tape_owed')} tape owed (the trade pass's),"
        f" {n('above_watermark'):,} above a watermark (the series' own resume)"
    )
    check(name, not faults, "; ".join([*faults, detail]))


def _fade_overlap_h(start: datetime, end: datetime) -> float:
    """Hours of [start, end) spent inside any 23:00-04:00Z fade window."""
    total = 0.0
    span_h = (24 - FADE_WINDOW_START_H) + FADE_WINDOW_END_H
    day = (start - timedelta(days=1)).date()
    while day <= end.date():
        ws = datetime(day.year, day.month, day.day, FADE_WINDOW_START_H, tzinfo=UTC)
        we = ws + timedelta(hours=span_h)
        total += max(0.0, (min(end, we) - max(start, ws)).total_seconds())
        day += timedelta(days=1)
    return total / 3600.0


def _cgroupless_abort(timer: str, failed_at: str | None) -> list[BatchRun]:
    """The run a failure with no `Consumed` line stands for, if there was one.

    A unit that fails before its cgroup does any work -- 10-05 09:01Z, the
    sweep exiting 1 at boot -- gets NO `Consumed` line. It is still a run that
    did not do its work: an abort of zero length. Before #118 its flag rode on
    to the NEXT run's `Consumed` and marked a clean 18.94h finish as an abort.
    """
    if failed_at is None:
        return []
    try:
        end = datetime.fromisoformat(failed_at).astimezone(UTC)
    except ValueError:
        return []
    return [BatchRun(timer, end, 0.0, ok=False)]


def _record_ts(line: str) -> datetime | None:
    """A journal record's own instant in UTC; None for a line that is not one."""
    m = _JOURNAL_TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1)).astimezone(UTC)
    except ValueError:
        return None


def _reset_cut(timer: str, started_at: datetime | None, last_at: datetime | None) -> list[BatchRun]:
    """The run a host reset or poweroff ended, if one was open at the boot marker.

    systemd writes a failure result and a `Consumed` line for a run it
    outlives; a run the HOST dies under gets neither, because the manager
    that would write them died with it. Its start was simply followed by the
    next boot's marker, and until 2026-12-01 that parsed as no run at all:
    the 11-30 04:15Z poly sweep, 3.66 h and 4,000 of 19,268 markets in at its
    last journal record (07:54:48Z), was missing from the aborted runs, so the universe
    tripwire took its partial stats group for an enumeration and printed
    `last completed sweep ... enumerated 2907 markets vs prior-10d peak
    19359` (mistakes #260; #255 fixed the same reading for an abort systemd
    did record). Only the BOOT marker is evidence: a start followed by a
    start with no accounting between them can be a dropped journal line, and
    stays no run. The end is the run's last RECORD, a lower bound on when it
    died and sometimes a loose one: that run's journal stopped at 07:54:48Z
    because journald could no longer write to the full disk, and files the
    box kept creating put the host up until at least 12:51Z (mistakes #261).
    """
    if started_at is None:
        return []
    end = last_at or started_at
    return [BatchRun(timer, end, (end - started_at).total_seconds() / 3600.0, ok=False)]


POLY_SWEEP_TIMER = "hyxlab-poly-sweep.timer"


def poly_cut_runs(now: datetime | None = None) -> list[BatchRun]:
    """The poly sweep's ABORTED runs over the universe tripwire's 10 days.

    An unreadable journal is no cut runs: the tripwire then judges every
    settled group, which is what it did before it could tell (a false red at
    worst, never a silenced one).
    """
    runs = read_batch_runs(days=10, now=now, timers=(POLY_SWEEP_TIMER,))[POLY_SWEEP_TIMER]
    return [r for r in runs or [] if not r.ok]


def read_batch_runs(
    days: int = BATCH_RUN_LOOKBACK_DAYS,
    now: datetime | None = None,
    timers: Sequence[str] | None = None,
) -> dict[str, list[BatchRun] | None]:
    """Completed runs per budgeted unit, or None for a unit journald cannot reach.

    None is not an empty list: "the journal did not go back that far" and "the
    unit never ran" are different facts and only one of them is a problem.
    """
    now = now or datetime.now(UTC)
    # Read one CONTEXT span wider than the lookback: the run before the oldest
    # in-window run is the witness `_catch_up_abort` needs, and an abort always
    # ends before the catch-up it certifies, so it is always the first to leave
    # a read of exactly `days` (#56, #118). The check counts only runs ending
    # inside the lookback; the context ones are siblings, never verdicts.
    since = now - timedelta(days=days + BATCH_RUN_CONTEXT_DAYS)
    out: dict[str, list[BatchRun] | None] = {}
    for timer in sorted(BATCH_RUN_BUDGET_H if timers is None else timers):
        service = timer.removesuffix(".timer") + ".service"
        text = _journal(service, since, now)
        if text is None:
            out[timer] = None
            continue
        runs = []
        # Timestamp of a failure line whose `Consumed` line has not arrived.
        failed_at: str | None = None
        # The run's own done line, printed before systemd's `Consumed` and
        # attached to it there. It is reset at every run boundary and at
        # every `Consumed`, so a done line can only ever describe the run
        # whose cgroup accounting follows it -- never ride on to the next.
        segments = ""
        # The open run's start and the newest record seen since: a boot
        # marker reached with a start still open is a run the HOST cut
        # (`_reset_cut`).
        started_at: datetime | None = None
        last_at: datetime | None = None

        for line in text.splitlines():
            # Failure is announced BEFORE the cgroup accounting, so the flag is
            # always set by the time its own `Consumed` line arrives, and is
            # cleared there. A run BOUNDARY (the next start, or a reboot) with
            # the flag still set means that `Consumed` line never came.
            boot = line.startswith("-- Boot")
            if boot or _STARTING_RE.search(line):
                runs += _cgroupless_abort(timer, failed_at)
                if boot and failed_at is None:
                    runs += _reset_cut(timer, started_at, last_at)
                failed_at, segments = None, ""
                started_at = last_at = None if boot else _record_ts(line)
                continue
            last_at = _record_ts(line) or last_at
            if _FAILED_RE.search(line) and f"{service}:" in line:
                failed_at = failed_at or line.split(maxsplit=1)[0]
            d = _DONE_RE.search(line)
            if d:
                done = _parse_done(d.group(1))
                segments = _segments_clause(done) if done else ""
                continue
            m = _CONSUMED_RE.match(line)
            if not m or m.group(2) != service:
                continue
            ok, failed_at = failed_at is None, None
            started_at = None
            run_segments, segments = segments, ""
            try:
                end = datetime.fromisoformat(m.group(1)).astimezone(UTC)
            except ValueError:
                continue
            secs = parse_systemd_duration(m.group(3))
            if secs is None:
                continue
            runs.append(BatchRun(timer, end, secs / 3600.0, ok=ok, segments=run_segments))
        runs += _cgroupless_abort(timer, failed_at)
        out[timer] = runs
    return out


#: The unit whose runs write `sweep_log`: the Kalshi sweep alone (the poly
#: sweep keeps `poly_sweep_log` and has no per-series budget to cut at).
BACKLOG_UNIT = "hyxlab-sweep.timer"
#: `sweep_log`'s truncated rows over the batch read, as (swept_at, hours the
#: frontier was behind), set by the archive section inside its one hold and
#: read by `qa_batch_run_budget`, which is journal-side and must not take the
#: archive lock for itself. None until that section runs: an unread backlog.
_sweep_truncations: list[tuple[datetime, float]] | None = None


def read_sweep_truncations(conn, now: datetime) -> list[tuple[datetime, float]]:
    """Every truncated `sweep_log` row the batch-run read can reach, as
    (swept_at, lag hours). Lag is `swept_at - max_close` on the row itself, as
    `qa_sweep_frontier` takes it; a repair pass moves no watermark and is not
    a frontier reading."""
    rows = conn.execute(
        """
        SELECT swept_at, max_close FROM sweep_log
        WHERE status = 'truncated' AND max_close IS NOT NULL
          AND swept_at > ? - INTERVAL (?) DAY
          AND coalesce(note, '') NOT LIKE 'repair pass%'
        ORDER BY swept_at
        """,
        [now, BATCH_RUN_LOOKBACK_DAYS + BATCH_RUN_CONTEXT_DAYS],
    ).fetchall()
    return [(at, (at - mc).total_seconds() / 3600.0) for at, mc in rows]


def run_backlog(
    run: BatchRun, truncations: list[tuple[datetime, float]] | None
) -> tuple[int | None, float | None]:
    """Pure: (series cut, hours owed between them) by the rows written inside
    the run's own interval. (None, None) when the archive was not read; (0,
    0.0) is a run that cut nothing. `sweep_log` is naive UTC, the run aware."""
    if truncations is None:
        return None, None
    lo, hi = run.start.replace(tzinfo=None), run.end.replace(tzinfo=None)
    lags = [lag for at, lag in truncations if lo <= at <= hi]
    return len(lags), sum(lags)


def with_backlog(
    runs: dict[str, list[BatchRun] | None],
    truncations: list[tuple[datetime, float]] | None,
    unit: str = BACKLOG_UNIT,
) -> dict[str, list[BatchRun] | None]:
    """`runs` with each of `unit`'s runs carrying its `run_backlog`."""
    if not runs.get(unit):
        return runs
    out = dict(runs)
    out[unit] = [
        replace(r, truncated=n, backlog_h=h)
        for r in runs[unit] or []
        for n, h in (run_backlog(r, truncations),)
    ]
    return out


def _catch_up_abort(run: BatchRun, siblings: list[BatchRun]) -> BatchRun | None:
    """The abort a breach is catching up from, when there is one.

    A run that follows an aborted one carries the work the abort left behind,
    so it is long for a reason that re-measuring the budget would not fix —
    it would bake a one-off backlog in and blind the check to real drift.
    Live case: 08-20 aborted 1h21m in at 600/3458 series, and 08-21 then ran
    14.64h against a 12.5h budget with double the usual CPU time.
    """
    prior = [r for r in siblings if r.end <= run.start]
    if not prior:
        return None
    last = max(prior, key=lambda r: r.end)
    return None if last.ok else last


#: Hours between consecutive run STARTS of a budgeted unit: all three timers
#: are daily (`tests/test_systemd_units.py` reads the specs).
BATCH_RUN_CADENCE_H = 24.0
#: A run starting this long after the run before it STARTED carries a missed
#: slot's work. 30 h, a quarter-day past the cadence: the widest on-schedule
#: start-to-start over 11-20..11-29 is 26.8 h (a hand restart 40 min after an
#: abort), and the two missed-slot runs measured 36.8 h and 59.5 h.
BATCH_CATCH_UP_MIN_GAP_H = 1.25 * BATCH_RUN_CADENCE_H


def _catch_up_missed_slot(run: BatchRun, siblings: list[BatchRun]) -> BatchRun | None:
    """The run before a breach, when a slot between the two never ran.

    The abort is one way a run inherits a backlog; a host that was OFF at the
    slot is the other, and it leaves no failed run to point at -- the timer's
    `Persistent=` fires the missed slot at boot and the run walks every market
    that closed since the last one. Measured on the Kalshi sweep (mistakes
    #256): on-slot days 11-25..11-27 walked 52,619-63,713 ladder markets in
    391-479 min; the run started 11-23 17:40Z, 59.5 h after the one before
    it, walked 86,558 in 686 min (15.51 h wall), and the one started 11-28
    18:58Z after the 12 h 53 min poweroff, 36.8 h on, walked 72,587 in 551 min
    (13.11 h) -- at the same 0.45-0.48 s a market every day. The budget is a
    claim about one day's work, so these two say nothing about it, exactly as
    a run after an abort does not; both sat in the lookback as `stale budget`
    FAILs for a week each.

    Start to START, because the work is what closed since the prior run began
    walking. A run with no visible predecessor is not certified.
    """
    prior = [r for r in siblings if r.end <= run.start]
    if not prior:
        return None
    last = max(prior, key=lambda r: r.end)
    gap_h = (run.start - last.start).total_seconds() / 3600.0
    return last if gap_h >= BATCH_CATCH_UP_MIN_GAP_H else None


def _catch_up_carried(run: BatchRun, siblings: list[BatchRun]) -> BatchRun | None:
    """The catch-up run before a breach, when that run did not finish the backlog.

    The two arms above assume one run burns a backlog off. The sweep's
    per-series budgets say otherwise: a series past its budget is cut
    (`TRUNCATED ... resumes next run`) and the rest of its backlog is the NEXT
    run's work. Measured 2026-12-03: after the 11-30 and 12-01 aborts the
    12-02 run walked 94,593 markets in 15.82 h and left 7 series truncated,
    295 h of close-time behind between them; the 12-03 run, on its own slot
    after a run that exited 0, walked the carried half and ran ~15 h. Neither
    arm had anything to point at, so the next QA would have filed a two-day
    outage's second day as a constant gone stale and failed on it for a week.

    Certified only when all three hold:
      * the run before this one exited 0 and is ITSELF certified as carrying
        a backlog (an abort, a missed slot, or this arm again);
      * it left a backlog -- `backlog_h` above zero: series cut at their
        budget, by the hours their frontiers were behind;
      * this run left LESS -- the backlog is shrinking.
    The third is the bound, and it is why the measure is the frontier and not
    the walk: while several series sit at their budget every run walks the
    same budget-shaped total (12-02 94,593 markets, 12-03 ~91k with the same
    seven series cut), so "walked fewer" is noise on a plateau, while the
    hours owed fell 295 -> ~230. A budget the listings have outgrown is the
    opposite reading: its truncated frontiers recede, the hours grow, and
    nothing here excuses it. A backlog that could not be read (`None`: the
    archive section did not run) certifies nothing.
    """
    prior = [r for r in siblings if r.end <= run.start]
    if not prior:
        return None
    last = max(prior, key=lambda r: r.end)
    if not last.ok or last.backlog_h is None or run.backlog_h is None:
        return None
    if last.backlog_h <= 0 or run.backlog_h >= last.backlog_h:
        return None
    return last if _catch_up_witness(last, siblings) is not None else None


def _catch_up_witness(run: BatchRun, siblings: list[BatchRun]) -> BatchRun | None:
    """The run that certifies a breach as a backlog: an abort, else a missed
    slot, else a catch-up that left the backlog unfinished."""
    return (
        _catch_up_abort(run, siblings)
        or _catch_up_missed_slot(run, siblings)
        or _catch_up_carried(run, siblings)
    )


def _catch_up_clause(run: BatchRun, siblings: list[BatchRun]) -> str:
    """`_catch_up_witness` as the sentence printed beside the breach."""
    last = _catch_up_abort(run, siblings)
    if last is not None:
        return f" — catch-up after the {last.end:%m-%d %H:%M}Z abort, not a stale budget"
    last = _catch_up_missed_slot(run, siblings)
    if last is not None:
        gap_h = (run.start - last.start).total_seconds() / 3600.0
        return (
            f" — catch-up after a missed slot: started {gap_h:.1f}h after the prior run's start"
            f" ({last.start:%m-%d %H:%M}Z) against a {BATCH_RUN_CADENCE_H:g}h cadence,"
            " not a stale budget"
        )
    last = _catch_up_carried(run, siblings)
    if last is None:
        return ""
    return (
        f" — catch-up carried over: the run ending {last.end:%m-%d %H:%M}Z was itself a"
        f" catch-up and left {last.truncated} truncated series {last.backlog_h:.0f} h behind"
        f" between them; this one left {run.truncated} series {run.backlog_h:.0f} h behind,"
        " not a stale budget"
    )


def qa_batch_run_budget(
    runs: dict[str, list[BatchRun] | None] | None = None,
    now: datetime | None = None,
) -> None:
    """Fail when a batch unit outruns the budget its schedule assumes.

    EXP-961. `test_kalshi_batch_units_finish_before_the_live_fade_window`
    asserts `OnCalendar + BATCH_RUN_BUDGET_H <= 23:00Z`. That is an invariant
    over two CONSTANTS: it is green for as long as the budget is written down,
    whether or not the budget is true. On 2026-08-03 it was not — the sweep's
    first full crypto pass ran **10h06m**, 2.1h past the 8.0h the constant
    claimed, and every check in the repo stayed green through it. The suite
    cannot see this; only the journal can. So this is the other half of the
    same invariant, and the halves fail differently on purpose:

      budget breach   -> the CONSTANT is stale. FAIL: it is repairable, either
                         by re-measuring or by making the unit faster, and it
                         must keep failing until someone does one of them.
      catch-up breach -> a breach whose prior run ABORTED, or that started
                         a missed slot late (`_catch_up_missed_slot`: the
                         host was off at the timer), or whose prior run was
                         such a catch-up and left series truncated while
                         this one left fewer hours of them
                         (`_catch_up_carried`: the backlog's second day,
                         read from `sweep_log`). FAIL on a NEW run,
                         WATCH on one already reported: `_catch_up_abort` has
                         already certified the constant is NOT stale, so
                         neither of those repairs applies and a permanent FAIL
                         would be a week of red with nothing to do about it.
      fade overlap    -> the unit actually spent Kalshi quota inside the live
                         agent's window (EXP-958). FAIL on a NEW date, WATCH
                         on one already reported — a past overlap cannot be
                         un-spent, and a permanent FAIL is the noise that
                         trains an operator to stop reading QA.

    Overlap is computed from the run's own measured interval, never from
    OnCalendar + budget. The 08-03 run is exactly why: it started 11:10Z under
    the pre-EXP-950 local-time schedule, not the 06:10Z its timer now reads, so
    judging it by the current spec put its finish at 16:17Z and "7.6h clear"
    when it truly ended 21:16:38Z with **1h43m** of margin. A schedule
    describes future runs; only the journal describes the ones that happened.
    """
    now = now or datetime.now(UTC)
    name = "batch units within measured run budget"
    if runs is None:
        runs = with_backlog(read_batch_runs(now=now), _sweep_truncations)
    # `siblings` keeps the context read for catch-up attribution; every count,
    # verdict and key below is over the lookback only.
    siblings = {u: r for u, r in runs.items() if r}
    since = now - timedelta(days=BATCH_RUN_LOOKBACK_DAYS)
    runs = {u: None if r is None else [x for x in r if x.end >= since] for u, r in runs.items()}

    measured = {u: r for u, r in runs.items() if r}
    if not measured:
        _skipped.append("batch-run-budget")
        unreachable = sorted(u for u, r in runs.items() if r is None)
        print(
            f"SKIP  {name} — UNVERIFIED: no COMPLETED run of any budgeted unit "
            f"({', '.join(sorted(runs))}) could be read from the journal over the last "
            f"{BATCH_RUN_LOOKBACK_DAYS}d"
            + (f"; unreadable: {', '.join(unreachable)}" if unreachable else "")
            + ", so the budgets are neither confirmed nor refuted",
            flush=True,
        )
        return

    # Only a run that finished measures how long the work takes. An aborted
    # run's wall clock says when it died, and folding that into the budget can
    # only ever understate it (EXP-1351).
    healthy = {u: [r for r in rs if r.ok] for u, rs in measured.items()}
    aborted = [r for rs in measured.values() for r in rs if not r.ok]

    over = [r for rs in healthy.values() for r in rs if r.wall_h > BATCH_RUN_BUDGET_H[r.unit]]
    # A breach splits by what it is EVIDENCE OF, and the two halves decay
    # differently because their repairs differ. `stale_budget` is a claim about
    # a CONSTANT that is still wrong today, so it must keep failing until the
    # constant is re-measured or the unit is made faster. A catch-up breach is
    # a PAST EVENT — this check itself certifies it is not a stale budget, and
    # neither repair applies to it: the backlog was already burned off by the
    # run being reported. It sits in the 7-day lookback for a week, so failing
    # on it every day is exactly the noise this docstring refuses to create
    # (and the policy the abort key already follows). Loud once, then a WATCH
    # that still says it. Each catch-up keys on its own run, so a unit that
    # aborts and overruns again is fresh news again.
    state = _load_state()
    entry = state.setdefault("batch-run-budget", {})
    reported = set(entry.get("reported") or [])
    catch_up = {id(r): a for r in over if (a := _catch_up_witness(r, siblings[r.unit])) is not None}
    # An abort always ENDS before the catch-up it certifies, so it leaves the
    # lookback first: 09-17 10:00Z read the 09-11 catch-up without the 09-10
    # 07:45Z abort and failed it as a stale budget. A catch-up key is minted
    # only for a certified run, so the record is the certification's witness
    # once the abort's own journal line is out of reach.
    aged_out = {
        id(r)
        for r in over
        if id(r) not in catch_up and f"catchup:{r.unit}@{r.end:%Y-%m-%dT%H:%M}" in reported
    }
    catch_up |= dict.fromkeys(aged_out)

    def clause(r: BatchRun) -> str:
        if id(r) in aged_out:
            return (
                f" — catch-up after an abort now outside the {BATCH_RUN_LOOKBACK_DAYS}d read"
                " (certified on the record), not a stale budget"
            )
        return _catch_up_clause(r, siblings[r.unit])

    stale_budget = [r for r in over if id(r) not in catch_up]
    # Overlap, unlike the budget, is about quota actually spent — a run that
    # died inside the fade window still spent it, so this reads every run of
    # every unit that SPENDS that quota; a Polymarket run inside the window
    # spent none (KALSHI_BATCH_UNITS).
    overlaps = [
        (r, _fade_overlap_h(r.start, r.end))
        for unit, rs in measured.items()
        if unit in KALSHI_BATCH_UNITS
        for r in rs
        if _fade_overlap_h(r.start, r.end) > 0
    ]

    keys = {f"{r.unit}@{r.end:%Y-%m-%dT%H:%M}" for r, _ in overlaps}
    keys |= {f"abort:{r.unit}@{r.end:%Y-%m-%dT%H:%M}" for r in aborted}
    keys |= {f"catchup:{r.unit}@{r.end:%Y-%m-%dT%H:%M}" for r in over if id(r) in catch_up}
    fresh = keys - reported
    entry["reported"] = sorted(reported | keys)
    entry.setdefault("first_seen", now.isoformat())
    _save_state(state)

    # The bare `unit@end` form IS the overlap key, so every other kind has to be
    # subtracted by name. (A catch-up key is minted in the same run as that
    # run's overlap key when both apply, so today a missed prefix could not
    # flip a verdict — but the set is read as "overlaps", and the next kind
    # added here would not be so lucky.)
    fresh_overlap = {k for k in fresh if not k.startswith(("abort:", "catchup:"))}
    fresh_abort = [r for r in aborted if f"abort:{r.unit}@{r.end:%Y-%m-%dT%H:%M}" in fresh]
    fresh_catch_up = [
        r for r in over if id(r) in catch_up and f"catchup:{r.unit}@{r.end:%Y-%m-%dT%H:%M}" in fresh
    ]

    worst = {u: max(r.wall_h for r in rs) for u, rs in healthy.items() if rs}
    detail = (
        f"{sum(len(rs) for rs in healthy.values())} completed run(s) over "
        f"{BATCH_RUN_LOOKBACK_DAYS}d"
    )
    if worst:
        detail += "; worst " + ", ".join(
            f"{u} {worst[u]:.2f}h/{BATCH_RUN_BUDGET_H[u]:g}h" for u in sorted(worst)
        )
    if aborted:
        detail += (
            f"; {len(aborted)} aborted ("
            + ", ".join(
                f"{r.unit} {r.end:%m-%d %H:%M}Z after {r.wall_h:.2f}h"
                for r in sorted(aborted, key=lambda r: r.end)
            )
            + ")"
        )
    starved = sorted(u for u, rs in healthy.items() if not rs)
    if starved:
        detail += (
            f"; UNVERIFIED, every run aborted so the budget is unmeasured: {', '.join(starved)}"
        )
    unmeasured = sorted(u for u, r in runs.items() if not r)
    if unmeasured:
        detail += f"; UNMEASURED: {', '.join(unmeasured)}"

    if stale_budget or fresh_catch_up or fresh_overlap or fresh_abort:
        reasons = (
            [
                f"{r.unit} ran {r.wall_h:.2f}h (budget {BATCH_RUN_BUDGET_H[r.unit]:g}h), "
                f"{r.start:%m-%d %H:%M}Z -> {r.end:%m-%d %H:%M}Z{r.segments}" + clause(r)
                for r in sorted(stale_budget + fresh_catch_up, key=lambda r: r.end)
            ]
            + [
                f"{r.unit} spent {h:.2f}h inside the {FADE_WINDOW_START_H}:00Z fade window "
                f"({r.start:%m-%d %H:%M}Z -> {r.end:%m-%d %H:%M}Z)"
                for r, h in overlaps
                if f"{r.unit}@{r.end:%Y-%m-%dT%H:%M}" in fresh_overlap
            ]
            + [
                f"{r.unit} ABORTED {r.wall_h:.2f}h in at {r.end:%m-%d %H:%M}Z — its wall "
                f"clock measures the abort, not the work"
                for r in sorted(fresh_abort, key=lambda r: r.end)
            ]
        )
        check(name, False, detail + "; " + "; ".join(reasons))
        return
    # `catch_up` is NOT implied by `aborted`: a recorded catch-up outlives its
    # abort in the lookback (`aged_out` above), and dropping it from this test
    # would print PASS over a breach that is still in the window.
    if overlaps or aborted or catch_up:
        past = (
            [
                f"{r.unit} overlapped the fade window by {h:.2f}h ending {r.end:%m-%d %H:%M}Z"
                for r, h in overlaps
            ]
            + [
                f"{r.unit} aborted {r.wall_h:.2f}h in at {r.end:%m-%d %H:%M}Z"
                for r in sorted(aborted, key=lambda r: r.end)
            ]
            + [
                f"{r.unit} ran {r.wall_h:.2f}h (budget {BATCH_RUN_BUDGET_H[r.unit]:g}h) "
                f"ending {r.end:%m-%d %H:%M}Z{r.segments}" + clause(r)
                for r in sorted((r for r in over if id(r) in catch_up), key=lambda r: r.end)
            ]
        )
        watch(name, f"{detail}; " + "; ".join(past) + " (already reported)")
        return
    check(name, True, detail)
    _record_ok("batch-run-budget", now)


# EXP-1383 — WHAT READS QA'S OWN VERDICT. Nothing did.
# `hyxlab-qa.service` is `Type=oneshot` with no `OnFailure=`, no
# `ExecStopPost=` and no notifier, and the repo contains no `systemctl
# is-failed`, no `--failed` and no other reader of a unit's state (checked
# repo-wide 2026-09-05). So `sys.exit(1)` set the unit to `failed` where
# nothing queried it, and the `NOT a full pass` line exits 0 — for that one
# even systemd's own state reads clean. The journal holds both, and the only
# journal reader in this project is qa.py itself (`_journal`, and
# `read_batch_runs` over the two units in BATCH_RUN_BUDGET_H, which does not
# include this one). That makes the answer structural rather than a matter of
# taste: the only consumer available to QA is the NEXT QA run, so it is made
# one here.
#
# WHAT THIS CATCHES that nothing else can. The freshness checks are
# INSTANTANEOUS (EXP-1359), so a defect that repairs itself between two 10:00Z
# runs leaves no trace anywhere: yesterday's FAIL scrolled past in a journal
# nobody reads and today's run is green. Recording the verdict makes the heal
# reportable. The same record makes a MISSED run reportable, which is the
# other half — a disabled timer, a box that stayed down, or a qa.py that dies
# before its first line all look identical from inside a run that happens.
#
# WHAT IT CANNOT DO, stated so the next pass does not assume otherwise: report
# its own non-execution. No in-process check can, which is exactly why the gap
# arm reads the record's AGE instead of trusting that a run occurred — a
# crash-looping QA is named by the first run that completes, and until one
# does, no reader inside this process exists to name it.
QA_RUN_SECTION = "run"
QA_RUN_CHECK = "prior QA run was read"
# The timer is daily (17:10Z since 2026-12-04, 10:00Z before) with
# `Persistent=true`, so consecutive records
# sit 24h apart and ONE missed slot is 48h. 36h is the midpoint: it trips on a
# single missed run while leaving 12h of slack for a late start or a boot
# catch-up, and it is the tolerance SKIP_MAX_AGE_H already uses for the same
# daily cadence.
QA_RUN_GAP_BUDGET_H = 36.0


def _own_findings() -> list[str]:
    """This run's failures MINUS its own prior-run report. Including that
    report would let one unread failure re-arm the report of itself, every
    day, forever — the check would then be describing nothing but its own
    echo."""
    return [f for f in _failures if f != QA_RUN_CHECK]


def _record_run(failures: list[str], skipped: list[str], now: datetime, unread: str = "") -> None:
    """Persist WHAT THIS RUN FOUND, for the next run to read back.

    The two lists are stored rather than a single verdict word because the
    next run's question is not "did it pass" but "did anything it reported go
    unread" — and that is answered per NAME, against what is true today.

    `unread` is THIS run's own `qa_prior_run` reason, and it is a THIRD field
    rather than a sixth name in `failures` on purpose. The record has two
    readers asking different questions, and one list cannot answer both:

      next qa run  -> "did a name I reported go quiet?"  MUST NOT see this
                      one. `_own_findings` explains why: an unread failure
                      would re-arm the report of itself, every day, forever.
      health digest -> "what did the last run find?"     MUST see it. It is
                      the whole finding, and it is invisible in `failures` by
                      the construction directly above.

    Keeping it out of `failures` preserves the first answer exactly; putting
    it on the record at all is what gives the second one a path. Nothing
    compares against this field, so it cannot echo.
    """
    state = _load_state()
    state[QA_RUN_SECTION] = {
        "last_run": now.isoformat(),
        "failures": sorted(failures),
        "skipped": sorted(skipped),
        "unread": unread,
    }
    _save_state(state)


@dataclass(frozen=True)
class PriorRun:
    """The last recorded run, as the one parser of the record reports it."""

    at: datetime
    failures: tuple[str, ...]
    skipped: tuple[str, ...]
    #: The run's own `qa_prior_run` reason, "" if it passed. Absent on any
    #: record written before this field existed, which reads the same as a
    #: pass -- the conservative direction: a digest that stays silent about
    #: one historical run, never one that invents a finding for it.
    unread: str = ""


def _prior_run(state: dict | None = None) -> PriorRun | None:
    """The last recorded run, or None if there is none — one parser for the
    record, so nothing can hold a second opinion about what it says. `state`
    lets a reader outside this process pass a record loaded from another
    tree's path without reimplementing the parse.

    A record written by an older qa.py, a truncated file or a hand-edited
    timestamp all read as "no prior run": the alternative is failing on the
    day the check is installed, which is how a check gets switched off. Naive
    timestamps are read as UTC — sections.json has carried both forms since
    before this record shared it.
    """
    entry = (_load_state() if state is None else state).get(QA_RUN_SECTION)
    if not isinstance(entry, dict):
        return None
    try:
        at = datetime.fromisoformat(entry["last_run"])
    except (KeyError, TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)

    def _names(key: str) -> tuple[str, ...]:
        raw = entry.get(key)
        return tuple(str(x) for x in raw) if isinstance(raw, list) else ()

    raw_unread = entry.get("unread")
    return PriorRun(
        at,
        _names("failures"),
        _names("skipped"),
        raw_unread if isinstance(raw_unread, str) else "",
    )


def qa_prior_run(
    now: datetime | None = None,
    failures: list[str] | None = None,
    skipped: list[str] | None = None,
    ran: list[str] | None = None,
    watched: list[str] | None = None,
) -> str:
    """Read back what the previous run reported, because nothing else does.

    Returns the reason it FAILED on, or "" — so that `main` can put this
    check's own finding on the record for the digest, which `_own_findings`
    keeps out of `failures` and which therefore reached no reader at all.
    See `_record_run`.

    Runs LAST, and is given this run's own findings, because both of its arms
    are comparisons against today:

      record too old  -> the run did not HAPPEN. The archive went unwatched
                         across the gap, whatever the last run said.
      unread + healed -> a name the prior run FAILED or SKIPPED that is green
                         today AND was actually re-run today (`ran`). That is the state nothing else in the project
                         can see: the checks are instantaneous (EXP-1359), so
                         a defect that repairs itself between two 10:00Z runs
                         leaves yesterday's line in a journal nobody reads and
                         today's run green.

    ONLY THE HEALED SET, and the production steady state is why. `collect-skips`
    reports UNVERIFIED — hence SKIPPED — on every run of a healthy box, so
    "the prior run was partial" is the NORMAL verdict here and an arm that
    fired on it would fail every night forever. A name that is still failing
    or still skipped today is reported by today's own line and bounded by its
    own clock (SKIP_MAX_AGE_H); repeating it here would be a second opinion
    about a live state, which is the noise that trains an operator to stop
    reading QA. What is NOT repeated anywhere is the name that went quiet.

    That is also what keeps the FAIL from re-arming itself: the record written
    after this check carries the OTHER sections' findings, so a healed failure
    is named exactly once and its own report is not a finding to report.
    """
    now = now or datetime.now(UTC)
    today_failed, today_skipped = set(failures or ()), set(skipped or ())
    # A name that FAILED today ran today, by construction — folded in so the
    # execution evidence cannot disagree with the findings it is filtering.
    today_ran = set(_ran if ran is None else ran) | today_failed
    # Measured today, condition still there, deliberately not failed on. Ran --
    # so not unwatched -- but not green either, so it is kept out of `today_ran`
    # rather than folded into it. See `watch()`.
    today_open = set(_watched if watched is None else watched)
    prior = _prior_run()
    if prior is None:
        check(QA_RUN_CHECK, True, "no prior run on record — nothing to read back")
        return ""
    age_h = (now - prior.at).total_seconds() / 3600.0
    reasons = []
    if age_h > QA_RUN_GAP_BUDGET_H:
        reasons.append(
            f"QA DID NOT RUN — last run {prior.at:%Y-%m-%d %H:%M}Z, {age_h:.1f}h ago "
            f"(budget {QA_RUN_GAP_BUDGET_H:.0f}h)"
        )
    # HEALED IS A CLAIM ABOUT TODAY, SO ONLY TODAY'S EXECUTED CHECKS CAN MAKE IT.
    # A name absent from `today_failed` does not mean it passed — it means no
    # FAIL was recorded for it, and a check that never reached a verdict records
    # none. Both no-verdict paths were live on the 09-11 10:00Z run, and this
    # arm announced BOTH as "green today":
    #
    #   SKIP  — `collector cycles are not skipped for the lock` FAILED on 09-10
    #           and printed SKIP/UNVERIFIED on 09-11 (no cycle waited out the
    #           lock), in the same file whose exit path already says a skipped
    #           section is NOT a passed one.
    #   WATCH — `batch units within measured run budget` FAILED on 09-10 naming
    #           the 09-10 07:45Z sweep abort, and on 09-11 printed
    #           `WATCH ... (already reported)` and RETURNED. The abort had not
    #           gone away; the report of it had been acknowledged.
    #
    # The section namespace could not catch either: the record's `skipped` list
    # holds SECTION names ("collect-skips") and its `failures` list holds CHECK
    # names, so the check name crossed into an arm that could not see the skip
    # — and no section is skipped at all in the WATCH case. `_ran` is fed from
    # `check()`, the one place a PASS or FAIL verdict is reached, so it covers
    # both paths and whatever third one is written next without being told.
    #
    # THAT LAST CLAUSE WAS WRONG ABOUT THE WATCH PATH, and production said so on
    # 2026-09-18: `batch units within measured run budget` printed its measured
    # WATCH line and this check reported it, three lines below, as "the section
    # did not run". Covering a path is not the same as classifying it. A WATCH
    # that MEASURED its condition is a verdict -- just not one `check()` can
    # spell -- and it belongs in neither set here: not healed (the abort is
    # still on the books) and not unwatched (it ran). `watch()`/`_watched` is
    # that third outcome, and it lands in `still` below. The UNMEASURED WATCHes
    # do still belong here: "did not run" is the true thing to say about them.
    unwatched = sorted(set(prior.failures) - today_ran - today_open)
    healed_f = sorted((set(prior.failures) & today_ran) - today_failed)
    healed_s = sorted(set(prior.skipped) - today_skipped)
    if healed_f:
        reasons.append(f"prior run FAILED {healed_f} and is green today — nothing read it")
    if healed_s:
        reasons.append(f"prior run SKIPPED {healed_s} and ran today — nothing read it")
    # Reported as CONTEXT on whatever verdict the arms above reach, never as a
    # reason of its own. A prior failure whose section skips again today is the
    # normal shape of a chronic skip (`collect-skips` is UNVERIFIED on every run
    # of a healthy box), so failing on it would fire every night forever — the
    # same trap the healed-only rule above exists to avoid. How long a section
    # may go unrun is already owned, and bounded, by its own
    # `<section> checks completed within 36h` line.
    tail = (
        f"; {unwatched} not re-checked today — the section did not run, so "
        "neither healed nor still-failing can be claimed"
        if unwatched
        else ""
    )
    if reasons:
        reason = "; ".join(reasons) + tail
        check(QA_RUN_CHECK, False, reason)
        return reason
    still = sorted((set(prior.failures) | set(prior.skipped)) - set(unwatched))
    check(
        QA_RUN_CHECK,
        True,
        f"prior run {prior.at:%m-%d %H:%M}Z was {age_h:.1f}h ago"
        + (f"; {still} still open today, reported by their own lines" if still else ", clean")
        + tail,
    )
    return ""


def main() -> None:
    ap = argparse.ArgumentParser(description="hyxlab daily data-quality checks")
    ap.add_argument("--hours", type=float, default=26.0, help="recency window")
    args = ap.parse_args()

    now = datetime.now(UTC)
    print(f"[qa] {now:%Y-%m-%d %H:%M} window={args.hours}h", flush=True)
    # So the block below describes THIS run's attaches and not an import's.
    reset_attach_waits()
    try:
        qa_disk_headroom()  # filesystem-only; must not be gated by an archive lock
        qa_stream(args.hours)
        qa_divergence()  # sidecar ledger + report dir; never gated by the archive lock
        pull_age_d = qa_archive(args.hours, poly_cut=poly_cut_runs())
        qa_signals_fetch(pull_age_d)  # sidecar witness; the archive cannot see a dropped series
        qa_collect_skips()  # sidecar journal; never gated by the archive lock
        qa_collect_spool()  # the recovery half of the same hole; also sidecar-only
        qa_collect_source_errors()  # collect_cycles, else journal: a source failing every tick exits 0
        qa_stream_stalls()  # ledger + journal witness; a stall IS the archive unwritable
        qa_fade_window_capture()  # journal-only, for the same reason
        qa_batch_run_budget()  # journal-only, for the same reason
        qa_poly_since_audit()  # journal-only: the sweep's own done line
        qa_kalshi_settled_audit()  # journal-only: the Kalshi sweep's own done line
        # `_ran` and `_watched` are read here for the same reason the findings
        # are: they must be the LIVE sets at the moment of the comparison, not
        # ones captured earlier.
        # the only reader of the last run
        unread = qa_prior_run(now, _own_findings(), _skipped, _ran, _watched)
        # Re-read AFTER the check rather than reusing the list above: the
        # exclusion is then a live filter, not an artifact of statement order.
        _record_run(_own_findings(), _skipped, now, unread)  # BEFORE either exit path
    finally:
        # WHAT QA COST THE WRITERS IT READS, and in `finally` for the same
        # reason `charge_hold` records there: a section that raised still held
        # the file for every second up to the exception, and a run that died
        # is the one whose holds most need a witness (mistakes #91). QA writes
        # no JSON, so this line is the whole artifact -- it must name the file
        # per hold, which `attach_wait_line` does since the scalars stopped
        # being a sum over different locks (mistakes #101). No budget is
        # printed: `_connect_ro` hand-rolls its own ladder in
        # `RETRY_SLEEP_S` steps rather than using a `store` budget, so a
        # `budget_s` here would be a denominator from another ladder.
        print(attach_wait_line(attach_wait_block(rows=False), prefix="[qa]"), flush=True)
    if _failures:
        print(f"[qa] {len(_failures)} FAILURES: {_failures}", flush=True)
        sys.exit(1)
    # A skipped section is NOT a passed one. Saying "all checks pass" while
    # half the checks never ran is how the archive half went unwatched on 10
    # of 14 runs (Jul 20 – Aug 02 2026) with every journal line reading green.
    if _skipped:
        print(
            f"[qa] {_passes} checks pass, {len(_skipped)} SECTION(S) SKIPPED "
            f"({', '.join(_skipped)}) — NOT a full pass",
            flush=True,
        )
        return
    print("[qa] all checks pass", flush=True)


def stop_post() -> None:
    """`python -m collector.qa --clear-snapshot`, the unit's second
    ExecStopPost. Deliberately NOT a branch of `main`: no exit may precede
    the run record there (tests/test_qa_prior_run.py), and this runs no check,
    reads no verdict and writes no record."""
    n, size = clear_stream_snapshot()
    if n:
        print(
            f"[qa] stop-post: cleared {n} leftover entr{'y' if n == 1 else 'ies'} from"
            f" data/{STREAM_SNAPSHOT_DIRNAME} ({size / 1e9:.1f} GB apparent) -- the run"
            " ended without reaching its own cleanup",
            flush=True,
        )
    else:
        print(f"[qa] stop-post: data/{STREAM_SNAPSHOT_DIRNAME} already empty", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--clear-snapshot"]:
        stop_post()
    else:
        main()
