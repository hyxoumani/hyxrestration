"""Registered read: is there a locked cross-venue position on the
December 2026 Fed decision, net of fees, that lasts long enough to reach?

Everything that decides the verdict is a constant in this file and is
frozen by `docs/hyxpredict/prereg_xvenue_fed_decision.md`, written on
2026-12-02 before any price of these markets was read. The arithmetic is
`simulator.xvenue`.

    # price-free: rows landed per registered leg, gap rows, from a backup slot
    HYXLAB_BACKUP_DIR=/home/devs/hyx-backups .venv/bin/python -m simulator.run_xvenue_fed --watch

    # the one registered read (refuses until its gates open)
    HYXLAB_BACKUP_DIR=/home/devs/hyx-backups .venv/bin/python -m simulator.run_xvenue_fed

Two gates, both mechanical, both checked BEFORE the archive is opened:

1. **The pair is the user's to verify.** A bucket is scored only if
   `watchlist.json` `cross_venue_pairs` names its
   `["kalshi", <ticker>, "polymarket", <condition id>]` -- the key a pair
   enters when a human has checked that the two venues resolve it alike.
   The stream holds both books under `kalshi_book_series` /
   `polymarket_book_markets`, which claim nothing.
2. **The window is closed and a backup slot covers it.** The read never
   attaches the live archive (ops: a report on a closed window reads a
   slot), so it waits for the first slot taken an hour past Kalshi's close.

`--watch` opens neither gate and selects no price column. It is also the
`hyxlab-xvwatch` unit (daily, on the 03:30Z slot): exit 1 while a registered
leg has no row in the newest 24 h of the slot, so a leg that stops landing
inside the window is a FAILED unit on the digest, not a finding at the read.
"""

from __future__ import annotations

import argparse
import heapq
import json
import sys
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyxlab import lagledger
from hyxlab.backupslot import Slot, covering_slot
from hyxlab.fees import FeeModel, kalshi_model
from hyxlab.reportdir import shared_reports
from hyxlab.store import attach_wait_block, attach_wait_line, held_attach, reset_attach_waits
from hyxlab.streamstore import BookEvent
from hyxlab.watchlist import load_watchlist
from simulator import xvenue
from simulator.archivepool import archive_pool
from simulator.bookreplay import BOOK_COLS
from simulator.xvenue import Bucket, Gap, Opportunity

REGISTRATION = "docs/hyxpredict/prereg_xvenue_fed_decision.md"
LIVE_STREAM_DB = "data/hyxstream.duckdb"

# -- the registration, as constants ----------------------------------------

#: The stream restart that first subscribed the Polymarket legs; books are
#: built from here so they are known at `WINDOW_START`.
SEED_FROM = datetime(2026, 12, 2, 14, 54, 0)
WINDOW_START = datetime(2026, 12, 2, 15, 0, 0)
#: Kalshi's close, the earlier of the two venues' (Polymarket: 23:59Z).
WINDOW_END = datetime(2026, 12, 9, 18, 59, 0)

QTY = 100.0  # contracts / shares per leg
THETA = 0.01  # net dollars per contract, after both fees
PERSIST = timedelta(seconds=2)
COOLDOWN = timedelta(seconds=60)

MIN_OPPORTUNITIES = 10
MIN_DAYS = 3
MIN_BUCKETS = 2
MIN_COVERED = 0.5

#: Series `KXFEDDECISION`: `quadratic_with_maker_fees`, multiplier 1.0.
K_FEE = kalshi_model("quadratic_with_maker_fees", 1.0)
#: The venue's own per-market schedule, read from Gamma 2026-12-02:
#: `feeType economics_fees`, `feeSchedule {rate 0.01, exponent 1, takerOnly}`.
P_FEE = FeeModel("polymarket[economics_fees 0.01]", taker_factor=0.01, maker_factor=0.0)
FREE = FeeModel("free", taker_factor=0.0, maker_factor=0.0)

