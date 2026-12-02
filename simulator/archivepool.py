"""The pool a one-pass reader of the stream archive (or a slot of it) wants.

Its own module so a reader that needs only this -- `run_xvenue_fed`, which a
unit runs -- does not import `simulator.queuescore` and everything a maker
report reaches. `queuescore.archive_pool` is this function, re-exported.
"""

from __future__ import annotations

from pathlib import Path

from hyxlab.store import spill_cap

ARCHIVE_POOL = "1GiB"


def archive_pool(conn, stream_db: str | Path) -> None:
    """Lower a one-pass archive reader's DuckDB pool to `ARCHIVE_POOL`.

    The pool is a cache a single pass never re-reads; at the cgroup-derived
    default (half the cap) it put the econ bracket's hold 139 MB under a 4G
    unit, and at 1 GiB the same hold peaks 1 GiB lower in the same time
    (`bookreplay.copy_out`, mistakes #191). The spill bound follows the
    limit it is derived from."""
    conn.execute(f"SET memory_limit = '{ARCHIVE_POOL}'")
    spill_cap(conn, stream_db)
