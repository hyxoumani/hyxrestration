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
consequence is written down rather than worked around: a split costs one
stop/start of the daemon, and a WEEKLY roll must not -- that roll belongs
inside the daemon, at a flush boundary, and is not built yet.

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
from hyxlab.streamstore import SPLIT_TABLES, table_parts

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


class SplitRefused(RuntimeError):
    """The file is not in the state the action needs. Nothing was written."""


def _ddl(conn, table: str) -> str:
    return conn.execute("SELECT sql FROM duckdb_tables() WHERE table_name = ?", [table]).fetchone()[
        0
    ]


def _create_like(conn, src: str, dst: str) -> None:
    """`dst` with `src`'s exact definition (types AND `NOT NULL`s, which
    `CREATE TABLE ... AS` and `LIKE` do not both keep), from the catalog."""
    ddl = _ddl(conn, src)
    made = ddl.replace(f"TABLE {src}", f"TABLE {dst}", 1)
    if made == ddl:
        raise SplitRefused(f"cannot derive {dst}'s definition from {src}'s: {ddl[:80]!r}")
    conn.execute(made)


def _set_view(conn, table: str, parts: list[str]) -> None:
    conn.execute(f"DROP VIEW IF EXISTS {table}")
    conn.execute(
        f"CREATE VIEW {table} AS " + " UNION ALL ".join(f"SELECT * FROM {p}" for p in parts)
    )


def _is_split(conn, table: str) -> bool:
    return table_parts(conn, table) != [table]


def status(conn) -> dict[str, dict[str, int]]:
    """Rows per part, per big table. The counts are per TABLE (folded from
    statistics), never through a view."""
    return {
        t: {
            p: conn.execute(f"SELECT count(*) FROM {p}").fetchone()[0] for p in table_parts(conn, t)
        }
        for t in SPLIT_TABLES
    }


def split(conn) -> list[str]:
    """Rename each big table to `_base`, create its `_head`, keep the name
    as a view. All three or none: the caller's transaction."""
    done = [t for t in SPLIT_TABLES if _is_split(conn, t)]
    if done:
        raise SplitRefused(f"already split: {', '.join(done)}")
    for t in SPLIT_TABLES:
        conn.execute(f"ALTER TABLE {t} RENAME TO {t}_base")
        _create_like(conn, f"{t}_base", f"{t}_head")
        _set_view(conn, t, [f"{t}_base", f"{t}_head"])
    return list(SPLIT_TABLES)


def roll(conn, day: datetime | None = None) -> dict[str, str]:
    """Seal each non-empty head as `T_w<YYYYMMDD>` (the UTC day of the
    roll), give `T` a new empty head and rebuild its view. Returns
    {table: sealed name}. An empty head is left as it is: an empty sealed
    table is a view branch that buys nothing.

    Named by the day it was SEALED, not by what it holds: the names then
    sort in the order the tables were written, which is the order
    `table_parts` and every reader's pruning assume, whatever a late spill
    drain put inside one."""
    stamp = (day or datetime.now(UTC)).strftime("%Y%m%d")
    missing = [t for t in SPLIT_TABLES if not _is_split(conn, t)]
    if missing:
        raise SplitRefused(f"not split: {', '.join(missing)} -- nothing to roll")
    sealed: dict[str, str] = {}
    for t in SPLIT_TABLES:
        parts = table_parts(conn, t)
        head = f"{t}_head"
        if parts[-1] != head:
            raise SplitRefused(f"{t} has no head (parts: {parts})")
        if conn.execute(f"SELECT count(*) FROM {head}").fetchone()[0] == 0:
            continue
        name = f"{t}_w{stamp}"
        if name in parts:
            raise SplitRefused(f"{name} exists: a head was already sealed on that day")
        conn.execute(f"DROP VIEW {t}")
        conn.execute(f"ALTER TABLE {head} RENAME TO {name}")
        _create_like(conn, name, head)
        _set_view(conn, t, [*parts[:-1], name, head])
        sealed[t] = name
    return sealed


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
    db: str, unit: str = STREAM_UNIT, working_dir=_unit_working_dir
) -> tuple[str, str]:
    """Can the daemon that will next flush into `db` write a split file?

    ('none', why)  the stream unit does not own this file (a copy, a test)
    ('aware', why) the tree the unit starts from has `insert_target`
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
        if "def insert_target(" not in src.read_text():
            return "stale", f"{src} has no insert_target: {unit} would insert into the name"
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


def _print_status(db: str) -> None:
    with held_attach(db) as conn:
        got = status(conn)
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
    act.add_argument("--roll", action="store_true")
    act.add_argument("--unsplit", action="store_true")
    ap.add_argument("--chunk-hours", type=float, default=UNSPLIT_CHUNK_H)
    ap.add_argument("--final-rows", type=int, default=UNSPLIT_FINAL_ROWS)
    args = ap.parse_args(argv)
    if args.status:
        _print_status(args.db)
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
