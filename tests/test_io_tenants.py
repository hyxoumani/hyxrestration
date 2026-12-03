"""`scripts/io_tenants.py`: naming the tenant behind the host's IO pressure.

Fixture numbers are the 2026-12-03 21:04Z window (120 s): the host read 35.7%
stalled, the Chromium app scope waited 56.7 s and the stream daemon 0.2 s.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("io_tenants", REPO / "scripts" / "io_tenants.py")
io_tenants = importlib.util.module_from_spec(spec)
spec.loader.exec_module(io_tenants)

APP = "/user.slice/user-1000.slice/user@1000.service/app.slice"


def _p(some: int, full: int) -> dict[str, int]:
    return {"some": some, "full": full}


def test_a_pressure_file_is_its_two_totals_or_nothing() -> None:
    text = (
        "some avg10=0.08 avg60=0.08 avg300=0.12 total=238647419\n"
        "full avg10=0.08 avg60=0.08 avg300=0.11 total=231813134\n"
    )
    assert io_tenants.parse_pressure(text) == _p(238647419, 231813134)
    assert io_tenants.parse_pressure(text.splitlines()[0]) is None  # no `full` line
    assert io_tenants.parse_pressure("some avg10=0.00 total=x\nfull total=1\n") is None
    assert io_tenants.parse_pressure("") is None


def test_the_tenant_is_the_cgroup_no_waiting_child_explains() -> None:
    before = {
        "/": _p(0, 0),
        "/user.slice": _p(0, 0),
        f"{APP}/app-org.chromium.Chromium-12448.scope": _p(0, 0),
        f"{APP}/hyxlab-stream.service": _p(1_000_000, 0),
        f"{APP}/hyxlab-shadow.service": _p(5, 5),
        "/gone-at-the-end.scope": _p(0, 0),
    }
    after = {
        "/": _p(42_800_000, 41_500_000),
        "/user.slice": _p(40_900_000, 39_500_000),
        f"{APP}/app-org.chromium.Chromium-12448.scope": _p(56_700_000, 56_700_000),
        f"{APP}/hyxlab-stream.service": _p(1_200_000, 150_000),
        f"{APP}/hyxlab-shadow.service": _p(5, 5),
        "/new-in-the-window.scope": _p(9_000_000, 9_000_000),
    }
    rows = io_tenants.waits(before, after)
    assert rows[0] == (56.7, 56.7, f"{APP}/app-org.chromium.Chromium-12448.scope")
    assert len(rows) == 5  # only cgroups read at BOTH ends are differenced
    got = io_tenants.leaves(rows)
    assert [(round(s, 1), k.rsplit("/", 1)[-1]) for s, _, k in got] == [
        (56.7, "app-org.chromium.Chromium-12448.scope"),
        (0.2, "hyxlab-stream.service"),
    ]
    # with no child above the floor a slice is itself the tenant
    alone = io_tenants.leaves([(3.0, 3.0, "/system.slice"), (0.01, 0.0, "/system.slice/x")])
    assert alone == [(3.0, 3.0, "/system.slice")]


def test_a_process_cgroup_is_named_by_its_unit_not_its_instance() -> None:
    assert (
        io_tenants.cgroup_key(f"{APP}/hyxlab-stream.service") == "app.slice/hyxlab-stream.service"
    )
    assert (
        io_tenants.cgroup_key("/kubepods.slice/pod1/0123456789abcdef0123456789abcdef")
        == "/kubepods.slice/pod1"
    )
    assert io_tenants.cgroup_key("/system.slice/containerd.service/tasks") == (
        "/system.slice/containerd.service"
    )
