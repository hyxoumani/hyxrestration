"""The digest reads a RUNNING unit's cgroup memory counters live.

`scripts/cgmem.sh` publishes `memory.events` at STOP, which covers oneshots
and covers a daemon only when it dies. A healthy daemon never stops (shadow
was 209h up on 2026-10-14), so until this pass its verdict -- `oom_kill`, and
whether `peak == cap` is reclaim or footprint -- was reachable only by hand.
These arms pin: the parse, the words the ops rule requires, that only BUSY
units are read, that a vanished cgroup is not a fault, and that the line and
the ATTENTION headline reach stdout.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from collector import health

STAT = "anon 166502400\nfile 731754496\nkernel 10366976\n"
EVENTS = "low 0\nhigh 0\nmax 37742\noom 0\noom_kill 0\noom_group_kill 0\nsock_throttled 0\n"


def test_parse_reads_anon_peak_cap_and_events() -> None:
    c = health.parse_cgmem("u.service", STAT, EVENTS, "2147549184\n", "2147483648\n")
    assert c == health.CgMem("u.service", 166502400, 2147549184, 2147483648, 37742, 0, 0)


def test_an_uncapped_unit_reads_cap_none_not_zero() -> None:
    c = health.parse_cgmem("u.service", STAT, EVENTS, "298000000", "max\n")
    assert c.cap is None
    assert "uncapped" in health.judge_cgmem(c).detail


def test_a_missing_counter_is_none_never_zero() -> None:
    c = health.parse_cgmem("u.service", None, None, None, None)
    assert c.anon is None and c.peak is None and c.max_events is None and c.oom_kill is None
    v = health.judge_cgmem(c)
    assert v.state == "CGMEM"
    assert "oom_kill ?" in v.detail


def test_peak_at_cap_is_worded_as_reclaim_not_a_kill() -> None:
    """ops.md: `MemoryPeak == cap` on a healthy I/O-heavy unit is page-cache
    reclaim. The number alone reads as a footprint; the line must say which."""
    c = health.parse_cgmem("hyxlab-stream.service", STAT, EVENTS, "2147549184", "2147483648")
    v = health.judge_cgmem(c)
    assert v.state == "CGMEM"
    assert "== cap" in v.detail
    assert "37742 reclaim events, not kills" in v.detail
    assert "anon 158M" in v.detail


def test_peak_under_cap_says_the_cap_was_never_reached() -> None:
    c = health.parse_cgmem(
        "hyxlab-simui.service", "anon 28721152\n", "max 0\noom_kill 0\n", "36012032", "1073741824"
    )
    assert "of cap 1.0G (cap never reached)" in health.judge_cgmem(c).detail


def test_an_oom_kill_is_the_fault_and_only_that() -> None:
    killed = health.parse_cgmem(
        "u.service", STAT, EVENTS.replace("oom_kill 0", "oom_kill 2"), "1", "1"
    )
    assert health.judge_cgmem(killed).state == "OOM-KILLED"
    # 37,742 reclaim events with zero kills is a healthy unit, not an alarm.
    assert health.judge_cgmem(health.parse_cgmem("u", STAT, EVENTS, "1", "1")).state == "CGMEM"


def test_read_cgmem_reads_the_four_files_under_the_root(tmp_path: Path) -> None:
    d = tmp_path / "user.slice" / "x.service"
    d.mkdir(parents=True)
    (d / "memory.stat").write_text(STAT)
    (d / "memory.events").write_text(EVENTS)
    (d / "memory.peak").write_text("5\n")
    (d / "memory.max").write_text("9\n")
    c = health.read_cgmem("x.service", "/user.slice/x.service", root=tmp_path)
    assert c == health.CgMem("x.service", 166502400, 5, 9, 37742, 0, 0)


def test_a_cgroup_that_vanished_between_show_and_read_is_none(tmp_path: Path) -> None:
    """A oneshot can stop between `systemctl show` and the read; its
    `cgmem.sh` line already published the verdict. Not a fault, not a raise."""
    assert health.read_cgmem("x.service", "/user.slice/gone.service", root=tmp_path) is None
    assert health.read_cgmem("x.service", "", root=tmp_path) is None


def test_a_cgroup_missing_one_file_still_reads(tmp_path: Path) -> None:
    d = tmp_path / "x.service"
    d.mkdir()
    (d / "memory.events").write_text(EVENTS)
    c = health.read_cgmem("x.service", "/x.service", root=tmp_path)
    assert c is not None and c.peak is None and c.max_events == 37742


def test_control_group_is_a_field_the_digest_asks_for() -> None:
    """`show` requests exactly `PROPS`; a field read but not requested comes
    back empty and every running unit silently reads as having no cgroup."""
    assert "ControlGroup" in health.PROPS


def test_only_busy_units_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    props = {
        "a.service": {"ActiveState": "active", "ControlGroup": "/a"},
        "b.service": {"ActiveState": "inactive", "ControlGroup": ""},
        "c.service": {"ActiveState": "deactivating", "ControlGroup": "/c"},
    }
    read: list[tuple[str, str]] = []
    monkeypatch.setattr(health, "show", lambda u: props[u])
    monkeypatch.setattr(
        health,
        "read_cgmem",
        lambda u, cg, root=None, uptime_s=None: (
            read.append((u, cg)) or health.CgMem(u, 1, 1, 1, 0, 0)
        ),
    )
    out = health.live_cgmem(list(props))
    assert read == [("a.service", "/a"), ("c.service", "/c")]
    assert [c.unit for c in out] == ["a.service", "c.service"]


def test_the_line_and_the_attention_headline_reach_stdout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict computed and not printed is the defect the digest exists to
    answer; an oom_kill on a daemon must also reach the ATTENTION list, since
    `Restart=always` hides it from the unit's own state."""
    monkeypatch.setattr(health, "report", lambda *a, **k: [])
    monkeypatch.setattr(health, "read_unit_failures", lambda units, hours=24: [])
    monkeypatch.setattr(health, "failure_history_lines", lambda *a, **k: [])
    monkeypatch.setattr(health, "drift_report", lambda: [])
    monkeypatch.setattr(health, "judge_qa", lambda *a, **k: "QA (stubbed)")
    monkeypatch.setattr(
        health,
        "live_cgmem",
        lambda units=None: [
            health.CgMem("hyxlab-stream.service", 160 * 2**20, 2**31, 2**31, 37742, 0),
            health.CgMem("hyxlab-shadow.service", 2**28, 2**30, 2**30, 986, 1),
        ],
    )
    health.main()
    out = capsys.readouterr().out
    assert "CGMEM      hyxlab-stream.service" in out
    assert "37742 reclaim events, not kills" in out
    assert "OOM-KILLED hyxlab-shadow.service" in out
    assert "ATTENTION: ['hyxlab-shadow.service']" in out


