"""The trade pass and the signals pull refuse a write under the disk floor
(mistakes #283).

`hyxlab.diskfloor` exists because a checkpoint of `data/hyxlab.duckdb` cut off
by a full disk tore the file (2026-11-30 06:18Z, mistakes #257). On 12-01 it
went into `sweep.writer_burst`, the poly flush, the collector, the stream and
the shadow -- every writer that was failing that day. `hyxlab-tradepass`
(06:35Z) and `hyxlab-signals` (04:40Z) take the writer flock by hand and
attach through `held_open`, so they got nothing: two daily read-write
attaches to the collector's file with no floor, found on 12-05 with the disk
10 GB from the floor and falling 1.4 GB an hour.
"""

from __future__ import annotations

import ast
import fcntl
import re
from datetime import datetime
from pathlib import Path

import pytest

import collector.trades_backfill as tb
from collector import signals
from hyxlab import diskfloor
from hyxlab.diskfloor import DiskFloorRefused
from hyxlab.store import Store, held_open

REPO = Path(__file__).resolve().parent.parent


def _flock_is_free(path: str) -> bool:
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(f, fcntl.LOCK_UN)
    return True


def _free_after(monkeypatch, roomy_calls: int) -> list[int]:
    """The disk reads roomy for `roomy_calls` askings of the floor, then
    full. Returns the list the askings are counted in."""
    asked: list[int] = []

    def free(_db):
        asked.append(1)
        return 1 << 40 if len(asked) <= roomy_calls else 0

    monkeypatch.setattr(diskfloor, "fs_free_b", free)
    return asked


def _exit_code(fn) -> int | None:
    """`fn()`'s SystemExit code, with the exception -- and the frames whose
    locals it pins, the run's instance lock among them -- gone on return,
    as they are when the real process exits."""
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return None


def _no_attach(*a, **k):
    raise AssertionError("attached the archive under the disk floor")


# --- the trade pass -----------------------------------------------------------


@pytest.fixture
def tradepass(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = str(tmp_path / "t.duckdb")
    store = Store(db)
    try:
        for i in range(3):
            store.conn.execute(
                "INSERT INTO markets (venue, market_id, series, close_time, result)"
                " VALUES ('kalshi', ?, 'KXT', ?, 'yes')",
                [f"KXT-{i}", datetime(2026, 7, 1 + i)],
            )
    finally:
        store.close()
    lock = str(tmp_path / "data" / "writer.lock")
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(tb, "LOCK_FILE", lock)
    fetched: list[str] = []

    def get_trades(ticker, session=None, **kwargs):
        fetched.append(ticker)
        return [], False

    monkeypatch.setattr(tb.kalshi, "get_trades", get_trades)
    monkeypatch.setattr(tb.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["tradepass", "--db", db, "--rps", "1000"])
    return db, lock, fetched


def _swept(db: str) -> int:
    with held_open(db, read_only=True) as st:
        return st.conn.execute("SELECT count(*) FROM trades_swept").fetchone()[0]


def test_tradepass_under_the_floor_skips_before_it_attaches_or_fetches(
    tradepass, monkeypatch, capsys
):
    db, lock, fetched = tradepass
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: diskfloor.FLOOR_B - 1)
    monkeypatch.setattr(tb, "held_open", _no_attach)
    assert _exit_code(tb.cli) == 75
    out = capsys.readouterr().out
    assert "[tradepass] SKIPPED: archive disk FULL (DiskFloorRefused" in out
    assert "refused BEFORE the write" in out
    assert fetched == [] and _flock_is_free(lock)


def test_a_disk_that_fills_mid_run_refuses_the_flush_and_loses_no_market(
    tradepass, monkeypatch, capsys
):
    """The schema burst and the proven-empty mark land, the tapes are
    fetched, and the flush is refused: no market is marked, so the next run
    -- with space back -- refetches and lands all three."""
    db, lock, fetched = tradepass
    asked = _free_after(monkeypatch, roomy_calls=2)
    assert _exit_code(tb.cli) == 75 and len(asked) == 3
    assert "[tradepass] SKIPPED: archive disk FULL" in capsys.readouterr().out
    assert fetched == ["KXT-0", "KXT-1", "KXT-2"]
    assert _swept(db) == 0 and _flock_is_free(lock)

    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 1 << 40)
    fetched.clear()
    tb.cli()
    assert fetched == ["KXT-0", "KXT-1", "KXT-2"] and _swept(db) == 3


def test_every_write_attach_of_the_trade_pass_asks_the_floor_first(tradepass, monkeypatch):
    db, lock, _ = tradepass
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 0)
    monkeypatch.setattr(tb, "held_open", _no_attach)
    with pytest.raises(DiskFloorRefused):
        tb._flush(db, [("KXT-0", [], "empty")])
    assert _flock_is_free(lock)
    with pytest.raises(DiskFloorRefused):
        tb.mark_proven_empty(db)
    assert _flock_is_free(lock)


