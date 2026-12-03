"""The OWNER keeps the head split up, inside the attach a flush already holds
(`docs/plans/stream-head-split/proposal.md`, build step 4).

A split or a roll by the by-hand tool needs the daemon stopped (it takes the
owner lock): every shard reconnecting, once a week, for a rename. So
`StreamStore._maintain_layout` does both after a flush's rows are committed
-- the first split when `<archive>.split-request` asks for it, the roll when
the head's oldest `book_events` row is a week old -- and the properties that
matter are the ones a daemon cannot afford to get wrong:

  * a failed split or roll never fails, repeats or duplicates the flush that
    carried it, and leaves all three tables as they were;
  * the question is asked once a check period, not inside every 15 s hold;
  * a request is consumed by one attempt.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from collector import streamsplit
from hyxlab import store, streamstore
from hyxlab.streamstore import SPLIT_TABLES, StreamStore, table_parts
from tests.test_stream_head_split_writer import T0, _counts, _feed


def _parts(path) -> dict[str, list[str]]:
    with store.duck_connect(str(path), read_only=True, ledger=False) as conn:
        return {t: table_parts(conn, t) for t in SPLIT_TABLES}


UNSPLIT = {t: [t] for t in SPLIT_TABLES}
SPLIT = {t: [f"{t}_base", f"{t}_head"] for t in SPLIT_TABLES}


def _sealed_once(path) -> str:
    """Asserts every big table is base + ONE sealed part + head, all sealed
    under the same day, and returns that day's suffix. Read from the file
    rather than from the clock: a day stamped at import ages with the suite,
    and one read after the roll can sit on the other side of UTC midnight."""
    parts = _parts(path)
    day = parts["book_events"][1].removeprefix("book_events_")
    assert day.startswith("w") and len(day) == 9, parts
    assert parts == {t: [f"{t}_base", f"{t}_{day}", f"{t}_head"] for t in SPLIT_TABLES}
    return day


@pytest.fixture
def unsplit(tmp_path):
    """An archive with 5 rows a table, and a store that has just booted on it."""
    path = tmp_path / "s.duckdb"
    first = StreamStore(path)
    _feed(first, 5, T0)
    assert first.flush() == 15
    return StreamStore(path), path


@pytest.fixture
def split(unsplit):
    """The same, split (5 rows in each base, empty heads), a fresh boot on it."""
    _, path = unsplit
    with store.duck_connect(str(path), ledger=False) as conn:
        streamstore.layout_split(conn)
    return StreamStore(path), path


def _ago(**kw) -> datetime:
    return datetime.now(UTC) - timedelta(**kw)


class _Counting:
    def __init__(self, real):
        self.real, self.n = real, 0

    def __call__(self, *a, **k):
        self.n += 1
        return self.real(*a, **k)


class _FailsOn:
    """`_set_view`, raising on its `nth` call: a layout step that dies after
    the first table was already renamed."""

    def __init__(self, nth: int):
        self.real, self.nth, self.n = streamstore._set_view, nth, 0

    def __call__(self, conn, table, parts):
        self.n += 1
        if self.n == self.nth:
            raise duckdb.Error("injected")
        self.real(conn, table, parts)


# --- nothing asked, nothing due ----------------------------------------------


def test_an_unsplit_file_nobody_asked_about_is_left_alone(unsplit):
    s, path = unsplit
    _feed(s, 2, T0 + timedelta(hours=1))
    out = s.flush_outcome()
    assert (out.rows, out.layout) == (6, None)
    assert _parts(path) == UNSPLIT


def test_a_flush_with_nothing_to_write_does_not_consume_a_request(unsplit):
    """It never opens the file (`touched` False), so it cannot have split it."""
    s, path = unsplit
    s.split_request_path.write_text("requested\n")
    out = s.flush_outcome()
    assert out.touched is False and out.layout is None
    assert s.split_request_path.exists() and _parts(path) == UNSPLIT


# --- the first split, on request ----------------------------------------------


def test_a_requested_split_rides_the_next_flush(unsplit):
    s, path = unsplit
    # Not the boot's first flush: the hourly check is spent, and a request
    # is still honoured at once -- it does not wait for the next check.
    _feed(s, 1, T0 + timedelta(minutes=30))
    assert s.flush_outcome().layout is None
    s.split_request_path.write_text("requested\n")
    _feed(s, 3, T0 + timedelta(hours=1))
    out = s.flush_outcome()
    assert out.rows == 9
    assert out.layout.startswith("split on request: book_events, stream_ticker, stream_trades")
    assert not s.split_request_path.exists()
    assert _parts(path) == SPLIT
    # The flush that carried it was committed BEFORE the split: its rows are
    # in the base, and the same store's next flush lands in the head.
    _feed(s, 2, T0 + timedelta(hours=2))
    assert s.flush_outcome().layout is None
    got = _counts(path)
    for t in SPLIT_TABLES:
        assert (got[f"{t}_base"], got[f"{t}_head"]) == (9, 2)
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 11)


def test_a_request_on_a_file_already_split_is_dropped_and_said(split):
    s, path = split
    s.split_request_path.write_text("requested\n")
    _feed(s, 1, _ago(hours=1))
    out = s.flush_outcome()
    assert out.layout == "split request dropped: the archive is already split"
    assert not s.split_request_path.exists() and _parts(path) == SPLIT


def test_a_split_that_fails_rolls_back_whole_and_the_flush_stands(unsplit, monkeypatch):
    s, path = unsplit
    monkeypatch.setattr(streamstore, "_set_view", _FailsOn(2))  # book_events done, ticker dies
    s.split_request_path.write_text("requested\n")
    _feed(s, 3, T0 + timedelta(hours=1))
    out = s.flush_outcome()
    assert out.rows == 9 and out.layout.startswith("layout FAILED (Error: injected)")
    assert _parts(path) == UNSPLIT, "three tables or none: the first rename is undone"
    # The flush is neither failed nor repeated: nothing went back to the buffer.
    assert s.pending == 0
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 8)
    # One attempt per request: not retried inside every later hold.
    assert not s.split_request_path.exists()
    monkeypatch.undo()
    _feed(s, 1, T0 + timedelta(hours=2))
    assert s.flush_outcome().layout is None and _parts(path) == UNSPLIT


# --- the weekly roll ----------------------------------------------------------


def test_a_head_whose_oldest_row_is_a_week_old_is_sealed(split):
    s, path = split
    _feed(s, 4, _ago(days=7, minutes=5))
    out = s.flush_outcome()
    assert out.rows == 12
    assert out.layout.startswith("rolled: the head's oldest book_events row was 7.0 d old")
    day = _sealed_once(path)
    assert f"sealed book_events_{day}, stream_ticker_{day}, stream_trades_{day}" in out.layout
    got = _counts(path)
    for t in SPLIT_TABLES:
        assert (got[f"{t}_base"], got[f"{t}_{day}"], got[f"{t}_head"]) == (5, 4, 0)
    # Every row once through the names, and the next flush in the NEW head.
    _feed(s, 2, _ago(minutes=1))
    assert s.flush_outcome().layout is None
    assert _counts(path)["book_events_head"] == 2
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 11)


def test_a_head_a_day_short_of_a_week_is_not(split):
    s, path = split
    _feed(s, 4, _ago(days=6))
    assert s.flush_outcome().layout is None
    assert _parts(path) == SPLIT


def test_an_empty_book_head_is_not_a_failure(split):
    """The roll's clock is `book_events`' head, and a flush can carry none
    of its rows (a quiet venue, a fresh head): nothing is due, and nothing
    is wrong."""
    from tests.test_stream_head_split_writer import _trades

    s, path = split
    s.append_trades(_trades(2, _ago(days=9)))
    out = s.flush_outcome()
    assert (out.rows, out.layout) == (2, None)
    assert _parts(path) == SPLIT


def test_a_failed_step_hands_the_flush_back_a_clean_connection(unsplit, monkeypatch):
    """Rolled back THERE, not at the close: on the connection itself the
    half-made split is gone, so nothing the flush does next runs inside it."""
    s, path = unsplit
    monkeypatch.setattr(streamstore, "_set_view", _FailsOn(2))
    s.split_request_path.write_text("requested\n")
    with store.duck_connect(str(path), ledger=False) as conn:
        assert s._maintain_layout(conn).startswith("layout FAILED")
        assert {t: table_parts(conn, t) for t in SPLIT_TABLES} == UNSPLIT
        conn.execute("BEGIN")  # raises if the failed step's transaction were still open
        conn.execute("ROLLBACK")


def test_the_question_is_asked_once_a_check_period_not_inside_every_hold(split, monkeypatch):
    s, path = split
    asked = _Counting(streamstore.oldest_head_recv_ts)
    catalog = _Counting(streamstore.is_split)
    monkeypatch.setattr(streamstore, "oldest_head_recv_ts", asked)
    monkeypatch.setattr(streamstore, "is_split", catalog)
    for i in range(3):
        _feed(s, 1, _ago(days=6, minutes=-i))
        assert s.flush_outcome().layout is None
    assert (asked.n, catalog.n) == (1, 1), "the boot's first flush asks; the next two do not"
    # A period later the head's oldest row has turned a week old.
    s._layout_checked -= streamstore.LAYOUT_CHECK_S
    monkeypatch.setattr(streamstore, "HEAD_ROLL_AGE_S", 6 * 86400.0)
    _feed(s, 1, _ago(minutes=1))
    assert s.flush_outcome().layout.startswith("rolled:")
    assert asked.n == 2 and _sealed_once(path)


def test_a_roll_that_fails_leaves_every_view_and_is_asked_again_next_period(split, monkeypatch):
    s, path = split
    monkeypatch.setattr(streamstore, "_set_view", _FailsOn(2))
    _feed(s, 4, _ago(days=8))
    out = s.flush_outcome()
    assert out.rows == 12 and out.layout.startswith("layout FAILED (Error: injected)")
    assert _parts(path) == SPLIT, "book_events' seal is undone with the ticker's failure"
    assert s.pending == 0
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 9)
    monkeypatch.undo()
    # Not at the next flush: a roll that cannot be made is not retried every 15 s.
    _feed(s, 1, _ago(minutes=2))
    assert s.flush_outcome().layout is None and _parts(path) == SPLIT
    s._layout_checked -= streamstore.LAYOUT_CHECK_S
    _feed(s, 1, _ago(minutes=1))
    assert s.flush_outcome().layout.startswith("rolled:") and _sealed_once(path)
    assert {t: s.counts()[t] for t in SPLIT_TABLES} == dict.fromkeys(SPLIT_TABLES, 11)


def test_the_layout_seconds_are_inside_the_hold_the_flush_reports(unsplit, monkeypatch):
    """The split is DDL under the same lock every reader waits on: it must be
    in `held_s`, or the owner's own instrument under-reads its worst flush."""
    s, _ = unsplit
    real = streamstore.layout_split

    def slow(conn):
        streamstore.time.sleep(0.3)
        return real(conn)

    monkeypatch.setattr(streamstore, "layout_split", slow)
    s.split_request_path.write_text("requested\n")
    _feed(s, 1, T0 + timedelta(hours=1))
    s.take_flush_steps()
    out = s.flush_outcome()
    assert out.layout.startswith("split on request") and out.held_s >= 0.3
    # ...and in none of the four steps: on STREAMHOLD it reads as `other`,
    # not as a checkpoint that took 0.3 s longer.
    assert sum(s.take_flush_steps()) < 0.3


