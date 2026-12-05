"""The late-settler audit is the standing Kalshi sweep's last step (2026-12-06).

`collector.settled_audit` found 7,437 never-listed markets in 14 days
(mistakes #282) and repaired them by hand; a by-hand tool repairs the batch a
pass happens to be awake for. `sweep.main` now runs it after the per-series
loop and carries the block on the done line, where QA reads it.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from collector import qa
from collector import settled_audit as sa
from collector import sweep as sweep_mod

from .conftest import SETTLED_AUDIT_STEP_SHIPPED


class _FakeLock:
    def close(self):
        pass


class _StubStore:
    conn = object()

    def log_sweep(self, *args):
        pass

    def counts(self):
        return {"markets": 0}


@pytest.fixture
def main(monkeypatch, capsys):
    """`sweep.main` over a faked loop; returns the parsed done line and what
    the step was handed."""
    seen = {"steps": [], "bursts": 0}

    @contextmanager
    def fake_burst(db, lock_file=None):
        seen["bursts"] += 1
        yield _StubStore()

    def run_step(db, sess, run_start, **kw):
        seen["steps"].append({"db": db, "run_start": run_start, **kw})
        return {"status": "clean", "missed": 0, "listed": 7, "error": None}

    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr(sweep_mod.settled_audit, "run_step", run_step)
    monkeypatch.setattr(sweep_mod, "SETTLED_AUDIT_STEP", SETTLED_AUDIT_STEP_SHIPPED)

    def go(argv, totals=None, code=None):
        monkeypatch.setattr(
            sweep_mod, "run_sweep", lambda *a, **k: dict(totals or {"series": 3, "aborted": False})
        )
        monkeypatch.setattr("sys.argv", ["sweep", *argv])
        if code is None:
            sweep_mod.main()
        else:
            with pytest.raises(SystemExit) as e:
                sweep_mod.main()
            assert e.value.code == code
        out = capsys.readouterr().out
        line = next(ln for ln in out.splitlines() if ln.startswith("[sweep] done:"))
        blocks = qa.kalshi_settled_blocks(f"2026-12-06T11:31:07+0000 hyz python[1]: {line}")
        return (blocks[0][1] if blocks else None), seen

    return go


def test_the_step_ships_on():
    assert SETTLED_AUDIT_STEP_SHIPPED is True


def test_the_standing_run_audits_and_its_done_line_is_one_qa_can_read(main):
    """The producer's own print through the consumer's parser (#95)."""
    before = int(datetime.now(UTC).timestamp())
    blk, seen = main([])
    assert blk == {"status": "clean", "missed": 0, "listed": 7, "error": None}
    (step,) = seen["steps"]
    assert step["db"] == "data/hyxlab.duckdb"
    # The NEXT step's floor: when this run started, taken before the loop.
    assert before <= step["run_start"] <= int(datetime.now(UTC).timestamp())
    assert step["excluded"] == sweep_mod.EXCLUDED_SERIES_PREFIXES
    assert step["read"] is sweep_mod._audit_read


@pytest.mark.parametrize(
    "argv",
    [
        ["--series", "KXBTC"],
        ["--limit", "5"],
        ["--series", "KXBTC", "--refetch-from", "2026-12-01T00:00:00Z"],
    ],
)
def test_a_targeted_run_does_not_audit(main, argv):
    """It swept a part of the universe on purpose: an audit after it would
    move the next window's floor past series it never looked at."""
    blk, seen = main(argv)
    assert blk is None and seen["steps"] == []


def test_an_aborted_run_does_not_audit_and_says_so(main):
    blk, seen = main([], totals={"series": 3, "aborted": True}, code=75)
    assert seen["steps"] == []
    assert blk["status"] == "not_run" and "abort" in blk["error"]


def test_switched_off_the_done_line_carries_no_block(main, monkeypatch):
    monkeypatch.setattr(sweep_mod, "SETTLED_AUDIT_STEP", False)
    blk, seen = main([])
    assert blk is None and seen["steps"] == []


def test_the_steps_repair_is_the_sweeps_own_below_watermark_repair(main, monkeypatch):
    calls = []

    def sweep_series(db, series, days, sess, max_markets, **kw):
        calls.append((db, series, days, max_markets, kw))
        return 71, 12, False

    monkeypatch.setattr(sweep_mod, "sweep_series", sweep_series)
    _, seen = main(["--days", "2"])
    at = datetime(2026, 12, 4, 6, tzinfo=UTC)
    assert seen["steps"][0]["repair"]("KXSILVERH", at) == (71, 12, False)
    # Unbudgeted, floor and ceiling the one close time (the watermark is
    # neither read nor moved), and not clamped to the purge horizon.
    kw = {"refetch_from": at, "refetch_to": at, "purge_clamp": False}
    assert calls == [("data/hyxlab.duckdb", "KXSILVERH", 2, None, kw)]


def test_the_steps_archive_read_queues_on_the_writer_lock(monkeypatch):
    """A read attach's retry ladder guesses at the poly sweep's hold; the
    flock waits exactly as long as it lasts (mistakes #167)."""
    order = []

    @contextmanager
    def fake_burst(db, lock_file=None):
        order.append(("lock", db))
        yield _StubStore()
        order.append(("release", db))

    def read_tables(conn, tickers, since):
        order.append(("read", conn is _StubStore.conn, tickers))
        return {}, {}, set(), set()

    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sa, "read_tables", read_tables)
    got = sweep_mod._audit_read("a.duckdb", ["T-1"], datetime(2026, 12, 5, tzinfo=UTC))
    assert got == ({}, {}, set(), set())
    assert order == [("lock", "a.duckdb"), ("read", True, ["T-1"]), ("release", "a.duckdb")]