_P = "polymarket"
BUCKETS: tuple[Bucket, ...] = (
    Bucket(
        "cut25",
        "KXFEDDECISION-26DEC-C25",
        "0xf17ad24eb4ad57926495b114149c765b9b95bc286eadc91cbbfa901ceb10d0b8",
        "77367448845023382525249480243608609306658725883285195065573683809293972009019",
        "23677896678650147625251750117853328843601853501710889530409633595389256242910",
    ),
    Bucket(
        "cut50",
        "KXFEDDECISION-26DEC-C26",
        "0xb9aee520bf51ac5f00b5c43e54ef9245bc9fcdef866ce8a33025f9a441cc651d",
        "17640596861394454242836532536014033416733783473450136742726948856144855149507",
        "104236736263775307891497202874191911203963566711959725788584750440530976742193",
    ),
    Bucket(
        "hold",
        "KXFEDDECISION-26DEC-H0",
        "0x723822eb2b143cee54c0bd7c1efba322b21f0051984c266df8879c394f1011c0",
        "42865728742506860386768556888821101266630139112044622335353850919229585308601",
        "8077351031134730167836761678618167504307708651130165095377248922919635337796",
    ),
    Bucket(
        "hike25",
        "KXFEDDECISION-26DEC-H25",
        "0x8a4196617dcb703e49d9bb36d3847bf6a75fd364dbd19f8d408ac944bf1a03d8",
        "111662129652828266889360374468657435151479595863413519836161861837506140152890",
        "94483965432909797688470702512207472940215538148754820061518518664128018848687",
    ),
    Bucket(
        "hike50",
        "KXFEDDECISION-26DEC-H26",
        "0xa5f8a44504de30fa36fff2406b2b27b3d15476ed50448e4fc3ead4861d8a5e3e",
        "35090254409399344650860070211816464534198960801264823587796928404808383727584",
        "17037715451587457598270390992151934195448806241696976473961259598235638233970",
    ),
)

#: `--watch` calls a leg STALE when the newest hours of its span hold no row,
#: and the unit exits 1 on one until the window's last slot has been read.
WATCH_RECENT = timedelta(hours=24)
WATCH_ALARM_UNTIL = WINDOW_END + timedelta(hours=36)

#: Hours per ordered read: the sort a slice costs is its own rows only.
SLICE_HOURS = 12.0

GAPS_SQL = """
SELECT started_at, venue, shard FROM stream_gaps
WHERE started_at < ? AND ended_at >= ?
  AND ((venue IN ('kalshi', '*') AND channel IN ('books', '*'))
    OR (venue IN ('polymarket', '*') AND channel IN ('market', '*')))
ORDER BY started_at
"""

EVENTS_SQL = f"""
SELECT {BOOK_COLS} FROM book_events
WHERE recv_ts >= ? AND recv_ts < ? AND venue = ? AND list_contains(?, market_id)
ORDER BY recv_ts, market_id, seq
"""

#: `--watch`: counts and instants only. No price, no size.
WATCH_SQL = """
SELECT venue, market_id, kind, count(*), count(DISTINCT recv_ts), min(recv_ts), max(recv_ts),
       count(*) FILTER (WHERE recv_ts >= ?)
FROM book_events
WHERE recv_ts >= ? AND recv_ts < ? AND venue = ? AND list_contains(?, market_id)
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
"""


# -- gates -------------------------------------------------------------------


def verified_buckets(pairs: Iterable[Sequence[str]], buckets: Sequence[Bucket] = BUCKETS):
    """The registered buckets a human entered in `cross_venue_pairs`."""
    named = {tuple(p) for p in pairs}
    return [
        b
        for b in buckets
        if ("kalshi", b.kalshi, _P, b.poly_condition) in named
        or (_P, b.poly_condition, "kalshi", b.kalshi) in named
    ]


def gate_reason(now: datetime, verified: Sequence[Bucket], slot: Slot | None) -> str | None:
    """Why the registered read may not run yet; None when both gates are open."""
    if not verified:
        return (
            "no registered bucket is in watchlist.json cross_venue_pairs -- the "
            "resolution-rule check is the user's, and no price is read before it"
        )
    if now < WINDOW_END:
        return f"the window is open until {WINDOW_END:%Y-%m-%d %H:%M}Z (Kalshi's close)"
    if slot is None:
        return (
            f"no backup slot of {LIVE_STREAM_DB} was taken an hour past "
            f"{WINDOW_END:%Y-%m-%d %H:%M}Z yet (or HYXLAB_BACKUP_DIR is unset); "
            "the live archive is never attached for this read"
        )
    return None


# -- reading a slot -------------------------------------------------------------


