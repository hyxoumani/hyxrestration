"""`collector.streamsplit`: split, roll and unsplit the stream archive's
three big tables (`docs/plans/stream-head-split/proposal.md`, step 3).

The properties held here: no reader of a NAME can tell which layout it was
handed (same rows, same count, same newest row) at any commit of any
action; `--split` and `--roll` copy nothing; `--unsplit` is the exact
inverse; and a store instance that was running keeps flushing across all
three.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from collector import streamsplit
from hyxlab import store, streamstore
from hyxlab.streamstore import (
    SPLIT_TABLES,
    StreamStore,
    newest_recv_ts,
    row_count,
    table_parts,
)
from tests.test_stream_head_split_writer import _feed

T0 = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)
DAY1 = datetime(2026, 11, 23, tzinfo=UTC)
DAY2 = datetime(2026, 11, 30, tzinfo=UTC)


def _rw(path):
    return store.duck_connect(str(path), ledger=False)


def _image(path) -> dict[str, list[tuple]]:
    """Every row of the three NAMES, in a canonical order: what a reader of
    the name can see, whatever is behind it."""
    with store.duck_connect(str(path), read_only=True, ledger=False) as conn:
        return {
            t: conn.execute(f"SELECT * FROM {t} ORDER BY recv_ts, seq").fetchall()
            for t in SPLIT_TABLES
        }


def _facts(path) -> dict[str, tuple]:
    with store.duck_connect(str(path), read_only=True, ledger=False) as conn:
        return {t: (row_count(conn, t), newest_recv_ts(conn, t)) for t in SPLIT_TABLES}


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "s.duckdb"
    s = StreamStore(path)
    _feed(s, 20, T0)
    assert s.flush() == 60
    return s, path


def test_split_keeps_every_row_behind_the_same_names(archive):
    _, path = archive
    before, facts = _image(path), _facts(path)
    with _rw(path) as conn:
        assert streamsplit.split(conn) == list(SPLIT_TABLES)
        assert streamsplit.status(conn)["book_events"] == {
            "book_events_base": 20,
            "book_events_head": 0,
        }
    assert _image(path) == before
    assert _facts(path) == facts


def test_the_head_keeps_the_constraints_of_the_table_it_extends(archive):
    """The head is made from the base's catalog definition, not from
    `CREATE TABLE AS`: a NULL the base would refuse, the head refuses."""
    _, path = archive
    with _rw(path) as conn:
        streamsplit.split(conn)
        with pytest.raises(duckdb.ConstraintException):
            conn.execute(
                "INSERT INTO book_events_head (venue, market_id, recv_ts, kind, side, price, qty)"
                " VALUES (NULL, 'M', TIMESTAMP '2026-11-20 12:00:00', 'delta', 'yes', 0.5, 1.0)"
            )


def test_split_twice_and_roll_unsplit_are_refused(archive):
    _, path = archive
    with _rw(path) as conn:
        with pytest.raises(streamsplit.SplitRefused, match="not split"):
            streamsplit.roll(conn, DAY1)
        streamsplit.split(conn)
        with pytest.raises(streamsplit.SplitRefused, match="already split"):
            streamsplit.split(conn)
        assert table_parts(conn, "book_events") == ["book_events_base", "book_events_head"]


def test_roll_seals_the_head_under_the_day_and_starts_an_empty_one(archive):
    s, path = archive
    with _rw(path) as conn:
        streamsplit.split(conn)
    _feed(s, 5, T0 + timedelta(hours=1))
    s.flush()
    before, facts = _image(path), _facts(path)
    with _rw(path) as conn:
        assert streamsplit.roll(conn, DAY1) == {t: f"{t}_w20261123" for t in SPLIT_TABLES}
        assert streamsplit.status(conn)["book_events"] == {
            "book_events_base": 20,
            "book_events_w20261123": 5,
            "book_events_head": 0,
        }
    assert _image(path) == before
    assert _facts(path) == facts


def test_roll_skips_an_empty_head_and_refuses_a_second_seal_on_one_day(archive):
    s, path = archive
    with _rw(path) as conn:
        streamsplit.split(conn)
        assert streamsplit.roll(conn, DAY1) == {}  # nothing in any head yet
        assert table_parts(conn, "book_events") == ["book_events_base", "book_events_head"]
    s.append_events(_feed_events(4, T0 + timedelta(hours=1)))
    s.flush()
    with _rw(path) as conn:
        # Only the table whose head has rows is sealed.
        assert streamsplit.roll(conn, DAY1) == {"book_events": "book_events_w20261123"}
        assert table_parts(conn, "stream_trades") == ["stream_trades_base", "stream_trades_head"]
    s.append_events(_feed_events(2, T0 + timedelta(hours=2)))
    s.flush()
    with _rw(path) as conn:
        with pytest.raises(streamsplit.SplitRefused, match="book_events_w20261123 exists"):
            streamsplit.roll(conn, DAY1)
        assert streamsplit.roll(conn, DAY2) == {"book_events": "book_events_w20261130"}
        assert table_parts(conn, "book_events") == [
            "book_events_base",
            "book_events_w20261123",
            "book_events_w20261130",
            "book_events_head",
        ]
        assert row_count(conn, "book_events") == 26


def _feed_events(n, start):
    from tests.test_stream_head_split_writer import _events

    return _events(n, start)


def test_one_store_instance_flushes_across_split_roll_and_unsplit(archive):
    """No restart anywhere in the life cycle: the writer reads its target
    from the catalog on every load."""
    s, path = archive
    with _rw(path) as conn:
        streamsplit.split(conn)
    _feed(s, 3, T0 + timedelta(hours=1))
    assert s.flush() == 9
    with _rw(path) as conn:
        streamsplit.roll(conn, DAY1)
    _feed(s, 2, T0 + timedelta(hours=2))
    assert s.flush() == 6
    with _rw(path) as conn:
        assert streamsplit.status(conn)["stream_trades"] == {
            "stream_trades_base": 20,
            "stream_trades_w20261123": 3,
            "stream_trades_head": 2,
        }
    before = _image(path)
    for t in SPLIT_TABLES:
        with _rw(path) as conn:
            assert streamsplit.unsplit_step(conn, t, chunk_h=1.0, final_rows=10**9) == (True, 5)
    assert _image(path) == before
    with _rw(path) as conn:
        # The final step moved a sealed table AND a head: oldest first, so
        # the table reads in written order again.
        got = [r[0] for r in conn.execute("SELECT recv_ts FROM stream_trades").fetchall()]
        assert got == sorted(got)
    _feed(s, 1, T0 + timedelta(hours=3))
    assert s.flush() == 3
    with _rw(path) as conn:
        assert table_parts(conn, "book_events") == ["book_events"]
        assert conn.execute("SELECT count(*) FROM book_events").fetchone()[0] == 26


def test_unsplit_moves_in_chunks_and_the_name_shows_each_row_once_throughout(archive):
    """The inverse in bounded transactions. After EVERY step the name holds
    exactly the rows it held before (a chunk is inserted into the base and
    deleted from its table in one transaction), and at the end nothing of
    the split is left in the catalog."""
    s, path = archive
    with _rw(path) as conn:
        streamsplit.split(conn)
    _feed(s, 30, T0 + timedelta(hours=1))  # one row a second: 30 s of head
    s.flush()
    with _rw(path) as conn:
        streamsplit.roll(conn, DAY1)
    _feed(s, 30, T0 + timedelta(hours=2))
    s.flush()
    before, facts = _image(path), _facts(path)
    steps = 0
    finished = False
    while not finished:
        with _rw(path) as conn:
            conn.execute("BEGIN")
            finished, moved = streamsplit.unsplit_step(
                conn, "book_events", chunk_h=10 / 3600, final_rows=0
            )
            conn.execute("COMMIT")
        steps += 1
        assert moved <= 10 or finished
        assert _image(path)["book_events"] == before["book_events"], f"after step {steps}"
        assert steps < 50
    assert steps >= 6, "60 rows in 10 s chunks is several transactions, not one"
    for t in ("stream_ticker", "stream_trades"):
        with _rw(path) as conn:
            assert streamsplit.unsplit_step(conn, t, chunk_h=1.0, final_rows=10**9)[0]
    assert _image(path) == before
    assert _facts(path) == facts
    with _rw(path) as conn:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_name LIKE 'book_events%' OR table_name LIKE 'stream_t%'"
                " ORDER BY 1"
            ).fetchall()
        ]
        assert names == ["book_events", "stream_ticker", "stream_trades"]
        assert (
            conn.execute("SELECT count(*) FROM duckdb_views() WHERE NOT internal").fetchone()[0]
            == 0
        )
        # And the rows went back in WRITTEN order, which is what makes a
        # `recv_ts` window prune by zone map on the unsplit table.
        got = [r[0] for r in conn.execute("SELECT recv_ts FROM book_events").fetchall()]
        assert got == sorted(got)


def test_an_unsplit_table_is_already_finished(archive):
    _, path = archive
    with _rw(path) as conn:
        assert streamsplit.unsplit_step(conn, "book_events", chunk_h=1.0, final_rows=0) == (True, 0)


def test_the_cli_refuses_to_split_under_a_writer_that_cannot_write_it(archive, monkeypatch, capsys):
    """A daemon on code without `insert_target` fails every flush on a
    split file and its buffer dies at the cgroup cap. The check is read
    from the tree the unit starts from; the file is untouched by a refusal."""
    _, path = archive
    monkeypatch.setattr(
        streamsplit,
        "next_writer_state",
        lambda db: ("stale", "the unit would insert into the name"),
    )
    assert streamsplit.main(["--db", str(path), "--split"]) == 2
    assert "REFUSED" in capsys.readouterr().err
    with _rw(path) as conn:
        assert table_parts(conn, "book_events") == ["book_events"]


def test_the_cli_splits_rolls_reports_and_unsplits(archive, monkeypatch, capsys):
    s, path = archive
    before = _image(path)
    monkeypatch.setattr(streamsplit, "next_writer_state", lambda db: ("none", "a test file"))
    assert streamsplit.main(["--db", str(path), "--split"]) == 0
    _feed(s, 4, T0 + timedelta(hours=1))
    s.flush()
    assert streamsplit.main(["--db", str(path), "--roll"]) == 0
    assert streamsplit.main(["--db", str(path), "--status"]) == 0
    out = capsys.readouterr().out
    assert "book_events: split, 3 part(s)" in out
    assert "held " in out and " s (open " in out  # every write attach says what it held
    assert streamsplit.main(["--db", str(path), "--unsplit"]) == 0
    assert "book_events: unsplit" in capsys.readouterr().out
    with _rw(path) as conn:
        assert conn.execute("SELECT count(*) FROM book_events").fetchone()[0] == 24
    assert {t: rows[:20] for t, rows in _image(path).items()} == before
    assert streamsplit.main(["--db", str(path), "--roll"]) == 2  # not split any more


def test_a_failed_action_leaves_the_file_as_it_was(archive, monkeypatch):
    """One transaction per attach: a split that dies after the first table
    was renamed rolls back, and the daemon's next flush finds its tables."""
    s, path = archive
    real = streamstore._set_view
    calls = []

    def boom(conn, table, parts):
        calls.append(table)
        if len(calls) == 2:
            raise duckdb.Error("injected")
        real(conn, table, parts)

    monkeypatch.setattr(streamstore, "_set_view", boom)  # the DDL lives in the kernel
    monkeypatch.setattr(streamsplit, "next_writer_state", lambda db: ("none", "a test file"))
    with pytest.raises(duckdb.Error, match="injected"):
        streamsplit.main(["--db", str(path), "--split"])
    with _rw(path) as conn:
        assert [table_parts(conn, t) for t in SPLIT_TABLES] == [[t] for t in SPLIT_TABLES]
    _feed(s, 1, T0 + timedelta(hours=1))
    assert s.flush() == 3


