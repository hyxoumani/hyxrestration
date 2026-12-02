"""The flush that ends an outage lands in bounded transactions (mistakes #264).

A flush is ~105k rows and one transaction. The first flush after an outage
carries every row the outage buffered, and until 2026-12-02 it too was one
transaction: built whole as row tuples, loaded whole by one `read_csv`.
Measured on the stable venv, 6.3M book events cost +1,064 MB of anon RSS
above the buffer itself, 1,020 MB of it inside the load. On 2026-12-02
01:06:18Z that was the cgroup kill at the stream's 4G cap, 12 s into the
first flush after eleven minutes under the disk floor -- the buffer lost at
the moment it could land.

What must hold: every row lands exactly once whatever the chunking; a
failure part-way keeps what was committed and puts back ONLY the rest; and
an ordinary flush is still one transaction.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from hyxlab import streamstore
from hyxlab.streamstore import BookEvent, StreamStore, StreamTrade

T0 = datetime(2026, 12, 2, 1, 0, 0)


def _events(n: int) -> list[BookEvent]:
    return [
        BookEvent(
            venue="kalshi",
            market_id=f"M{i % 5}",
            recv_ts=T0 + timedelta(microseconds=i),
            src_ts=None,
            sid=1 + i % 3,
            seq=i,
            kind="delta",
            side="yes",
            price=0.5,
            qty=float(i),
        )
        for i in range(n)
    ]


def _trades(n: int) -> list[StreamTrade]:
    return [
        StreamTrade("kalshi", "M0", T0 + timedelta(microseconds=i), None, 0.4, float(i), "yes", i)
        for i in range(n)
    ]


def _qtys(path, table: str) -> list[float]:
    with duckdb.connect(str(path), read_only=True) as conn:
        return [r[0] for r in conn.execute(f"SELECT qty FROM {table} ORDER BY qty").fetchall()]


def _count_inserts(store: StreamStore, monkeypatch, fail_on: int | None = None) -> list[int]:
    """Record the row count of every `_insert`; raise on call `fail_on`."""
    calls: list[int] = []
    real = store._insert

    def spy(conn, *tables):
        if fail_on is not None and len(calls) + 1 == fail_on:
            calls.append(-1)
            raise duckdb.IOException("injected: the archive refused this chunk")
        calls.append(sum(len(t) for t in tables))
        return real(conn, *tables)

    monkeypatch.setattr(store, "_insert", spy)
    return calls


def test_a_batch_past_the_chunk_lands_once_in_bounded_transactions(tmp_path, monkeypatch):
    store = StreamStore(tmp_path / "s.duckdb")
    store.FLUSH_CHUNK_ROWS = 100
    store.append_events(_events(250))
    store.append_trades(_trades(120))
    calls = _count_inserts(store, monkeypatch)

    out = store.flush_outcome()

    assert out.rows == 370 and out.touched
    assert calls == [100, 100, 50, 100, 20]
    assert max(calls) <= store.FLUSH_CHUNK_ROWS
    assert _qtys(store.path, "book_events") == [float(i) for i in range(250)]
    assert _qtys(store.path, "stream_trades") == [float(i) for i in range(120)]
    assert store.pending == 0
    assert not list(tmp_path.glob(".*.csv"))


def test_a_chunk_that_fails_keeps_what_committed_and_restores_only_the_rest(tmp_path, monkeypatch):
    store = StreamStore(tmp_path / "s.duckdb")
    store.FLUSH_CHUNK_ROWS = 100
    store.SPILL_CAP = 10_000
    store.append_events(_events(250))
    store.append_trades(_trades(120))
    calls = _count_inserts(store, monkeypatch, fail_on=3)

    with pytest.raises(duckdb.IOException):
        store.flush_outcome()

    assert calls == [100, 100, -1]
    # Two chunks are in the archive, and the buffer holds exactly the others.
    assert _qtys(store.path, "book_events") == [float(i) for i in range(200)]
    assert [e.qty for e in store._events] == [float(i) for i in range(200, 250)]
    assert len(store._trades) == 120

    monkeypatch.undo()
    store.FLUSH_CHUNK_ROWS = 100
    assert store.flush_outcome().rows == 170
    assert _qtys(store.path, "book_events") == [float(i) for i in range(250)]
    assert _qtys(store.path, "stream_trades") == [float(i) for i in range(120)]


def test_an_ordinary_flush_is_one_transaction_staged_before_the_open(tmp_path, monkeypatch):
    store = StreamStore(tmp_path / "s.duckdb")
    store.FLUSH_CHUNK_ROWS = 100
    store.append_events(_events(60))
    store.append_trades(_trades(40))
    calls = _count_inserts(store, monkeypatch)
    staged_outside: list[bool] = []
    real_stage = store._stage

    def stage(tables, *, yield_s=None):
        staged_outside.append(yield_s is not None)
        return real_stage(tables, yield_s=yield_s)

    monkeypatch.setattr(store, "_stage", stage)

    assert store.flush_outcome().rows == 100
    assert calls == [100]
    assert staged_outside[0] is True


def test_a_batch_past_the_chunk_is_never_staged_whole_before_the_open(tmp_path, monkeypatch):
    """Staging outside the hold writes the WHOLE batch to disk first; an
    outage's batch must go through the chunked path even when the last flush
    landed (`_stage_in_hold` False)."""
    store = StreamStore(tmp_path / "s.duckdb")
    store.FLUSH_CHUNK_ROWS = 100
    assert store._stage_in_hold is False
    store.append_events(_events(101))
    sizes: list[int] = []
    real_stage = store._stage

    def stage(tables, *, yield_s=None):
        sizes.append(sum(len(t) for t in tables))
        return real_stage(tables, yield_s=yield_s)

    monkeypatch.setattr(store, "_stage", stage)

    assert store.flush_outcome().rows == 101
    assert sizes == [100, 1]


def test_in_hold_staging_converts_a_block_at_a_time(tmp_path, monkeypatch):
    """The un-yielding staging path used to build every row tuple of the
    batch before writing one (~230 B a row)."""
    monkeypatch.setattr(streamstore, "STAGE_BLOCK_ROWS", 10)
    live = peak = 0

    def to_row(x):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        return (x,)

    class W:
        def __init__(self, real):
            self.real = real

        def writerows(self, rows):
            nonlocal live
            self.real.writerows(rows)
            live -= len(rows)

    real_writer = streamstore.csv.writer
    monkeypatch.setattr(streamstore.csv, "writer", lambda *a, **k: W(real_writer(*a, **k)))

    st = streamstore._stage_frame("stream_gaps", list(range(95)), tmp_path, to_row=to_row)

    assert st.n == 95 and peak == 10
    assert len(Path(st.path).read_text().splitlines()) == 95
