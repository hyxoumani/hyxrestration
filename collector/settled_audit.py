"""By hand: every Kalshi market that SETTLED in a window, across all series,
against what the per-series sweep archived (mistakes #282).

THE HOLE. `collector.sweep` lists one series at a time, `status=settled`,
by CLOSE time from the series' watermark, and then sets the watermark to the
newest close it saw. That is sound only if markets settle in the order they
close. They do not: on 2026-12-04 the 71 markets of `KXSILVERH-26DEC0401`
closed at 06:00Z and settled at 15:26Z, 9.4 h later; the sweep reached the
series at 14:47Z, took the settled markets closing up to 14:00Z and moved
the watermark there. The 06:00Z hour was below it from then on -- never
listed again. A series with no watermark has the same hole at its `--days`
floor (`KXMISOINDM`: closed 12-01, settled 12-04, floor 12-03).

`collector.reconcile` already repairs the ones that TRADED: its census is
the trade wire against the archive, after a two-day grace and inside a
request budget (508 in scope on 2026-12-05, 75 processed). The ones that
never traded -- 58 of this tool's first 74 -- are on no wire, and their
quote candles went at the venue's purge with nothing to say so.

THE WITNESS. `/markets` filters on settlement time with no `series_ticker`
(`min_settled_ts` / `max_settled_ts`, probed 2026-12-05: 2,500 rows in 3
requests, every `settlement_ts` inside the 10 minutes asked; a day is ~100
requests). So "everything that settled since yesterday" is one walk, and a
market in it that belongs to a swept series, was settled before that
series' newest sweep and has no `trades_swept` row is a market the sweep
will not ask for again. Rehearsed on 29.5 h (12-04 06:00Z .. 12-05 11:30Z,
118,890 markets, 135 requests): 0 of the 285 series the sweep found markets
in were absent from the walk. First run, 34 h to 12-05 15:09Z (133,968
markets, 149 requests, the archive held 0.39 s): 74 markets in 2 series
below their series' watermark or floor, never listed, 16 of them traded;
repaired the same minute.

WHAT IT DOES. Walks the window (hourly, narrowing a window that will not
drain; never a partial hour), reads the archive read-only for the series'
newest sweeps, watermarks and which listed tickers are swept, and prints the
missed markets by series with the exact repair range. With `--commit` it
runs the sweep's own below-watermark repair (`sweep_series(refetch_from=,
refetch_to=)`, which neither reads nor moves the watermark) for each
distinct close time of each series.

A market the sweep DID list but whose tape request failed (a 429 on one
market) is in `markets` with no `trades_swept` row: counted apart as
`tape_owed` and left to the daily trade pass, which owns it.

Run (asks the venue ~4 requests per hour of window; writes nothing without
--commit; keep it off the sweeps' hours, 04:15Z to ~11:30Z):
    python -m collector.settled_audit --hours 30
    python -m collector.settled_audit --hours 30 --commit
"""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, NamedTuple

import requests

from collector import sweep
from collector.venues import kalshi
from hyxlab.store import held_open

#: Seconds a market must have been settled before its series' newest sweep
#: for that sweep to have owed it. Settlement is not instant at the venue's
#: listing; ten minutes is the sweep's own unit of "the past".
SETTLE_MARGIN_S = 600
#: Close-time window of one walk request chain, and the pages it may take.
#: The busiest hour measured held 5,502 markets of one series; a window that
#: does not drain is halved, never accepted in part.
WINDOW_S = 3600
MIN_WINDOW_S = 60
MAX_PAGES = 20
PAGE = 1000
#: Seconds between requests: a listing costs 50 of the host's 600-deep
#: bucket and prints no header (venues.md), so this is 50 a second of 200.
PAUSE_S = 1.0
#: Seconds of settlement time audited per walk-and-read.
CHUNK_S = 86400


class Settled(NamedTuple):
    close_ts: int | None
    settled_ts: int | None
    volume: float


class Missed(NamedTuple):
    series: str
    ticker: str
    close_ts: int | None
    settled_ts: int
    volume: float


def series_of(ticker: str) -> str:
    """A market's series is its ticker up to the first hyphen (2,558 of
    2,558 archived Kalshi markets of one hour, 2026-12-05); the listing
    carries no `series_ticker` field."""
    return ticker.split("-", 1)[0]


def _epoch(v: Any) -> int | None:
    if not v:
        return None
    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())


def _volume(m: dict) -> float:
    try:
        return float(m.get("volume_fp") or m.get("volume") or 0)
    except (TypeError, ValueError):
        return 0.0


