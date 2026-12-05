"""By hand: fetch the rest of a Polymarket market's trade tape past the tail's
3,000-print cap (mistakes #279).

Until Data API v2 the venue served a market's newest 3,000 prints and no
more, and `trades_tail` still stops there: a market that printed more than
that between two fetches holds a SAMPLE of its tape. On 2026-12-05 the
archive had 6,584 Polymarket markets at 3,000+ prints, 4,294 of them at
EXACTLY 3,000 -- one capped fetch, never added to, 4,293 of those resolved,
so no sweep reads them again. The venue now pages the whole tape. This walks
it for a chosen population and inserts what the archive lacks.

WHAT IT DOES. Picks the markets whose archived print count is inside
`--min-prints..--max-prints` (default: exactly the cap), read from the newest
BACKUP SLOT when `HYXLAB_BACKUP_DIR` is set -- the count is a GROUP BY over
every Polymarket print and the live file is the 5-minute collector's. Each
market's tape is then walked newest-first from the top with no cutoff
(`polytail.trades_since`, 1,000 prints a page, `--max-pages` at most), with
nothing held; the rows go through `Store.insert_trades`, which dedupes on the
print's id scoped to the market, so the archived 3,000 are skipped and a
re-run adds nothing. v1-era ids match today's feed (measured 12-05 on four
markets, 14,453 of 14,453 archived ids in the venue's set).

WHAT IT KEEPS. Every walked market gets a line in the ledger
(`data/poly_tape_backfill.jsonl`): how the walk ended, pages, prints served,
prints inserted. A re-run skips a market whose walk reached the END of its
tape, and one cut by the page bound unless `--max-pages` is now higher. A
walk the venue stopped (the 429/408/500 class) keeps the prints it got and
is walked again next run. Ledger lines are written only after the burst
that landed the rows, so a kill between the two re-walks and never skips.

WHAT STOPS IT. Free space under `--min-free-gb` (default 20; the backfill
is the disk-gated item, and under the archives' own 1 GiB floor the burst
refuses anyway): it lands what it holds and exits 75. Three markets in a row
that the venue stopped or the transport failed: the same. A second copy is
refused at `data/poly_tape_backfill.instance.lock`. Run it outside the poly
sweep's hours (04:15Z to ~09Z) -- both draw the one Data API and queue on
`data/writer.lock`.

Run (asks the venue nothing and writes nothing without --commit):
    HYXLAB_BACKUP_DIR=/home/devs/hyx-backups python -m collector.poly_tape_backfill
    ... python -m collector.poly_tape_backfill --limit 20 --commit
    systemd-run --user --unit=hyxlab-tapefill -p MemoryMax=4G \\
        -p WorkingDirectory=$PWD -E HYXLAB_BACKUP_DIR=/home/devs/hyx-backups \\
        .venv/bin/python -u -m collector.poly_tape_backfill --commit
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import requests

from collector.sweep import writer_burst
from collector.venues import polymarket as poly
from collector.venues import polymarket_tail as polytail
from hyxlab import diskfloor
from hyxlab.backupslot import covering_slot
from hyxlab.lockid import instance_lock_or_reason
from hyxlab.store import attach_wait_block, attach_wait_line, held_open, reset_attach_waits

#: `trades_tail`'s bound: the archived count a capped market shows.
TAIL_CAP = 3000
#: Pages (1,000 prints each) one market's walk may take. Of 24 tapes probed
#: on 12-05, 21 ended inside 50 pages and 3 were still paging there.
MAX_PAGES = 50
#: Seconds between requests, the poly sweep's own pacing.
PACE_S = 0.25
#: Markets (or rows) walked before one writer burst lands them.
FLUSH_MARKETS = 20
FLUSH_ROWS = 150_000
#: Free bytes under which the run lands what it holds and stops.
MIN_FREE_GB = 20.0
#: Stopped or failed markets in a row that end the run.
MAX_CONSEC_BAD = 3
#: Seconds to wait after a stopped or failed walk before the next market.
BAD_BACKOFF_S = 30.0
LEDGER = "data/poly_tape_backfill.jsonl"
EXIT_TEMPFAIL = 75

#: `(market) -> (store rows, how, requests, foreign rows dropped)`.
Walk = Callable[[str], tuple[list[tuple], str, int, int]]


def capped_markets(conn, lo: int, hi: int, limit: int | None = None) -> list[tuple[str, int]]:
    """`(market_id, archived prints)` for every Polymarket market holding
    between `lo` and `hi` prints, in id order so a resumed run meets them in
    the same sequence."""
    sql = (
        "SELECT market_id, count(*) AS n FROM trades WHERE venue = 'polymarket'"
        " GROUP BY 1 HAVING n BETWEEN ? AND ? ORDER BY 1"
    )
    params: list = [lo, hi]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [(r[0], r[1]) for r in conn.execute(sql, params).fetchall()]


def read_ledger(path: str | Path) -> dict[str, dict]:
    """market -> its NEWEST ledger record. A line that does not parse is a
    refusal for the whole run: skipping it would re-walk or, worse, a later
    reader would take the file's count as the run's."""
    out: dict[str, dict] = {}
    p = Path(path)
    if not p.exists():
        return out
    for n, line in enumerate(p.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            out[rec["market_id"]] = rec
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path}:{n}: unreadable ledger line ({exc})") from exc
    return out


def settled(rec: dict | None, max_pages: int) -> bool:
    """Whether a ledgered walk answers for the market at this page bound:
    it reached the end of the tape, or it was cut by a bound at least as
    deep as the one asked for now."""
    if rec is None:
        return False
    if rec.get("how") == "end":
        return True
    return rec.get("how") == "deep" and int(rec.get("max_pages") or 0) >= max_pages


class PacedSession:
    """A `requests.Session` whose `get` leaves `pace_s` between requests:
    `trades_since` pages back to back, which is one page for the sweep's
    daily walk and tens of them here."""

    def __init__(self, session=None, pace_s: float = PACE_S, sleep=time.sleep) -> None:
        self._session = session or requests.Session()
        self._pace_s = pace_s
        self._sleep = sleep
        self._last: float | None = None

    def get(self, *args, **kwargs):
        now = time.monotonic()
        if self._last is not None and now - self._last < self._pace_s:
            self._sleep(self._pace_s - (now - self._last))
        try:
            return self._session.get(*args, **kwargs)
        finally:
            self._last = time.monotonic()


def http_walk(session, max_pages: int) -> Walk:
    def walk(cond: str) -> tuple[list[tuple], str, int, int]:
        raw, how, n_req = polytail.trades_since([cond], 0, session=session, max_pages=max_pages)
        mine = [t for t in raw if t.get("condition_id") == cond]
        return [poly.poly_trade_row(t) for t in mine], how, n_req, len(raw) - len(mine)

    return walk


def _flush(db: str, held: list[dict], ledger: str | Path) -> int:
    """Land the held markets in one writer burst, then ledger them. The
    insert is per market so each record carries what THAT tape lacked."""
    if not held:
        return 0
    with writer_burst(db) as store:
        for h in held:
            h["rec"]["inserted"] = store.insert_trades(h["rows"])
    with open(ledger, "a") as f:
        for h in held:
            f.write(json.dumps(h["rec"], sort_keys=True) + "\n")
    n = sum(h["rec"]["inserted"] for h in held)
    held.clear()
    return n


def run(
    db: str,
    markets: list[tuple[str, int]],
    walk: Walk,
    *,
    ledger: str | Path | None = None,
    max_pages: int = MAX_PAGES,
    min_free_b: int = int(MIN_FREE_GB * 1024**3),
    sleep=time.sleep,
) -> tuple[int, dict]:
    """Walk `markets` and land their tapes: `(exit code, totals)`.

    `ledger` resolves at CALL time: a default argument would bind the module
    constant at definition and ignore a test's redirect of it."""
    ledger = ledger or LEDGER
    t0 = time.monotonic()
    totals: dict = {
        "markets": 0,
        "by_how": Counter(),
        "requests": 0,
        "venue_prints": 0,
        "foreign_rows": 0,
        "inserted": 0,
        "stop": "",
    }
    held: list[dict] = []
    bad = 0
    code = 0
    try:
        for cond, archived in markets:
            free = diskfloor.fs_free_b(db)
            if free < min_free_b:
                totals["stop"] = (
                    f"free space {free / 1024**3:.1f} GB under {min_free_b / 1024**3:.1f}"
                )
                code = EXIT_TEMPFAIL
                break
            try:
                rows, how, n_req, foreign = walk(cond)
            except (requests.RequestException, ValueError) as exc:
                rows, how, n_req, foreign = [], "error", 0, 0
                print(
                    f"[tapefill] {cond[:16]} walk failed: {type(exc).__name__}: {exc}", flush=True
                )
            totals["markets"] += 1
            totals["by_how"][how] += 1
            totals["requests"] += n_req
            totals["venue_prints"] += len(rows)
            totals["foreign_rows"] += foreign
            held.append(
                {
                    "rows": rows,
                    "rec": {
                        "market_id": cond,
                        "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "how": how,
                        "requests": n_req,
                        "max_pages": max_pages,
                        "archived_before": archived,
                        "venue_prints": len(rows),
                    },
                }
            )
            if how in ("end", "deep"):
                bad = 0
            else:
                bad += 1
                if bad >= MAX_CONSEC_BAD:
                    totals["stop"] = f"{bad} markets in a row stopped or failed (last: {how})"
                    code = EXIT_TEMPFAIL
                    break
                sleep(BAD_BACKOFF_S)
            if len(held) >= FLUSH_MARKETS or sum(len(h["rows"]) for h in held) >= FLUSH_ROWS:
                totals["inserted"] += _flush(db, held, ledger)
                print(
                    f"[tapefill] {totals['markets']}/{len(markets)} | {totals['requests']} requests,"
                    f" {totals['venue_prints']} prints served, {totals['inserted']} inserted",
                    flush=True,
                )
        totals["inserted"] += _flush(db, held, ledger)
    except diskfloor.DiskFloorRefused as exc:
        totals["stop"] = f"{exc}; {len(held)} walked market(s) not landed"
        code = EXIT_TEMPFAIL
    totals["by_how"] = dict(sorted(totals["by_how"].items()))
    totals["elapsed_min"] = round((time.monotonic() - t0) / 60, 1)
    return code, totals