def test_above_the_floor_the_trade_pass_asks_once_per_write_attach(tradepass, monkeypatch):
    db, _, fetched = tradepass
    asked = _free_after(monkeypatch, roomy_calls=10**6)
    tb.cli()
    # The schema burst, the proven-empty mark, one flush of three markets.
    assert len(asked) == 3 and _swept(db) == 3


# --- the signals pull ---------------------------------------------------------


@pytest.fixture
def pull(tmp_path, monkeypatch):
    db = tmp_path / "hyxlab.duckdb"
    Store(db).close()
    lock = str(tmp_path / "writer.lock")
    calls: list[str] = []
    monkeypatch.setattr(signals, "LOCK_FILE", lock)
    monkeypatch.setattr(
        signals, "fetch_alfred", lambda sess, today=None: calls.append("alfred") or ({}, {})
    )
    monkeypatch.setattr(signals, "record_fetch", lambda *a, **k: None)
    monkeypatch.setattr("sys.argv", ["signals", "--db", str(db), "--skip-gdelt", "--skip-cli"])
    return str(db), lock, calls


def test_signals_under_the_floor_skips_before_any_request_or_attach(pull, monkeypatch, capsys):
    db, lock, calls = pull
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: diskfloor.FLOOR_B - 1)
    monkeypatch.setattr(signals, "held_open", _no_attach)
    assert _exit_code(signals.cli) == 75 and calls == []
    out = capsys.readouterr().out
    assert "[signals] SKIPPED: archive disk FULL (DiskFloorRefused" in out
    assert _flock_is_free(lock)


def test_a_disk_that_fills_during_the_pull_refuses_the_write_attach(pull, monkeypatch, capsys):
    db, lock, calls = pull
    asked = _free_after(monkeypatch, roomy_calls=1)
    opened: list[bool] = []

    def spy(path, **kw):
        opened.append(bool(kw.get("read_only")))
        return held_open(path, **kw)

    monkeypatch.setattr(signals, "held_open", spy)
    assert _exit_code(signals.cli) == 75 and len(asked) == 2
    # The watermark read happened; the read-write attach did not.
    assert opened == [True] and calls == ["alfred"]
    assert "[signals] SKIPPED: archive disk FULL" in capsys.readouterr().out
    assert _flock_is_free(lock)


def test_above_the_floor_the_pull_writes_and_asks_twice(pull, monkeypatch, capsys):
    asked = _free_after(monkeypatch, roomy_calls=10**6)
    signals.cli()
    assert len(asked) == 2
    assert "[signals] attach_wait:" in capsys.readouterr().out


# --- the class: every unit that attaches the archive read-write ---------------

_RW_OPENERS = {"held_open", "open_retry"}


def _unit_modules() -> set[str]:
    """Every `python -m <module>` a hyxlab unit runs: derived, never listed."""
    mods = set()
    for unit in (REPO / "scripts" / "systemd").glob("hyxlab-*.service"):
        mods.update(re.findall(r"^ExecStart=.*\s-m\s+([\w.]+)", unit.read_text(), flags=re.M))
    return mods


def _rw_attaches(src: str) -> list[int]:
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
        if name not in _RW_OPENERS:
            continue
        ro = next((kw.value for kw in node.keywords if kw.arg == "read_only"), None)
        if isinstance(ro, ast.Constant) and ro.value is True:
            continue
        out.append(node.lineno)
    return sorted(out)


def test_every_unit_that_attaches_the_archive_read_write_asks_the_floor():
    """`held_open` / `open_retry` without `read_only=True` is a writer of the
    collector's file. A unit module that holds one and never calls
    `refuse_below_floor` writes under a full disk -- the state this module
    found two units in, eleven days after the floor was built for the tear."""
    mods = _unit_modules()
    assert {"collector.trades_backfill", "collector.signals", "collector.sweep"} <= mods
    bare = {}
    for mod in sorted(mods):
        path = REPO / mod.replace(".", "/")
        # A module, or a package run by its `__main__` (simulator.simui).
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path.with_suffix(".py")]
        for f in files:
            src = f.read_text()
            rw = _rw_attaches(src)
            if rw and "refuse_below_floor(" not in src:
                bare[str(f.relative_to(REPO))] = rw
    assert not bare, f"read-write attaches with no disk floor in the module: {bare}"


def test_the_scan_sees_a_read_write_attach_and_ignores_a_read_only_one():
    src = (
        "with held_open(db) as a:\n    pass\n"
        "with held_open(db, read_only=True) as b:\n    pass\n"
        "c = open_retry(db, retries=5)\n"
        "d = store.open_retry(db, read_only=flag)\n"
    )
    assert _rw_attaches(src) == [1, 5, 6]
