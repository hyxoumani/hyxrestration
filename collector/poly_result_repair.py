"""One-shot: re-derive archived Polymarket settlements from the venue.

Until 2026-11-27 a closed Gamma row's `result` was `prices[0] > 0.5`
(mistakes #253): a market the venue resolved 50/50 was archived `no`, and
so was a closed row whose prices had not gone terminal yet. Each sweep on
`gamma_result` rewrites the closed markets it still enumerates (end date
in the last 7 days); every older row keeps the old derivation's answer and
no sweep reads it again. This re-reads them.

WHAT IT DOES. Takes every polymarket market archived `yes` or `no`, asks
Gamma for the rows by condition id (`/markets?condition_ids=..&closed=true`,
measured 2026-11-29: 100 ids answer in 0.18 s, 120 are a 414 on the URL's
length, and without `closed=true` a closed market is not served at all),
runs each through the sweep's own `gamma_result`, and where the venue's
answer differs writes the venue's: `void`, the other side, or '' for a
closed row the venue has not decided. A market Gamma does not serve is
LEFT as archived and counted -- never guessed at.

All HTTP happens with no lock held; the write is one `writer_burst`, and
it changes a row only while the row still carries the result this run
read, so a sweep that rewrote it in between wins.

Run (writes nothing to the archive without --commit). `--out` keeps the
whole change list, which is also the record that undoes it; `--apply`
commits a kept list without asking the venue again:
    python -m collector.poly_result_repair --limit 1500
    python -m collector.poly_result_repair --out data/runs/poly_result_repair.csv
    python -m collector.poly_result_repair --apply data/runs/poly_result_repair.csv --commit
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import requests

from collector.sweep import writer_burst
from collector.venues.polymarket import GAMMA, gamma_result
from hyxlab.store import attach_wait_block, attach_wait_line, held_open, reset_attach_waits

#: Ids per request. 100 answered and 120 was `414 URI Too Long` (each id is
#: 66 characters plus its parameter name), so 75 leaves a quarter of the
#: measured room.
BATCH = 75
#: Seconds between requests: ~2,600 batches for the whole archive is ~25 min.
PACE_S = 0.5
RETRIES = 4

Fetch = Callable[[list[str]], list[dict[str, Any]]]


def archived_results(store, limit: int | None = None) -> dict[str, str]:
    """market_id -> archived result for every polymarket row filed `yes` or
    `no`. `limit` takes a stable pseudo-random sample (a rehearsal), not the
    first N by id."""
    sql = (
        "SELECT market_id, result FROM markets "
        "WHERE venue = 'polymarket' AND result IN ('yes', 'no') ORDER BY hash(market_id)"
    )
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return dict(store.conn.execute(sql).fetchall())


def http_fetch(session: requests.Session, pace_s: float = PACE_S) -> Fetch:
    """One batch from Gamma, retried with a doubling wait; raises when the
    last attempt fails, so a run never writes from a read it did not get."""

    def fetch(ids: list[str]) -> list[dict[str, Any]]:
        wait = 2.0
        for attempt in range(RETRIES):
            try:
                resp = session.get(
                    f"{GAMMA}/markets",
                    params={"condition_ids": ids, "closed": "true", "limit": 500},
                    timeout=30,
                )
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, list):
                    raise ValueError(f"non-list body: {str(body)[:120]!r}")
                time.sleep(pace_s)
                return body
            except (requests.RequestException, ValueError) as exc:
                if attempt == RETRIES - 1:
                    raise
                print(f"[repair] retry in {wait:.0f}s: {type(exc).__name__}: {exc}"[:240])
                time.sleep(wait)
                wait *= 2
        raise AssertionError("unreachable")

    return fetch


def venue_results(
    ids: Iterable[str], fetch: Fetch, batch: int = BATCH, progress: int = 200
) -> dict[str, str]:
    """market_id -> `gamma_result` of the venue's row, for the ids Gamma
    served. An id asked for and not returned is absent, not ''."""
    ids = list(ids)
    asked = set(ids)
    out: dict[str, str] = {}
    for n, i in enumerate(range(0, len(ids), batch), 1):
        for row in fetch(ids[i : i + batch]):
            cid = row.get("conditionId", "")
            if cid in asked:
                out[cid] = gamma_result(row)
        if progress and n % progress == 0:
            print(f"[repair] {min(i + batch, len(ids))}/{len(ids)} ids read", flush=True)
    return out


def changes(archived: dict[str, str], venue: dict[str, str]) -> list[tuple[str, str, str]]:
    """(market_id, archived, venue's) where they differ, sorted."""
    return sorted(
        (m, old, venue[m]) for m, old in archived.items() if m in venue and venue[m] != old
    )


def write_changes(path: str, rows: list[tuple[str, str, str]]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(("market_id", "archived", "venue"))
        w.writerows(rows)


def read_changes(path: str) -> list[tuple[str, str, str]]:
    """A kept change list. Refuses a file whose header or values are not
    what `write_changes` writes, rather than applying its rows."""
    with open(path, newline="") as f:
        header, *rows = list(csv.reader(f))
    if tuple(header) != ("market_id", "archived", "venue"):
        raise ValueError(f"not a change list: header {header!r}")
    out = [(m, old, new) for m, old, new in rows]
    bad = [r for r in out if r[1] not in ("yes", "no") or r[2] not in ("yes", "no", "void", "")]
    if bad:
        raise ValueError(f"not a change list: {bad[0]!r}")
    return out


def _report(rows: list[tuple[str, str, str]]) -> None:
    kinds = Counter(f"{old}->{new or 'undecided'}" for _, old, new in rows)
    print(f"[repair] {len(rows)} differ: {dict(sorted(kinds.items()))}")
    for kind in sorted(kinds):
        some = [m[:16] for m, old, new in rows if f"{old}->{new or 'undecided'}" == kind][:4]
        print(f"[repair]   {kind}: {', '.join(some)}{' ...' if kinds[kind] > 4 else ''}")


def _attach_line(db: str) -> str:
    return attach_wait_line(attach_wait_block(db=Path(db).name), prefix="[repair]")


def main(argv: list[str] | None = None, fetch: Fetch | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="data/hyxlab.duckdb")
    ap.add_argument("--limit", type=int, default=None, help="rehearse on a sample of N rows")
    ap.add_argument("--out", help="keep the change list (CSV) here")
    ap.add_argument("--apply", help="commit this kept change list; no venue read")
    ap.add_argument("--commit", action="store_true", help="write (default: report only)")
    args = ap.parse_args(argv)
    reset_attach_waits()

    if args.apply:
        rows = read_changes(args.apply)
        print(f"[repair] change list {args.apply}: no request to the venue")
    else:
        # `held_open`: the 5-minute collector's file, measured (#91, #96).
        with held_open(args.db, read_only=True) as store:
            archived = archived_results(store, args.limit)
        filed = dict(sorted(Counter(archived.values()).items()))
        print(f"[repair] {len(archived)} polymarket row(s) archived yes/no: {filed}")
        venue = venue_results(archived, fetch or http_fetch(requests.Session()))
        rows = changes(archived, venue)
        print(
            f"[repair] venue served {len(venue)} of {len(archived)}; "
            f"{len(archived) - len(venue)} not served (left as archived)"
        )
    _report(rows)
    if args.out:
        write_changes(args.out, rows)
        print(f"[repair] change list written to {args.out}")
    if not args.commit:
        print("[repair] dry run -- pass --commit to write")
        print(_attach_line(args.db))
        return 0
    if rows:
        with writer_burst(args.db) as store:
            n = store.poly_rewrite_results(rows)
        print(f"[repair] rewrote result on {n} of {len(rows)} row(s)")
    print(_attach_line(args.db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
