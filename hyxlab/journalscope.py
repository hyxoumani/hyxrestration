"""The argv that scopes a `journalctl` read to this user's units -- in every
journal file the caller may read, never only the per-user one.

`journalctl --user` reads ONE file family, `user-<uid>*.journal`, and journald
splits a user's lines into it only while the persistent journal is open. On
2026-11-30 22:05:03Z the box booted on a disk at zero: `Failed to open system
journal: No space left on device`. journald kept recording into the runtime
journal under /run (volatile, and with no per-user split), so from that boot
every user unit's output was in the journal and every `--user` read returned
`-- No entries --`: the digest printed the stream's witness as `JOURNAL SILENT
... 1100.3 min` on a daemon logging every second, and the last line a `--user`
read could see was 2026-11-30 07:54:48Z (mistakes #258).

The same question without the file restriction is `--user-unit=X` (journalctl
builds the identical match -- the unit's own lines plus the manager's lines
ABOUT it, both pinned to this uid) and, for a read with no unit, the indexed
match `_UID=<uid>`, which is what makes a line land in the per-user file in
the first place. Both read the per-user files as well, so history is intact.

`tests/test_journal_scope.py` forbids `"--user"` in a journalctl argv.
"""

from __future__ import annotations

import os
from collections.abc import Iterable


def user_scope(args: Iterable[str] = ()) -> list[str]:
    """`args` with each `-u X` pair turned into `--user-unit=X`; when the read
    names no unit, the uid match is appended instead (a unit match already
    carries the uid)."""
    out: list[str] = []
    named = False
    it = iter(args)
    for a in it:
        if a == "-u":
            out.append(f"--user-unit={next(it)}")
            named = True
        else:
            out.append(a)
    if not named:
        out.append(f"_UID={os.getuid()}")
    return out