def walk_settled(
    lo_ts: int,
    hi_ts: int,
    session: requests.Session | None = None,
    *,
    pause_s: float = PAUSE_S,
    window_s: int = WINDOW_S,
    fetch=None,
) -> tuple[dict[str, Settled], int]:
    """Every market whose settlement falls in `[lo_ts, hi_ts)`, all series,
    and the requests it took. A window that does not drain in `MAX_PAGES` is
    halved and re-asked with nothing kept from the attempt; one that cannot
    drain at `MIN_WINDOW_S` raises -- an audit over a partial listing would
    call the unlisted remainder clean."""
    sess = session or requests.Session()
    fetch = fetch or (
        lambda params: kalshi._get_with_429_retry(
            sess, f"{kalshi.BASE}/markets", params, transport_budget=kalshi._TransportBudget()
        ).json()
    )
    out: dict[str, Settled] = {}
    n_req = 0
    lo = lo_ts
    window = window_s
    while lo < hi_ts:
        hi = min(lo + window, hi_ts)
        got: dict[str, Settled] = {}
        cursor = ""
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {
                "limit": PAGE,
                "status": "settled",
                "mve_filter": "exclude",
                "min_settled_ts": lo,
                "max_settled_ts": hi - 1,
            }
            if cursor:
                params["cursor"] = cursor
            body = fetch(params)
            n_req += 1
            if pause_s:
                time.sleep(pause_s)
            page = body.get("markets", [])
            for m in page:
                got[m["ticker"]] = Settled(
                    _epoch(m.get("close_time")), _epoch(m.get("settlement_ts")), _volume(m)
                )
            cursor = body.get("cursor") or ""
            if not cursor or not page:
                cursor = ""
                break
        if cursor:
            if hi - lo <= MIN_WINDOW_S:
                raise RuntimeError(
                    f"the settled listing for {lo}..{hi} did not drain in {MAX_PAGES} pages"
                )
            window = max(MIN_WINDOW_S, (hi - lo) // 2)
            continue
        out.update(got)
        lo = hi
    return out, n_req


def find_missed(
    listing: dict[str, Settled],
    last_sweep: dict[str, int],
    watermarks: dict[str, int],
    swept: set[str],
    listed: set[str],
    margin_s: int = SETTLE_MARGIN_S,
) -> tuple[list[Missed], dict[str, int]]:
    """`(missed, counts)`: the walk's markets the per-series sweep will not
    ask for again. Pure.

    `last_sweep` is series -> epoch of its newest completed sweep (the
    sweep's universe is its keys), `watermarks` series -> epoch, `swept` the
    walk's tickers with a `trades_swept` row, `listed` those with a
    `markets` row. A market is missed when it was settled `margin_s` before
    its series' newest sweep, has no swept row, was never listed, and sits
    at or below the series' watermark -- or the series has no watermark, in
    which case that sweep asked from its `--days` floor and would have taken
    the market had it been above it."""
    counts = dict.fromkeys(
        ("outside_universe", "swept", "settled_after_sweep", "above_watermark", "tape_owed"), 0
    )
    missed: list[Missed] = []
    for ticker, m in listing.items():
        series = series_of(ticker)
        looked = last_sweep.get(series)
        if looked is None:
            counts["outside_universe"] += 1
        elif ticker in swept:
            counts["swept"] += 1
        elif m.settled_ts is None or m.settled_ts > looked - margin_s:
            counts["settled_after_sweep"] += 1
        elif series in watermarks and m.close_ts is not None and m.close_ts > watermarks[series]:
            # A truncated or errored series resumes from its watermark.
            counts["above_watermark"] += 1
        elif ticker in listed:
            counts["tape_owed"] += 1
        else:
            missed.append(Missed(series, ticker, m.close_ts, m.settled_ts, m.volume))
    missed.sort(key=lambda x: (x.series, x.close_ts or 0, x.ticker))
    return missed, counts


def repair_ranges(missed: list[Missed]) -> dict[str, list[int]]:
    """series -> the distinct close times (epoch s) to refetch. One range
    per close time, floor and ceiling equal: a wider range would re-fetch
    the covered markets between two holes."""
    out: dict[str, set[int]] = defaultdict(set)
    for m in missed:
        if m.close_ts is not None:
            out[m.series].add(m.close_ts)
    return {s: sorted(v) for s, v in sorted(out.items())}


def read_archive(db: str, tickers: list[str], since: datetime) -> tuple[dict, dict, set, set]:
    """`(last_sweep, watermarks, swept, listed)` for `find_missed`, in one
    short read-only hold. `since` bounds the sweep_log read: a series with
    no completed sweep after it is outside the audit. A repair pass is not
    a sweep: it looked at one close time, not at the series."""
    with held_open(db, read_only=True) as st:
        conn = st.conn
        last = {
            r[0]: int(r[1].replace(tzinfo=UTC).timestamp())
            for r in conn.execute(
                "SELECT series, max(swept_at) FROM sweep_log"
                " WHERE swept_at >= ? AND status IN ('ok', 'truncated')"
                " AND coalesce(note, '') NOT LIKE 'repair pass%' GROUP BY 1",
                [since.astimezone(UTC).replace(tzinfo=None)],
            ).fetchall()
        }
        wms = {
            r[0]: int(r[1].replace(tzinfo=UTC).timestamp())
            for r in conn.execute("SELECT series, last_close_ts FROM watermarks").fetchall()
            if r[1] is not None
        }
        # One statement: the hold is on the 5-minute collector's file, and a
        # row-at-a-time insert of a day's ~100k tickers would be most of it.
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE audit_tickers AS"
            " SELECT unnest(?::VARCHAR[]) AS market_id",
            [tickers],
        )
        swept = {
            r[0]
            for r in conn.execute(
                "SELECT s.market_id FROM trades_swept s JOIN audit_tickers USING (market_id)"
            ).fetchall()
        }
        listed = {
            r[0]
            for r in conn.execute(
                "SELECT m.market_id FROM markets m JOIN audit_tickers USING (market_id)"
                " WHERE m.venue = 'kalshi'"
            ).fetchall()
        }
    return last, wms, swept, listed


