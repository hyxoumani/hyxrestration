#!/usr/bin/env python3
"""Whose IO is the host's IO pressure: one window, two readings.

`/proc/pressure/io` (the digest's HOSTIO row) is every tenant's waiting on
every kind of IO -- a network mount included -- and cannot say whose it is.
On 2026-12-03 it read 19-33% of the day while the NVMe was 18% busy and the
stream daemon's own cgroup waited 0.2%: the waiting was one `cp` of a backup
slot to the NAS (mistakes: ops.md, HOSTIO).

    scripts/io_tenants.py 120            # who WAITED: each cgroup's io.pressure
    scripts/io_tenants.py 90 --bytes     # who MOVED bytes: /proc/<pid>/io by cgroup

Both read counters twice and difference them; nothing is attached or written.
`--bytes` sees only processes this user may read and prints the device total
from `/proc/diskstats` beside them, so an unreadable tenant shows as the gap.
"""

from __future__ import annotations

import argparse
import collections
import os
import re
import time
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")
USER_PREFIX = re.compile(r"^/user\.slice/user-\d+\.slice/user@\d+\.service/")
#: A cgroup whose own `some` moved less than this in the window is not listed.
MIN_WAIT_S = 0.05
MAX_DEPTH = 6


def parse_pressure(text: str) -> dict[str, int] | None:
    """`some ... total=<us>` / `full ... total=<us>` -> {"some": us, "full": us};
    None when either line is missing or unreadable (never a zero)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        m = re.search(r"\btotal=(\d+)", rest)
        if kind in ("some", "full") and m:
            out[kind] = int(m.group(1))
    return out if len(out) == 2 else None


def read_pressures(root: Path = CGROUP_ROOT) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for d, subdirs, files in os.walk(root):
        rel = d[len(str(root)) :] or "/"
        if rel.count("/") > MAX_DEPTH:
            subdirs[:] = []
            continue
        if "io.pressure" not in files:
            continue
        try:
            got = parse_pressure((Path(d) / "io.pressure").read_text())
        except OSError:
            continue
        if got:
            out[rel] = got
    return out


def waits(
    before: dict[str, dict[str, int]], after: dict[str, dict[str, int]]
) -> list[tuple[float, float, str]]:
    """(some s, full s, cgroup) for every cgroup read at both ends, largest first."""
    rows = [
        ((v["some"] - before[k]["some"]) / 1e6, (v["full"] - before[k]["full"]) / 1e6, k)
        for k, v in after.items()
        if k in before
    ]
    return sorted(rows, reverse=True)


def leaves(
    rows: list[tuple[float, float, str]], min_s: float = MIN_WAIT_S
) -> list[tuple[float, float, str]]:
    """The rows no waiting descendant explains: a slice's wait is its children's,
    so only a cgroup with no child above `min_s` names a tenant."""

    def has_waiting_child(path: str) -> bool:
        prefix = path.rstrip("/") + "/"
        return any(k != path and k.startswith(prefix) and some >= min_s for some, _, k in rows)

    return [r for r in rows if r[0] >= min_s and not has_waiting_child(r[2])]


def cgroup_key(cgroup: str) -> str:
    """A process's cgroup as a tenant name: the user manager's prefix and a
    trailing per-instance leaf (`/tasks`, a long hex id) removed."""
    key = USER_PREFIX.sub("", cgroup)
    return re.sub(r"/(tasks|[a-f0-9-]{20,})$", "", key)


def read_procs() -> dict[str, tuple[str, str, int, int]]:
    out: dict[str, tuple[str, str, int, int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            io = dict(line.split(": ") for line in (entry / "io").read_text().splitlines())
            cgroup = (entry / "cgroup").read_text().strip().split("::")[-1]
            comm = (entry / "comm").read_text().strip()
            out[entry.name] = (cgroup, comm, int(io["read_bytes"]), int(io["write_bytes"]))
        except (OSError, ValueError, KeyError):
            continue
    return out


def read_disks() -> dict[str, tuple[int, int, int]]:
    """Whole NVMe devices: (bytes read, bytes written, ms doing IO)."""
    out: dict[str, tuple[int, int, int]] = {}
    for line in Path("/proc/diskstats").read_text().splitlines():
        f = line.split()
        if len(f) > 12 and re.fullmatch(r"nvme\d+n\d+", f[2]):
            out[f[2]] = (int(f[5]) * 512, int(f[9]) * 512, int(f[12]))
    return out


def report_waits(secs: float) -> None:
    host0, before, t0 = (
        parse_pressure(Path("/proc/pressure/io").read_text()),
        read_pressures(),
        time.time(),
    )
    time.sleep(secs)
    host1, after, dt = (
        parse_pressure(Path("/proc/pressure/io").read_text()),
        read_pressures(),
        time.time() - t0,
    )
    if host0 and host1:
        some, full = ((host1[k] - host0[k]) / 1e6 for k in ("some", "full"))
        print(
            f"window {dt:.0f} s | host: some {some:.1f} s ({100 * some / dt:.1f}%), full {full:.1f} s ({100 * full / dt:.1f}%)"
        )
    print("cgroups by their OWN wait (no waiting child explains it):")
    for some, full, key in leaves(waits(before, after)):
        print(f"  some {some:6.1f} s ({100 * some / dt:5.1f}%)  full {full:6.1f} s  {key[-95:]}")


def report_bytes(secs: float) -> None:
    procs0, disks0, t0 = read_procs(), read_disks(), time.time()
    time.sleep(secs)
    procs1, disks1, dt = read_procs(), read_disks(), time.time() - t0
    for dev, now in disks1.items():
        r, w, ms = (now[i] - disks0.get(dev, now)[i] for i in range(3))
        print(
            f"device {dev}: read {r / 1e6 / dt:6.1f} MB/s  written {w / 1e6 / dt:6.1f} MB/s  busy {ms / 10 / dt:.0f}%"
        )
    agg: dict[str, list] = collections.defaultdict(lambda: [0, 0, set()])
    for pid, (cgroup, comm, r, w) in procs1.items():
        r0, w0 = procs0[pid][2:] if pid in procs0 else (0, 0)
        row = agg[cgroup_key(cgroup)]
        row[0] += r - r0
        row[1] += w - w0
        row[2].add(comm)
    read_b, written_b = sum(v[0] for v in agg.values()), sum(v[1] for v in agg.values())
    print(
        f"readable processes ({len(procs1)}): read {read_b / 1e6 / dt:6.1f} MB/s  written {written_b / 1e6 / dt:6.1f} MB/s over {dt:.0f} s"
    )
    for key, (r, w, comms) in sorted(agg.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
        if r + w < 1e6:
            break
        print(
            f"  {r / 1e6 / dt:6.2f} MB/s read  {w / 1e6 / dt:6.2f} MB/s written  {key[-70:]}  [{', '.join(sorted(comms))[:60]}]"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("seconds", type=float, help="length of the window")
    ap.add_argument("--bytes", action="store_true", help="bytes moved by cgroup, not waits")
    args = ap.parse_args()
    (report_bytes if args.bytes else report_waits)(args.seconds)


if __name__ == "__main__":
    main()
