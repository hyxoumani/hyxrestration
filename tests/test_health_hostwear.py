"""The HOSTWEAR digest line: what the box writes to the archives' device.

ARCHBURN printed the stream daemon's writes against its archive's growth
(x65) for two days and nothing priced them against the drive. Measured
2026-12-04: 5.74 TB in the 3.43 d since boot on a drive rated for 1,200 TB
over five years -- 2.0 years at that rate -- with 64% charged to
`user.slice`, 36% to no cgroup at all (the filesystem's own metadata), and
the stream daemon 62% of `user.slice`'s rate.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from collector import health

TB = 10**12
GB = 10**9

MOUNTINFO = """\
40 1 0:33 /@ / rw,relatime shared:1 - btrfs /dev/nvme0n1p2 rw,compress=zstd:3,subvol=/@
33 40 0:37 / /tmp rw,nosuid,nodev shared:18 - tmpfs tmpfs rw,inode64
56 40 0:33 /@home /home rw,relatime shared:120 - btrfs /dev/nvme0n1p2 rw,subvol=/@home
68 40 8:1 / /boot rw,relatime shared:132 - vfat /dev/sda1 rw,fmask=0022
70 40 8:32 / /scratch rw,relatime shared:140 - xfs /dev/sdc rw
1480 40 0:251 / /mnt/nas rw,relatime shared:820 - autofs systemd-1 rw,fd=87
1755 1480 0:254 / /mnt/nas rw,relatime shared:830 - nfs4 nas:/export/sda rw,vers=4.2
1800 40 0:260 / /mnt/usb rw,relatime shared:840 - autofs systemd-1 rw,fd=90
1801 1800 8:17 / /mnt/usb rw,relatime shared:850 - ext4 /dev/sdb1 rw
1900 40 8:99 / /mnt/gone rw,relatime shared:860 - ext4 /dev/sdz1 rw
a line that is not a mount line
"""


def _sys(tmp_path):
    """A /sys/class/block of symlinks into a device tree, as the kernel lays
    it out: a partition is a directory INSIDE its whole disk's."""
    devices, block = tmp_path / "sys" / "devices", tmp_path / "sys" / "class" / "block"
    block.mkdir(parents=True)

    def disk(name: str, devno: str, parts: dict[str, str], model: str | None = None) -> None:
        d = devices / name
        d.mkdir(parents=True)
        (d / "dev").write_text(devno + "\n")
        if model is not None:
            (d / "device").mkdir()
            (d / "device" / "model").write_text(model + "            \n")
        (block / name).symlink_to(d)
        for part, pdev in parts.items():
            (d / part).mkdir()
            (d / part / "dev").write_text(pdev + "\n")
            (d / part / "partition").write_text(part[-1] + "\n")
            (block / part).symlink_to(d / part)

    disk("nvme0n1", "259:0", {"nvme0n1p2": "259:2"}, "Samsung SSD 990 EVO Plus 2TB")
    disk("sda", "8:0", {"sda1": "8:1"})
    disk("sdb", "8:16", {"sdb1": "8:17"})
    disk("sdc", "8:32", {})
    return block


def test_the_device_is_the_whole_disk_under_the_paths_filesystem(tmp_path) -> None:
    block = _sys(tmp_path)

    def dev(path: str):
        return health.block_device_of(path, MOUNTINFO, block)

    # THE MUTANT THIS KILLS: the partition's own devno -- no cgroup `io.stat`
    # carries a line for 259:2, so the row would read `unread` forever.
    assert dev("/home/devs/workspace/data") == ("nvme0n1", "259:0")
    assert dev("/") == ("nvme0n1", "259:0")
    # The longest mount point holding the path, by path component.
    assert dev("/boot/efi") == ("sda", "8:0")
    assert dev("/bootleg/efi") == ("nvme0n1", "259:0")
    # A filesystem on a whole disk has no parent to climb to.
    assert dev("/scratch/x") == ("sdc", "8:32")
    # Two mounts on one point: the LATER line is the one on top.
    assert dev("/mnt/usb/x") == ("sdb", "8:16")
    # Not a block device (an export whose last component NAMES one included),
    # or one /sys does not list: unread, never a guess.
    assert dev("/tmp/x") is None
    assert dev("/mnt/nas/x") is None
    assert dev("/mnt/gone/x") is None
    assert health.block_device_of("/home", "", block) is None


IO_STAT = """\
8:0 rbytes=1 wbytes=777 rios=1 wios=1 dbytes=0 dios=0
259:0 rbytes=34163373046784 wbytes={w} rios=347955649 wios=231389023 dbytes=1469311893504 dios=6569035
"""


