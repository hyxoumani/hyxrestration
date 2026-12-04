"""`scripts/timer_move_check.py` and its gate in `promote.sh` (mistakes #276).

The arithmetic is systemd's own (`systemd-analyze calendar --base-time=`), so
the three measured arms of 2026-12-04 are replayed against the real tool:
last trigger yesterday with the new time later and still ahead today (fired),
last trigger today with the new time ahead (did not), and a new time already
past and after the last trigger (fired, the 2026-10-17 case).
"""

from __future__ import annotations

import importlib.util
import shutil
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.test_promote_usage import PROMOTE, _ran, sandbox  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "timer_move_check", REPO / "scripts" / "timer_move_check.py"
)
tmc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tmc  # dataclasses resolve annotations through sys.modules
spec.loader.exec_module(tmc)

needs_systemd = pytest.mark.skipif(
    shutil.which("systemd-analyze") is None, reason="systemd-analyze is not installed"
)


def _ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def _timer(spec_line: str, persistent: str = "true") -> str:
    return (
        "[Unit]\nDescription=x\n[Timer]\n# OnCalendar=*-*-* 01:00:00 UTC (a comment)\n"
        f"OnCalendar={spec_line}\nPersistent={persistent}\n[Install]\nWantedBy=timers.target\n"
    )


def test_a_timer_file_is_its_calendar_lines_and_its_persistence() -> None:
    assert tmc.timer_fields(_timer("*-*-* 17:10:00 UTC")) == (("*-*-* 17:10:00 UTC",), True)
    assert tmc.timer_fields(_timer("*:0/5 UTC", "false")) == (("*:0/5 UTC",), False)
    two = _timer("*-*-* 06:10:00 UTC") + "OnCalendar=Mon 02:48:00 UTC\n"
    assert tmc.timer_fields(two)[0] == ("*-*-* 06:10:00 UTC", "Mon 02:48:00 UTC")
    assert tmc.timer_fields("[Timer]\nOnBootSec=5min\n") == ((), False)


@needs_systemd
def test_the_first_elapse_is_counted_from_the_last_trigger_not_from_today() -> None:
    # Arm X: last trigger YESTERDAY 16:26:33Z, new time 17:26:38 -- yesterday's.
    assert tmc.first_elapse_after("*-*-* 17:26:38 UTC", _ts("2026-12-03 16:26:33")) == _ts(
        "2026-12-03 17:26:38"
    )
    # Arm Y, and today's promote: last trigger today 10:00Z, new time 17:10Z today.
    assert tmc.first_elapse_after("*-*-* 17:10:00 UTC", _ts("2026-12-04 10:00:00")) == _ts(
        "2026-12-04 17:10:00"
    )
    # A move EARLIER lands on the next day.
    assert tmc.first_elapse_after("*-*-* 09:00:00 UTC", _ts("2026-12-04 10:00:00")) == _ts(
        "2026-12-05 09:00:00"
    )
    assert tmc.first_elapse_after("not a calendar spec", _ts("2026-12-04 10:00:00")) is None
    assert tmc.first_elapse_after("2020-01-01 00:00:00 UTC", _ts("2026-12-04 10:00:00")) is None


def _dirs(tmp_path: Path, old: str, new: str, persistent: str = "true") -> tuple[Path, Path]:
    repo, installed = tmp_path / "repo", tmp_path / "installed"
    repo.mkdir()
    installed.mkdir()
    (repo / "hyxlab-a.timer").write_text(_timer(new, persistent))
    (installed / "hyxlab-a.timer").write_text(_timer(old, persistent))
    return repo, installed