def test_sock_throttled_is_read_and_a_zero_is_a_measurement() -> None:
    """`memory.events` has one key that says reclaim had a COST: the kernel
    throttled the cgroup's sockets under memory pressure. `cgmem.sh` printed
    it at stop (441 on the stream's 10-10..10-14 run) and the live line
    dropped it, so the ops-rule wording -- reclaim, not kills -- stood for a
    run whose sockets were clamped 441 times."""
    c = health.parse_cgmem("hyxlab-stream.service", STAT, EVENTS, "2147549184", "2147483648")
    assert c.sock_throttled == 0
    assert "oom_kill 0, sock_throttled 0, " in health.judge_cgmem(c).detail


def test_a_nonzero_sock_throttled_is_worded_as_reclaim_with_a_cost() -> None:
    c = health.parse_cgmem(
        "hyxlab-stream.service",
        STAT,
        EVENTS.replace("sock_throttled 0", "sock_throttled 441"),
        "1",
        "1",
    )
    v = health.judge_cgmem(c)
    assert v.state == "CGMEM"  # cumulative over the run; the timed signal is streamd's own line
    assert "sock_throttled 441 (reclaim clamped its sockets)" in v.detail


def test_a_kernel_without_the_key_reads_unknown_not_zero() -> None:
    c = health.parse_cgmem("u", STAT, "max 0\noom_kill 0\n", "1", "2")
    assert c.sock_throttled is None
    assert "sock_throttled ?" in health.judge_cgmem(c).detail


PRESSURE = (
    "some avg10=0.00 avg60=0.00 avg300=0.00 total=141016\n"
    "full avg10=0.00 avg60=0.00 avg300=0.00 total=140367\n"
)


def test_psi_full_stall_is_read_and_shared_over_the_uptime() -> None:
    """`max` reclaim events are a count; `memory.pressure` is their COST.
    Measured 2026-10-14 15:07Z: the stream's 43,761 events (all at boot,
    flat 90s later at 833M file cache of 2G) were 0.14s of full stall over
    36 minutes. The line says the seconds and the share, so a reader can
    tell a boot burst from a daemon living under pressure."""
    c = health.parse_cgmem(
        "hyxlab-stream.service", STAT, EVENTS, "2147549184", "2147483648", PRESSURE, 2160.0
    )
    assert c.stall_full_us == 140367 and c.uptime_s == 2160.0
    assert health.judge_cgmem(c).detail.endswith("memory stall 0.1s (0.01% of 0.6h)")


def test_a_stall_over_an_unknown_uptime_prints_no_share() -> None:
    c = health.parse_cgmem("u", STAT, EVENTS, "1", "2", PRESSURE, None)
    d = health.judge_cgmem(c).detail
    assert d.endswith("memory stall 0.1s") and "%" not in d


