"""Refuse a write to a DuckDB archive BEFORE it starts when the filesystem is
nearly full, instead of letting the kernel refuse it halfway.

Measured 2026-11-30 06:18:27Z (mistakes #257): a checkpoint of
`data/hyxlab.duckdb` rewrites a whole 256 KiB metadata block in place; the
disk reached zero mid-block and left the checksum page of one version beside
sub-blocks of another. Every in-use byte was intact and six tables were
unreadable until the checksum was rewritten by hand. ENOSPC from the kernel
arrives at an arbitrary byte; a refusal here arrives between writes.

The refusal is an `OSError(ENOSPC)`, so its text carries what every existing
full-disk reader already keys on (`collector.sweep.is_disk_full`): a caller
that waits for space on a real ENOSPC waits on this one unchanged.

The floor is far above one burst (the largest flush stages tens of MB) and
far below the 2 GiB the sweeps wait for before resuming
(`collector.sweep.DISK_FULL_RESUME_B`), so a writer that resumed does not
immediately refuse again. Other tenants burn ~0.5 MB/s here: the floor is
minutes of their writing, which is the point -- the check and the write are
not atomic, and the margin is what covers the gap.
"""

from __future__ import annotations

import errno
import os

FLOOR_B = 1024**3


class DiskFloorRefused(OSError):
    """The write was not started: free space is under the floor."""


def fs_free_b(db: str) -> int:
    st = os.statvfs(os.path.dirname(os.path.abspath(db)))
    return st.f_bavail * st.f_frsize


def refuse_below_floor(db: str, *, floor_b: int = FLOOR_B, free=None) -> int:
    """Free bytes on `db`'s filesystem, or raise `DiskFloorRefused` when that
    is under `floor_b`. A filesystem that cannot be read refuses nothing:
    the write itself is then the only witness, as it was before."""
    try:
        got = int((free or fs_free_b)(db))
    except OSError:
        return -1
    if got < floor_b:
        raise DiskFloorRefused(
            errno.ENOSPC,
            "No space left on device (refused BEFORE the write:"
            f" {got / 1e9:.2f} GB free is under the {floor_b / 1e9:.2f} GB floor)",
            db,
        )
    return got