def _slices(lo: datetime, hi: datetime, hours: float = SLICE_HOURS):
    step = timedelta(hours=hours)
    while lo < hi:
        yield lo, min(lo + step, hi)
        lo += step


def _venue_rows(conn, venue: str, ids: list[str], lo: datetime, hi: datetime):
    cur = conn.cursor()  # own cursor: two walks interleave on one connection
    try:
        cur.execute(EVENTS_SQL, [lo, hi, venue, ids])
        while rows := cur.fetchmany(5_000):
            for r in rows:
                yield BookEvent(*r)
    finally:
        cur.close()


def read_events(conn, buckets: Sequence[Bucket], lo: datetime, hi: datetime) -> Iterator[BookEvent]:
    """Both venues' book rows for the registered legs in [lo, hi), by
    `recv_ts`; a Kalshi image's rows (one market, one seq) stay adjacent."""
    tickers = [b.kalshi for b in buckets]
    tokens = [t for b in buckets for t in (b.poly_yes, b.poly_no)]
    for a, b in _slices(lo, hi):
        yield from heapq.merge(
            _venue_rows(conn, "kalshi", tickers, a, b),
            _venue_rows(conn, _P, tokens, a, b),
            key=lambda e: e.recv_ts,
        )


def read_gaps(conn, lo: datetime, hi: datetime) -> list[Gap]:
    return [Gap(s, v, sh) for s, v, sh in conn.execute(GAPS_SQL, [hi, lo]).fetchall()]


# -- scoring -------------------------------------------------------------------


def verdict(opps: Sequence[Opportunity], covered_frac: float) -> str:
    """INVALID-COVERAGE | LEAD | NULL, exactly as registered."""
    if covered_frac < MIN_COVERED:
        return "INVALID-COVERAGE"
    days = {o.start.date() for o in opps}
    buckets = {o.bucket for o in opps}
    recurring = len(opps) >= MIN_OPPORTUNITIES and len(days) >= MIN_DAYS
    return "LEAD" if recurring and len(buckets) >= MIN_BUCKETS else "NULL"


def _share(points, end: datetime, floor: float) -> float:
    """Seconds of the series with a lock at net edge >= floor."""
    total = 0.0
    for p, nxt in zip(points, [*points[1:], None], strict=True):
        if p.covered and p.edge is not None and p.edge >= floor - xvenue.EPS:
            total += ((end if nxt is None else nxt.ts) - p.ts).total_seconds()
    return total


def score(
    events_for,
    gaps: Sequence[Gap],
    buckets: Sequence[Bucket],
    *,
    late_hours: frozenset[datetime] = frozenset(),
    start: datetime = WINDOW_START,
    end: datetime = WINDOW_END,
) -> dict:
    """The registered statistic and its pre-declared descriptives.

    `events_for()` returns a fresh event iterator (the gross pass replays
    the same rows with both fees at zero). `late_hours` are clock hours
    the receive-lag ledger reads LATE: an opportunity that starts in one
    is listed and not counted.
    """
    window_s = (end - start).total_seconds()
    net = xvenue.timeline(events_for(), gaps, buckets, qty=QTY, k_fee=K_FEE, p_fee=P_FEE)
    poly_gross = xvenue.PolyBooks()
    gross = xvenue.timeline(
        events_for(), gaps, buckets, qty=QTY, k_fee=FREE, p_fee=FREE, poly=poly_gross
    )
    counted: list[Opportunity] = []
    late: list[Opportunity] = []
    locks: dict[str, dict] = {}
    covered_total = 0.0
    kw = {"theta": THETA, "cooldown": COOLDOWN}
    for lock, series in net.items():
        pts = xvenue.clip(series, start, end)
        gpts = xvenue.clip(gross[lock], start, end)
        opps = xvenue.opportunities(lock, pts, end, persist=PERSIST, **kw)
        for o in opps:
            hour = o.start.replace(minute=0, second=0, microsecond=0)
            (late if hour in late_hours else counted).append(o)
        covered = xvenue.covered_seconds(pts, end)
        covered_total += covered
        edges = [p.edge for p in pts if p.covered and p.edge is not None]
        gross_edges = [p.edge for p in gpts if p.covered and p.edge is not None]
        locks[lock] = {
            "covered_s": round(covered, 1),
            "covered_frac": round(covered / window_s, 4),
            "state_changes": len(pts),
            "lock_s": round(_share(pts, end, float("-inf")), 1),
            "net_ge_0_s": round(_share(pts, end, 0.0), 1),
            "net_ge_theta_s": round(_share(pts, end, THETA), 1),
            "gross_ge_0_s": round(_share(gpts, end, 0.0), 1),
            "max_net_edge": max(edges) if edges else None,
            "max_gross_edge": max(gross_edges) if gross_edges else None,
            "opportunities": len(opps),
            "opportunities_persist_0s": len(
                xvenue.opportunities(lock, pts, end, persist=timedelta(0), **kw)
            ),
            "opportunities_persist_10s": len(
                xvenue.opportunities(lock, pts, end, persist=timedelta(seconds=10), **kw)
            ),
        }
    covered_frac = covered_total / (window_s * len(net)) if net else 0.0
    counted.sort(key=lambda o: o.start)
    return {
        "registration": REGISTRATION,
        "window": [f"{start:%Y-%m-%dT%H:%M:%S}Z", f"{end:%Y-%m-%dT%H:%M:%S}Z"],
        "buckets_scored": [b.name for b in buckets],
        "qty": QTY,
        "theta": THETA,
        "persist_s": PERSIST.total_seconds(),
        "cooldown_s": COOLDOWN.total_seconds(),
        "fees": {"kalshi": K_FEE.name, "polymarket": P_FEE.name},
        "covered_frac": round(covered_frac, 4),
        "poly_ambiguous_groups": poly_gross.ambiguous,
        "locks": locks,
        "opportunities": [_opp_row(o) for o in counted],
        "opportunities_in_late_hours": [_opp_row(o) for o in late],
        "days": sorted({f"{o.start:%Y-%m-%d}" for o in counted}),
        "verdict": verdict(counted, covered_frac),
    }