def test_every_write_action_leaves_75_while_the_daemon_owns_the_file(archive, capsys):
    """EXP-1372: DuckDB's file lock excludes nothing between a daemon's
    write bursts, so a second writer of a daemon-owned file is refused by
    the OWNER lock, held for the daemon's whole life -- and this tool is a
    second writer. `--status` only reads and is not refused."""
    from hyxlab import lockid

    _, path = archive
    held = lockid.acquire_owner_lock(str(path))
    assert held is not None
    try:
        for action in ("--split", "--roll", "--unsplit"):
            assert streamsplit.main(["--db", str(path), action]) == 75, action
            assert "nothing written" in capsys.readouterr().err
        assert streamsplit.main(["--db", str(path), "--status"]) == 0
        assert "book_events: unsplit" in capsys.readouterr().out
    finally:
        held.close()
    with _rw(path) as conn:
        assert table_parts(conn, "book_events") == ["book_events"]


@pytest.fixture
def unit_tree(tmp_path):
    """A stand-in for the worktree the stream unit starts from: a tree with
    `hyxlab/streamstore.py` and `data/hyxstream.duckdb`."""
    tree = tmp_path / "stable"
    (tree / "hyxlab").mkdir(parents=True)
    (tree / "data").mkdir()
    src = tree / "hyxlab" / "streamstore.py"
    src.write_text("def insert_target(conn, table):\n    return table\n")
    db = tree / "data" / "hyxstream.duckdb"
    db.write_bytes(b"")
    return src, db, (lambda unit: str(tree))