# --- the daemon says so --------------------------------------------------------


def _daemon(tmp_path, s, monkeypatch) -> tuple:
    from collector import streamd

    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = s
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))
    lines: list[str] = []
    monkeypatch.setattr(streamd, "_log", lines.append)
    return d, lines, streamd


def test_the_daemon_journals_the_layout_line_of_the_flush_that_carried_it(
    unsplit, monkeypatch, tmp_path
):
    """The store prints nothing; a split nobody was told of is a schema
    change found by the next reader."""
    import asyncio

    s, path = unsplit
    d, lines, streamd = _daemon(tmp_path, s, monkeypatch)
    s.split_request_path.write_text("requested\n")
    _feed(s, 1, T0 + timedelta(hours=1))
    rounds = {"n": 0}

    async def one_tick(_secs):
        rounds["n"] += 1
        if rounds["n"] > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(streamd.asyncio, "sleep", one_tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(d.flusher())
    assert [ln for ln in lines if ln.startswith("archive layout: split on request")], lines
    assert _parts(path) == SPLIT


def test_the_shutdown_drain_journals_it_too(unsplit, monkeypatch, tmp_path):
    s, path = unsplit
    d, lines, _ = _daemon(tmp_path, s, monkeypatch)
    s.split_request_path.write_text("requested\n")
    _feed(s, 1, T0 + timedelta(hours=1))
    d._final_drain()
    assert [ln for ln in lines if ln.startswith("archive layout: split on request")], lines
    assert _parts(path) == SPLIT


# --- the tool asks; it does not do -------------------------------------------


def _aware(monkeypatch, state="aware"):
    seen = {}

    def fake(db, **kw):
        seen.update(kw)
        return state, "a test tree"

    monkeypatch.setattr(streamsplit, "next_writer_state", fake)
    return seen


def test_the_tool_requests_a_split_and_the_owner_performs_it(unsplit, monkeypatch, capsys):
    s, path = unsplit
    seen = _aware(monkeypatch)
    assert streamsplit.main(["--db", str(path), "--request-split"]) == 0
    # It asked whether the unit's tree can READ a request, not merely write a split file.
    assert seen == {"needs": "_maintain_layout"}
    assert s.split_request_path.exists() and _parts(path) == UNSPLIT, "the tool wrote no DDL"
    assert streamsplit.main(["--db", str(path), "--status"]) == 0
    assert "SPLIT REQUESTED" in capsys.readouterr().out
    _feed(s, 1, T0 + timedelta(hours=1))
    assert s.flush_outcome().layout.startswith("split on request")
    assert _parts(path) == SPLIT
    assert streamsplit.main(["--db", str(path), "--status"]) == 0
    assert "SPLIT REQUESTED" not in capsys.readouterr().out


@pytest.mark.parametrize("state", ["stale", "none"])
def test_a_request_nobody_would_read_is_refused(unsplit, monkeypatch, capsys, state):
    """On a tree without `_maintain_layout` the marker would sit unread and
    then fire at whatever restart first brought that code."""
    s, path = unsplit
    _aware(monkeypatch, state)
    assert streamsplit.main(["--db", str(path), "--request-split"]) == 2
    assert "REFUSED" in capsys.readouterr().err and not s.split_request_path.exists()


def test_a_request_on_a_split_file_is_refused_by_the_tool(split, monkeypatch, capsys):
    s, path = split
    _aware(monkeypatch)
    assert streamsplit.main(["--db", str(path), "--request-split"]) == 2
    assert "already split" in capsys.readouterr().err and not s.split_request_path.exists()


def test_the_request_needs_no_owner_lock(unsplit, monkeypatch):
    """The daemon holds it and is meant to be running: a tool that took it
    could only ever ask a stopped daemon."""
    from hyxlab.lockid import db_owner_lock_or_reason

    s, path = unsplit
    _aware(monkeypatch)
    lock, why = db_owner_lock_or_reason(str(path))
    assert lock is not None, why
    try:
        assert streamsplit.main(["--db", str(path), "--split"]) == 75  # a write: refused
        assert streamsplit.main(["--db", str(path), "--request-split"]) == 0
    finally:
        lock.close()
    assert s.split_request_path.exists()


def test_the_unit_tree_check_looks_for_the_code_that_reads_a_request(tmp_path):
    tree = tmp_path / "stable"
    (tree / "hyxlab").mkdir(parents=True)
    (tree / "data").mkdir()
    db = tree / streamsplit.STREAM_DB
    db.write_bytes(b"")
    src = tree / "hyxlab" / "streamstore.py"
    src.write_text("def insert_target(conn, table):\n    ...\n")

    def wd(unit):
        return str(tree)

    assert streamsplit.next_writer_state(str(db), working_dir=wd)[0] == "aware"
    assert (
        streamsplit.next_writer_state(str(db), working_dir=wd, needs="_maintain_layout")[0]
        == "stale"
    )
    src.write_text(src.read_text() + "    def _maintain_layout(self, conn):\n        ...\n")
    assert (
        streamsplit.next_writer_state(str(db), working_dir=wd, needs="_maintain_layout")[0]
        == "aware"
    )


# --- QA reads the archive's state, not the owner's word -----------------------


def _qa_head(path, now=None) -> tuple[set, str]:
    """`_check_head_sealed` on `path`: (names failed, the line printed)."""
    import contextlib
    import io

    from collector import qa

    qa._failures.clear()
    out = io.StringIO()
    with (
        store.duck_connect(str(path), read_only=True, ledger=False) as conn,
        contextlib.redirect_stdout(out),
    ):
        qa._check_head_sealed(conn, now or datetime.now(UTC).replace(tzinfo=None))
    failed = set(qa._failures)
    qa._failures.clear()
    return failed, out.getvalue().strip()


def test_qa_fails_a_head_the_owner_never_sealed(split, monkeypatch):
    """The roll that was never ASKED: no `layout FAILED` line exists to grep
    for, and the head just grows. Read from the file, it is a week and a
    day old."""
    s, path = split
    monkeypatch.setattr(streamstore.StreamStore, "_maintain_layout", lambda self, conn: None)
    _feed(s, 3, _ago(days=8))
    assert s.flush_outcome().layout is None
    failed, line = _qa_head(path)
    assert failed == {"stream head sealed on schedule"}
    assert "8.0 d old against a 7-d roll; 0 sealed part(s)" in line and "not happening" in line


def test_qa_passes_the_head_the_owner_sealed_and_a_young_one(split):
    s, path = split
    _feed(s, 3, _ago(days=8))
    assert s.flush_outcome().layout.startswith("rolled:")
    failed, line = _qa_head(path)
    assert failed == set() and line.endswith("head empty; 1 sealed part(s)")
    _feed(s, 2, _ago(days=3))
    s.flush()
    failed, line = _qa_head(path)
    assert failed == set() and "3.0 d old against a 7-d roll; 1 sealed part(s)" in line


def test_qa_allows_the_owner_its_check_period_and_no_more(split, monkeypatch):
    from collector import qa

    s, path = split
    monkeypatch.setattr(streamstore.StreamStore, "_maintain_layout", lambda self, conn: None)
    oldest = _ago(days=7).replace(tzinfo=None)
    _feed(s, 1, oldest.replace(tzinfo=UTC))
    s.flush()
    limit = oldest + timedelta(seconds=streamstore.HEAD_ROLL_AGE_S + qa.HEAD_ROLL_SLACK_S)
    assert _qa_head(path, now=limit)[0] == set()
    assert _qa_head(path, now=limit + timedelta(seconds=1))[0] == {"stream head sealed on schedule"}


def test_qa_says_an_unsplit_archive_has_no_head_to_seal(unsplit):
    _, path = unsplit
    failed, line = _qa_head(path)
    assert failed == set() and line.endswith("archive not split: no head to seal")


def test_the_stream_section_runs_the_head_check(split, monkeypatch, tmp_path):
    from collector import qa

    s, path = split
    monkeypatch.setattr(streamstore.StreamStore, "_maintain_layout", lambda self, conn: None)
    _feed(s, 3, _ago(days=8))
    s.flush()
    qa._failures.clear()
    qa.qa_stream(26.0, path=str(path))
    failed = set(qa._failures)
    qa._failures.clear()
    assert "stream head sealed on schedule" in failed
