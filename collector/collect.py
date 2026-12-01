"""Snapshot collector CLI.

Each cycle:
- Kalshi: for every watchlist series, pull open markets (metadata upsert +
  top-of-book snapshot) and recently settled markets (results, so the sim
  can settle positions).
- Polymarket: batch-fetch CLOB books for configured token pairs.
- NWS: pull the 7-day forecast per station; every pull is stored with
  fetched_at for no-lookahead replay.

A cycle is FETCH -> acquire writer lock -> WRITE -> release (EXP-957).
The HTTP half never runs under the lock; see `fetch_cycle`.

Run:
    python -m collector.collect --once
    python -m collector.collect --interval 300
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import requests

from collector import rawlag, rawsizes, spool
from collector.venues import kalshi, nws, polymarket
from hyxlab.diskfloor import DiskFloorRefused, refuse_below_floor
from hyxlab.lockid import note_holder, read_holder
from hyxlab.models import Forecast, MarketInfo, Snapshot, SourceResult
from hyxlab.store import Store, lock_holder, open_retry
from hyxlab.watchlist import DEFAULT_WATCHLIST, load_watchlist

__all__ = [
    "DEFAULT_WATCHLIST",
    "LOCK_WAIT_S",
    "SKIP_LOG",
    "Cycle",
    "acquire_writer_lock",
    "collect_once",
    "fetch_cycle",
    "load_watchlist",
    "main",
    "record_skip",
    "write_cycle",
]

LOCK_FILE = "data/writer.lock"
SKIP_LOG = "data/collect_skips.jsonl"
# Bounded well under the 300s timer period: a cycle that waits longer than
# this would still be running when the next one fires, so runs would stack.
# Since EXP-957 the fetch runs BEFORE the wait, so `main` spends this as a
# whole-cycle budget (fetch elapsed is subtracted from the wait) rather
# than as a wait that starts from zero after ~29s of HTTP.
LOCK_WAIT_S = 240.0


def acquire_writer_lock(lock_file: str | None = None, wait_s: float | None = None):
    """Exclusive flock, waiting up to `wait_s`; None on timeout.

    2026-08-02: this wait used to be `flock -n` in the unit file, so a
    cycle that found the lock held was DROPPED — and dropped before
    python started (3ms CPU), which is why nothing in the archive ever
    recorded it. A dropped cycle is an unrecoverable hole in the 5-min
    tape; the collector cannot backfill a snapshot it never took. That still
    holds for the cycle dropped BEFORE the fetch and only for it: since
    EXP-957 the fetch runs first, so a cycle that loses this wait
    already HAS its rows, and `collector.spool` keeps them. Waiting
    is almost always right here, because every other writer touches the
    DB in short bursts (poly_sweep, trades_backfill, signals, and since
    this change collector.sweep too).

    `lock_file`/`wait_s` resolve at CALL time: a default argument binds
    the module constant at definition and silently ignores a patched
    value, which is how the first version of the test blocked on the
    live production lock.
    """
    lock_file = lock_file or LOCK_FILE
    wait_s = LOCK_WAIT_S if wait_s is None else wait_s
    Path(lock_file).parent.mkdir(exist_ok=True)
    f = open(lock_file, "a")  # noqa: SIM115 — handle must outlive this call
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            note_holder(lock_file)
            return f
        except OSError:
            if time.monotonic() >= deadline:
                f.close()
                return None
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def record_skip(
    reason: str, waited_s: float, path: str | None = None, holder: dict | None = None
) -> None:
    """Append a skipped cycle to the sidecar journal.

    A skip cannot be recorded in the archive — the archive is precisely
    what could not be opened — so it goes to a file beside it. QA reads
    this (`collector cycles are not being skipped`) and fails on a rate,
    because the 07-20..08-02 outage was invisible for 14 days exactly
    because a skip left no trace an archive-reading instrument could see.

    EXP-944: `holder` names the blocker (see `hyxlab.lockid`). The
    2026-08-03 12:54/12:59/13:04Z skips recorded the WAIT but not the
    WAITED-ON, so a 15-minute tape hole was attributable only by
    inference. A count of holes tells you the tape is damaged; only the
    holder tells you what to fix. `None` is written through rather than
    omitted — "nobody recorded a holder" is itself a finding, and a
    missing key would read as an older-format row instead.
    """
    path = path or SKIP_LOG
    with contextlib.suppress(OSError):
        Path(path).parent.mkdir(exist_ok=True)
    rec = {
        "at": datetime.now(UTC).isoformat(),
        "reason": reason,
        "waited_s": round(waited_s, 1),
        "holder": holder,
    }
    # Never raises (mistakes #207): `_skip_cycle` calls this BEFORE it spools
    # the rows in hand, and on a full disk the append is refused -- rehearsed
    # 2026-11-17, `OSError 28` here skipped the spool attempt, the skip line
    # and the exit 75. QA counts exit-75 runs against this ledger, so a lost
    # line is still seen (`qa_collect_skips`).
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        print(f"[collect] WARNING skip ledger unwritable: {type(e).__name__}: {e}", flush=True)


@dataclass
class Cycle:
    """One cycle's worth of fetched rows, buffered for a single write burst.

    Held in memory between `fetch_cycle` and `write_cycle`. MEASURED
    (EXP-957): a full production cycle (5,913 market infos + 670
    snapshots + 35 forecasts) buffers to **1.8 MB** — 0.7% of the
    collector's 240.8M peak RSS, because the raw API dicts are converted
    to models per series and dropped, so only the models survive the
    fetch. The buffer is not the cost; the lock was.
    """

    ts: datetime
    infos: list[MarketInfo] = field(default_factory=list)
    kalshi_snaps: list[Snapshot] = field(default_factory=list)
    poly_snaps: list[Snapshot] = field(default_factory=list)
    forecasts: list[Forecast] = field(default_factory=list)
    #: One `SourceResult` per watchlist source: rows it contributed, its
    #: wall, and the exception class when it failed (`collect_cycles`).
    sources: list[SourceResult] = field(default_factory=list)
    errors: int = 0


def fetch_cycle(watchlist: dict, session: requests.Session | None = None) -> Cycle:
    """All HTTP for one cycle. **Must run with the writer lock FREE.**

    EXP-957: `collect` used to take `data/writer.lock` in `main()` and
    hold it across every fetch of the cycle — the lock is needed for the
    WRITE, never for the FETCH. Measured on 2026-08-03 against the live
    31-series/5-station watchlist: the fetch half costs **28.9 s** (28.6 s
    Kalshi over 62 paginated calls, 0.25 s NWS, 0.01 s model conversion)
    of a cycle whose whole hold was ~52 s. Those seconds are rival with
    every other archive writer, and during 23:00-04:00Z they are rival
    with the weather collection that feeds live trading.

    Per-source isolation is unchanged and stays HERE: a bad series or a
    Gamma error object costs its own rows, not the cycle. What moved is
    only WHEN the rows are written.
    """
    sess = session or requests.Session()
    cyc = Cycle(ts=datetime.now(UTC))

    def account(source: str, name: str, n_rows: int, t0: float, exc: Exception | None) -> None:
        # The per-source witness the archive lacked (mistakes #133): a
        # source with no rows AND no error is a quiet source, not a dead one.
        cyc.sources.append(
            SourceResult(
                source,
                name,
                n_rows,
                round(time.monotonic() - t0, 3),
                type(exc).__name__ if exc is not None else None,
            )
        )

    for series in watchlist.get("kalshi_series", []):
        t0 = time.monotonic()
        try:
            open_markets = kalshi.get_markets(series_ticker=series, status="open", session=sess)
            settled = kalshi.get_markets(
                series_ticker=series, status="settled", max_pages=1, session=sess
            )
            cyc.infos.extend(kalshi.to_market_info(m) for m in open_markets + settled)
            cyc.kalshi_snaps.extend(kalshi.to_snapshot(m, cyc.ts) for m in open_markets)
            account("kalshi", series, len(open_markets), t0, None)
        except Exception as e:  # isolation: one bad source must not kill the cycle
            cyc.errors += 1
            account("kalshi", series, 0, t0, e)
            print(f"[collect] kalshi {series}: {type(e).__name__}: {e}")

    pairs = watchlist.get("polymarket_pairs", [])
    if pairs:
        t0 = time.monotonic()
        try:
            tokens = [t for _, yes_t, no_t in pairs for t in (yes_t, no_t)]
            books = polymarket.get_books(tokens, session=sess)
            snaps = [
                polymarket.pair_snapshot(mid, books.get(yes_t), books.get(no_t), cyc.ts)
                for mid, yes_t, no_t in pairs
            ]
            cyc.poly_snaps.extend(snaps)
            account("polymarket", "books", len(snaps), t0, None)
        except Exception as e:  # Gamma serves error objects with HTTP 200
            cyc.errors += 1
            account("polymarket", "books", 0, t0, e)
            print(f"[collect] polymarket books: {type(e).__name__}: {e}")

    for station in watchlist.get("nws_stations", []):
        t0 = time.monotonic()
        try:
            got = nws.get_daily_highs(station, session=sess)
            cyc.forecasts.extend(got)
            account("nws", station, len(got), t0, None)
        except Exception as e:
            cyc.errors += 1
            account("nws", station, 0, t0, e)
            print(f"[collect] nws {station}: {type(e).__name__}: {e}")

    return cyc


def write_cycle(store: Store, cyc: Cycle) -> dict:
    """Persist a fetched cycle in ONE transaction. Lock-held section.

    Atomic on purpose: buffering the whole cycle turns 31+ independently
    committed statements into one burst, and a crash between two of them
    would leave a cycle half in the archive — a hole that reads like data.
    Losing a whole cycle is acceptable (the tape already tolerates a
    skip, and `record_skip` counts it); corrupting one is not. On any
    failure the transaction is rolled back and the cycle is reported as
    an error rather than half-written.

    MEASURED (EXP-957, production-scale scratch DB: 2.85M snapshots,
    324k markets, 260k forecasts): this half cost **15.8 s** — 15.3 s of
    it `upsert_markets` (5,913 row-at-a-time INSERT OR REPLACE against
    the markets PK). EXP-963 refuted the idea that batching caused it
    (one call 11.0s vs 31 chunked calls 12.4s on the same table — the
    per-statement PK maintenance is the cost either way) and rewrote
    `upsert_markets` set-based: same rows in ~1.0 s. The per-cycle
    `timings=` print in `main` carries the live figure.
    """
    counts = {
        "kalshi_snaps": 0,
        "kalshi_markets": 0,
        "poly_snaps": 0,
        "forecasts": 0,
        "errors": cyc.errors,
    }
    store.conn.execute("BEGIN TRANSACTION")
    try:
        store.upsert_markets(cyc.infos)
        store.insert_snapshots(cyc.kalshi_snaps)
        store.insert_snapshots(cyc.poly_snaps)
        store.insert_forecasts(cyc.forecasts)
        # Same transaction as the rows it accounts for: a cycle has its
        # per-source record exactly when it has its snapshots (#133).
        store.insert_collect_cycle(cyc.ts, cyc.sources)
        store.conn.execute("COMMIT")
    except Exception as e:
        store.conn.execute("ROLLBACK")
        counts["errors"] += 1
        print(f"[collect] write rolled back: {type(e).__name__}: {e}")
        return counts
    counts["kalshi_markets"] = len(cyc.infos)
    counts["kalshi_snaps"] = len(cyc.kalshi_snaps)
    counts["poly_snaps"] = len(cyc.poly_snaps)
    counts["forecasts"] = len(cyc.forecasts)
    return counts


def _write_spooled(store: Store, kwargs: dict) -> bool:
    """`spool.drain` callback: write one recovered cycle, True on success.

    `write_cycle` never raises -- it rolls back and reports -- so success
    is read off `errors`, and a cycle whose FETCH recorded errors is not
    thereby a failed write. Only the delta counts, or a spooled cycle
    with one bad series would be retried until the cap dropped it.
    """
    before = kwargs.get("errors", 0)
    return write_cycle(store, Cycle(**kwargs))["errors"] <= before


def collect_once(store: Store, watchlist: dict, session: requests.Session | None = None) -> dict:
    """Fetch then write, against an ALREADY-OPEN store.

    Kept for callers that manage their own store. `main()` deliberately
    does NOT use it: holding an open `Store` spans the DuckDB file lock
    across the fetch, which is the same starvation in a different lock.
    """
    return write_cycle(store, fetch_cycle(watchlist, session=session))


def _open_archive(db: str) -> Store:
    """The archive attach, after the flock. A seam for the tests."""
    return open_retry(db, retries=5)


def _skip_cycle(cyc: Cycle, reason: str, waited: float, holder: dict | None) -> None:
    """Record a skipped cycle and spool its rows for the next firing.

    The rows are already IN HAND and stamped at fetch time, so this hole is
    recoverable -- unlike the pre-python cycle the `flock -n` wrapper used
    to drop. See collector/spool.py; a spool failure must never mask the
    skip, which is why it is caught rather than allowed to replace the exit.
    """
    record_skip(reason, waited, holder=holder)
    try:
        spool.spool_cycle(
            cyc.ts,
            cyc.errors,
            infos=cyc.infos,
            kalshi_snaps=cyc.kalshi_snaps,
            poly_snaps=cyc.poly_snaps,
            forecasts=cyc.forecasts,
            sources=cyc.sources,
        )
    except (OSError, ValueError) as e:
        print(f"[collect] spool failed, cycle LOST: {type(e).__name__}: {e}")
    # Nonzero exit (the caller's) so systemd records it, AND a durable
    # record so an instrument that never sees systemd can count the hole.
    if holder and "disk_free_b" in holder:
        who = f"nobody: {holder['disk_free_b'] / 1e9:.2f} GB free on the archive's disk"
    elif holder and "attach_holder" in holder:
        who = holder["attach_holder"] or "no live holder named"
    elif holder:
        who = (
            f"{holder.get('unit') or 'no unit'} pid={holder['pid']}"
            f" since {holder.get('at')}{'' if holder.get('alive') else ' (DEAD/stale record)'}"
        )
    else:
        who = "holder unrecorded"
    print(f"[collect] skipped: {reason} for {waited:.0f}s by {who}")


def fs_free_bytes(db: str) -> int | None:
    """Free bytes on the filesystem holding `db`, or `None` if it cannot be
    read. The QA headroom series (`collector.qa.DISK_SERIES`) samples this
    once a day, and a day-cadence series cannot locate a step inside the day
    (2026-10-25/26: 69 GB lost in one 24h window, 28 GB/day either side, the
    excess unattributable from static sizes). Printed on every cycle line, the
    journal holds the same quantity at the collector's cadence for free."""
    try:
        return shutil.disk_usage(Path(db).resolve().parent).free
    except OSError:
        return None