@needs_systemd
def test_the_three_measured_arms(tmp_path: Path) -> None:
    repo, installed = _dirs(tmp_path, "*-*-* 16:26:33 UTC", "*-*-* 17:26:38 UTC")
    now = _ts("2026-12-04 14:26:38")
    # X: old time not yet fired today, new time later and still ahead today.
    (x,) = tmc.moved_timers(repo, installed, last=lambda u: _ts("2026-12-03 16:26:33"))
    assert x.fires(now) and x.first_after == _ts("2026-12-03 17:26:38")
    assert tmc.move_line(x, now) == (
        "hyxlab-a.timer: OnCalendar *-*-* 16:26:33 UTC -> *-*-* 17:26:38 UTC; last trigger"
        " 12-03 16:26:33Z; the new spec's first elapse after it, 12-03 17:26:38Z, is PAST --"
        " daemon-reload WILL FIRE hyxlab-a.service at once (mistakes #276)"
    )
    assert "systemctl --user stop hyxlab-a.timer && touch" in tmc.remedy_lines(x)[0]
    assert (
        tmc.remedy_lines(x)[0]
        .split("touch ")[1]
        .startswith(str(tmc.STAMP_DIR / "stamp-hyxlab-a.timer"))
    )
    assert "--fire-moved-timers" in tmc.remedy_lines(x)[1]
    # Y: the same move once today's old time has fired.
    (y,) = tmc.moved_timers(repo, installed, last=lambda u: _ts("2026-12-04 14:26:38"))
    assert not y.fires(now + 60)
    assert tmc.move_line(y, now + 60).endswith(
        "last trigger 12-04 14:26:38Z; first elapse after it 12-04 17:26:38Z, still ahead --"
        " the reload fires nothing"
    )
    # W: the new time is past today and after the last trigger; the boundary is inclusive.
    (w,) = tmc.moved_timers(repo, installed, last=lambda u: _ts("2026-12-04 17:26:00"))
    assert w.first_after == _ts("2026-12-04 17:26:38")
    assert w.fires(_ts("2026-12-04 17:26:38")) and not w.fires(_ts("2026-12-04 17:26:37"))


def test_only_a_moved_persistent_timer_with_a_last_trigger_can_fire(tmp_path: Path) -> None:
    past = lambda spec, base: base + 1.0  # noqa: E731 -- every elapse already missed
    last = lambda unit: 1000.0  # noqa: E731
    repo, installed = _dirs(tmp_path, "*-*-* 10:00:00 UTC", "*-*-* 17:10:00 UTC")
    (m,) = tmc.moved_timers(repo, installed, last=last, elapse=past)
    assert (m.unit, m.old, m.new) == (
        "hyxlab-a.timer",
        ("*-*-* 10:00:00 UTC",),
        ("*-*-* 17:10:00 UTC",),
    )
    assert m.fires(2000.0)
    # Never triggered (a stopped timer with no stamp, a timer that never ran).
    (never,) = tmc.moved_timers(repo, installed, last=lambda u: None, elapse=past)
    assert never.first_after is None and not never.fires(2000.0)
    assert "never triggered (no stamp)" in tmc.move_line(never, 2000.0)
    # A spec with no elapse after the trigger.
    (none,) = tmc.moved_timers(repo, installed, last=last, elapse=lambda s, b: None)
    assert not none.fires(2000.0) and "no elapse after it" in tmc.move_line(none, 2000.0)
    # Unchanged, not Persistent, or new (no installed copy): not a move at all.
    (repo / "hyxlab-a.timer").write_text((installed / "hyxlab-a.timer").read_text())
    assert tmc.moved_timers(repo, installed, last=last, elapse=past) == []
    (repo / "hyxlab-a.timer").write_text(_timer("*-*-* 17:10:00 UTC", "false"))
    assert tmc.moved_timers(repo, installed, last=last, elapse=past) == []
    (repo / "hyxlab-a.timer").write_text(_timer("*-*-* 17:10:00 UTC"))
    (installed / "hyxlab-a.timer").unlink()
    assert tmc.moved_timers(repo, installed, last=last, elapse=past) == []
    # Two specs: the EARLIEST first elapse decides.
    (installed / "hyxlab-a.timer").write_text(_timer("*-*-* 10:00:00 UTC"))
    (repo / "hyxlab-a.timer").write_text(_timer("A") + "OnCalendar=B\n")
    by_spec = {"A": 5000.0, "B": 1500.0}
    (two,) = tmc.moved_timers(repo, installed, last=last, elapse=lambda s, b: by_spec[s])
    assert two.first_after == 1500.0 and two.fires(2000.0)


