"""The stream store WRITES a head-split archive with the code that writes
today's (`docs/plans/stream-head-split/proposal.md`, build step 2).

On a split file the three big names are views; an `INSERT` into one raises.
Every insert the store makes goes through `_load_staged`, which asks the
catalog for the target on each load -- so the flush, the chunked flush and
the sidecar drain all land in `<name>_head`, the base is never touched, and
a store that was running BEFORE the file was split keeps flushing after it
without a restart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from hyxlab import store
from hyxlab.streamstore import (
    SPLIT_TABLES,
    BookEvent,
    StreamStore,
    StreamTicker,
    StreamTrade,
    insert_target,
    table_parts,
)
from tests.test_stream_head_split_readers import _Recorder, _split

T0 = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _events(n: int, start: datetime) -> list[BookEvent]:
    return [
        BookEvent(
            "kalshi", "KXA-1", start + timedelta(seconds=i), None, 1, i, "delta", "yes", 0.5, 1.0
        )
        for i in range(n)
    ]


def _trades(n: int, start: datetime) -> list[StreamTrade]:
    return [
        StreamTrade("kalshi", "KXA-1", start + timedelta(seconds=i), None, 0.5, 1.0, "yes", i)
        for i in range(n)
    ]


def _tickers(n: int, start: datetime) -> list[StreamTicker]:
    blank = [None] * (len(StreamTicker.__dataclass_fields__) - 6)
    return [
        StreamTicker("kalshi", "KXA-1", start + timedelta(seconds=i), None, 1, i, *blank)
        for i in range(n)
    ]


def _feed(s: StreamStore, n: int, start: datetime) -> None:
    s.append_events(_events(n, start))
    s.append_trades(_trades(n, start))
    s.append_tickers(_tickers(n, start))


def _counts(path) -> dict[str, int]:
    with store.duck_connect(str(path), read_only=True, ledger=False) as conn:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM duckdb_tables() WHERE table_name SIMILAR TO"
                " '(book_events|stream_ticker|stream_trades)(_.*)?'"
            ).fetchall()
        ]
        return {n: conn.execute(f"SELECT count(*) FROM {n}").fetchone()[0] for n in names}


@pytest.fixture
def split_store(tmp_path):
    """A store whose file was written unsplit (5 rows a table), then split."""
    path = tmp_path / "s.duckdb"
    s = StreamStore(path)
    _feed(s, 5, T0)
    assert s.flush() == 15
    with store.duck_connect(str(path), ledger=False) as conn:
        _split(conn)
    return s, path


def test_a_flush_on_a_split_file_lands_in_the_heads(split_store):
    s, path = split_store
    _feed(s, 7, T0 + timedelta(hours=1))
    assert s.flush() == 21
    got = _counts(path)
    for t in SPLIT_TABLES:
        assert got[f"{t}_base"] == 5, "the base is never written again"
        assert got[f"{t}_head"] == 7
    # And every reader of the NAME sees both: the store's own count does.
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 12)


def test_the_same_store_flushes_across_the_migration_with_no_restart(tmp_path):
    """The deployment property the per-load catalog read buys: a daemon that
    booted on the unsplit file is not holding a stale answer. A cached
    target would raise `CatalogException: book_events is not an table` on
    the first flush after the split and on every one after it."""
    path = tmp_path / "s.duckdb"
    s = StreamStore(path)
    _feed(s, 3, T0)
    assert s.flush() == 9
    with store.duck_connect(str(path), ledger=False) as conn:
        _split(conn)
    _feed(s, 4, T0 + timedelta(minutes=1))
    assert s.flush() == 12
    _feed(s, 2, T0 + timedelta(minutes=2))
    assert s.flush() == 6
    got = _counts(path)
    assert got["book_events_base"] == 3 and got["book_events_head"] == 6


def test_the_view_itself_refuses_an_insert(split_store):
    """Vacuity guard for the two tests above: on this DuckDB the name really
    is unwritable once split, so a flush that landed did go to the head."""
    _, path = split_store
    with (
        store.duck_connect(str(path), ledger=False) as conn,
        pytest.raises(duckdb.Error, match="book_events"),
    ):
        conn.execute("INSERT INTO book_events SELECT * FROM book_events_head")


def test_a_chunked_flush_lands_in_the_heads(split_store, monkeypatch):
    """A batch past `FLUSH_CHUNK_ROWS` commits in pieces (mistakes #264);
    every piece resolves its own target."""
    s, path = split_store
    monkeypatch.setattr(StreamStore, "FLUSH_CHUNK_ROWS", 4)
    _feed(s, 10, T0 + timedelta(hours=1))
    assert s.flush() == 30
    got = _counts(path)
    assert [got[f"{t}_head"] for t in SPLIT_TABLES] == [10, 10, 10]
    assert [got[f"{t}_base"] for t in SPLIT_TABLES] == [5, 5, 5]


def test_a_drained_spill_lands_in_the_heads(split_store):
    """The sidecar drain is the other path that inserts: rows spilled to
    disk and replayed on the next good flush go where a flush's go."""
    s, path = split_store
    _feed(s, 6, T0 + timedelta(hours=1))
    assert s.spill_all() == 18
    assert s.pending == 0
    s.flush()
    got = _counts(path)
    assert [got[f"{t}_head"] for t in SPLIT_TABLES] == [6, 6, 6]
    assert [got[f"{t}_base"] for t in SPLIT_TABLES] == [5, 5, 5]


def test_targets_by_layout(split_store, tmp_path):
    _, path = split_store
    plain = tmp_path / "plain.duckdb"
    StreamStore(plain)
    with store.duck_connect(str(plain), read_only=True, ledger=False) as conn:
        assert [insert_target(conn, t) for t in SPLIT_TABLES] == list(SPLIT_TABLES)
    with store.duck_connect(str(path), read_only=True, ledger=False) as conn:
        assert [insert_target(conn, t) for t in SPLIT_TABLES] == [f"{t}_head" for t in SPLIT_TABLES]
        # A table the split never divides is written by name on any file,
        # and without a catalog read: four of a flush's seven loads are
        # these, every 15 s, inside the hold.
        rec = _Recorder(conn)
        assert insert_target(rec, "stream_gaps") == "stream_gaps"
        assert rec.sql == []


def test_a_split_file_without_a_head_is_refused_not_written(split_store):
    """Half a roll: the head renamed away and no new one made. The newest
    part is then a SEALED table; writing it would put rows where no reader's
    pruning expects them, so the flush fails loudly and keeps its rows."""
    s, path = split_store
    with store.duck_connect(str(path), ledger=False) as conn:
        conn.execute("DROP VIEW book_events")
        conn.execute("ALTER TABLE book_events_head RENAME TO book_events_w20261116")
        conn.execute(
            "CREATE VIEW book_events AS SELECT * FROM book_events_base"
            " UNION ALL SELECT * FROM book_events_w20261116"
        )
        assert table_parts(conn, "book_events") == ["book_events_base", "book_events_w20261116"]
        with pytest.raises(RuntimeError, match="no book_events_head"):
            insert_target(conn, "book_events")
    s.append_events(_events(3, T0 + timedelta(hours=1)))
    with pytest.raises(RuntimeError, match="no book_events_head"):
        s.flush()
    assert s.pending == 3, "a refused flush keeps its rows for the retry"
    assert _counts(path)["book_events_w20261116"] == 0