IO_PRESSURE = "/proc/pressure/io"


def io_full_us(path: str = IO_PRESSURE) -> int | None:
    """The host's lifetime IO stall, microseconds: `full ... total=` of
    `/proc/pressure/io` (every non-idle task stalled on IO at once), or `None`
    when it cannot be read. A counter, not a rate: the digest differences two
    cycles' readings (`collector.health` HOSTIO), so the share over any span
    of cycles is exact where the kernel's `avg300` is one window nobody kept.
    2026-11-25: the stream's flush hold doubled for 3.5 h and the shadow's
    hold flagged `BEYOND THE ARCHIVE` under a sibling's disk load, and both
    were attributed by hand because no line of ours carried this."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("full "):
                    m = re.search(r" total=(\d+)", line)
                    return int(m.group(1)) if m else None
    except OSError:
        return None
    return None


NET_SNMP = "/proc/net/snmp"
NET_ROUTE = "/proc/net/route"
NET_NETSTAT = "/proc/net/netstat"
NET_SYS = "/sys/class/net"


def default_route_iface(route: str = NET_ROUTE) -> str | None:
    """The interface of the default route with the lowest metric (the one the
    kernel sends new traffic through), or `None`."""
    best: tuple[int, str] | None = None
    try:
        with open(route) as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if len(p) >= 8 and p[1] == "00000000" and p[7] == "00000000":
                    cand = (int(p[6]), p[0])
                    if best is None or cand < best:
                        best = cand
    except (OSError, ValueError):
        return None
    return best[1] if best else None


def _proc_net_table(path: str, prefix: str) -> dict[str, int]:
    """One `Prefix: names` / `Prefix: values` pair of a /proc/net file."""
    with open(path) as f:
        rows = [line.split() for line in f if line.startswith(prefix)]
    return {k: int(v) for k, v in zip(rows[0][1:], rows[1][1:], strict=True)}


def net_counters(
    snmp: str = NET_SNMP,
    route: str = NET_ROUTE,
    sysnet: str = NET_SYS,
    netstat: str = NET_NETSTAT,
) -> str | None:
    """`<iface>/<rx bytes>/<tx bytes>/<segments sent>/<resent>/<SYN retries>/
    <segments received>/<received out of order>`: the default route's
    interface with its lifetime byte counters and the host's lifetime TCP
    counters (`OutSegs`, `RetransSegs`, `TCPSynRetrans`, `InSegs`,
    `TCPOFOQueue`), or `None` when any part cannot be read. Counters, not
    rates: the digest differences two cycles (`collector.health` HOSTTCP), as
    it does `io_full_us`.

    2026-11-26 16:30-18:22Z: 45 keepalive timeouts on 20 stream connections
    of BOTH venues and a receive-lag p99 of 3-30 s with the median untouched,
    on the wired route, with no link event and the event loop on time. "The
    path was lossy" was an inference from who timed out; nothing on this box
    had kept the numbers that say it. The interface is named because a route
    change makes two series.

    SYN retries ride apart because `RetransSegs` alone is not the path:
    measured the same day on a quiet path, 104 of 104 resends in 45 s were
    SYNs to a peer that never answers (the kubelet dialling a control plane
    that is down, ~140 a minute), which is a constant, not a loss. And the
    daemons here RECEIVE for a living, so the inbound side is the out-of-order
    count: a segment lost on the way in queues every one behind it."""
    iface = default_route_iface(route)
    if iface is None:
        return None
    try:
        rx = int(Path(sysnet, iface, "statistics", "rx_bytes").read_text())
        tx = int(Path(sysnet, iface, "statistics", "tx_bytes").read_text())
        tcp = _proc_net_table(snmp, "Tcp:")
        ext = _proc_net_table(netstat, "TcpExt:")
        return (
            f"{iface}/{rx}/{tx}/{tcp['OutSegs']}/{tcp['RetransSegs']}/{ext['TCPSynRetrans']}"
            f"/{tcp['InSegs']}/{ext['TCPOFOQueue']}"
        )
    except (OSError, ValueError, KeyError, IndexError):
        return None


def cycle_line(
    counts,
    db_counts,
    drained: int,
    timings: dict,
    fs_free_b: int | None,
    io_full: int | None = None,
    net: str | None = None,
) -> str:
    """The one cycle summary line; everything the journal knows about a cycle
    is rendered HERE (#95: one renderer per block). `spooled=` prints every
    cycle, zeros included: a recovery mechanism that only speaks when it fires
    is one nobody can tell apart from a dead one (#46)."""
    return (
        f"[collect] {datetime.now(UTC).isoformat()} {counts} db={db_counts} "
        f"spooled={drained} timings={timings} fs_free_b={fs_free_b} io_full_us={io_full} "
        f"net={net}"
    )


#: The skip ledger's `reason` for a cycle refused by `hyxlab.diskfloor`.
DISK_FULL_REASON = "archive disk full"


def disk_skip_line(
    exc: OSError, fs_free_b: int | None, io_full: int | None = None, net: str | None = None
) -> str:
    """The line a disk-floor skip prints INSTEAD of `cycle_line`. Same three
    host fields under the same names, because HOSTFS, HOSTIO and HOSTTCP grep
    this unit's journal for them and a full disk must not blind all three."""
    return (
        f"[collect] {datetime.now(UTC).isoformat()} SKIPPED: archive disk FULL"
        f" ({exc.strerror}) fs_free_b={fs_free_b} io_full_us={io_full} net={net}"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="hyxlab market-data collector")
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--watchlist", default=str(DEFAULT_WATCHLIST))
    ap.add_argument("--interval", type=int, default=300, help="seconds between cycles")
    ap.add_argument("--once", action="store_true", help="one cycle, then exit")
    ap.add_argument(
        "--pace",
        type=float,
        default=kalshi.COLLECT_PACE_INTERVAL_S,
        help="floor in seconds between Kalshi request starts (0 disables; see kalshi.set_pace)",
    )
    ap.add_argument(
        "--lock-wait",
        type=float,
        default=LOCK_WAIT_S,
        help="seconds to wait for the archive writer lock before skipping the cycle",
    )
    args = ap.parse_args()

    watchlist = load_watchlist(args.watchlist)
    sess = requests.Session()
    # The walk is paced rather than refused: ~64 requests at ~18 req/s drew
    # 3-5 x 429 and 13.6-34.1s of fetch every cycle for 48h (status
    # 2026-10-23 03:45Z); see the pacer block in `collector.venues.kalshi`.
    kalshi.set_pace(args.pace)
    while True:
        t0 = time.monotonic()
        kalshi.reset_pace_stats()
        kalshi.reset_retry_counts()
        cyc = fetch_cycle(watchlist, session=sess)  # NO lock held here (EXP-957)
        pace = kalshi.pace_stats()
        pace_s = pace["slept_s"]
        kalshi_req = pace["requests"]
        kalshi_429 = kalshi.retry_counts()["rate_limit"]
        fetch_s = time.monotonic() - t0
        # Under the disk floor the archive is not attached at all: the
        # kernel's own refusal lands mid-checkpoint and tore this very file
        # on 2026-11-30 (mistakes #257). The cycle is spooled like any other
        # skip (~0.1 MB gzipped, capped at a day; a spool the disk refuses says
        # so and loses only this cycle), and the line still carries the three
        # host fields the digest reads from this unit -- a full disk is when
        # HOSTFS most needs its 5-minute sample.
        try:
            refuse_below_floor(args.db)
        except DiskFloorRefused as e:
            free_b = fs_free_bytes(args.db)
            _skip_cycle(cyc, DISK_FULL_REASON, 0.0, {"disk_free_b": free_b or 0})
            print(disk_skip_line(e, free_b, io_full_us(), net_counters()), flush=True)
            if args.once:
                sys.exit(75)  # EX_TEMPFAIL
            time.sleep(args.interval)
            continue
        # The lock budget is a budget for the CYCLE, not for the wait: the
        # fetch now runs first, and a wait of the full LOCK_WAIT_S on top
        # of it could still be running when the next 5-min firing arrives.
        wait_s = max(0.0, args.lock_wait - (time.monotonic() - t0))
        t_lock = time.monotonic()
        lock = acquire_writer_lock(wait_s=wait_s)
        if lock is None:
            # Time spent WAITING ON THE LOCK, not whole-cycle elapsed. Since
            # EXP-957 the fetch runs first, so measuring from t0 would bill
            # the lock for ~29 s of HTTP — and this field is read by exactly
            # the operator diagnosing lock contention.
            waited = time.monotonic() - t_lock
            holder = read_holder(LOCK_FILE)
            _skip_cycle(cyc, "writer lock held", waited, holder)
            if args.once:
                sys.exit(75)  # EX_TEMPFAIL
            time.sleep(args.interval)
            continue

        # Per-phase decomposition, printed every cycle (EXP-963): the 08-03
        # scratch figures (fetch 28.9s + write 15.8s) stopped reconciling
        # with production within a day — a live 39.2s fetch and a 59.9s
        # cycle. A budget nobody measures is a constant agreeing with
        # itself, so the cycle now reports where its seconds went and
        # journald keeps the series.
        lock_wait_s = time.monotonic() - t_lock
        t_open = time.monotonic()
        try:
            store = _open_archive(args.db)
        except duckdb.Error as e:
            # The flock above excludes this repo's WRITERS; a reader that
            # attaches without it (an ad-hoc probe, a sibling project) holds
            # DuckDB's own lock, and the ladder runs out with the cycle in
            # hand. Same remedy as a flock skip -- 4 cycles on 2026-10-05
            # 13:29-13:52Z were dropped with exit 1 before this.
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            named = lock_holder(e)
            _skip_cycle(
                cyc,
                "archive attach refused",
                time.monotonic() - t_open,
                {"attach_holder": named},
            )
            if named is None:
                # No LIVE holder: a lock left behind or an unreachable file.
                # That is an incident, not contention -- stay loud.
                raise
            if args.once:
                sys.exit(75)  # EX_TEMPFAIL
            time.sleep(args.interval)
            continue
        open_s = time.monotonic() - t_open
        try:
            # Oldest first, and BEFORE the live cycle: the spool holds
            # strictly earlier observations, and a drain that ran after
            # would write the tape out of order for no reason.
            t_drain = time.monotonic()
            drained = spool.drain(functools.partial(_write_spooled, store))
            drain_s = time.monotonic() - t_drain
            t_write = time.monotonic()
            counts = write_cycle(store, cyc)
            write_s = time.monotonic() - t_write
            db_counts = store.counts()
        finally:
            t_close = time.monotonic()
            store.close()
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        timings = {
            "fetch_s": round(fetch_s, 1),
            # Seconds of fetch_s spent on the pacer's floor, so the floor's
            # price is read off the journal and not off its constant.
            "pace_s": round(pace_s, 1),
            # Requests the floor paced and 429s the ladder retried, THIS
            # cycle, so the sink's rate is readable from the journal as
            # 429s per request: Kalshi's 429s carry no rate-limit header
            # (195k organic samples in data/rate_limit_headers.jsonl, all
            # served from CloudFront's edge), so the count is the only
            # instrument the floor can be set from.
            "kalshi_req": kalshi_req,
            "kalshi_429": kalshi_429,
            "wait_s": round(lock_wait_s, 1),
            "open_s": round(open_s, 1),
            "drain_s": round(drain_s, 1),
            "write_s": round(write_s, 1),
            "close_s": round(time.monotonic() - t_close, 1),
            "total_s": round(time.monotonic() - t0, 1),
        }
        print(
            cycle_line(
                counts,
                db_counts,
                drained,
                timings,
                fs_free_bytes(args.db),
                io_full_us(),
                net_counters(),
            )
        )
        # After the cycle's own line and outside every lock: the as-written
        # size of each closed raw frame file, before the sibling's
        # recompressor rewrites it in place (mistakes #188). A stat and six
        # bytes per unledgered file; it must never cost a cycle.
        try:
            rawsizes.record_closed()
        except Exception as e:  # noqa: BLE001 -- an instrument, not the capture
            print(f"[collect] raw frame size ledger skipped: {type(e).__name__}: {e}")
        # The same hour files' receive lag (mistakes #232), bounded to a few
        # files and seconds a cycle; the line appears only when it read one.
        try:
            t_lag = time.monotonic()
            n_lag = rawlag.record_closed()
            if n_lag:
                print(
                    f"[collect] receive-lag ledger: {n_lag} hour file(s) read in"
                    f" {time.monotonic() - t_lag:.1f}s"
                )
        except Exception as e:  # noqa: BLE001 -- an instrument, not the capture
            print(f"[collect] receive-lag ledger skipped: {type(e).__name__}: {e}")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
