"""Split, roll and unsplit the stream archive's three big tables.

    python -m collector.streamsplit --status
    python -m collector.streamsplit --split
    python -m collector.streamsplit --roll
    python -m collector.streamsplit --unsplit

`docs/plans/stream-head-split/proposal.md`. Every flush's checkpoint
rewrites the row-group metadata of each table it touched, so a 117k-row
flush into a 19.6B-row `book_events` writes ~137 MB and holds the file
~1.9 s. Split, each big name `T` is a view over

    T_base        the table as it was, renamed; never written again
    T_w<YYYYMMDD> a former head, named by the UTC day it was sealed
    T_head        the only table a flush inserts into

and the flush rewrites the head's metadata only (measured 2026-12-03 with
the real flush on a reflink copy: 41-44 MB and 1.14-1.20 s against 134-191
MB and 1.76-2.39 s).

NO ROW IS COPIED by `--split` or `--roll`: each is renames plus a view, in
one transaction, one write attach of about a second. `--unsplit` is the
inverse and the only action that moves rows: the later tables go back into
the base in bounded transactions, each one moving a chunk AND deleting it
from where it was, so the name shows every row exactly once at every commit.

EVERY WRITE ACTION TAKES THE FILE'S OWNER LOCK and exits 75 when the stream
daemon holds it: this tool runs with the daemon STOPPED. The store's writer
would in fact keep flushing across a split made between two of its flushes
(it asks the catalog for its insert target on every load; measured on a
copy), but DuckDB's file lock excludes nothing between a daemon's write
bursts and this repo does not let a second process write a daemon-owned
file in those gaps (EXP-1372, `tests/test_owned_db_discipline.py`). The
consequence is written down rather than worked around: BY THIS TOOL a split
or a roll costs one stop/start of the daemon. So the owner does both itself
(`StreamStore._maintain_layout`, inside the attach a flush already holds):
the weekly roll with nobody asking, and the first split when asked --

    python -m collector.streamsplit --request-split

writes `<archive>.split-request`, which the daemon's next flush reads and
consumes; its journal says `archive layout: split on request ...`. The DDL
itself (`layout_split`, `layout_roll`) lives in `hyxlab.streamstore` for
that reason and is imported here.

`--split` also refuses unless the tree the stream unit will START from has
the layout-aware writer (`streamstore.insert_target`): an older writer's
`INSERT INTO book_events` raises on a view and its buffer dies at the
cgroup cap.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyxlab.diskfloor import refuse_below_floor
from hyxlab.lockid import db_owner_lock_or_reason
from hyxlab.store import held_attach
from hyxlab.streamstore import (
    HEAD_ROLL_AGE_S,
    SPLIT_REQUEST_SUFFIX,
    SPLIT_TABLES,
    SplitRefused,
    table_parts,
)
from hyxlab.streamstore import layout_roll as roll
from hyxlab.streamstore import layout_split as split

STREAM_DB = "data/hyxstream.duckdb"
STREAM_UNIT = "hyxlab-stream.service"

#: `--unsplit` moves the later tables back in transactions of this many
#: hours of `recv_ts`. A 55M-row `INSERT ... SELECT` (about three hours of
#: a 2026-12 day) ran in 26-29 s at 3.8 GB peak RSS in a 6G unit; a
#: 1.03B-row transaction died at a 3 GB pool (both measured 2026-12-02/03).
UNSPLIT_CHUNK_H = 3.0

#: ...and finishes -- the last rows, the drops and the rename back, in ONE
#: transaction -- once no more than this many rows are left outside the
#: base. The daemon keeps flushing into the head between this tool's
#: attaches, so "left" never reaches zero by waiting; a flush is ~117k rows.
UNSPLIT_FINAL_ROWS = 5_000_000


def status(conn) -> dict[str, dict[str, int]]:
    """Rows per part, per big table. The counts are per TABLE (folded from
    statistics), never through a view."""
    return {
        t: {
            p: conn.execute(f"SELECT count(*) FROM {p}").fetchone()[0] for p in table_parts(conn, t)
        }
        for t in SPLIT_TABLES
    }


def unsplit_step(conn, table: str, *, chunk_h: float, final_rows: int) -> tuple[bool, int]:
    """One transaction's worth of `--unsplit` for one table, in the caller's
    transaction. Returns (finished, rows moved).

    Either the whole remainder is small enough to finish -- move it, drop
    the view and the emptied tables, rename the base back -- or one chunk of
    the OLDEST later table moves: inserted into the base and deleted from
    its table together, so a reader of the name sees each row once whether
    it attaches before this commit or after."""
    parts = table_parts(conn, table)
    if parts == [table]:
        return True, 0
    base, later = parts[0], parts[1:]
    if base != f"{table}_base":
        raise SplitRefused(f"{table} has no base (parts: {parts})")
    left = {p: conn.execute(f"SELECT count(*) FROM {p}").fetchone()[0] for p in later}
    if sum(left.values()) <= final_rows:
        moved = 0
        for p in later:  # oldest first: the base stays in written order
            if left[p]:
                conn.execute(f"INSERT INTO {base} SELECT * FROM {p}")
                moved += left[p]
        conn.execute(f"DROP VIEW {table}")
        for p in later:
            conn.execute(f"DROP TABLE {p}")
        conn.execute(f"ALTER TABLE {base} RENAME TO {table}")
        return True, moved
    part = next(p for p in later if left[p])
    lo = conn.execute(f"SELECT min(recv_ts) FROM {part}").fetchone()[0]
    hi = lo + timedelta(hours=chunk_h)
    moved = conn.execute(f"SELECT count(*) FROM {part} WHERE recv_ts < ?", [hi]).fetchone()[0]
    conn.execute(f"INSERT INTO {base} SELECT * FROM {part} WHERE recv_ts < ?", [hi])
    conn.execute(f"DELETE FROM {part} WHERE recv_ts < ?", [hi])
    return False, moved


def _unit_working_dir(unit: str) -> str:
    return subprocess.run(
        ["systemctl", "--user", "show", "-p", "WorkingDirectory", "--value", unit],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()


def next_writer_state(
    db: str,
    unit: str = STREAM_UNIT,
    working_dir=_unit_working_dir,
    needs: str = "insert_target",
) -> tuple[str, str]:
    """Can the daemon that will next flush into `db` write a split file?

    ('none', why)  the stream unit does not own this file (a copy, a test)
    ('aware', why) the tree the unit starts from has `needs` (the writer
                   that resolves its target per load; for a REQUEST, the
                   `_maintain_layout` that reads it)
    ('stale', why) it does not, or cannot be shown to

    Read from the unit's own WorkingDirectory, not from a flag the operator
    sets and not from this checkout: the daemon runs from the STABLE
    worktree, and "main has the change" says nothing about what the next
    start imports."""
    try:
        wd = working_dir(unit).lstrip("!")
    except (OSError, subprocess.SubprocessError) as e:
        return "stale", f"cannot ask systemd for {unit}: {e}"
    if not wd:
        return "stale", f"{unit} has no WorkingDirectory to read its writer from"
    try:
        tree = Path(wd)
        owned = tree / STREAM_DB
        if not (owned.exists() and Path(db).exists() and os.path.samefile(owned, db)):
            return "none", f"{unit} ({tree}) does not own {db}"
        src = tree / "hyxlab" / "streamstore.py"
        if f"def {needs}(" not in src.read_text():
            return "stale", f"{src} has no {needs}: {unit} cannot do what this asks of it"
    except OSError as e:
        return "stale", f"cannot read {unit}'s tree {wd}: {e}"
    return "aware", f"{unit} starts from {src}"


def _write_bytes() -> int:
    try:
        with open("/proc/self/io") as fh:
            return int(dict(line.strip().split(": ") for line in fh)["write_bytes"])
    except (OSError, KeyError, ValueError):
        return 0


def _burst(db: str, body):
    """One write attach: floor check, one transaction, measured."""
    refuse_below_floor(db)
    w0, t0 = _write_bytes(), time.monotonic()
    # A short ladder for the READERS that may be attached (the shadow's
    # poll, a report); the daemon itself is stopped -- `main` holds its lock.
    with held_attach(db, read_only=False, retries=20, delay=0.5) as conn:
        t1 = time.monotonic()
        conn.execute("BEGIN")
        try:
            out = body(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    held, mb = time.monotonic() - t1, (_write_bytes() - w0) / 1e6
    print(f"[streamsplit] held {db} {held:.2f} s (open {t1 - t0:.2f} s), wrote {mb:.1f} MB")
    return out


def request_path(db: str) -> Path:
    return Path(db).with_name(Path(db).name + SPLIT_REQUEST_SUFFIX)


def request_split(db: str) -> Path:
    """Ask the RUNNING owner for the first split: write the marker its next
    flush reads (`StreamStore._maintain_layout`). Writes no byte of the
    archive and takes no lock -- the daemon does the DDL, in its own attach.
    Refused on a file already split, and unless the unit's tree has the
    code that reads the marker (it would sit there unread, and then fire at
    whatever restart first brought that code)."""
    with held_attach(db) as conn:
        done = [t for t in SPLIT_TABLES if table_parts(conn, t) != [t]]
    if done:
        raise SplitRefused(f"already split: {', '.join(done)}")
    state, why = next_writer_state(db, needs="_maintain_layout")
    if state != "aware":
        raise SplitRefused(f"no running owner would read the request -- {why}")
    path = request_path(db)
    path.write_text(f"requested {datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} by pid {os.getpid()}\n")
    return path


def _print_status(db: str) -> None:
    with held_attach(db) as conn:
        got = status(conn)
    if request_path(db).exists():
        print(
            f"[streamsplit] SPLIT REQUESTED ({request_path(db).read_text().strip()}):"
            " the owner's next flush performs it"
        )
    print(
        f"[streamsplit] the owner seals a head {HEAD_ROLL_AGE_S / 86400.0:g} d after its first row"
    )
    for t, parts in got.items():
        layout = "unsplit" if list(parts) == [t] else f"split, {len(parts)} part(s)"
        print(f"[streamsplit] {t}: {layout}")
        for p, n in parts.items():
            print(f"[streamsplit]   {p:<32} {n:>16,} rows")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=STREAM_DB)
    act = ap.add_mutually_exclusive_group(required=True)
    act.add_argument("--status", action="store_true", help="rows per part; read-only")
    act.add_argument("--split", action="store_true")
    act.add_argument(
        "--request-split",
        action="store_true",
        help="ask the running daemon to split at its next flush (no stop)",
    )
    act.add_argument("--roll", action="store_true")
    act.add_argument("--unsplit", action="store_true")
    ap.add_argument("--chunk-hours", type=float, default=UNSPLIT_CHUNK_H)
    ap.add_argument("--final-rows", type=int, default=UNSPLIT_FINAL_ROWS)
    args = ap.parse_args(argv)
    if args.status:
        _print_status(args.db)
        return 0
    if args.request_split:
        # Not a write of the archive: the owner performs it. No owner lock
        # (the daemon holds it, and is meant to be running).
        try:
            path = request_split(args.db)
        except SplitRefused as e:
            print(f"[streamsplit] REFUSED: {e}", file=sys.stderr)
            return 2
        print(
            f"[streamsplit] split requested ({path}); read the stream journal for"
            " `archive layout: split on request` at its next flush"
        )
        return 0
    # Every other action writes a daemon-owned file: take its owner lock,
    # held to process exit, and leave 75 when the daemon has it.
    lock, why = db_owner_lock_or_reason(args.db)
    if lock is None:
        print(f"[streamsplit] {why}; stop it first -- nothing written", file=sys.stderr)
        return 75
    try:
        if args.split:
            state, why = next_writer_state(args.db)
            if state == "stale":
                raise SplitRefused(f"the writer cannot write a split file -- {why}")
            print(f"[streamsplit] writer: {state} ({why})")
            print(f"[streamsplit] split: {', '.join(_burst(args.db, split))}")
            _print_status(args.db)
        elif args.roll:
            sealed = _burst(args.db, roll)
            print(f"[streamsplit] rolled: {sealed or 'nothing (every head is empty)'}")
            _print_status(args.db)
        else:
            for t in SPLIT_TABLES:
                finished, total, steps = False, 0, 0
                while not finished:
                    finished, moved = _burst(
                        args.db,
                        lambda conn, t=t: unsplit_step(
                            conn, t, chunk_h=args.chunk_hours, final_rows=args.final_rows
                        ),
                    )
                    total, steps = total + moved, steps + 1
                print(
                    f"[streamsplit] {t}: back in one table, {total:,} row(s) moved in {steps} attach(es)"
                )
            _print_status(args.db)
    except SplitRefused as e:
        print(f"[streamsplit] REFUSED: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
