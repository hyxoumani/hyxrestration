"""Polymarket archival sweep: metadata, volume series, price history,
trade tails — everything the venue still serves (probed 2026-07-07).

    python -m collector.poly_sweep [--db ...] [--min-volume 10000] [--limit N]

Retention facts driving the design:
- prices-history: ~60-day ROLLING window; closed markets purge ~1-2
  months after close → capture incrementally (per-token watermark),
  daily, before it rolls off.
- data-api trades: hard cap of the LAST 3,000 prints per market — a
  tail sample, never a tape. The forward tape is the WS stream; these
  tails fill in low-volume markets completely and busy ones partially.
- Gamma metadata + volumeNum/liquidityNum: full history, cheap — swept
  volume-desc down to --min-volume, plus recently-closed markets for
  settlement results.

Plays nice with the 5-min collector: REST fetching holds no lock; DB is
touched in short flock-guarded bursts (same pattern as trades_backfill).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import duckdb
import requests

from collector.netwait import OutagePause
from collector.stmtcost import StatementCost
from collector.sweep import ABORT_CONSEC_DISK_FULL, is_disk_full, wait_for_space
from collector.venues import polymarket as poly
from collector.venues import polymarket_prices as polyprices
from collector.venues import polymarket_tail as polytail
from hyxlab.diskfloor import refuse_below_floor
from hyxlab.lockid import instance_lock_or_reason, note_holder
from hyxlab.store import (
    attach_wait_block,
    attach_wait_line,
    charge_hold,
    open_retry,
    reset_attach_waits,
)

#: When a batch is worth a writer burst. The trades dedup is a full read of
#: `trades.market_id` (703M rows on the 2026-10-24 backup; poly ids are random
#: hex, so the BETWEEN prunes nothing) and its cost is per FLUSH, not per row:
#: measured on that backup at 4 threads, 7.21s for 25 markets / 18k prints,
#: 7.80s for 100 / 74k, 6.82s for 200 / 164k. Until 2026-12-05 the trigger was
#: 100 ENUMERATED markets, priced when every market brought its full tail
#: (~74k prints a batch). The since-walk cut an open batch to ~17k prints, and
#: in the closed segment 9 markets in 100 are fetched at all -- the rest are
#: resolved skips with a Gamma row and nothing else -- so the 12-05 run paid
#: 195 scans, `trades` 34.7 min of flush for 1.95M fetched prints against 34.5
#: for 5.13M the day before. The trigger is now the batch's ROWS, at the size
#: the 100-market batch used to be, so a failed flush carries what it did.
FLUSH_ROWS = 100_000
#: Enumerated markets a batch may carry whatever its rows: the bound on the
#: Gamma rows, stats rows and sweep-log rows of skipped markets, and (with
#: `FLUSH_ROWS`) on the fetching a kill loses -- ~22 min of a quiet open
#: segment at 1.3 s a market, refetched by the next run.
FLUSH_MARKETS = 1000
LOCK_FILE = "data/writer.lock"
REQUEST_PAUSE_S = 0.25  # CLOB/data-api pacing

#: DuckDB worker threads for this sweep's writes. The default (one per core,
#: 24 here) is what sized the 2026-10-11 anon spikes: a 25-market trades flush
#: dedups against every poly print (the market_id scope's BETWEEN spans the
#: whole random-hex range, so it never prunes), and each scan thread holds its
#: own buffers OUTSIDE `memory_limit`. Measured on the 10-10 backup, one real
#: 43,966-print batch: uncapped 7.7 GiB / 8.9s; capped at 2G (limit 1 GiB) at 24
#: threads, OOM-killed; at 4 threads 855 MiB under a 1G cap in 6.4-6.8s. 2
#: threads is 725 MiB but 9.1s. So 4 is the fastest setting as well as a small one.
DUCK_THREADS = 4


def _open(db: str):
    """`open_retry` + the thread pin, closing on any escape (#97: a wrapper
    that owns the connection between the open and its caller leaks the
    writer lock if the tuning raises)."""
    store = open_retry(db)  # readers (QA/doctor/backtest) don't take the flock
    try:
        store.conn.execute(f"SET threads = {DUCK_THREADS}")
    except BaseException:
        store.close()
        raise
    return store


#: The statements of one flush burst, in the order they run. `open` is the
#: attach (its retry ladder included) and precedes the hold; the rest ARE the
#: hold, `close` being DuckDB's checkpoint. The run's holds rose from a
#: 3,091-3,768 s band to 4,097 / 5,647 / 4,835 s on 2026-11-15..17 for the
#: same ~180 flushes and the same rows, and nothing said which statement:
#: the archive's state was ruled out only by replaying the dedup reads on
#: two backup slots (mistakes #208, #209). Summed on the done line as
#: `flush_steps_min`.
FLUSH_STEPS = ("open", "markets", "stats", "prices", "trades", "tail_stops", "sweep_log", "close")
#: A flush whose hold reaches this prints its own line with the split. The
#: routine hold is 17-32 s and a run's worst 75-109 s (11-10..11-17), so this
#: is the tail: a handful of lines a day, each stamped by the journal.
LONG_FLUSH_S = 60.0


def _step(spent: dict, name: str, fn):
    """Run `fn`, charging its wall to `spent[name]` whether or not it raised:
    a statement that failed after 80 s held the file for 80 s."""
    t = time.monotonic()
    try:
        return fn()
    finally:
        spent[name] = spent.get(name, 0.0) + (time.monotonic() - t)


def long_flush_line(
    spent: dict, lock_s: float, n_prices: int, n_trades: int, cost: StatementCost | None = None
) -> str | None:
    """The journal line for one flush, or None under `LONG_FLUSH_S`. The hold
    is every step but `open`; zero steps are left out. `cost` adds where the
    hold went by statement kind and how much of it was CPU (mistakes #212:
    `trades 73.1` is three kinds of work, and 10 s of it on a replay)."""
    held = sum(v for k, v in spent.items() if k != "open")
    if held < LONG_FLUSH_S:
        return None
    split = ", ".join(f"{k} {spent[k]:.1f}" for k in FLUSH_STEPS if spent.get(k, 0.0) >= 0.05)
    by_kind = cost.clause() if cost is not None else ""
    return (
        f"[poly] long flush: held {held:.1f}s after {lock_s:.1f}s queued ({split})"
        f" for {n_prices} prices + {n_trades} trades staged"
        + (f" [by statement: {by_kind}]" if by_kind else "")
    )


def flush_due(batch: dict) -> bool:
    """Whether the batch is worth a burst: `FLUSH_ROWS` staged price and
    trade rows, or `FLUSH_MARKETS` enumerated markets."""
    return (
        len(batch["prices"]) + len(batch["trades"]) >= FLUSH_ROWS
        or len(batch["infos"]) >= FLUSH_MARKETS
    )


def _flush(db: str, batch: dict) -> None:
    spent: dict[str, float] = {}
    lock_s = [0.0]  # seconds queued on the flock, legible to the `finally`
    staged = (len(batch["prices"]), len(batch["trades"]))
    cost: StatementCost | None = None
    try:
        with open(LOCK_FILE, "a") as lock:
            # The flock is a SECOND lock in front of the attach, shared with the
            # 5-min collector, the kalshi sweep, signals, migrate -- and the
            # attach ledger (`[poly] attach_wait:`) starts its clock AFTER it:
            # 2026-10-23's done line carried `flush 157.6 min` with the ledger
            # explaining 2 min of waiting and 110 min of holding, ~45 min of
            # flush wall spent in neither (10-22: ~1 min). Timed here so the
            # done line can say whether that gap is this queue.
            t_l = time.monotonic()
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock_s[0] = time.monotonic() - t_l
            batch["lock_wait_s"] = batch.get("lock_wait_s", 0.0) + lock_s[0]
            note_holder(LOCK_FILE)
            # Refused BEFORE the attach when the disk is under the floor: the
            # kernel's own refusal lands mid-checkpoint (mistakes #257).
            refuse_below_floor(db)
            store = _step(spent, "open", lambda: _open(db))
            cost = StatementCost.attach(store)
            try:
                # `charge_hold`: `_open` is a wrapper (open + thread pin) that
                # hands the connection here, so THIS body is the hold -- on the
                # 5-minute collector's file, one burst per batch across a 15-17h
                # run, summed on the `[poly] attach_wait:` line after `done:`.
                # It closes the store in its own `finally` (close, THEN clock).
                with charge_hold(lambda: _step(spent, "close", store.close)):
                    if batch["infos"]:
                        _step(spent, "markets", lambda: store.upsert_markets(batch["infos"]))
                    if batch["stats"]:
                        _step(spent, "stats", lambda: store.insert_poly_stats(batch["stats"]))
                    if batch["prices"]:
                        batch["n_prices"] += _step(
                            spent, "prices", lambda: store.insert_poly_prices(batch["prices"])
                        )
                    if batch["trades"]:
                        batch["n_trades"] += _step(
                            spent, "trades", lambda: store.insert_trades(batch["trades"])
                        )
                    # Carried in the batch, not drained from the client here: a
                    # failed flush holds the batch and retries it, and a stop
                    # drained inside the failing burst would be the one row the
                    # retry no longer has -- archiving a short tail with no record
                    # that it was short, which is precisely the blindness this
                    # table removes.
                    if batch["tail_stops"]:
                        batch["n_tail_stops"] += _step(
                            spent,
                            "tail_stops",
                            lambda: store.insert_poly_tail_stops(batch["tail_stops"]),
                        )
                    if batch.get("swept"):
                        _step(
                            spent, "sweep_log", lambda: store.insert_poly_sweep_log(batch["swept"])
                        )
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        # Summed and printed on the failure path too: a burst that died at
        # its trades insert is the one whose split is wanted.
        total = batch.setdefault("step_s", {})
        for k, v in spent.items():
            total[k] = total.get(k, 0.0) + v
        line = long_flush_line(spent, lock_s[0], *staged, cost=cost)
        if line:
            print(line, flush=True)
    batch["infos"], batch["stats"], batch["prices"], batch["trades"] = [], [], [], []
    batch["tail_stops"], batch["swept"] = [], []


def disk_full_stop(db: str, totals: dict, consec: int, *, wait=None) -> None:
    """A flush the disk refused: wait for space as the Kalshi sweep does, and
    END the run when it does not come back.

    Until 2026-12-01 this sweep had no such stop. On 2026-11-30 it enumerated
    for 3.6 h on a disk at zero with `144921 prices, 93059 trades` frozen and
    1,358 `flush failed, batch held` lines, each one a write attempted at the
    edge of ENOSPC against the file the 5-minute collector shares -- the
    condition that tore a metadata block of it at 06:18:27Z (mistakes #257).
    The batch is held, never dropped: the next flush retries it, and a run
    that exits here re-reads the same tokens from their watermarks tomorrow.
    Exit 75 so the unit files it as a failure with this line as its last.
    """
    totals["disk_full_skips"] = totals.get("disk_full_skips", 0) + 1
    print("[poly] flush SKIPPED: archive disk FULL; batch held, waiting for space", flush=True)
    back, waited, free_b = (wait or wait_for_space)(db)  # resolved at call time
    totals["disk_full_wait_s"] = round(totals.get("disk_full_wait_s", 0.0) + waited, 1)
    if back and consec < ABORT_CONSEC_DISK_FULL:
        print(
            f"[poly] disk has {free_b / 1e9:.1f} GB free again after {waited:.0f}s; continuing",
            flush=True,
        )
        return
    why = (
        f"{consec} consecutive flushes refused with {free_b / 1e9:.1f} GB reading free"
        if back
        else f"no space back after {waited:.0f}s ({free_b / 1e9:.1f} GB free)"
    )
    print(
        f"[poly] ABORT: the archive's disk is FULL -- {why}; watermarks intact,"
        f" next run resumes ({totals['disk_full_skips']} full-disk skip(s),"
        f" {totals['disk_full_wait_s']:.0f}s waited)",
        flush=True,
    )
    sys.exit(75)


#: Markets between progress lines; also the window the trailing rate is read over.
PROGRESS_EVERY = 200
#: `poly_sweep_log` rows this far back are the previous daily run (04:15Z,
#: ~17h) and nothing older; a market's LATEST wall in the window is its prior.
ETA_PRIOR_LOOKBACK_H = 30
#: Tail-stop classes the #81 absorber is licensed for (the next sweep
#: re-fetches a truncated tail): every one of the 3,418 stops over
#: 2026-09-06..11-02 carried 429 or 408. 500 joined on 2026-11-15, measured
#: per market and per depth: the Data API began answering a sparse 500 on
#: tail pages on 11-14 (7 stops that run, 4 the next, 11 distinct markets),
#: and the 11-15 sweep re-fetched all 7 of 11-14's deeper than the stop --
#: 4 open (2000/0/500/0 prints at the stop -> 5764/3094/4654/1850 archived)
#: and 3 FIRST SEEN CLOSED, where the re-fetch exists only because
#: `Store.poly_resolved_complete` keeps a market that owes a tail out of the
#: skip set (1000/0/500 -> 1642/1546/1864). A live re-read of 11-15's four
#: 3.5 h later: 26 pages, 0 x 500. QA holds the class to a tighter band of
#: its own (`qa.POLY_TAIL_STOP_CLASS_BUDGET`). Owned here because the absorber
#: is this module's; `collector.qa` reads the ledger against the same set.
TAIL_STOP_CLASSES = frozenset({429, 408, 500})
#: Days the lookback walks back, one run each, to find a prior run whose
#: tail-stop ledger carries NO foreign class. A run whose tails all stopped
#: on a class outside `TAIL_STOP_CLASSES` recorded a wall per market with
#: the tail missing from it: 2026-11-03 (7,871 x 410, mistakes #154) summed
#: 243 min against 378-398 on the two clean days before it, p90 1.26 s vs
#: 4.6-5.0 s. Weighted against it, the 2026-11-04 line opened at x3.41 and
#: walked to x1.81 by 6,000 -- the scale absorbing a shortfall that is not
#: uniform across rank (the open, trade-heavy markets lose the most) -- so
#: the estimate read LOW all the way. A refused run is named on the line.
ETA_PRIOR_MAX_DAYS_BACK = 7
#: A `poly_sweep_log` wall above this is a FETCH (at least one HTTP round
#: trip); below it, the skip branch (median 6e-6 s on the 2026-10-20 backup).
#: The log does not record which branch ran, so this is how a prior run's
#: first-seen-closed fetches are told apart inside today's skip set.
SKIP_WALL_MAX_S = 0.01


def prior_market_wall(store, now: datetime | None = None) -> dict[str, float]:
    """`market_id -> wall seconds` from the previous CLEAN run's `poly_sweep_log`.

    Advisory: a wrong prior costs an ETA, nothing else, so a store with no
    archive behind it or any read failure returns {} and the line falls back
    to the mean rate, tagged. The refusal half is `load_prior`.
    """
    return load_prior(store, now)[0]


def load_prior(store, now: datetime | None = None) -> tuple[dict[str, float], str]:
    """`(market_id -> wall seconds, refusal note)` for the ETA line.

    The lookback starts at `ETA_PRIOR_LOOKBACK_H` (the previous daily run)
    and widens a day at a time, up to `ETA_PRIOR_MAX_DAYS_BACK`, past every
    day whose `poly_tail_stops` rows carry a status outside
    `TAIL_STOP_CLASSES` -- a run that fetched prices and no tails is not a
    prior for a run that fetches both. Within the window a market's LATEST
    wall on a non-refused day wins. The note names each refused day with its
    foreign class and count (`11-03 refused: 7871 x 410`), empty when none.
    """
    conn = getattr(store, "conn", None)
    if conn is None:
        return {}, ""
    now = now or datetime.now(UTC).replace(tzinfo=None)
    floor = now - timedelta(hours=ETA_PRIOR_LOOKBACK_H, days=ETA_PRIOR_MAX_DAYS_BACK)
    try:
        foreign = conn.execute(
            "SELECT CAST(stopped_at AS DATE), status, count(*) FROM poly_tail_stops"
            " WHERE stopped_at >= ? AND status IS NOT NULL AND status NOT IN ("
            + ",".join("?" * len(TAIL_STOP_CLASSES))
            + ") GROUP BY 1, 2 ORDER BY 1, 3 DESC",
            [floor, *sorted(TAIL_STOP_CLASSES)],
        ).fetchall()
        rows = conn.execute(
            "SELECT CAST(swept_at AS DATE), market_id, arg_max(wall_s, swept_at),"
            " max(swept_at) FROM poly_sweep_log WHERE swept_at >= ? GROUP BY 1, 2",
            [floor],
        ).fetchall()
    except duckdb.Error:
        return {}, ""
    refused = {d for d, _, _ in foreign}
    for back in range(ETA_PRIOR_MAX_DAYS_BACK + 1):
        since = now - timedelta(hours=ETA_PRIOR_LOOKBACK_H, days=back)
        prior: dict[str, float] = {}
        latest: dict[str, datetime] = {}
        for day, market, wall, at in rows:
            if day in refused or at < since:
                continue
            if market not in latest or at > latest[market]:
                latest[market] = at
                prior[market] = float(wall)
        if prior:
            break
    else:
        return {}, _refusal_note(foreign, now)
    named = [r for r in foreign if r[0] >= (since - timedelta(days=1)).date()]
    return prior, _refusal_note(named, now)


def _refusal_note(foreign: list[tuple], now: datetime) -> str:
    """`11-03 refused: 7871 x 410` per refused day, the top class per day."""
    seen: dict = {}
    for day, status, n in foreign:
        seen.setdefault(day, (status, n))
    return ", ".join(f"{d:%m-%d} refused: {n} x {s}" for d, (s, n) in sorted(seen.items()))


def eta_weighted(
    done: list[str],
    remaining: list[str],
    elapsed_s: float,
    prior: dict[str, float],
    skip: set[str] | frozenset[str] = frozenset(),
    closed: set[str] | frozenset[str] = frozenset(),
) -> tuple[float, str]:
    """ETA in minutes for `remaining` plus a tag naming the estimate it is.

    With a prior: each remaining market costs its previous-run wall, scaled
    by today's pace -- elapsed over the prior cost of the markets already
    done, which absorbs the flushes and the day's rate limit (a flat x1.37
    across the 2026-10-20 run: the per-market wall is 73% of the loop).
    Without one: the mean rate since the start, tagged `mean rate` so a
    reader knows it carries the opening (2026-10-17: `~404` at 11,600 for
    328 actual) and, past the trade-heavy mid-rank, the other way
    (2026-10-18: `~509` at 10,000 for ~425).

    A market WITHOUT a prior is new to the enumeration, so no prior run set
    its result and today's run fetches it. It costs the median prior of the
    markets today FETCHES -- `skip`, the markets this run skips, is excluded
    from that population, because a skip's prior is the microseconds the
    skip branch took (median 1.8e-5 s over 18,458 priors on the 2026-10-20
    backup, 12,475 of them skips) and prices 1,151 new markets at nothing:
    ~40 min of a 478-min line (median fetched prior 1.56 s, x1.37).

    A market IN `skip` costs 0.0 whatever its prior says, on both sides of
    the scale. A market that resolved between the two runs was FETCHED by
    the prior run and is skipped by this one, so its prior is a fetch wall
    (2026-10-20: 1,671 such markets, median 5.3 s, 132 min unscaled);
    charged at that prior the line read `~125 min left` at 11,600 for 75
    actual, and on the done side the same priors inflated the pace
    denominator and walked the scale 1.44 -> 1.24 through the closed
    segment. The skip legs' flush time (15-19 s per 200) rides in the
    scale, so a skip-heavy remainder reads a few minutes low, not an hour
    high.

    An unpriced market in `closed` is a first-seen-closed fetch -- prices
    to the close plus the whole tail from offset 0 -- and costs the median
    prior of the markets that WERE that yesterday: today's skip members
    whose prior is a fetch wall (above `SKIP_WALL_MAX_S`). 2026-10-20:
    1,056 such markets ran 88.8 min, 5.0 s each, against a fetched median
    of 1.56 s dominated by the open segment; that pool's median was 5.27 s.
    With no such pool (the first run with a skip set) it falls back to the
    fetched median.
    """
    if not prior or not done or elapsed_s <= 0:
        mean = len(remaining) * elapsed_s / len(done) / 60 if done and elapsed_s > 0 else 0.0
        return mean, "mean rate"
    fetched = sorted(w for m, w in prior.items() if m not in skip) or sorted(prior.values())
    med = fetched[len(fetched) // 2]
    closed_fetched = sorted(w for m, w in prior.items() if m in skip and w > SKIP_WALL_MAX_S)
    closed_med = closed_fetched[len(closed_fetched) // 2] if closed_fetched else med

    def cost(m: str) -> float:
        if m in skip:
            return 0.0
        if m in prior:
            return prior[m]
        return closed_med if m in closed else med

    prior_done = sum(cost(m) for m in done)
    scale = elapsed_s / prior_done if prior_done > 0 else 1.0
    unpriced = sum(1 for m in remaining if m not in prior and m not in skip)
    eta = sum(cost(m) for m in remaining) * scale / 60
    return eta, f"prior-run weighted x{scale:.2f}, {unpriced} unpriced"


def eta_minutes(done: int, total: int, elapsed_s: float, window_s: float) -> tuple[float, float]:
    """`(mean-rate ETA, window-rate ETA)` in minutes for the markets left.

    The mean rate since the start carries the run's slow opening to its
    last line: on 2026-10-17 it read `~404 min left` at 11,600/18,497 for
    328 actual and `~60` at 17,400 for 48, and three passes pre-registered
    a budget FAIL off it. The trailing rate -- the last `PROGRESS_EVERY`
    markets over the seconds since the previous line -- is the other
    estimate; the line prints both and names them, so a reader projecting
    a done time knows which one is the bias. Both are advisory.
    """
    left = max(total - done, 0)
    mean = left * elapsed_s / done / 60 if done > 0 and elapsed_s > 0 else 0.0
    window = left * window_s / PROGRESS_EVERY / 60 if window_s > 0 else mean
    return mean, window


#: The since-walk (2026-12-05). Until then every fetched market's trade tail
#: was read from offset 0 every day: on 12-04 the open segment fetched
#: 4,390,886 prints in ~11,700 requests to insert the day's new ones, ~3% of
#: them (a sample of 150: median 1 new print a market a day, mean 22). An OPEN
#: market a prior run fetched now gets only the prints since that run, 20
#: markets to a request (`polytail.trades_since`). False restores the full tail
#: for every market.
SINCE_WALK = True
#: Seconds the walk reaches back past the START of the run that last fetched
#: the market. That start is already a margin -- the market's own fetch came
#: at least the ~4 min enumeration later -- and it was enough: on two backup
#: slots (12-03 and 12-04 03:30Z) the 12-03 run added 98,542 prints to 5,307
#: open markets fetched by both runs and NOT ONE was older than the 12-02
#: run's start (1,260,775 prints of the 30 days before it, identical counts
#: in both slots). The hour on top is for a venue whose feed lags more on
#: some other day; it costs ~2% of the walked rows.
SINCE_MARGIN_S = 3600
#: `poly_market_stats` rows this far back name the run that last fetched a
#: market. A market no run of the last four days fetched takes the full tail.
SINCE_LOOKBACK_DAYS = 4
#: Pages one merged walk may take before the batch falls back to single
#: tails: 30,000 prints for 20 markets, against ~440 on an ordinary day.
SINCE_MAX_PAGES = 30
#: Every open market still takes its FULL tail one day in this many, by a
#: hash of its id: the absorber for whatever the walk's premise misses (a
#: print the feed served later than the margin), bounded at a week, and the
#: run's audit -- that day the market is walked AND tailed, and the tail's
#: prints inside the walked window are counted against the walk's.
FULL_TAIL_EVERY_DAYS = 7
#: The audit compares prints older than this before the walk: the tail is
#: fetched after the walk, and a print lands in the feed up to minutes late.
AUDIT_SETTLE_S = 600

#: A CLOSED market the run still fetches (first seen closed) is walked as
#: well as tailed, and the two are joined. The tail's 3,000 is THIS client's
#: cap since v2 (the venue pages past it) and it binds on the busiest closing
#: days, the one fetch such a market ever gets: of 238 markets that closed
#: between the 12-02 and 12-03 runs, four came back at exactly 3,000 new
#: prints and the venue still serves 109, 1,021, 19 and 1,335 more of theirs
#: from after the 12-02 run's start (two controls under the cap: 0). The walk
#: has no such cap. The tail stays -- this is the market's last fetch, with
#: no rotation day behind it -- so the join can only add prints. On since
#: 2026-12-05, after the open segment's first production run read clean
#: (`audit_missed` 0 of 14,621 prints on 842 markets, 0 fallbacks, 0 foreign
#: rows); False leaves the closed segment tails-only, as it was.
CLOSED_WALK = True
#: Pages one merged walk of CLOSED markets may take: a closing day is a
#: burst, and a walk cut short here still keeps what it fetched (the tail is
#: fetched regardless).
SINCE_MAX_PAGES_CLOSED = 100
#: `trades_tail`'s own bound (its `max_offset` default): a tail this long was
#: cut by the client, not ended by the venue.
TAIL_CAP = 3000
#: Pages a market with NO floor (first seen, open or closed) is walked when
#: its tail comes back at `TAIL_CAP`; 0 leaves it at the tail. No floor means
#: nothing of its tape is archived, so the walk has no cutoff: it runs to the
#: end of the tape or this bound. 4-15 markets a day meet the cap on first
#: sight (five nightly slots, 12-01..12-04), and a sample of 24 markets
#: holding 3,000+ archived prints, paged at the venue: 21 tapes ended inside
#: 50 pages, 19 of them longer than the archive's copy (median x1.17, max
#: x10.7), 3 still paging at 50,000. Set with `CLOSED_WALK`, not before.
FIRST_SEEN_PAGES = 0

TAIL_MODES = ("since", "full_rotation", "full_new", "full_owed", "full_resolved", "closed_walked")


def tail_mode(cond: str, floor, last_stop, resolved: set[str], day: int) -> str:
    """How one OPEN market's tail is fetched this run.

    `floor` is the start of the newest run that fetched the market
    (`poly_market_stats.ts`, written only for a market whose fetch did not
    raise), `last_stop` its newest `poly_tail_stops` row. The walk's premise
    is "the archive holds this market's tape up to `floor`", and each full
    mode is a way that premise is not established:

    * `full_new`: no run inside the lookback fetched it.
    * `full_owed`: a tail stopped early at or after `floor` -- the hole sits
      BELOW the newest archived print and a walk from the floor would never
      refill it. The full tail is the absorber `qa.qa_poly_tail_absorbed`
      checks: its re-visit oracle reads the stats row after a stop as "a run
      that fetched the whole tail", so that run must be one.
    * `full_resolved`: listed open, archived as resolved -- its last stats
      row may be the skip branch's, which fetched nothing.
    * `full_rotation`: its day of `FULL_TAIL_EVERY_DAYS`.
    """
    if floor is None:
        return "full_new"
    if last_stop is not None and last_stop >= floor:
        return "full_owed"
    if cond in resolved:
        return "full_resolved"
    if zlib.crc32(cond.encode()) % FULL_TAIL_EVERY_DAYS == day % FULL_TAIL_EVERY_DAYS:
        return "full_rotation"
    return "since"


def tail_floors(store, now: datetime) -> tuple[dict, dict]:
    """`(market -> start of the newest run that fetched it, market -> newest
    tail stop)`, or two empty maps with a line when the archive cannot answer
    -- every market then takes the full tail, slow and lossless."""
    conn = getattr(store, "conn", None)
    if conn is None:
        return {}, {}
    since = now.astimezone(UTC).replace(tzinfo=None) - timedelta(days=SINCE_LOOKBACK_DAYS)
    try:
        floors = dict(
            conn.execute(
                "SELECT market_id, max(ts) FROM poly_market_stats WHERE ts > ? GROUP BY 1",
                [since],
            ).fetchall()
        )
        stops = dict(
            conn.execute(
                "SELECT market_id, max(stopped_at) FROM poly_tail_stops"
                " WHERE stopped_at > ? GROUP BY 1",
                [since],
            ).fetchall()
        )
    except duckdb.Error as exc:
        print(f"[poly] tail floors unreadable, full tail for every market: {exc}", flush=True)
        return {}, {}
    return floors, stops


class TailPlan:
    """Which open markets are walked since their last fetch, in which merged
    batch, and the run's count of what that did.

    Batches are built up front, in loop order, from markets that share a
    floor (nearly all share yesterday's run start), so a batch's cutoff is
    every member's own. A batch is walked when the loop reaches its first
    member, inside that market's fetch -- so the outage pause covers it --
    and its rows wait, as store rows keyed by market, for the others. A walk
    that did not reach its cutoff (`stopped`, `deep`) sends every member to
    its own full tail. A market outside the plan (a closed market with no
    floor, or a plan built with no floors) takes the full tail, as before
    2026-12-05.

    `closed` (under `CLOSED_WALK`) are the closed markets the run fetches:
    one with a floor is walked in a batch of closed markets AND tailed, and
    the walk's rows are kept whatever way the walk ended -- they are real
    prints and the tail is this market's answer either way.
    """

    def __init__(self, conds, floors, stops, resolved, now: datetime, closed=()) -> None:
        self.modes: dict[str, str] = {}
        self.batch_of: dict[str, int] = {}
        self.batches: list[tuple[int, list[str]]] = []
        self.closed_batches: set[int] = set()
        self.rows: dict[int, dict[str, list[tuple]] | None] = {}
        self.walked_at: dict[int, float] = {}
        self.counts: dict[str, int] = dict.fromkeys(
            (
                "batches",
                "requests",
                "prints",
                "fallback_stopped",
                "fallback_deep",
                "fallback_markets",
                "foreign_rows",
                "audit_markets",
                "audit_prints",
                "audit_missed",
                "walk_extra",
                "closed_batches",
                "closed_requests",
                "closed_prints",
                "closed_partial",
                "first_deep",
                "first_deep_requests",
                "first_deep_extra",
                "first_deep_cut",
            ),
            0,
        )
        day = now.astimezone(UTC).toordinal()
        filling: dict[object, int] = {}
        for cond in conds:
            if not cond or cond in self.modes:
                continue
            floor = floors.get(cond) if SINCE_WALK else None
            mode = tail_mode(cond, floor, stops.get(cond), resolved, day)
            self.modes[cond] = mode
            if mode not in ("since", "full_rotation"):
                continue
            self._enlist(cond, floor, filling, closed=False)
        for cond in closed if SINCE_WALK and CLOSED_WALK else ():
            floor = floors.get(cond)
            if not cond or cond in self.modes or floor is None:
                continue
            self.modes[cond] = "closed_walked"
            self._enlist(cond, floor, filling, closed=True)

    def _enlist(self, cond: str, floor, filling: dict, *, closed: bool) -> None:
        """Put `cond` in the open batch for its floor and kind, opening one
        when there is none or it is full. Closed markets batch apart: their
        walk has its own page bound and its own counters."""
        b = filling.get((floor, closed))
        if b is None or len(self.batches[b][1]) >= polytail.SINCE_BATCH:
            cutoff = int(floor.replace(tzinfo=UTC).timestamp()) - SINCE_MARGIN_S
            self.batches.append((cutoff, []))
            b = filling[(floor, closed)] = len(self.batches) - 1
            if closed:
                self.closed_batches.add(b)
        self.batches[b][1].append(cond)
        self.batch_of[cond] = b

    def _walk(self, sess, b: int) -> None:
        cutoff, conds = self.batches[b]
        t_walk = time.time()
        closed = b in self.closed_batches
        raw, how, n_req = polytail.trades_since(
            conds,
            cutoff,
            session=sess,
            max_pages=SINCE_MAX_PAGES_CLOSED if closed else SINCE_MAX_PAGES,
        )
        time.sleep(REQUEST_PAUSE_S)
        c = self.counts
        tag = "closed_" if closed else ""
        c[f"{tag}batches"] += 1
        c[f"{tag}requests"] += n_req
        complete = how in ("cutoff", "end")
        if not complete and not closed:
            c[f"fallback_{how}"] += 1
            c["fallback_markets"] += len(conds)
            self.rows[b] = None
            return
        if not complete:
            c["closed_partial"] += 1
        by: dict[str, list[tuple]] = {cond: [] for cond in conds}
        for t in raw:
            mine = by.get(t.get("condition_id") or "")
            if mine is None:
                c["foreign_rows"] += 1
            else:
                mine.append(poly.poly_trade_row(t))
        c[f"{tag}prints"] += len(raw)
        self.rows[b] = by
        if complete:  # only a walk that reached its cutoff is audited
            self.walked_at[b] = t_walk

    def _audit(self, b: int, cond: str, walked: list[tuple], full: list[tuple]) -> None:
        lo = datetime.fromtimestamp(self.batches[b][0], tz=UTC)
        hi = datetime.fromtimestamp(self.walked_at[b] - AUDIT_SETTLE_S, tz=UTC)
        have = {r[2] for r in walked}
        window = [r for r in full if lo <= r[3] < hi]
        missed = sum(1 for r in window if r[2] not in have)
        c = self.counts
        c["audit_markets"] += 1
        c["audit_prints"] += len(window)
        c["audit_missed"] += missed
        if missed:
            print(
                f"[poly] since-walk AUDIT: {cond[:16]} full tail holds {missed} of {len(window)}"
                " print(s) inside the walked window that the merged walk did not return",
                flush=True,
            )

    def tail(self, sess, cond: str) -> list[tuple]:
        """This market's trade rows for the run: the walk's, or the full
        tail's (plus, on its rotation day, whatever the walk held past the
        tail's 3,000)."""
        mode = self.modes.get(cond, "full_new")
        b = self.batch_of.get(cond)
        walked: list[tuple] | None = None
        if b is not None:
            if b not in self.rows:
                self._walk(sess, b)
            got = self.rows[b]
            walked = None if got is None else got.get(cond, [])
        if mode == "since" and walked is not None:
            return walked
        full = [poly.poly_trade_row(t) for t in poly.trades_tail(cond, session=sess)]
        time.sleep(REQUEST_PAUSE_S)
        if walked is None:
            if b is None and SINCE_WALK and FIRST_SEEN_PAGES and len(full) >= TAIL_CAP:
                return self._first_deep(sess, cond, full)
            return full
        if b in self.walked_at:
            self._audit(b, cond, walked, full)
        have = {r[2] for r in full}
        extra = [r for r in walked if r[2] not in have]
        # What the tail's 3,000 cap (or an early stop) would have dropped.
        self.counts["walk_extra"] += len(extra)
        return full + extra

    def _first_deep(self, sess, cond: str, full: list[tuple]) -> list[tuple]:
        """A first-seen market whose tail came back at the cap: walk its own
        tape from the top with no cutoff, `FIRST_SEEN_PAGES` at most, and
        join what the tail did not hold. The rows are kept however the walk
        ends; `first_deep_cut` counts the walks the bound ended."""
        raw, how, n_req = polytail.trades_since([cond], 0, session=sess, max_pages=FIRST_SEEN_PAGES)
        time.sleep(REQUEST_PAUSE_S)
        have = {r[2] for r in full}
        rows = (poly.poly_trade_row(t) for t in raw if t.get("condition_id") == cond)
        extra = [r for r in rows if r[2] not in have]
        c = self.counts
        c["first_deep"] += 1
        c["first_deep_requests"] += n_req
        c["first_deep_extra"] += len(extra)
        c["first_deep_cut"] += how == "deep"
        return full + extra

    def block(self) -> dict:
        """The done line's `tail_since`: open markets by mode, then the walk."""
        modes = dict.fromkeys(TAIL_MODES, 0)
        for mode in self.modes.values():
            modes[mode] += 1
        return {"markets": modes, **self.counts, "margin_s": SINCE_MARGIN_S}


#: Prices 20 tokens to a request (`polyprices.prices_batch`). Until this is
#: on, every fetched market costs two `/prices-history` requests and half a
#: second of pause -- 13,942 requests on 2026-12-05, by arithmetic ~76 min
#: of an open segment of 125.8. Measured the same day: the batch answers each
#: token's list point for point as the single endpoint does (23 of 23
#: tokens), and a token's points from an EARLIER start, cut at its own, are
#: the points from its own start (4 of 4), so one request can start at the
#: oldest watermark among its tokens. OFF until the flush trigger's and the
#: closed walk's first run (12-06) is read: three changes in one first run
#: would leave `elapsed_min` unattributable.
PRICES_BATCH = False
#: A token whose watermark is older than this keeps the single, chunked
#: path: the batch refuses a span past 15 d (`polyprices.BATCH_MAX_SPAN_S`
#: is 14), and a day of margin covers a run that starts late.
PRICE_BATCH_MAX_AGE_S = 13 * 86400
#: How far back a token with no watermark is asked: the venue's ~60 d of
#: retained history with margin. Longer than one batch request may span, so
#: a first-seen batch is asked in `polyprices.BATCH_MAX_SPAN_S` chunks --
#: the windows `prices_history_range` asks one token at a time (2026-12-05:
#: 3 of 3 probed tokens and 120 of 120 through the plan's rehearsal hold
#: the single path's points, 66,301 of them, none only in either arm).
FIRST_SEEN_DAYS = 62


class PricePlan:
    """Which tokens' price history is asked in which batch request, and the
    run's count of what that did. `TailPlan`'s shape, for the other fetch.

    Batches are built up front in loop order from tokens with a recent
    watermark, a market's two tokens together, and a batch is fetched when
    the loop reaches its first member -- inside that market's fetch, so the
    outage pause covers it -- from the OLDEST watermark among its tokens;
    each token then takes the points at or after its own start. Tokens with
    no watermark (first seen) are batched apart from those, 20 to a batch
    from `FIRST_SEEN_DAYS` back, and such a batch is one request per 14-day
    chunk: a single request for each of them was five. A token with an old
    watermark, and every token of a batch the venue refused (any chunk of
    it), is asked singly, as before.

    The audit is the since-walk's: on a market's rotation day
    (`FULL_TAIL_EVERY_DAYS`) its tokens are asked singly AS WELL, the single
    answer is what is archived (with anything only the batch held), and
    `audit_missed` counts the single's points, older than the batch's fetch
    less `AUDIT_SETTLE_S`, that the batch did not return. A point a batch
    dropped sits below tomorrow's watermark and is otherwise gone for good.
    """

    def __init__(self, markets, watermarks: dict, now: datetime) -> None:
        self.batch_of: dict[str, int] = {}
        self.batches: list[tuple[int, list[str]]] = []
        self.rows: dict[int, dict[str, list[dict]] | None] = {}
        self.fetched_at: dict[int, float] = {}
        self.day = now.astimezone(UTC).toordinal()
        self.counts: dict[str, int] = dict.fromkeys(
            (
                "batches",
                "requests",
                "batched_tokens",
                "points",
                "single_tokens",
                "fallback_batches",
                "fallback_tokens",
                "audit_tokens",
                "audit_points",
                "audit_missed",
                "batch_extra",
            ),
            0,
        )
        now_s = now.timestamp()
        first_start = int((now - timedelta(days=FIRST_SEEN_DAYS)).timestamp())
        self.first_tokens = 0
        # The batch still filling, per kind: a first-seen batch costs a
        # request per chunk, so a watermarked token never rides in one.
        filling: dict[bool, int] = {}
        for _cond, pair in markets:
            mine: dict[bool, list[tuple[str, int]]] = {False: [], True: []}
            for token in dict.fromkeys(pair):
                if token in self.batch_of:
                    continue
                wm = watermarks.get(token)
                if wm is None:
                    mine[True].append((token, first_start))
                    continue
                wm_s = wm.replace(tzinfo=UTC).timestamp()
                if now_s - wm_s <= PRICE_BATCH_MAX_AGE_S:
                    mine[False].append((token, int(wm_s) + 1))
            for first, tokens in mine.items():
                if not tokens:
                    continue
                b = filling.get(first)
                if b is None or len(self.batches[b][1]) + len(tokens) > polyprices.BATCH_TOKENS:
                    b = filling[first] = len(self.batches)
                    self.batches.append((tokens[0][1], []))
                start = min(self.batches[b][0], *(s for _, s in tokens))
                self.batches[b] = (start, self.batches[b][1])
                for token, _ in tokens:
                    self.batches[b][1].append(token)
                    self.batch_of[token] = b
                self.first_tokens += len(tokens) if first else 0

    def _fetch(self, sess, b: int) -> None:
        """Ask batch `b`: one request, or one per `BATCH_MAX_SPAN_S` chunk of
        a span longer than that (a first-seen batch), over the windows
        `prices_history_range` walks. A refused chunk refuses the batch."""
        start, tokens = self.batches[b]
        t_fetch = time.time()
        end = int(t_fetch)
        got: dict[str, list[dict]] | None = {t: [] for t in tokens}
        t = start
        while got is not None and t < end:
            part = polyprices.prices_batch(
                tokens, t, min(t + polyprices.BATCH_MAX_SPAN_S, end), session=sess
            )
            time.sleep(REQUEST_PAUSE_S)
            self.counts["requests"] += 1
            if part is None:
                got = None
                break
            for token, points in part.items():
                got[token].extend(points)
            t += polyprices.BATCH_MAX_SPAN_S
        self.counts["batches"] += 1
        if got is None:
            self.counts["fallback_batches"] += 1
            self.counts["fallback_tokens"] += len(tokens)
        else:
            self.fetched_at[b] = t_fetch
        self.rows[b] = got

    def _single(self, sess, token: str, start: int) -> list[dict]:
        hist = poly.prices_history_range(token, start, session=sess)
        time.sleep(REQUEST_PAUSE_S)
        return hist

    def history(self, sess, token: str, cond: str, start: int) -> list[dict]:
        """This token's points at or after `start` (epoch s): its batch's,
        or the single endpoint's when it has no batch or the batch was
        refused, or both joined on its market's rotation day."""
        b = self.batch_of.get(token)
        if b is not None and b not in self.rows:
            self._fetch(sess, b)
        got = self.rows.get(b) if b is not None else None
        c = self.counts
        if got is None:
            c["single_tokens"] += 1
            return self._single(sess, token, start)
        # Taken once and dropped: a first-seen batch can hold 20 tokens x
        # ~1,400 points, and the plan outlives the fetch by hours.
        mine = [h for h in got.pop(token, ()) if int(h["t"]) >= start]
        c["batched_tokens"] += 1
        c["points"] += len(mine)
        if zlib.crc32(cond.encode()) % FULL_TAIL_EVERY_DAYS != self.day % FULL_TAIL_EVERY_DAYS:
            return mine
        single = self._single(sess, token, start)
        have = {int(h["t"]) for h in mine}
        hi = self.fetched_at[b] - AUDIT_SETTLE_S
        window = [h for h in single if int(h["t"]) < hi]
        missed = sum(1 for h in window if int(h["t"]) not in have)
        c["audit_tokens"] += 1
        c["audit_points"] += len(window)
        c["audit_missed"] += missed
        if missed:
            print(
                f"[poly] price-batch AUDIT: token {token[:10]} of {cond[:16]}: the single"
                f" request holds {missed} of {len(window)} point(s) the batch did not return",
                flush=True,
            )
        theirs = {int(h["t"]) for h in single}
        extra = [h for h in mine if int(h["t"]) not in theirs]
        c["batch_extra"] += len(extra)
        return single + extra

    def block(self) -> dict:
        """The done line's `prices_batch`."""
        return {
            "planned_tokens": len(self.batch_of),
            "first_tokens": self.first_tokens,
            **self.counts,
        }


def _fetch_market(sess, m, cond, pair, watermarks, now, batch, plan, prices=None) -> None:
    """The paced fetches for one market: each token's price history from its
    watermark (chunked; the API rejects spans over ~30d) and the trade tail
    as `plan` has it -- since the last run's start, or from offset 0 -- with
    the tail stops the client recorded. Under `PRICES_BATCH` the history
    comes through `prices`, which asks 20 tokens to a request."""
    for token, outcome in zip(pair, ("yes", "no"), strict=True):
        wm = watermarks.get(token)
        # First capture reaches the full ~60d retention window; later
        # sweeps resume from the watermark.
        start = (
            int(wm.replace(tzinfo=UTC).timestamp()) + 1
            if wm
            else int((now - timedelta(days=FIRST_SEEN_DAYS)).timestamp())
        )
        if prices is not None:
            hist = prices.history(sess, token, cond, start)
        else:
            hist = poly.prices_history_range(token, start, session=sess)
            time.sleep(REQUEST_PAUSE_S)
        batch["prices"].extend(poly.price_rows(token, cond, outcome, hist))
    batch["trades"].extend(plan.tail(sess, cond))
    batch["tail_stops"].extend(poly.take_tail_stops())


class _EnumerationSession:
    """The Gamma keyset walk's session: each page `get` through the run's
    outage pause as a REQUIRED call, probing Gamma's own host.

    WHY (mistakes #267). The per-market loop has ridden outages since #172;
    the enumeration in front of it did not, on the reasoning that it is a few
    minutes of a 6-8 h run. On 2026-12-03 the wired link lost carrier 3 min
    45 s into it and the first page to time out raised through
    `iter_markets_by_volume` and out of `main`: no market fetched, the day's
    slot spent. Wrapping the PAGE (not the walk) keeps the cursor: the walk
    resumes at the page that failed. Here rather than in the client, so the
    stream daemon's one-page top-volume refresh keeps its own handling."""

    def __init__(self, sess: requests.Session, pause: OutagePause) -> None:
        self._sess, self._pause = sess, pause
        self._hosts = [urlparse(poly.GAMMA).hostname or ""]

    def get(self, url: str, **kw):
        return self._pause.run_required(
            lambda: self._sess.get(url, **kw), "enumeration", hosts=self._hosts
        )


def resolved_complete(store) -> set[str]:
    """`Store.poly_resolved_complete`, or the empty set with a line when the
    archive cannot answer: the fallback is the old behaviour (fetch every
    market), which is slow and lossless -- a skip set from a failed read
    would be neither."""
    try:
        return store.poly_resolved_complete()
    except (duckdb.Error, AttributeError) as exc:
        print(f"[poly] resolved set unreadable, fetching every market: {exc}", flush=True)
        return set()


def sweep(
    db: str,
    min_volume: float,
    limit: int | None = None,
    include_closed_days: int = 7,
) -> dict:
    sess = requests.Session()
    sess.headers["User-Agent"] = "hyxlab-research"
    # Module-level counters span every run in the process otherwise -- the
    # bug #80 found in kalshi's ledger. One run, one reading.
    poly.reset_retry_counts()

    now = datetime.now(UTC)
    # The two hosts the per-market fetches call. Gamma is the enumeration's
    # alone, and is probed for it by name (`_EnumerationSession`).
    pause = OutagePause(
        [urlparse(u).hostname or "" for u in (poly.CLOB, poly.DATA_API)], tag="poly"
    )
    listing = _EnumerationSession(sess, pause)
    print("[poly] enumerating markets via Gamma (volume-desc)...", flush=True)
    markets = poly.iter_markets_by_volume(min_volume, closed=False, session=listing)
    n_open = len(markets)
    closed_floor = (now - timedelta(days=include_closed_days)).strftime("%Y-%m-%d")
    markets += poly.iter_markets_by_volume(
        min_volume, closed=True, session=listing, end_date_min=closed_floor
    )
    if limit:
        markets = markets[:limit]
        n_open = min(n_open, limit)
    # The order IS the pace profile: every open market first, volume-desc,
    # then the closed ones -- so the resolved skip cannot land before index
    # `n_open`. The 2026-10-19 reading of the first skip run compared leg
    # walls at index 2,000-5,000 against the prior day and found ~13 min,
    # because all 6,105 of those were open; name the boundary.
    print(
        f"[poly] {len(markets)} markets >= ${min_volume:g} volume"
        f" ({n_open} open, {len(markets) - n_open} closed)",
        flush=True,
    )

    with open(LOCK_FILE, "a") as lock:  # ensure schema + read watermarks
        fcntl.flock(lock, fcntl.LOCK_EX)
        note_holder(LOCK_FILE)
        store = _open(db)
        try:
            with charge_hold(store.close):  # the watermark read is a hold too
                watermarks = store.poly_price_watermarks()
                prior, prior_note = load_prior(store)
                resolved = resolved_complete(store)
                floors, stops = tail_floors(store, now)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    batch: dict = {
        "infos": [],
        "stats": [],
        "prices": [],
        "trades": [],
        "tail_stops": [],
        "swept": [],
        "n_prices": 0,
        "n_trades": 0,
        "n_tail_stops": 0,
        "lock_wait_s": 0.0,
    }
    totals: dict = {"markets": 0, "errors": 0, "skipped_resolved": 0}
    # The three populations the walk is made of, each with the rows it
    # FETCHED (pre-dedup, counted at the fetch; `n_prices`/`n_trades` are
    # the archive's post-dedup insert counts) and its loop wall. On the
    # first skip run (2026-10-19) the closed-fetched 1,572 markets carried
    # ~718k of the run's 810k trades -- the final prints before a close --
    # and 6.7 s/market against 2.7 for the open ones; readable until now
    # only by hand-differencing the progress lines across the open/closed
    # boundary. `flush_min` is the rest of the loop, so the four walls sum
    # to `elapsed_min` less the enumeration.
    segments: dict[str, dict] = {
        k: {"markets": 0, "prices": 0, "trades": 0, "wall_s": 0.0}
        for k in ("open", "closed_fetched", "closed_skipped")
    }
    flush_s = 0.0
    consec_disk_full = 0
    # `errors` alone cannot say WHAT failed: 23 days of journal carry 107
    # HTTPError and 4 ConnectionError under one integer. Keyed by class, a
    # rising total is actionable without a journal scrape.
    error_classes: dict[str, int] = {}
    t0 = time.monotonic()
    t_line = t0
    ids = [m.get("conditionId") or "" for m in markets]
    # The markets this run skips (the loop's `skip`, decided up front): the
    # ETA's fallback price for a market with no prior is the median of the
    # OTHER population, the markets it fetches.
    closed_ids = {c for m, c in zip(markets, ids, strict=True) if m.get("closed")}
    skipped_ids = {c for c in closed_ids if c in resolved}
    # The open segment is walked INSTEAD of tailed; a closed market's fetch
    # is its last and keeps the full tail (joined with a walk under
    # `CLOSED_WALK`).
    fetched_closed = [c for c in ids[n_open:] if c in closed_ids and c not in skipped_ids]
    plan = TailPlan(ids[:n_open], floors, stops, resolved, now, closed=fetched_closed)
    print(f"[poly] tail plan: {json.dumps(plan.block()['markets'])}", flush=True)
    price_plan: PricePlan | None = None
    if PRICES_BATCH:
        fetched = [
            (c, pair)
            for m, c in zip(markets, ids, strict=True)
            if c and c not in skipped_ids and (pair := poly.token_pair(m)) is not None
        ]
        price_plan = PricePlan(fetched, watermarks, now)
        print(
            f"[poly] price plan: {len(price_plan.batch_of)} token(s) in"
            f" {len(price_plan.batches)} batch(es) of {2 * len(fetched)} to fetch"
            f" ({price_plan.first_tokens} of them first seen, asked {FIRST_SEEN_DAYS} d back)",
            flush=True,
        )

    for i, m in enumerate(markets):
        cond = m.get("conditionId")
        pair = poly.token_pair(m)
        if not cond or pair is None:
            continue
        t_m = time.monotonic()
        # A market a PRIOR run archived as resolved, owing no tail, gets its
        # Gamma row (info + stats, free with the enumeration) and neither
        # fetch: nothing trades on a closed market, and the run that first
        # saw it closed already fetched to that instant. Gamma's flag alone
        # is not enough -- the final prints land in the run that sees the
        # close (see `Store.poly_resolved_complete`). 12,458 of 18,496
        # markets were resolved on 2026-10-17 and cost 74% of the run's
        # ~93k requests (plus their pacing), for 0 new rows.
        skip = bool(m.get("closed")) and cond in resolved
        seg = segments["open" if i < n_open else "closed_skipped" if skip else "closed_fetched"]
        n_p, n_t = len(batch["prices"]), len(batch["trades"])
        n_i, n_s = len(batch["infos"]), len(batch["stats"])
        n_ts = len(batch["tail_stops"])
        try:
            batch["infos"].append(poly.gamma_market_info(m))
            batch["stats"].append(
                (cond, now, float(m.get("volumeNum") or 0), float(m.get("liquidityNum") or 0))
            )
            if skip:
                totals["skipped_resolved"] += 1
            else:

                def fetch(m=m, cond=cond, pair=pair, n_p=n_p, n_t=n_t, n_ts=n_ts) -> None:
                    # Idempotent for the outage retry: a fetch that raised
                    # after one token must not leave that token's rows in
                    # the batch twice.
                    del batch["prices"][n_p:]
                    del batch["trades"][n_t:]
                    del batch["tail_stops"][n_ts:]
                    _fetch_market(sess, m, cond, pair, watermarks, now, batch, plan, price_plan)

                pause.run(fetch, cond[:16])
        except Exception as exc:
            totals["errors"] += 1
            name = type(exc).__name__
            error_classes[name] = error_classes.get(name, 0) + 1
            print(f"[poly] {name} at {cond[:16]}: {str(exc)[:80]}", flush=True)
            # A market whose fetch raised is NOT one this run fetched, so it
            # keeps neither row that says so. Its Gamma row sets
            # `markets.result` for a closed market, and the stats row is
            # the tail-absorption oracle's "a run fetched after the stop";
            # with both archived, tomorrow's `poly_resolved_complete` skips
            # the market's two fetches for good -- prices from a ~60-day
            # rolling window, tail capped at 3,000 -- a permanent hole for
            # every market FIRST seen closed on an incident day. Measured
            # 2026-10-21: 87 CLOB `500 Server Error` on prices-history from
            # 09:04Z, still landing as the loop crossed the open/closed
            # boundary at 09:17Z (`prices_history` had no 5xx retry until
            # 2026-11-10; this branch now sees only an exhausted ladder). The
            # prices/trades it put in the batch before raising stay (the
            # watermark is max(ts), so a partial token is re-read tomorrow).
            del batch["infos"][n_i:]
            del batch["stats"][n_s:]
            time.sleep(2)
        totals["markets"] += 1
        # The market's own wall, before the flush it may trigger: tomorrow's
        # prior for this market. The flush cost lands in the pace scale.
        wall_m = time.monotonic() - t_m
        batch["swept"].append((cond, datetime.now(UTC), wall_m))
        # Counted after the fetch, so a market that raised mid-way still
        # owns the rows it put in the batch (they are flushed with it).
        seg["markets"] += 1
        seg["prices"] += len(batch["prices"]) - n_p
        seg["trades"] += len(batch["trades"]) - n_t
        seg["wall_s"] += wall_m
        if flush_due(batch) or i == len(markets) - 1:
            t_f = time.monotonic()
            try:
                _flush(db, batch)
                consec_disk_full = 0
            except Exception as exc:  # batch is cleared only on success
                totals["errors"] += 1
                error_classes["flush"] = error_classes.get("flush", 0) + 1
                print(f"[poly] flush failed, batch held: {str(exc)[:80]}", flush=True)
                if is_disk_full(exc):
                    consec_disk_full += 1
                    disk_full_stop(db, totals, consec_disk_full)
            flush_s += time.monotonic() - t_f
        if (i + 1) % PROGRESS_EVERY == 0:
            now_m = time.monotonic()
            _, eta_w = eta_minutes(i + 1, len(markets), now_m - t0, now_m - t_line)
            eta, tag = eta_weighted(
                ids[: i + 1], ids[i + 1 :], now_m - t0, prior, skipped_ids, closed_ids
            )
            if prior_note and prior:
                tag = f"{tag}; {prior_note}"
            t_line = now_m
            print(
                f"[poly] {i + 1}/{len(markets)} | {batch['n_prices']} prices,"
                f" {batch['n_trades']} trades, {totals['skipped_resolved']} skipped"
                f" | ~{eta:.0f} min left ({tag};"
                f" ~{eta_w:.0f} at the last {PROGRESS_EVERY}'s rate)",
                flush=True,
            )
    t_f = time.monotonic()
    _flush(db, batch)
    flush_s += time.monotonic() - t_f
    totals["n_prices"], totals["n_trades"] = batch["n_prices"], batch["n_trades"]
    totals["segments"] = {
        k: {**{f: v for f, v in d.items() if f != "wall_s"}, "wall_min": round(d["wall_s"] / 60, 1)}
        for k, d in segments.items()
    }
    totals["flush_min"] = round(flush_s / 60, 1)
    # The part of `flush_min` spent queued on `data/writer.lock` before the
    # attach; the ledger line after `done:` has the rest (sleep + hold).
    totals["flush_lock_min"] = round(batch.get("lock_wait_s", 0.0) / 60, 1)
    # Where the flush bursts' time went, by statement (`FLUSH_STEPS`); every
    # step but `open` is hold on the 5-minute collector's file.
    totals["flush_steps_min"] = {
        k: round(batch.get("step_s", {}).get(k, 0.0) / 60, 1) for k in FLUSH_STEPS
    }
    totals["n_tail_stops"] = batch["n_tail_stops"]
    totals["tail_since"] = plan.block()
    if price_plan is not None:
        totals["prices_batch"] = price_plan.block()
    totals["elapsed_min"] = round((time.monotonic() - t0) / 60, 1)
    totals["error_classes"] = error_classes
    totals["net_pauses"] = pause.block()
    # The per-class retry/fault ledger this run spent. `tail_truncated` is
    # the population the `errors` total was structurally blind to -- ~80 per
    # run, absorbed by the next sweep. The COUNT alone could not re-check
    # that absorber (the claim is per market and per depth); `n_tail_stops`
    # counts the same faults archived as rows, which can, and does in
    # `qa.qa_poly_tail_absorbed`.
    totals["http_retries"] = poly.retry_counts()
    totals["keyset_budget_frac"] = round(poly.keyset_budget_frac(), 3)
    return totals


def main() -> None:
    ap = argparse.ArgumentParser(description="hyxlab polymarket archival sweep")
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--min-volume", type=float, default=10000.0)
    ap.add_argument("--limit", type=int, default=None, help="max markets (smoke tests)")
    ap.add_argument("--closed-days", type=int, default=7, help="recently-closed lookback")
    args = ap.parse_args()
    Path(LOCK_FILE).parent.mkdir(exist_ok=True)
    # ~7h of paced HTTP against per-token watermarks: a second instance
    # re-walks the same worklist, doubles writer-lock contention against
    # the 5-min collector, and spends the venue rate budget twice.
    lock, why = instance_lock_or_reason("poly_sweep")
    if lock is None:
        print(f"[poly] {why}; aborting", flush=True)
        sys.exit(75)  # EX_TEMPFAIL — the next timer firing resumes
    reset_attach_waits()
    try:
        totals = sweep(args.db, args.min_volume, args.limit, args.closed_days)
    finally:
        lock.close()
    print(f"[poly] done: {json.dumps(totals)}", flush=True)
    # The run's whole exclusion of the collector's file -- every `_flush`
    # burst -- through the one renderer (#95), db-scoped.
    print(attach_wait_line(attach_wait_block(db=Path(args.db).name), prefix="[poly]"), flush=True)


if __name__ == "__main__":
    main()