def test_the_step_end_to_end_through_the_real_run_step(monkeypatch, tmp_path, capsys):
    """No fake of `run_step`: `late_settler_step` over a faked venue walk and
    a faked archive, the repair landing rows the read-back then finds."""
    close = int(datetime(2026, 12, 4, 6, tzinfo=UTC).timestamp())
    settled = int(datetime(2026, 12, 4, 15, 26, tzinfo=UTC).timestamp())
    look = int(datetime(2026, 12, 5, 9, 54, tzinfo=UTC).timestamp())
    listing = {"KXSILVERH-26DEC0401-T1": sa.Settled(close, settled, 3.0)}
    archive: set[str] = set()
    walks = []

    def walk(lo, hi, sess):
        walks.append((lo, hi))
        return (listing if len(walks) == 1 else {}), 3

    def sweep_series(db, series, days, sess, max_markets, **kw):
        archive.update(listing)
        return 1, 0, False

    monkeypatch.setattr(sa, "walk_settled", walk)
    monkeypatch.setattr(
        sweep_mod,
        "_audit_read",
        lambda db, tickers, since: ({"KXSILVERH": look}, {"KXSILVERH": look}, set(archive), set()),
    )
    monkeypatch.setattr(sweep_mod, "sweep_series", sweep_series)
    now = int(datetime(2026, 12, 5, 11, 30, tzinfo=UTC).timestamp())
    monkeypatch.setattr(sa.time, "time", lambda: now)
    blk = sweep_mod.late_settler_step("a.duckdb", 2, now - 5 * 3600, aborted=False)
    assert blk["status"] == "repaired"
    assert (blk["missed"], blk["missed_traded"], blk["unrepaired"]) == (1, 1, 0)
    (rec,) = sa.read_ledger(sa.LEDGER)  # the conftest's redirected ledger
    assert rec["complete"] is True and rec["run_start"] == now - 5 * 3600
    assert "repaired KXSILVERH at 2026-12-04T06:00:00Z" in capsys.readouterr().out


def test_a_step_that_raises_anything_does_not_cost_the_run_its_done_line(main, monkeypatch):
    """Every series is persisted when the step runs: a row the step cannot
    parse, or a bug in it, is an `error` block on the done line -- which QA
    fails -- and never a traceback in place of the line."""

    def boom(db, sess, run_start, **kw):
        raise ValueError("Invalid isoformat string: 'soon'")

    monkeypatch.setattr(sweep_mod.settled_audit, "run_step", boom)
    blk, _ = main([])
    assert blk["status"] == "error"
    assert "uncaught in the step: ValueError: Invalid isoformat string" in blk["error"]
    for lst in (qa._failures, qa._ran, qa._skipped):
        lst.clear()
    line = f"2026-12-06T11:31:07+0000 hyz python[1]: [sweep] done: {{'settled_audit': {blk!r}}}"
    qa.qa_kalshi_settled_audit(line, datetime(2026, 12, 6, 17, 10, tzinfo=UTC))
    assert qa._failures == ["kalshi late settlers audited and repaired"]
    qa._failures.clear()
    qa._ran.clear()


def test_a_standing_run_that_reaches_the_venue_fails_the_test_that_drove_it(monkeypatch, capsys):
    """The conftest refusal against the catch-all above: a sweep test that
    drives `main` without faking the step must fail, not read `error`."""

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield _StubStore()

    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr(sweep_mod, "run_sweep", lambda *a, **k: {"series": 3, "aborted": False})
    monkeypatch.setattr(sweep_mod, "SETTLED_AUDIT_STEP", True)
    monkeypatch.setattr(sa.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["sweep"])
    with pytest.raises(pytest.fail.Exception, match="live settled-markets listing"):
        sweep_mod.main()
