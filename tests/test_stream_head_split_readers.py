"""Readers answer alike on a head-split stream archive and an unsplit one.

`docs/plans/stream-head-split/proposal.md`: the three big tables become
`<name>_base` + sealed weeks + `<name>_head` behind a `UNION ALL` view that
keeps the name. Filtered readers do not change. What changes is every
aggregate that today is folded from a table's statistics: through the view
it is a full scan (measured 2026-12-03 on the 19.6B-row archive, 75-79 s for
`max(recv_ts)` against 1.1 s). `streamstore.newest_recv_ts` and `row_count`
are the one place that asks the tables instead, and these tests hold them
to the same answers on both layouts -- before any file is migrated.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

from hyxlab import store
from hyxlab.streamstore import (
    SPLIT_TABLES,
    StreamStore,
    newest_recv_ts,
    row_count,
    table_parts,
)

T0 = datetime(2026, 11, 20, 12, 0, 0)


def _book(ts: datetime, market: str = "KXA-1") -> tuple:
    return ("kalshi", market, ts, ts, 1, 1, "delta", "yes", 0.5, 1.0)


def _trade(ts: datetime) -> tuple:
    return ("kalshi", "KXA-1", ts, ts, 0.5, 1.0, "yes", 1)


def _insert(conn, table: str, rows: list[tuple]) -> None:
    if rows:
        marks = ", ".join("?" for _ in rows[0])
        conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)


def _split(conn, seal: dict[str, list[str]] | None = None) -> None:
    """The proposal's migration, by hand: rename, create a head, keep the
    name as a view. `seal` adds empty sealed tables by suffix."""
    for t in SPLIT_TABLES:
        ddl = conn.execute("SELECT sql FROM duckdb_tables() WHERE table_name = ?", [t]).fetchone()[
            0
        ]
        conn.execute(f"ALTER TABLE {t} RENAME TO {t}_base")
        parts = [f"{t}_base"]
        for suffix in (seal or {}).get(t, []):
            conn.execute(ddl.replace(f"TABLE {t}", f"TABLE {t}_{suffix}", 1))
            parts.append(f"{t}_{suffix}")
        conn.execute(ddl.replace(f"TABLE {t}", f"TABLE {t}_head", 1))
        parts.append(f"{t}_head")
        conn.execute(
            f"CREATE VIEW {t} AS " + " UNION ALL ".join(f"SELECT * FROM {p}" for p in parts)
        )


@pytest.fixture
def pair(tmp_path):
    """Two archives holding the SAME rows: one as written today, one split
    with two sealed weeks and a head, the rows in time order across them."""
    books = [_book(T0 + timedelta(minutes=i)) for i in range(40)]
    trades = [_trade(T0 + timedelta(minutes=i, seconds=7)) for i in range(40)]
    plain, split = tmp_path / "plain.duckdb", tmp_path / "split.duckdb"
    for path in (plain, split):
        StreamStore(path)
    with store.duck_connect(str(plain), ledger=False) as conn:
        _insert(conn, "book_events", books)
        _insert(conn, "stream_trades", trades)
    with store.duck_connect(str(split), ledger=False) as conn:
        _insert(conn, "book_events", books[:10])
        _insert(conn, "stream_trades", trades[:10])
        _split(conn, {t: ["w20261116", "w20261123"] for t in SPLIT_TABLES})
        _insert(conn, "book_events_w20261116", books[10:20])
        _insert(conn, "book_events_w20261123", books[20:30])
        _insert(conn, "book_events_head", books[30:])
        _insert(conn, "stream_trades_w20261116", trades[10:25])
        _insert(conn, "stream_trades_head", trades[25:])
    return plain, split


def _ro(path):
    return store.duck_connect(str(path), read_only=True, ledger=False)


def test_parts_are_the_name_itself_until_the_file_is_split(pair):
    plain, split = pair
    with _ro(plain) as conn:
        assert [table_parts(conn, t) for t in SPLIT_TABLES] == [[t] for t in SPLIT_TABLES]
    with _ro(split) as conn:
        assert table_parts(conn, "book_events") == [
            "book_events_base",
            "book_events_w20261116",
            "book_events_w20261123",
            "book_events_head",
        ]
        # A table the split never divides is its own only part on any file.
        assert table_parts(conn, "stream_gaps") == ["stream_gaps"]


def test_a_lookalike_table_is_not_a_part(pair):
    """Parts are matched by the exact suffixes the roll writes, not by
    prefix: a scratch table beside them must not join the sum."""
    _, split = pair
    with store.duck_connect(str(split), ledger=False) as conn:
        conn.execute("CREATE TABLE book_events_headroom AS SELECT * FROM book_events_head")
        conn.execute("CREATE TABLE book_events_w2026 AS SELECT * FROM book_events_head")
        assert "book_events_headroom" not in table_parts(conn, "book_events")
        assert "book_events_w2026" not in table_parts(conn, "book_events")
        assert row_count(conn, "book_events") == 40


def test_newest_and_count_agree_across_layouts(pair):
    plain, split = pair
    with _ro(plain) as a, _ro(split) as b:
        for t in SPLIT_TABLES:
            assert newest_recv_ts(a, t) == newest_recv_ts(b, t), t
            assert row_count(a, t) == row_count(b, t), t
        assert newest_recv_ts(b, "book_events") == T0 + timedelta(minutes=39)
        assert row_count(b, "book_events") == 40
        assert newest_recv_ts(b, "stream_ticker") is None  # every part empty
        assert row_count(b, "stream_ticker") == 0


def test_an_empty_head_falls_back_to_the_table_before_it(pair):
    """The state just after a roll: the head exists and holds nothing."""
    _, split = pair
    with store.duck_connect(str(split), ledger=False) as conn:
        conn.execute("DELETE FROM book_events_head")
        assert newest_recv_ts(conn, "book_events") == T0 + timedelta(minutes=29)


def test_newest_is_exact_when_the_head_holds_only_old_rows(pair):
    """A spill drained after a roll lands OLD rows in the fresh head while
    the sealed table before it holds newer ones. `max` of the head alone
    would move the daemon's startup gap and the shadow's anchor backwards;
    the read above that bound, through the view, is what makes it exact."""
    _, split = pair
    with store.duck_connect(str(split), ledger=False) as conn:
        conn.execute("DELETE FROM book_events_head")
        _insert(conn, "book_events_head", [_book(T0 - timedelta(days=3))])
        assert conn.execute("SELECT max(recv_ts) FROM book_events_head").fetchone()[0] == (
            T0 - timedelta(days=3)
        )
        assert newest_recv_ts(conn, "book_events") == T0 + timedelta(minutes=29)


class _Recorder:
    """Connection proxy that keeps every statement it was asked to run."""

    def __init__(self, inner):
        self._inner = inner
        self.sql: list[str] = []

    def execute(self, sql, *a, **k):
        self.sql.append(sql)
        return self._inner.execute(sql, *a, **k)


def test_no_statement_scans_the_view_unbounded(pair):
    """The whole point, executed: on a split file neither helper may issue
    an aggregate over the VIEW without a `recv_ts` bound -- that statement
    is the 75 s scan. Vacuity guard: the same proxy does see the bare
    statement on the unsplit file, where it is the folded form."""
    plain, split = pair
    view = re.compile(r"FROM (book_events|stream_ticker|stream_trades)\b(?!_)")
    with _ro(split) as conn:
        rec = _Recorder(conn)
        for t in SPLIT_TABLES:
            newest_recv_ts(rec, t)
            row_count(rec, t)
        through_view = [s for s in rec.sql if view.search(s)]
        assert through_view, "the exactness read goes through the view"
        assert all("WHERE recv_ts >= ?" in s for s in through_view), through_view
        # And the bound comes from the NEWEST part: asking the base for its
        # maximum loads its row groups (1.1 s on the real archive) for an
        # answer the head already had in 0.001 s.
        maxes = [s for s in rec.sql if s.startswith("SELECT max(recv_ts) FROM book_events_")]
        assert maxes == ["SELECT max(recv_ts) FROM book_events_head"], maxes
    with _ro(plain) as conn:
        rec = _Recorder(conn)
        newest_recv_ts(rec, "book_events")
        assert "SELECT max(recv_ts) FROM book_events" in rec.sql


def test_the_store_reads_a_split_file_as_it_reads_a_plain_one(pair):
    """`counts`, `last_recv_ts` and `mark_startup_gap` are the store's own
    statistics-folded reads; each must give the unsplit file's answer."""
    plain, split = pair
    a, b = StreamStore(plain), StreamStore(split)
    assert a.counts() == b.counts()
    assert a.counts()["book_events"] == 40
    for channel in ("books", "trades", "ticker"):
        assert a.last_recv_ts("kalshi", channel) == b.last_recv_ts("kalshi", channel), channel
    assert b.last_recv_ts("kalshi", "books") == T0 + timedelta(minutes=39)
    now = (T0 + timedelta(hours=1)).replace(tzinfo=__import__("datetime").UTC)
    for s in (a, b):
        s.mark_startup_gap(now)
        s.flush()
    gaps = []
    for path in (plain, split):
        with _ro(path) as conn:
            gaps.append(
                conn.execute(
                    "SELECT venue, channel, started_at, reason FROM stream_gaps"
                    " WHERE reason = 'daemon_start'"
                ).fetchall()
            )
    assert gaps[0] == gaps[1]
    # The newest row of ANY of the tables: trades run 7 s past the books.
    assert gaps[1] == [("*", "*", T0 + timedelta(minutes=39, seconds=7), "daemon_start")]


def test_the_shadow_anchor_on_a_split_file(pair):
    """`simulator.shadow`'s first poll anchors at the archive's newest book
    row; on a split file that read must be the helper's, not a bare
    aggregate over the view."""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "simulator/shadow.py").read_text()
    assert 'self.cursor = newest_recv_ts(conn, "book_events")' in src
    assert "SELECT max(recv_ts) FROM book_events" not in src
