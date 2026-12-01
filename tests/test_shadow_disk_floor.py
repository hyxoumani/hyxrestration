"""The shadow's ledger writes ask the disk floor before they attach.

`hyxshadow.duckdb` was the last archive a daemon wrote with no floor
(mistakes #257 covered the collector's and the stream's files): booted onto a
full disk on 2026-11-30 22:05Z the shadow died on its first commit 28 times
in 14 minutes. A refusal must hold the rows the way a lock refusal does, and
a start must wait instead of committing.
"""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime

import pytest

from hyxlab import diskfloor
from hyxlab.diskfloor import DiskFloorRefused
from simulator import shadow
from simulator.shadow import ShadowLedger, ShadowRunner

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
BLOCK = {
    "n": 1,
    "held_n": 1,
    "held_unknown_n": 0,
    "held_s_total": 0.5,
    "held_s_max": 0.5,
    "contended_n": 0,
    "exhausted_n": 0,
}


def _full(monkeypatch):
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: diskfloor.FLOOR_B - 1)


def _roomy(monkeypatch):
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 1 << 40)


def _no_attach(monkeypatch):
    """Any attach of the ledger from here on fails the test: a refusal that
    arrives after the open has already taken the file."""

    def boom(*a, **k):
        raise AssertionError("attached the ledger under the disk floor")

    monkeypatch.setattr(shadow, "held_duck", boom)


def test_persist_and_record_holds_refuse_before_attaching(tmp_path, monkeypatch):
    ledger = ShadowLedger(tmp_path / "shadow.duckdb")
    _full(monkeypatch)
    _no_attach(monkeypatch)
    with pytest.raises(DiskFloorRefused, match="refused BEFORE the write"):
        ledger.persist("r", [], (T0, 100.0))
    with pytest.raises(DiskFloorRefused):
        ledger.record_holds("r", BLOCK)
    # Nothing to write is still nothing asked of the disk or the file.
    ledger.persist("r", [], None)
    ledger.record_holds("r", None)


def test_poll_once_holds_the_rows_and_lands_them_when_space_returns(tmp_path, monkeypatch, capsys):
    import duckdb

    db = tmp_path / "shadow.duckdb"
    runner = ShadowRunner(
        [],
        latency=0.0,
        stream_db=str(tmp_path / "stream.duckdb"),
        archive_db=str(tmp_path / "archive.duckdb"),
        ledger=ShadowLedger(db),
    )
    monkeypatch.setattr(runner, "_read_new", lambda: ([], []))
    runner.sim.result.equity_curve.append((T0, 100.0))
    runner.sim.result.fills.append(object())  # never encoded while refused
    _full(monkeypatch)
    capsys.readouterr()
    runner.poll_once()  # must not raise: an OSError here ended the daemon
    out = capsys.readouterr().out
    assert "ledger persist declined" in out and "No space left on device" in out
    assert runner._n_fills_persisted == 0
    with duckdb.connect(str(db), read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM shadow_equity").fetchone()[0] == 0
    _roomy(monkeypatch)
    runner.sim.result.fills.clear()
    runner.poll_once()
    with duckdb.connect(str(db), read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM shadow_equity").fetchone()[0] == 1


def test_a_start_waits_for_the_disk_and_says_so_once(monkeypatch, capsys):
    reads = iter([diskfloor.FLOOR_B - 1] * 3 + [diskfloor.FLOOR_B])
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: next(reads))
    slept: list[float] = []
    assert shadow.wait_for_disk("x.duckdb", sleep=slept.append, poll_s=60.0) == 180.0
    assert slept == [60.0, 60.0, 60.0]
    out = capsys.readouterr().out
    assert out.count("start WAITING: ledger disk FULL") == 1
    assert "over the floor again after 180s; starting" in out


def test_a_start_on_a_roomy_disk_waits_for_nothing_and_prints_nothing(capsys):
    assert shadow.wait_for_disk("x.duckdb", sleep=lambda s: pytest.fail("slept")) == 0.0
    assert capsys.readouterr().out == ""


#: Ledger writes that carry no floor of their own, with the reason. Each runs
#: only at a start, behind `wait_for_disk` in `main`.
BOOT_ONLY = {
    "__init__": "schema, first act of a start",
    "start_run": "one row, in the runner's constructor",
    "set_anchor": "one row, in the first poll's seed",
}


def test_every_ledger_write_is_floored_or_named_as_boot_only():
    """A new ledger write method must ask the floor or be listed above."""
    tree = ast.parse(inspect.getsource(ShadowLedger))
    cls = tree.body[0]
    attaching, floored = set(), set()
    for fn in cls.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        names = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        if "held_duck" in names:
            attaching.add(fn.name)
        if "refuse_below_floor" in names:
            floored.add(fn.name)
    assert attaching - floored == set(BOOT_ONLY), sorted(attaching - floored)
    assert floored == {"persist", "record_holds"}
    # ...and the start they hide behind does wait, before the runner exists.
    src = inspect.getsource(shadow.main)
    assert src.index("wait_for_disk(SHADOW_DB)") < src.index("ShadowRunner(")