def test_a_missing_pressure_file_reads_unknown_not_zero() -> None:
    c = health.parse_cgmem("u", STAT, EVENTS, "1", "2", None, 10.0)
    assert c.stall_full_us is None
    assert health.judge_cgmem(c).detail.endswith("memory stall ?")


def test_read_cgmem_reads_pressure_and_carries_the_uptime(tmp_path: Path) -> None:
    d = tmp_path / "x.service"
    d.mkdir()
    (d / "memory.events").write_text(EVENTS)
    (d / "memory.pressure").write_text(PRESSURE)
    c = health.read_cgmem("x.service", "/x.service", root=tmp_path, uptime_s=5.0)
    assert c is not None and c.stall_full_us == 140367 and c.uptime_s == 5.0


def test_live_cgmem_derives_the_uptime_from_active_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    props = {
        "a.service": {"ActiveState": "active", "ControlGroup": "/a", "ActiveEnterTimestamp": "@100"}
    }
    seen: dict = {}
    monkeypatch.setattr(health, "show", lambda u: props[u])
    monkeypatch.setattr(health._time, "time", lambda: 160.0)
    monkeypatch.setattr(
        health,
        "read_cgmem",
        lambda u, cg, root=None, uptime_s=None: (
            seen.update(up=uptime_s) or health.CgMem(u, 1, 1, 1, 0, 0)
        ),
    )
    health.live_cgmem(["a.service"])
    assert seen["up"] == 60.0


def test_a_running_oneshot_takes_its_base_from_the_main_process_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A oneshot is `activating` for its whole run and never enters `active`,
    so `ActiveEnterTimestamp` is empty for exactly the units (sweep,
    poly-sweep) whose stall share matters most -- poly-sweep read 28.0s with
    no share on the first smoke run."""
    props = {
        "s.service": {
            "ActiveState": "activating",
            "ControlGroup": "/s",
            "ActiveEnterTimestamp": "",
            "ExecMainStartTimestamp": "@40",
        }
    }
    seen: dict = {}
    monkeypatch.setattr(health, "show", lambda u: props[u])
    monkeypatch.setattr(health._time, "time", lambda: 100.0)
    monkeypatch.setattr(
        health,
        "read_cgmem",
        lambda u, cg, root=None, uptime_s=None: (
            seen.update(up=uptime_s) or health.CgMem(u, 1, 1, 1, 0, 0)
        ),
    )
    health.live_cgmem(["s.service"])
    assert seen["up"] == 60.0


# --- the unit's OWN io wait (2026-12-03) ------------------------------------
#
# HOSTIO printed `PRESSURED: 24 of 24 judged hour(s)` while a `cp` of a backup
# slot to the NAS waited on the network; the stream's own cgroup had waited
# 0.22% of its run. Verbatim `io.pressure` of hyxlab-stream.service, 21:07Z.

IO_PRESSURE = (
    "some avg10=0.08 avg60=0.08 avg300=0.12 total=238647419\n"
    "full avg10=0.08 avg60=0.08 avg300=0.11 total=231813134\n"
)


def test_the_units_own_io_wait_is_some_total_as_a_share_of_its_uptime() -> None:
    c = health.parse_cgmem(
        "hyxlab-stream.service", STAT, EVENTS, "1", "2", None, 107_640.0, IO_PRESSURE
    )
    assert c.io_some_us == 238_647_419  # `some`, not the `full` line's 231,813,134
    assert ", io wait 238.6s (0.22%), memory stall ?" in health.judge_cgmem(c).detail


def test_an_unread_io_pressure_is_a_question_mark_and_no_share_without_a_base() -> None:
    none = health.parse_cgmem("u", STAT, EVENTS, "1", "2", None, 10.0)
    assert none.io_some_us is None
    assert ", io wait ?, " in health.judge_cgmem(none).detail
    no_base = health.parse_cgmem("u", STAT, EVENTS, "1", "2", None, None, IO_PRESSURE)
    assert ", io wait 238.6s, " in health.judge_cgmem(no_base).detail
    garbled = health.parse_cgmem("u", STAT, EVENTS, "1", "2", None, 10.0, "some avg10=x\n")
    assert garbled.io_some_us is None


def test_the_io_wait_is_read_from_the_units_own_cgroup_file(tmp_path) -> None:
    d = tmp_path / "app.slice" / "u.service"
    d.mkdir(parents=True)
    (d / "memory.stat").write_text(STAT)
    (d / "memory.events").write_text(EVENTS)
    (d / "memory.peak").write_text("1\n")
    (d / "memory.max").write_text("2\n")
    (d / "io.pressure").write_text(IO_PRESSURE)
    c = health.read_cgmem("u.service", "/app.slice/u.service", root=tmp_path, uptime_s=1000.0)
    assert c is not None and c.io_some_us == 238_647_419
    (d / "io.pressure").unlink()
    c = health.read_cgmem("u.service", "/app.slice/u.service", root=tmp_path, uptime_s=1000.0)
    assert c is not None and c.io_some_us is None
