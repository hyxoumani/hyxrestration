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
market in it that belongs to a swept series, closes at or below that
series' watermark and has no `trades_swept` row is a market the sweep
will not ask for again (`find_missed` has the rule and its no-watermark
arm). Rehearsed on 29.5 h (12-04 06:00Z .. 12-05 11:30Z,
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

THE STEP. Since 2026-12-06 the daily Kalshi sweep runs this itself after its
per-series loop (`run_step`, called from `collector.sweep.main`): the window
is everything that settled since the START of the last run whose audit
completed, less an hour -- a market that settled after that run reached its
series was "tomorrow's" then and is judged now -- and every hole found is
repaired in the same run and read back from the archive. The block rides
the sweep's done line as `settled_audit`; `data/settled_audit.jsonl` is the
step's own ledger of which windows were audited to the end, so a run whose
audit failed leaves its window to the next one. This module imports nothing
of the sweep at module level: the sweep hands the step its own repair call,
because `python -m collector.sweep` is `__main__` and a second import of it
here would be a second copy of every counter it keeps.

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
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import duckdb
import requests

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

#: The step's ledger: one record per run of `run_step`, appended. Relative,
#: like `qa.STATE`: each tree keeps its own.
LEDGER = "data/settled_audit.jsonl"
#: Seconds the step's window reaches back past the start of the last audited
#: run. A market is judged against its series' newest sweep less
#: `SETTLE_MARGIN_S`, so the floor must sit below the first series that run
#: swept by at least that; an hour also covers the enumeration before it.
STEP_MARGIN_S = 3600
#: Window of a step with no audited run behind it (the first, or a ledger
#: that was lost): two days, the sweep's own `--days`.
STEP_FIRST_WINDOW_H = 48.0
#: The widest window a step walks (~4.4 requests an hour of window at one a
#: second: a week is ~13 min). A floor older than this is clipped and the
#: block says so -- the hours before it are a by-hand `--hours N --commit`.
STEP_MAX_WINDOW_H = 168.0
#: Repair ranges a step attempts (~8.6 s each, measured 12-05 on 501 ranges:
#: 2.4 h). The remainder leaves the step `incomplete`, so the next window
#: reaches back over it; a repaired market has a row and is not flagged twice.
STEP_MAX_RANGES = 1000
#: Consecutive repair ranges that may raise before the step stops asking.
STEP_ABORT_CONSEC_FAILS = 3
#: What a step may raise at and survive: the venue (`requests` errors are
#: `OSError`s, as is the disk floor's refusal), a listing that would not
#: drain, the archive.
STEP_ERRORS = (RuntimeError, duckdb.Error, OSError)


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


def fetch_markets(sess: requests.Session, params: dict[str, Any]) -> dict:
    """One `/markets` page: the walk's only call to the venue, as a name of
    its own so the suite can refuse it (`tests/conftest.py`)."""
    return kalshi._get_with_429_retry(
        sess, f"{kalshi.BASE}/markets", params, transport_budget=kalshi._TransportBudget()
    ).json()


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
    fetch = fetch or (lambda params: fetch_markets(sess, params))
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
    `markets` row. A market with neither row is missed when

    - its series HAS a watermark and it closes at or below it. Whenever it
      settled: every later sweep asks from the watermark up, so a settled
      market under it is asked for by nobody from this moment on. (Until
      2026-12-05 21:4xZ one that settled after the series' newest sweep was
      filed `settled_after_sweep` and left to the next day's audit -- a day
      late always, and never when that series errored or was skipped on the
      next run, because the audit then measured against the stale sweep
      again and the day after's window no longer reached it.)
    - its series has NO watermark and it was settled `margin_s` before the
      series' newest sweep: that sweep asked from its `--days` floor and
      would have taken the market had it been above it. One that settled
      later is `settled_after_sweep`: the next sweep's floor may reach it.

    Sound only while no sweep of the series is between its listing and its
    final burst -- which is why the step runs after the loop and the by-hand
    tool stays off the sweeps' hours."""
    counts = dict.fromkeys(
        ("outside_universe", "swept", "settled_after_sweep", "above_watermark", "tape_owed"), 0
    )
    missed: list[Missed] = []
    for ticker, m in listing.items():
        series = series_of(ticker)
        looked = last_sweep.get(series)
        wm = watermarks.get(series)
        if looked is None:
            counts["outside_universe"] += 1
        elif ticker in swept:
            counts["swept"] += 1
        elif wm is not None and m.close_ts is not None and m.close_ts > wm:
            # The series' next sweep resumes from its watermark and takes it
            # (tomorrow's, or a truncated or errored series' own resume).
            counts["above_watermark"] += 1
        elif wm is None and (m.settled_ts is None or m.settled_ts > looked - margin_s):
            counts["settled_after_sweep"] += 1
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


def read_tables(conn, tickers: list[str], since: datetime) -> tuple[dict, dict, set, set]:
    """`(last_sweep, watermarks, swept, listed)` for `find_missed`, on a
    connection the caller holds. `since` bounds the sweep_log read: a series
    with no completed sweep after it is outside the audit. A repair pass is
    not a sweep: it looked at one close time, not at the series."""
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
        "CREATE OR REPLACE TEMP TABLE audit_tickers AS SELECT unnest(?::VARCHAR[]) AS market_id",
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


def read_archive(db: str, tickers: list[str], since: datetime) -> tuple[dict, dict, set, set]:
    """`read_tables` in one short read-only hold: the by-hand tool's read.
    The sweep's step reads under `data/writer.lock` instead (it is in the
    writer club, and a queue waits exactly as long as the holder holds)."""
    with held_open(db, read_only=True) as st:
        return read_tables(st.conn, tickers, since)


def _z(ts: int | None) -> str:
    return "?" if ts is None else datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Audit(NamedTuple):
    missed: list[Missed]
    #: `find_missed`'s classes plus `excluded` (a family the sweep excludes
    #: by prefix): with `len(missed)` they PARTITION `listed`.
    counts: dict[str, int]
    watermarks: dict[str, int]
    listed: int
    requests: int
    held_s: float


def audit_window(
    db: str,
    lo: int,
    hi: int,
    sess: requests.Session,
    *,
    excluded: tuple[str, ...],
    read: Callable | None = None,
    tag: str = "[settled-audit]",
) -> Audit:
    """Walk what settled in `[lo, hi)` and sort it against the archive, a day
    at a time: ~100k markets is the unit the walk, the hold on the
    collector's file and this process's memory were measured at."""
    read = read or read_archive
    missed: list[Missed] = []
    counts: dict[str, int] = defaultdict(int)
    wms: dict[str, int] = {}
    n_listed = n_req = 0
    held_s = 0.0
    for c_lo in range(lo, hi, CHUNK_S):
        c_hi = min(c_lo + CHUNK_S, hi)
        t0 = time.monotonic()
        listing, n = walk_settled(c_lo, c_hi, sess)
        n_req += n
        n_listed += len(listing)
        mine = [t for t in listing if not series_of(t).startswith(excluded)]
        counts["excluded"] += len(listing) - len(mine)
        # A series' sweep counts from the day before the chunk on.
        since = datetime.fromtimestamp(c_lo - 86400, tz=UTC)
        t1 = time.monotonic()
        last, wms, swept, listed = read(db, mine, since)
        held = time.monotonic() - t1
        held_s += held
        found, c = find_missed({t: listing[t] for t in mine}, last, wms, swept, listed)
        missed.extend(found)
        for k, v in c.items():
            counts[k] += v
        print(
            f"{tag} {len(listing)} market(s) settled {_z(c_lo)} .. {_z(c_hi)}:"
            f" {n} request(s), {t1 - t0:.0f} s; archive held {held:.2f} s;"
            f" {len(found)} never listed",
            flush=True,
        )
    return Audit(missed, dict(counts), wms, n_listed, n_req, held_s)


def read_ledger(path: str | Path) -> list[dict]:
    """The step's records, oldest first. A missing file or a torn line is no
    record: the floor then falls back to an older one, the wider window."""
    out: list[dict] = []
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def step_floor(
    records: list[dict],
    now: int,
    *,
    margin_s: int = STEP_MARGIN_S,
    first_h: float = STEP_FIRST_WINDOW_H,
    max_h: float = STEP_MAX_WINDOW_H,
) -> tuple[int, bool]:
    """`(lo, clipped)`: where this step's window starts. The start of the
    newest run whose audit COMPLETED, less the margin -- not that audit's own
    end: a market that settled after that run reached its series was
    `settled_after_sweep` then, and only this window can judge it. No such
    record: `first_h` back. `clipped` when the floor was older than `max_h`."""
    starts = [
        r["run_start"]
        for r in records
        if r.get("complete") is True and isinstance(r.get("run_start"), int | float)
    ]
    lo = int(max(starts)) - margin_s if starts else now - int(first_h * 3600)
    oldest = now - int(max_h * 3600)
    return (oldest, True) if lo < oldest else (lo, False)


def run_step(
    db: str,
    sess: requests.Session,
    run_start: int,
    *,
    repair: Callable[[str, datetime], tuple],
    excluded: tuple[str, ...],
    read: Callable | None = None,
    ledger: str | Path | None = None,
    now: int | None = None,
    tag: str = "[sweep] settled audit:",
) -> dict:
    """The audit as a step of the daily sweep: walk, repair, read back.

    `repair(series, at)` is the sweep's own below-watermark repair for one
    close time and returns `sweep_series`'s tuple. `run_start` is the epoch
    the calling run started at: the NEXT step's floor. Never raises for the
    venue, the archive or the disk -- the per-series work is done and
    persisted when this runs -- and says which it was in `status`:

    `clean` nothing missed; `repaired` every missed market has a row now;
    `unrepaired` every range was asked and some market still has none, or
    some carried no close time to ask by (`no_close`);
    `incomplete` a range raised or the range budget ran out; `error` the
    walk or the read raised and nothing was judged. Only the first three
    are a COMPLETED audit: after the other two the next step's window still
    starts where this one's did.
    """
    read = read or read_archive
    now = int(time.time()) if now is None else now
    ledger = LEDGER if ledger is None else ledger
    t0 = time.monotonic()
    lo, clipped = step_floor(read_ledger(ledger), now)
    blk: dict[str, Any] = {
        "status": "error",
        "window_h": round((now - lo) / 3600, 1),
        "clipped": clipped,
        "listed": 0,
        "requests": 0,
        "archive_held_s": 0.0,
        "missed": 0,
        "missed_traded": 0,
        "missed_series": 0,
        "no_close": 0,
        "ranges": 0,
        "repaired_ranges": 0,
        "failed_ranges": 0,
        "repaired_markets": 0,
        "repaired_candles": 0,
        "unrepaired": 0,
        "unrepaired_eg": [],
        "error": None,
    }
    try:
        got = audit_window(db, lo, now, sess, excluded=excluded, read=read, tag=tag)
        blk.update(got.counts)
        blk.update(listed=got.listed, requests=got.requests)
        # Asked whatever their close time: they are on a listing the venue
        # served by settlement time this minute, and the purge horizon
        # counts from close (12-03's batch settled 1,414 markets that had
        # closed 70-124 days earlier; the venue still lists them by close).
        askable = [m for m in got.missed if m.close_ts is not None]
        ranges = [(s, c) for s, closes in repair_ranges(askable).items() for c in closes]
        blk.update(
            missed=len(got.missed),
            missed_traded=sum(1 for m in got.missed if m.volume > 0),
            missed_series=len({m.series for m in got.missed}),
            no_close=len(got.missed) - len(askable),
            ranges=len(ranges),
        )
        consec = 0
        for series, close in ranges[:STEP_MAX_RANGES]:
            try:
                n_m, n_c, _ = repair(series, datetime.fromtimestamp(close, tz=UTC))
            except STEP_ERRORS as e:
                blk["failed_ranges"] += 1
                blk["error"] = f"{type(e).__name__}: {str(e)[:160]}"
                consec += 1
                print(
                    f"{tag} repair of {series} at {_z(close)} FAILED ({blk['error']})", flush=True
                )
                if consec >= STEP_ABORT_CONSEC_FAILS:
                    break
                continue
            consec = 0
            blk["repaired_ranges"] += 1
            blk["repaired_markets"] += n_m
            blk["repaired_candles"] += n_c
            print(
                f"{tag} repaired {series} at {_z(close)}: {n_m} market(s), {n_c} candle(s)",
                flush=True,
            )
        held = got.held_s
        if askable:
            # Read back: the repair is the sweep's listing by CLOSE time, and
            # a market it did not return is still a hole whatever it counted.
            t1 = time.monotonic()
            _, _, swept, listed = read(
                db, [m.ticker for m in askable], datetime.fromtimestamp(lo - 86400, tz=UTC)
            )
            held += time.monotonic() - t1
            left = [m.ticker for m in askable if m.ticker not in swept and m.ticker not in listed]
            blk.update(unrepaired=len(left), unrepaired_eg=left[:3])
        blk["archive_held_s"] = round(held, 2)
        if blk["repaired_ranges"] < blk["ranges"]:
            blk["status"] = "incomplete"
        elif blk["unrepaired"] or blk["no_close"]:
            blk["status"] = "unrepaired"
        else:
            blk["status"] = "repaired" if got.missed else "clean"
    except STEP_ERRORS as e:
        blk["status"] = "error"
        blk["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        print(f"{tag} FAILED ({blk['error']}); the next run's window starts where this did")
    blk["wall_s"] = round(time.monotonic() - t0, 1)
    complete = blk["status"] in ("clean", "repaired", "unrepaired")
    rec = {"ts": now, "run_start": int(run_start), "lo": lo, "hi": now, "complete": complete, **blk}
    try:
        Path(ledger).parent.mkdir(parents=True, exist_ok=True)
        with open(ledger, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        # Unrecorded is the safe side: the next floor is an older record's.
        blk["ledger_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return blk


def main() -> None:
    # Here, never at module level: see THE STEP in the docstring.
    from collector import sweep

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--hours", type=float, default=30.0, help="settlement window, back from now")
    ap.add_argument("--commit", action="store_true", help="run the sweep's repair for each hole")
    args = ap.parse_args()
    now = int(time.time())
    lo = now - int(args.hours * 3600)
    sess = requests.Session()
    got = audit_window(args.db, lo, now, sess, excluded=sweep.EXCLUDED_SERIES_PREFIXES)
    missed, wms = got.missed, got.watermarks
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
                # Unclamped: see `run_step`.
                n_m, n_c, _ = sweep.sweep_series(
                    args.db,
                    series,
                    2,
                    sess,
                    None,
                    refetch_from=at,
                    refetch_to=at,
                    purge_clamp=False,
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
        "listed": got.listed,
        "archive_held_s": round(got.held_s, 2),
        "requests": got.requests,
        "missed": len(missed),
        "missed_traded": sum(1 for m in missed if m.volume > 0),
        "missed_series": len(by_series),
        **got.counts,
        "committed": bool(args.commit),
        "repaired": repaired,
    }
    print(f"[settled-audit] done: {json.dumps(done)}", flush=True)


if __name__ == "__main__":
    main()