def test_a_stopped_timer_is_read_from_its_stamp(tmp_path: Path, monkeypatch) -> None:
    """A stopped timer shows no `LastTriggerUSec`, and starting it reads the
    stamp: the same move behind a stop with an OLD stamp fired (arm Z0)."""

    class Shown:
        returncode = 0
        stdout = "LastTriggerUSec=\n"

    monkeypatch.setattr(tmc.subprocess, "run", lambda *a, **k: Shown())
    assert tmc.last_trigger("hyxlab-a.timer", tmp_path) is None
    stamp = tmp_path / "stamp-hyxlab-a.timer"
    stamp.touch()
    import os

    os.utime(stamp, (1796378400, 1796378400))
    assert tmc.last_trigger("hyxlab-a.timer", tmp_path) == 1796378400.0
    Shown.stdout = "LastTriggerUSec=@1796400000\n"
    assert tmc.last_trigger("hyxlab-a.timer", tmp_path) == 1796400000.0, "the manager's wins"
    Shown.stdout = "LastTriggerUSec=@0\n"
    assert tmc.last_trigger("hyxlab-a.timer", tmp_path) == 1796378400.0


def test_main_exits_3_only_when_a_move_would_fire(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, installed = _dirs(tmp_path, "*-*-* 10:00:00 UTC", "*-*-* 17:10:00 UTC")
    monkeypatch.setattr(tmc, "REPO_UNITS", repo)
    monkeypatch.setattr(tmc, "INSTALLED_UNITS", installed)
    monkeypatch.setattr(tmc, "last_trigger", lambda unit: 1000.0)
    monkeypatch.setattr(tmc, "first_elapse_after", lambda s, b: b + 1.0)
    assert tmc.main() == tmc.WOULD_FIRE == 3
    out = capsys.readouterr().out
    assert "WILL FIRE hyxlab-a.service" in out and "--fire-moved-timers" in out
    monkeypatch.setattr(tmc, "first_elapse_after", lambda s, b: 4e9)
    assert tmc.main() == 0
    assert "still ahead" in capsys.readouterr().out
    (repo / "hyxlab-a.timer").write_text((installed / "hyxlab-a.timer").read_text())
    assert tmc.main() == 0
    assert capsys.readouterr().out == "   no Persistent timer's OnCalendar moved\n"


def _python_stub(path: Path, log: Path, check_rc: int) -> None:
    """A dev-tree python that passes everything except the timer check."""
    path.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "python $*" >> "{log}"\n'
        f'case "$*" in *timer_move_check.py*) exit {check_rc} ;; esac\n'
        "exit 0\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.parametrize("mode", [(), ("--units-only",)])
def test_promote_refuses_before_it_moves_anything(sandbox, mode) -> None:  # noqa: F811
    run, log = sandbox
    _python_stub(log.parent / "dev" / ".venv" / "bin" / "python", log, check_rc=3)
    p = run(*mode)
    assert p.returncode == 3, (p.returncode, p.stdout, p.stderr)
    assert "== moved Persistent timers: would the reload fire one? ==" in p.stdout
    assert "refusing (timer check exit 3) -- nothing has been moved" in p.stderr
    ran = _ran(log)
    assert "timer_move_check.py" in ran
    for moved in ("git ", "cp ", "systemctl ", "pip "):
        assert moved not in ran.replace("python ", ""), (moved, ran)
    # A check that cannot run has not passed either.
    _python_stub(log.parent / "dev" / ".venv" / "bin" / "python", log, check_rc=1)
    assert run(*mode).returncode == 1


def test_the_override_and_the_clean_check_both_go_on(sandbox) -> None:  # noqa: F811
    run, log = sandbox
    _python_stub(log.parent / "dev" / ".venv" / "bin" / "python", log, check_rc=3)
    p = run("--fire-moved-timers")
    assert "--fire-moved-timers: proceeding" in p.stdout, p.stdout
    # The step after the check (the sandbox has no restart_decision.sh to go further).
    assert "diff --name-only HEAD main" in _ran(log), _ran(log)
    log.unlink()
    _python_stub(log.parent / "dev" / ".venv" / "bin" / "python", log, check_rc=0)
    p = run()
    assert "refusing" not in p.stderr and "diff --name-only HEAD main" in _ran(log)
    assert "--fire-moved-timers" in run("--help").stdout


def test_the_check_sits_between_the_gates_and_the_first_move() -> None:
    src = PROMOTE.read_text()
    full = src.index('echo "== tests (dev tree) =="')
    check = src.index("\ncheck_moved_timers\n", full)
    assert full < check < src.index("merge --ff-only main"), "after the suite, before the ff"
    units = src.index("tests/test_systemd_units.py tests/test_systemd_verify.py -q")
    assert (
        units
        < src.index("    check_moved_timers\n", units)
        < src.index("    install_units\n", units)
    )