def test_io_stat_is_read_for_the_one_device() -> None:
    text = IO_STAT.format(w=5743198635008)
    assert health.parse_io_stat(text, "259:0") == 5743198635008
    assert health.parse_io_stat(text, "8:0") == 777
    assert health.parse_io_stat(text, "259:2") is None  # not a prefix match either way
    assert health.parse_io_stat(text, "59:0") is None
    assert health.parse_io_stat("", "259:0") is None
    assert health.parse_io_stat("259:0 rbytes=5 rios=1\n", "259:0") is None


def _host(tmp_path, total: int | None, children: dict[str, int | None], uptime: str | None):
    block = _sys(tmp_path)
    root, proc = tmp_path / "cg", tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "mountinfo").write_text(MOUNTINFO)
    if uptime is not None:
        (proc / "uptime").write_text(uptime)
    root.mkdir()
    if total is not None:
        (root / "io.stat").write_text(IO_STAT.format(w=total))
    (root / "cgroup.procs").write_text("1\n")  # a file among the children
    for name, wrote in children.items():
        (root / name).mkdir()
        if wrote is not None:
            (root / name / "io.stat").write_text(IO_STAT.format(w=wrote))
    return {"root": root, "proc": proc, "sys_block": block}


def test_the_reader_splits_the_roots_bytes_by_child(tmp_path) -> None:
    kw = _host(
        tmp_path,
        5743 * GB,
        {"user.slice": 3685 * GB, "system.slice": 16 * GB, "idle.slice": 0, "dev.mount": None},
        "295944.02 5959631.89\n",
    )
    d = health.read_device_writes("/home/devs/data", **kw)
    assert d == health.DeviceWrites(
        "nvme0n1",
        "Samsung SSD 990 EVO Plus 2TB",
        pytest.approx(295944.02 / 86400),
        5743 * GB,
        {"system.slice": 16 * GB, "user.slice": 3685 * GB},
    )
    # A device with no model file is still read; the model is just unknown.
    assert health.read_device_writes("/boot", **kw).model == ""


def test_an_unread_half_is_none_never_a_zero(tmp_path) -> None:
    no_total = _host(tmp_path / "a", None, {"user.slice": 5 * GB}, "295944.02 1.0\n")
    assert health.read_device_writes("/home/x", **no_total) is None
    no_uptime = _host(tmp_path / "b", 9 * GB, {"user.slice": 5 * GB}, None)
    assert health.read_device_writes("/home/x", **no_uptime) is None
    garbled = _host(tmp_path / "c", 9 * GB, {"user.slice": 5 * GB}, "soon\n")
    assert health.read_device_writes("/home/x", **garbled) is None
    ok = _host(tmp_path / "d", 9 * GB, {"user.slice": 5 * GB}, "295944.02 1.0\n")
    assert health.read_device_writes("/tmp/x", **ok) is None  # tmpfs: no device
    assert health.read_device_writes("/home/x", **ok) is not None  # the guard on the four above
    assert "device writes unread" in health.device_writes_line(None)


D = health.DeviceWrites(
    "nvme0n1",
    "Samsung SSD 990 EVO Plus 2TB",
    3.43,
    5743 * GB,
    {"user.slice": 3685 * GB, "system.slice": 16 * GB},
)
STREAM = health.UnitWrites("hyxlab-stream.service", 41.4, 1327 * GB, 169 * GB)


def test_the_line_prices_the_rate_against_the_rating() -> None:
    line = health.device_writes_line(D, STREAM)
    assert line.startswith("nvme0n1 (Samsung SSD 990 EVO Plus 2TB): 5.74 TB written in the 3.43 d")
    assert "= 1.67 TB/day = 611 TB/year" in line
    # 1,200 TB at 611 TB/year is 1.96 y; the 5-year term over that is x2.5.
    assert "rated 1,200 TB written over 5 y, which this rate spends in 2.0 y from new" in line
    assert "OVER THE WARRANTY'S PACE x2.5" in line
    assert "wear to date is SMART's" in line
    # Largest first; what no child was charged is the remainder, named.
    assert "by cgroup: user.slice 64.2%, system.slice 0.3%, charged to no cgroup 35.6%" in line
    # (1327 - 169) GB in 41.4 h is 671 GB/day; user.slice's 3685 GB / 3.43 d is 1074.
    assert "hyxlab-stream.service 671 GB/day over its 41.4 h run = 62% of user.slice's 1074" in line
    assert "over different spans" in line


