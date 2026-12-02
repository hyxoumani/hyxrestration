"""The ARCHBURN digest line: how much of the disk's burn is our own archives.

HOSTFS reads the filesystem's net fall and cannot say whose it is. On
2026-11-22 a pass read free space going flat after the raw-frame copy
yielded and called the raw copy the whole burn; a sibling job was handing
space back while the stream archive kept growing 0.4 GB/h (mistakes #234).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from collector import health

NOW = datetime(2026, 11, 22, 14, 40, tzinfo=UTC)
GB = 10**9


def _pts(live: int, *slots: tuple[float, int]) -> list[tuple[datetime, int]]:
    return [(NOW, live)] + [(NOW - timedelta(hours=h), size) for h, size in slots]


def test_growth_is_read_against_the_newest_slot() -> None:
    # THE MUTANT THIS KILLS: min(slots) -- a week of growth over a week is
    # the average, and the day the rate changes is the day it is read.
    b = health.archive_burn("a.duckdb", _pts(430 * GB, (11.0, 426 * GB), (35.0, 410 * GB)), NOW)
    assert b.hours == pytest.approx(11.0)
    assert b.grew_b == 4 * GB


def test_a_slot_too_young_or_absent_is_unresolved_not_zero() -> None:
    young = health.archive_burn("a.duckdb", _pts(430 * GB, (0.5, 429 * GB)), NOW)
    assert young.grew_b is None and young.hours == pytest.approx(0.5)
    assert health.archive_burn("a.duckdb", _pts(430 * GB), NOW) == health.ArchiveBurn("a.duckdb")
    no_live = [(NOW - timedelta(hours=5), 400 * GB)]
    assert health.archive_burn("a.duckdb", no_live, NOW) == health.ArchiveBurn("a.duckdb")
    line = health.archive_burn_line([young, health.ArchiveBurn("b.duckdb")], 4 * GB)
    assert "a.duckdb unresolved (newest slot only 30 min old)" in line
    assert "b.duckdb unresolved (no backup slot or live file readable)" in line
    assert "ours" not in line and "fills" not in line  # nothing measured, nothing summed


def test_the_line_sums_the_rates_and_prices_the_free_space() -> None:
    burns = [
        health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB),
        health.ArchiveBurn("hyxlab.duckdb", 10.0, 1 * GB),
    ]
    line = health.archive_burn_line(burns, 5 * GB)
    assert "hyxstream.duckdb +4.00 GB in 10.0 h (+0.40 GB/h)" in line
    assert "hyxlab.duckdb +1.00 GB in 10.0 h (+0.10 GB/h)" in line
    assert "ours 0.50 GB/h = 12.0 GB/day" in line
    assert "alone it fills the 5.0 GB free in 10.0 h" in line
    assert "lower bound" in line
    # #95: every input moves the rendered line.
    seen = {line}
    for i in range(2):
        for bump in ({"hours": 20.0}, {"grew_b": 8 * GB}, {"name": "x.duckdb"}):
            changed = list(burns)
            changed[i] = health.ArchiveBurn(**{**burns[i].__dict__, **bump})
            seen.add(health.archive_burn_line(changed, 5 * GB))
    seen.add(health.archive_burn_line(burns, 6 * GB))
    assert len(seen) == 8
    assert health.archive_burn_line(burns, None).endswith("free space unread")


def test_an_unread_archive_is_named_and_the_sum_says_it_is_partial() -> None:
    burns = [
        health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB),
        health.ArchiveBurn("hyxlab.duckdb"),
    ]
    line = health.archive_burn_line(burns, 4 * GB)
    assert "ours 0.40 GB/h = 9.6 GB/day (1 archive(s) left out)" in line
    assert "fills the 4.0 GB free in 10.0 h" in line


def test_a_shrinking_archive_prints_no_time_to_full() -> None:
    line = health.archive_burn_line([health.ArchiveBurn("a.duckdb", 10.0, -2 * GB)], 4 * GB)
    assert "a.duckdb -2.00 GB in 10.0 h (-0.20 GB/h)" in line
    assert line.endswith("not growing") and "fills" not in line


def test_each_archive_is_read_against_its_own_slots(tmp_path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    sizes = {"hyxstream": (900, 700, 400), "hyxlab": (300, 250, 100)}
    dbs = []
    for stem, (live, sun, sat) in sizes.items():
        p = tmp_path / f"{stem}.duckdb"
        p.write_bytes(b"x" * live)
        dbs.append(str(p))
        for day, size, age_h in (("Sun", sun, 10), ("Sat", sat, 34)):
            s = slots / f"{stem}.{day}.duckdb"
            s.write_bytes(b"x" * size)
            ts = (NOW - timedelta(hours=age_h)).timestamp()
            os.utime(s, (ts, ts))
    got = health.read_archive_burns(NOW, tuple(dbs), slots)
    assert [(b.name, b.grew_b) for b in got] == [("hyxstream.duckdb", 200), ("hyxlab.duckdb", 50)]
    assert all(b.hours == pytest.approx(10.0) for b in got)


def test_the_digest_prints_the_row_from_the_one_renderer(capsys, monkeypatch) -> None:
    # The live reader on the real tree (or its absence) never raises.
    assert len(health.read_archive_burns(NOW)) == len(health.ARCHBURN_DBS)
    burns = [health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB)]
    monkeypatch.setattr(health, "read_archive_burns", lambda now: burns)
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostfs", lambda: health.HostFs(8 * GB, 2000 * GB))
    monkeypatch.setattr(health, "read_kubelet_window", lambda: None)
    health.main()
    rows = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    names = [ln.split()[0] for ln in rows]
    assert names.count("ARCHBURN") == 1
    i = names.index("ARCHBURN")
    assert (names[i - 1], names[i + 1]) == ("ENOSPC", "RAWFRAMES")
    assert rows[i].startswith("ARCHBURN   (host)")
    # The free space is the HOSTFS reading of the same run, not a second stat.
    assert health.archive_burn_line(burns, 8 * GB) in rows[i]
    assert "fills the 8.0 GB free in 20.0 h" in rows[i]


# --------------------------------------------------------------------------
# what the stream daemon WRITES for that growth (2026-12-02)
#
# 348 GB written in an 11.7 h run for an archive that grew 0.40 GB/h: each
# flush's checkpoint rewrites the row-group metadata of every table it touched
# (~123 MB a flush at 19.6B `book_events` rows), and no line said so in bytes.
# --------------------------------------------------------------------------

PROC_IO = """rchar: 2031816590392
wchar: 345628497093
syscr: 8440598
syscw: 1693514
read_bytes: 909094912
write_bytes: {w}
cancelled_write_bytes: {c}
"""


def _unit_tree(tmp_path, ios: dict[str, str | None]):
    """A cgroup with `ios`' pids and a /proc holding each pid's io (None: the
    process is listed but its io file is gone -- it exited between the reads)."""
    root, proc = tmp_path / "cg", tmp_path / "proc"
    cg = root / "user.slice" / "hyxlab-stream.service"
    cg.mkdir(parents=True)
    (cg / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in ios))
    for pid, text in ios.items():
        (proc / pid).mkdir(parents=True)
        if text is not None:
            (proc / pid / "io").write_text(text)
    return root, proc


def _props(monkeypatch, hours: float, state: str = "active") -> dict[str, str]:
    monkeypatch.setattr(health._time, "time", lambda: 1_000_000.0 + hours * 3600)
    return {
        "ActiveState": state,
        "ActiveEnterTimestamp": "@1000000",  # `show` asks for --timestamp=unix
        "ControlGroup": "/user.slice/hyxlab-stream.service",
    }


def test_proc_io_is_parsed_and_an_empty_read_is_none() -> None:
    assert health.parse_proc_io(PROC_IO.format(w=348, c=39)) == (348, 39)
    assert health.parse_proc_io("") is None
    assert health.parse_proc_io("rchar: 5\n") is None


def test_the_units_writes_are_summed_over_its_processes(tmp_path, monkeypatch) -> None:
    root, proc = _unit_tree(
        tmp_path,
        {"11": PROC_IO.format(w=300 * GB, c=30 * GB), "12": PROC_IO.format(w=48 * GB, c=9 * GB)},
    )
    w = health.read_unit_writes(root=root, proc=proc, props=_props(monkeypatch, 11.7))
    assert (w.wrote_b, w.cancelled_b) == (348 * GB, 39 * GB)
    assert w.hours == pytest.approx(11.7)


def test_a_process_that_exited_between_the_reads_is_left_out(tmp_path, monkeypatch) -> None:
    root, proc = _unit_tree(tmp_path, {"11": PROC_IO.format(w=300 * GB, c=0), "12": None})
    w = health.read_unit_writes(root=root, proc=proc, props=_props(monkeypatch, 2.0))
    assert w.wrote_b == 300 * GB


def test_an_unread_unit_is_unread_never_zero(tmp_path, monkeypatch) -> None:
    root, proc = _unit_tree(tmp_path, {"11": None})
    unreadable = health.read_unit_writes(root=root, proc=proc, props=_props(monkeypatch, 2.0))
    stopped = health.read_unit_writes(
        root=root, proc=proc, props=_props(monkeypatch, 2.0, state="inactive")
    )
    for w in (unreadable, stopped):
        assert w.wrote_b is None
        assert "device writes unread" in health.unit_writes_clause(w, [])


def test_the_clause_prices_the_writes_against_the_archives_growth() -> None:
    w = health.UnitWrites("hyxlab-stream.service", 10.0, 340 * GB, 40 * GB)
    burns = [
        health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB),
        health.ArchiveBurn("hyxlab.duckdb", 10.0, 1 * GB),
    ]
    line = health.unit_writes_clause(w, burns)
    # What reached the device is write_bytes MINUS the cancelled bytes.
    assert "wrote 300.0 GB to the device in the 10.0 h of this run" in line
    assert "(30.0 GB/h = 720 GB/day; 40.0 GB more was deleted before writeback)" in line
    # ...against the STREAM archive's growth alone, not the sum of both.
    assert "x75 the +0.40 GB/h its archive grew" in line
    # #95: every input moves the rendered clause.
    seen = {line}
    for bump in ({"hours": 20.0}, {"wrote_b": 400 * GB}, {"cancelled_b": 10 * GB}, {"unit": "x"}):
        seen.add(health.unit_writes_clause(health.UnitWrites(**{**w.__dict__, **bump}), burns))
    for bump in ({"hours": 4.0}, {"grew_b": 8 * GB}):
        changed = [health.ArchiveBurn(**{**burns[0].__dict__, **bump}), burns[1]]
        seen.add(health.unit_writes_clause(w, changed))
    assert len(seen) == 7


def test_a_young_run_or_an_unread_archive_prints_no_rate_or_ratio() -> None:
    burns = [health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB)]
    young = health.UnitWrites("hyxlab-stream.service", 0.4, 30 * GB, 1 * GB)
    assert "unresolved (this run is only 24 min old)" in health.unit_writes_clause(young, burns)
    w = health.UnitWrites("hyxlab-stream.service", 10.0, 340 * GB, 40 * GB)
    for unread in ([], [health.ArchiveBurn("hyxstream.duckdb")]):
        line = health.unit_writes_clause(w, unread)
        assert "30.0 GB/h" in line
        assert line.endswith("its archive's growth is unread, so no ratio")
    shrinking = [health.ArchiveBurn("hyxstream.duckdb", 10.0, -1 * GB)]
    assert "no ratio" in health.unit_writes_clause(w, shrinking)


def test_the_digest_row_carries_the_clause_from_the_one_renderer(capsys, monkeypatch) -> None:
    burns = [health.ArchiveBurn("hyxstream.duckdb", 10.0, 4 * GB)]
    w = health.UnitWrites("hyxlab-stream.service", 10.0, 340 * GB, 40 * GB)
    monkeypatch.setattr(health, "read_archive_burns", lambda now: burns)
    monkeypatch.setattr(health, "read_unit_writes", lambda: w)
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostfs", lambda: health.HostFs(8 * GB, 2000 * GB))
    monkeypatch.setattr(health, "read_kubelet_window", lambda: None)
    health.main()
    row = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("ARCHBURN"))
    assert row.endswith(" | " + health.unit_writes_clause(w, burns))