def _opp_row(o: Opportunity) -> dict:
    return {
        "lock": o.lock,
        "start": f"{o.start:%Y-%m-%dT%H:%M:%S.%f}Z",
        "seconds": round((o.end - o.start).total_seconds(), 3),
        "peak_net_edge": round(o.peak, 5),
        "runs": o.runs,
    }


def late_hours_of(start: datetime, end: datetime, ledger: str | Path | None = None):
    """(late clock hours, the ledger's one-line reading of the window)."""
    span = lagledger.span_lag(start, end, lagledger.load(ledger))
    return frozenset(h.hour for h in span.late), lagledger.span_text(span)


# -- the price-free watch ------------------------------------------------------


def watch(
    conn, buckets: Sequence[Bucket], lo: datetime, hi: datetime
) -> tuple[list[str], list[str]]:
    """Rows landed per registered leg in [lo, hi): counts and instants.

    Returns (lines, stale legs): a leg is STALE when it has no row in the
    last `WATCH_RECENT` of the span -- a cumulative count cannot see a leg
    that stopped landing yesterday.
    """
    legs = {b.kalshi: f"{b.name} kalshi" for b in buckets}
    legs |= {b.poly_yes: f"{b.name} polymarket yes" for b in buckets}
    legs |= {b.poly_no: f"{b.name} polymarket no" for b in buckets}
    tokens = [t for b in buckets for t in (b.poly_yes, b.poly_no)]
    recent_lo = max(lo, hi - WATCH_RECENT)
    seen: dict[str, list[str]] = {}
    recent: dict[str, int] = {}
    for venue, ids in (("kalshi", [b.kalshi for b in buckets]), (_P, tokens)):
        for _v, market, kind, n, instants, first, last, n_recent in conn.execute(
            WATCH_SQL, [recent_lo, lo, hi, venue, ids]
        ).fetchall():
            seen.setdefault(market, []).append(
                f"{kind} {n} row(s) at {instants} instant(s) {first:%m-%d %H:%M}Z..{last:%m-%d %H:%M}Z"
            )
            recent[market] = recent.get(market, 0) + n_recent
    hours = (hi - recent_lo).total_seconds() / 3600
    lines = [
        f"  {label:<24} "
        + (
            "; ".join(seen[m]) + f" | last {hours:.0f} h: {recent[m]} row(s)"
            if m in seen
            else "NO ROWS"
        )
        for m, label in legs.items()
    ]
    gaps = read_gaps(conn, lo, hi)
    by_venue: dict[str, int] = {}
    for g in gaps:
        by_venue[g.venue] = by_venue.get(g.venue, 0) + 1
    lines.append(
        f"  gap rows overlapping the span: {len(gaps)} "
        + (f"({', '.join(f'{v} {n}' for v, n in sorted(by_venue.items()))})" if gaps else "")
    )
    missing = [label for m, label in legs.items() if m not in seen]
    stale = [label for m, label in legs.items() if not recent.get(m)]
    lines.append(
        f"  {len(legs) - len(missing)} of {len(legs)} registered leg(s) have rows"
        + (f" -- MISSING: {', '.join(missing)}" if missing else "")
    )
    quiet = [label for label in stale if label not in missing]
    if quiet:
        lines.append(f"  STALE, no row in the last {hours:.0f} h of the span: {', '.join(quiet)}")
    return lines, stale