def test_the_next_writer_is_read_from_the_tree_the_unit_starts_from(unit_tree, tmp_path):
    src, db, wd = unit_tree
    assert streamsplit.next_writer_state(str(db), working_dir=wd)[0] == "aware"
    # A copy of the archive elsewhere: the unit does not own it.
    other = tmp_path / "copy.duckdb"
    other.write_bytes(b"")
    assert streamsplit.next_writer_state(str(other), working_dir=wd)[0] == "none"
    # systemd prints an optional directory as `!/path`.
    assert streamsplit.next_writer_state(str(db), working_dir=lambda u: "!" + wd(u))[0] == "aware"


def test_the_next_writer_is_stale_when_it_cannot_be_shown_to_be_the_new_one(unit_tree):
    """The unit's tree lacks the writer (main has it, stable does not: not
    promoted yet), or systemd cannot say where the unit starts. Neither is
    a reason to proceed."""
    src, db, wd = unit_tree
    src.write_text("def flush():\n    pass\n")
    state, why = streamsplit.next_writer_state(str(db), working_dir=wd)
    assert state == "stale" and "no insert_target" in why
    src.unlink()
    assert streamsplit.next_writer_state(str(db), working_dir=wd)[0] == "stale"

    def no_systemd(unit):
        raise OSError("no systemctl")

    assert streamsplit.next_writer_state(str(db), working_dir=no_systemd)[0] == "stale"
    assert streamsplit.next_writer_state(str(db), working_dir=lambda u: "")[0] == "stale"