def test_every_input_moves_the_line() -> None:
    # #95: bump each field of a real reading and the rendered line must change.
    base = health.device_writes_line(D, STREAM)
    seen = {base}
    for bump in (
        {"name": "sda"},
        {"model": "Samsung SSD 990 EVO Plus 4TB"},
        {"days": 6.86},
        {"total_b": 6000 * GB},
        {"by_child": {"user.slice": 3000 * GB, "system.slice": 16 * GB}},
        {"by_child": {"user.slice": 3685 * GB, "system.slice": 160 * GB}},
    ):
        seen.add(health.device_writes_line(replace(D, **bump), STREAM))
    for bump in ({"unit": "x.service"}, {"hours": 80.0}, {"wrote_b": 900 * GB}, {"cancelled_b": 0}):
        seen.add(health.device_writes_line(D, replace(STREAM, **bump)))
    assert len(seen) == 11


def test_a_rate_inside_the_warrantys_pace_is_not_flagged() -> None:
    # 0.5 TB/day is 182.5 TB/year: 1,200 TB lasts 6.6 y, past the 5-year term.
    slow = replace(D, total_b=int(0.5 * 3.43 * TB), by_child={})
    line = health.device_writes_line(slow)
    assert "spends in 6.6 y from new -- inside the warranty's pace (x0.8)" in line
    assert "OVER" not in line
    # The rating table is an input: a model it does not hold prints no horizon.
    unknown = health.device_writes_line(replace(D, model="WD Something 1TB"), STREAM)
    assert "no rated endurance on file for this model" in unknown
    assert "rated 1,200" not in unknown and "PACE" not in unknown
    assert "by cgroup: user.slice 64.2%" in unknown  # the split does not need a rating
    custom = health.device_writes_line(D, rated={D.model: (600, 3)})
    assert "rated 600 TB written over 3 y, which this rate spends in 1.0 y from new" in custom
    assert "OVER THE WARRANTY'S PACE x3.1" in custom
    assert health.device_writes_line(replace(D, model="")).startswith("nvme0n1: 5.74 TB")


def test_a_young_boot_is_unresolved_not_a_rate() -> None:
    young = replace(D, days=5.9 / 24, total_b=40 * GB)
    line = health.device_writes_line(young, STREAM)
    assert line == (
        "nvme0n1 (Samsung SSD 990 EVO Plus 2TB): unresolved "
        "(0.04 TB written, booted only 5.9 h ago)"
    )
    assert "TB/day" in health.device_writes_line(replace(young, days=6.0 / 24), STREAM)
    assert "unresolved" in health.device_writes_line(replace(D, total_b=0), STREAM)


def test_the_stream_clause_needs_both_halves_measured() -> None:
    def clause(d: health.DeviceWrites, s: health.UnitWrites | None) -> bool:
        return "of user.slice's" in health.device_writes_line(d, s)

    assert clause(D, STREAM)
    assert not clause(D, None)
    assert not clause(D, health.UnitWrites("hyxlab-stream.service"))  # not running
    assert not clause(D, replace(STREAM, hours=0.9))  # this run is its boot
    assert clause(D, replace(STREAM, hours=1.0))
    assert not clause(replace(D, by_child={"system.slice": 16 * GB}), STREAM)
    # Bytes deleted before writeback never reached the device.
    assert "671 GB/day" in health.device_writes_line(D, STREAM)
    assert "769 GB/day" in health.device_writes_line(D, replace(STREAM, cancelled_b=0))


def test_the_digest_prints_the_row_from_the_one_renderer(capsys, monkeypatch) -> None:
    # The live reader on the real tree (or its absence) never raises.
    live = health.read_device_writes()
    assert live is None or live.total_b >= 0
    monkeypatch.setattr(health, "read_device_writes", lambda: D)
    monkeypatch.setattr(health, "read_unit_writes", lambda: STREAM)
    monkeypatch.setattr(health, "read_archive_burns", lambda now: [])
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostfs", lambda: health.HostFs(8 * GB, 2000 * GB))
    monkeypatch.setattr(health, "read_kubelet_window", lambda: None)
    health.main()
    rows = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    names = [ln.split()[0] for ln in rows]
    assert names.count("HOSTWEAR") == 1
    i = names.index("HOSTWEAR")
    assert (names[i - 1], names[i + 1]) == ("ARCHBURN", "RAWFRAMES")
    # The stream's writes are ONE read shared with ARCHBURN's clause.
    assert rows[i].startswith("HOSTWEAR   (host)")
    assert rows[i].endswith("  " + health.device_writes_line(D, STREAM))