# -- entry ---------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--watch", action="store_true", help="price-free row counts from a slot")
    ap.add_argument("--watchlist", default=None)
    ap.add_argument("--backup-dir", default=None, help="default: $HYXLAB_BACKUP_DIR")
    ap.add_argument("--out", default=None, help="default: the shared reports root / xvenue")
    args = ap.parse_args(argv)
    now = _now()
    reset_attach_waits()

    if args.watch:
        slot = covering_slot(LIVE_STREAM_DB, SEED_FROM, backup_dir=args.backup_dir)
        if slot is None:
            print(f"[xvenue-fed] WATCH: no backup slot taken after {SEED_FROM:%m-%d %H:%M}Z yet")
            return 0
        hi = min(slot.taken, WINDOW_END)
        print(
            f"[xvenue-fed] WATCH (no price read): {slot.path.name}, taken {slot.taken:%m-%d %H:%M}Z,"
            f" rows {SEED_FROM:%m-%d %H:%M}Z..{hi:%m-%d %H:%M}Z"
        )
        with held_attach(slot.path) as conn:
            archive_pool(conn, slot.path)
            lines, stale = watch(conn, BUCKETS, SEED_FROM, hi)
        for line in lines:
            print(line)
        # After the release: `held_s` is charged by the close.
        print(attach_wait_line(attach_wait_block(db=slot.path.name), prefix="[xvenue-fed]"))
        # A leg not landing is a capture defect with the window still open to
        # fix it: exit 1 so the digest quotes the line. Past the window's last
        # slot nothing can be fixed and the unit goes quiet.
        return 1 if stale and slot.taken <= WATCH_ALARM_UNTIL else 0

    wl = load_watchlist(args.watchlist) if args.watchlist else load_watchlist()
    verified = verified_buckets(wl.get("cross_venue_pairs", []))
    slot = covering_slot(LIVE_STREAM_DB, WINDOW_END, backup_dir=args.backup_dir)
    reason = gate_reason(now, verified, slot)
    if reason is not None:
        print(f"[xvenue-fed] GATED: {reason}. Nothing was opened; see {REGISTRATION}")
        return 0
    assert slot is not None
    late, lag_line = late_hours_of(WINDOW_START, WINDOW_END)
    print(f"[xvenue-fed] stream source: {slot.path} (taken {slot.taken:%Y-%m-%d %H:%M}Z)")
    print(f"[xvenue-fed] receive lag: {lag_line}")
    with held_attach(slot.path) as conn:
        archive_pool(conn, slot.path)
        gaps = read_gaps(conn, SEED_FROM, WINDOW_END)
        report = score(
            lambda: read_events(conn, verified, SEED_FROM, WINDOW_END),
            gaps,
            verified,
            late_hours=late,
        )
    report["stream_source"] = str(slot.path)
    report["receive_lag"] = lag_line
    report["buckets_not_verified"] = [b.name for b in BUCKETS if b not in verified]
    print(attach_wait_line(attach_wait_block(db=slot.path.name), prefix="[xvenue-fed]"))
    out = Path(args.out) if args.out else shared_reports("xvenue")
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"fed_26dec.{now:%Y%m%dT%H%M%S}.json"
    path.write_text(json.dumps(report, indent=1))
    n = len(report["opportunities"])
    print(
        f"[xvenue-fed] {report['verdict']}: {n} opportunit{'y' if n == 1 else 'ies'} on "
        f"{len(report['days'])} day(s), covered {report['covered_frac']:.1%} of the window "
        f"over {len(verified)} bucket(s) -> {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