def _z(ts: int | None) -> str:
    return "?" if ts is None else datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--hours", type=float, default=30.0, help="settlement window, back from now")
    ap.add_argument("--commit", action="store_true", help="run the sweep's repair for each hole")
    args = ap.parse_args()
    now = int(time.time())
    lo = now - int(args.hours * 3600)
    sess = requests.Session()
    missed: list[Missed] = []
    counts: dict[str, int] = defaultdict(int)
    wms: dict[str, int] = {}
    n_listed = n_req = 0
    held_s = 0.0
    # A day at a time: ~100k markets is the unit the walk, the hold on the
    # collector's file and this process's memory were measured at.
    for c_lo in range(lo, now, CHUNK_S):
        c_hi = min(c_lo + CHUNK_S, now)
        t0 = time.monotonic()
        listing, n = walk_settled(c_lo, c_hi, sess)
        n_req += n
        n_listed += len(listing)
        mine = [t for t in listing if not series_of(t).startswith(sweep.EXCLUDED_SERIES_PREFIXES)]
        # A series' sweep counts from the day before the chunk on.
        since = datetime.fromtimestamp(c_lo - 86400, tz=UTC)
        t1 = time.monotonic()
        last, wms, swept, listed = read_archive(args.db, mine, since)
        held_s += time.monotonic() - t1
        found, c = find_missed({t: listing[t] for t in mine}, last, wms, swept, listed)
        missed.extend(found)
        for k, v in c.items():
            counts[k] += v
        print(
            f"[settled-audit] {len(listing)} market(s) settled {_z(c_lo)} .. {_z(c_hi)}:"
            f" {n} request(s), {t1 - t0:.0f} s; archive held {time.monotonic() - t1:.2f} s;"
            f" {len(found)} never listed",
            flush=True,
        )
    ranges = repair_ranges(missed)
    by_series: dict[str, list[Missed]] = defaultdict(list)
    for m in missed:
        by_series[m.series].append(m)
    for series, ms in by_series.items():
        traded = sum(1 for m in ms if m.volume > 0)
        print(
            f"[settled-audit] {series}: {len(ms)} market(s) never listed ({traded} traded),"
            f" watermark {_z(wms.get(series))}; e.g. {ms[0].ticker} closed {_z(ms[0].close_ts)}"
            f" settled {_z(ms[0].settled_ts)}",
            flush=True,
        )
        for close in ranges.get(series, []):
            print(
                f"    python -m collector.sweep --series {series} --max-markets 0"
                f" --refetch-from {_z(close)} --refetch-to {_z(close)}",
                flush=True,
            )
    repaired = {"ranges": 0, "markets": 0, "candles": 0}
    if args.commit:
        for series, closes in ranges.items():
            for close in closes:
                at = datetime.fromtimestamp(close, tz=UTC)
                n_m, n_c, _ = sweep.sweep_series(
                    args.db, series, 2, sess, None, refetch_from=at, refetch_to=at
                )
                repaired["ranges"] += 1
                repaired["markets"] += n_m
                repaired["candles"] += n_c
                print(
                    f"[settled-audit] repaired {series} at {_z(close)}: {n_m} market(s),"
                    f" {n_c} candle(s)",
                    flush=True,
                )
    done = {
        "window_h": args.hours,
        "listed": n_listed,
        "archive_held_s": round(held_s, 2),
        "requests": n_req,
        "missed": len(missed),
        "missed_traded": sum(1 for m in missed if m.volume > 0),
        "missed_series": len(by_series),
        **counts,
        "committed": bool(args.commit),
        "repaired": repaired,
    }
    print(f"[settled-audit] done: {json.dumps(done)}", flush=True)


if __name__ == "__main__":
    main()