def _select_db(db: str, select_db: str | None) -> str:
    if select_db:
        return select_db
    slot = covering_slot(db, datetime(2000, 1, 1))
    return str(slot.path) if slot is not None else db


def main(argv: list[str] | None = None, walk: Walk | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--select-db", help="where the population is counted (default: newest slot)")
    ap.add_argument("--min-prints", type=int, default=TAIL_CAP)
    ap.add_argument("--max-prints", type=int, default=TAIL_CAP)
    ap.add_argument("--limit", type=int, default=None, help="the first N markets of the population")
    ap.add_argument("--max-pages", type=int, default=MAX_PAGES)
    ap.add_argument("--min-free-gb", type=float, default=MIN_FREE_GB)
    ap.add_argument("--ledger", default=LEDGER)
    ap.add_argument("--commit", action="store_true", help="walk and write (default: plan only)")
    args = ap.parse_args(argv)
    reset_attach_waits()

    source = _select_db(args.db, args.select_db)
    # `held_open`: measured whichever file it is (#91, #96).
    with held_open(source, read_only=True) as store:
        population = capped_markets(store.conn, args.min_prints, args.max_prints, args.limit)
    done = read_ledger(args.ledger)
    todo = [(m, n) for m, n in population if not settled(done.get(m), args.max_pages)]
    print(
        f"[tapefill] population from {source}: {len(population)} market(s) holding"
        f" {args.min_prints}..{args.max_prints} prints; {len(population) - len(todo)} settled"
        f" in {args.ledger}, {len(todo)} to walk (at most {args.max_pages} pages each)"
    )
    if not args.commit:
        print("[tapefill] plan only -- pass --commit to walk and write")
        print(attach_wait_line(attach_wait_block(db=Path(source).name), prefix="[tapefill]"))
        return 0
    # Single-INSTANCE guard: hours of paced walks over one worklist. Two
    # copies fetch the same tapes twice at twice the rate.
    lock, why = instance_lock_or_reason("poly_tape_backfill")
    if lock is None:
        print(f"[tapefill] {why}; aborting", flush=True)
        return 75  # EX_TEMPFAIL -- the ledger resumes the run
    code, totals = run(
        args.db,
        todo,
        walk or http_walk(PacedSession(), args.max_pages),
        ledger=args.ledger,
        max_pages=args.max_pages,
        min_free_b=int(args.min_free_gb * 1024**3),
    )
    if totals["stop"]:
        print(f"[tapefill] STOPPED: {totals['stop']}")
    print(f"[tapefill] done: {json.dumps(totals, sort_keys=True)}")
    print(attach_wait_line(attach_wait_block(db=Path(args.db).name), prefix="[tapefill]"))
    return code


if __name__ == "__main__":
    sys.exit(main())
