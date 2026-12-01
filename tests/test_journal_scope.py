"""A journal read about this user's units must not be pinned to the per-user
journal FILE (mistakes #258). journald fills `user-<uid>.journal` only while
the persistent journal is open; on 2026-11-30 22:05:03Z it could not open it
(`Failed to open system journal: No space left on device`), recorded every
user unit into the runtime journal instead, and every `journalctl --user`
read in the digest and in QA returned nothing for a box that was logging."""

from __future__ import annotations

import ast
import os
from pathlib import Path

from hyxlab.journalscope import user_scope

REPO = Path(__file__).resolve().parents[1]
PACKAGES = ("collector", "simulator", "strategies", "hyxlab", "scripts")


def test_unit_pairs_become_user_unit_matches():
    assert user_scope(["-u", "a.service", "--utc", "-u", "b.service"]) == [
        "--user-unit=a.service",
        "--utc",
        "--user-unit=b.service",
    ]


def test_a_read_naming_no_unit_is_pinned_to_the_uid():
    assert user_scope(["--grep=HTTP 429", "-o", "json"]) == [
        "--grep=HTTP 429",
        "-o",
        "json",
        f"_UID={os.getuid()}",
    ]
    assert user_scope() == [f"_UID={os.getuid()}"]


def test_no_scope_flag_survives():
    for args in (["-u", "x.service"], [], ["-o", "cat"]):
        assert "--user" not in user_scope(args)
        assert "-u" not in user_scope(args)


def _file_pinned_reads(source: str) -> list[int]:
    """Line numbers of list literals that are a journalctl argv carrying
    `--user` as its own element."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List):
            continue
        consts = {e.value for e in node.elts if isinstance(e, ast.Constant)}
        if "journalctl" in consts and "--user" in consts:
            hits.append(node.lineno)
    return hits


def test_the_scan_sees_the_shape_it_forbids():
    assert _file_pinned_reads('x = ["journalctl", "--user", "-u", unit]\n') == [1]
    assert _file_pinned_reads('x = ["systemctl", "--user", "show", unit]\n') == []
    assert _file_pinned_reads('x = ["journalctl", *user_scope(["-u", unit])]\n') == []


def test_no_module_reads_only_the_per_user_journal_file():
    offenders = []
    files = [p for pkg in PACKAGES for p in sorted((REPO / pkg).rglob("*.py"))]
    assert len(files) > 50
    for path in files:
        for line in _file_pinned_reads(path.read_text()):
            offenders.append(f"{path.relative_to(REPO)}:{line}")
    assert offenders == [], (
        "journalctl --user reads one file family and is empty whenever journald "
        f"could not open it; build the argv with hyxlab.journalscope.user_scope: {offenders}"
    )


def test_every_journalctl_argv_that_names_a_user_unit_goes_through_the_helper():
    """The mirror: a bare `-u hyxlab-*` WITHOUT `--user` asks for a SYSTEM
    unit of that name and is empty for a different reason. Every journalctl
    argv literal here either carries `user_scope(...)` or reads a system
    source (the kernel ring, NetworkManager, the kubelet)."""
    bare = set()
    for pkg in PACKAGES:
        for path in sorted((REPO / pkg).rglob("*.py")):
            for fn in ast.walk(ast.parse(path.read_text())):
                if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                for node in ast.walk(fn):
                    if not isinstance(node, ast.List):
                        continue
                    consts = [e.value for e in node.elts if isinstance(e, ast.Constant)]
                    if "journalctl" not in consts:
                        continue
                    scoped = any(
                        isinstance(e, ast.Starred)
                        and isinstance(e.value, ast.Call)
                        and getattr(e.value.func, "id", "") == "user_scope"
                        for e in node.elts
                    )
                    if not scoped:
                        bare.add(f"{path.relative_to(REPO)}::{fn.name}")
    assert bare == SYSTEM_READS, sorted(bare ^ SYSTEM_READS)


# journalctl argv literals that read a SYSTEM source by design. A new line here
# is a claim that the read is not about one of this user's units.
SYSTEM_READS: set[str] = {
    "collector/health.py::_journal_window",  # NetworkManager and `-k`
    "collector/health.py::read_kernel_oom",  # `-k`
    "collector/health.py::read_kernel_oom_window",  # `-k`
    "collector/health.py::read_kubelet_window",  # the kubelet's system unit
}
