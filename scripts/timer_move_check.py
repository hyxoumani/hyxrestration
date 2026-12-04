#!/usr/bin/env python3
"""Would installing the repo's timer units fire one at `daemon-reload`?

A `Persistent=true` timer whose OnCalendar moved fires its service at reload
whenever the new spec's first elapse AFTER THE TIMER'S LAST TRIGGER is already
past: systemd derives the next elapse from the last trigger, never from now
(mistakes #276, measured 2026-12-04 on a throwaway timer -- last trigger
yesterday, new time later than the old and still ahead today: fired). For the
12 h sweep or QA that is a surprise run against the live archives, and the
rule that was meant to prevent it was half wrong for seven weeks.

    scripts/timer_move_check.py            # repo scripts/systemd vs ~/.config/systemd/user

One line per timer whose OnCalendar differs from the installed copy; exit 3
when any of them would fire, 0 otherwise. `scripts/promote.sh` runs it before
it moves anything and refuses on 3 unless told `--fire-moved-timers`.

The last trigger is the manager's `LastTriggerUSec`, and for a timer that is
not running the mtime of its stamp file -- a stopped timer shows no last
trigger, and starting it reads the stamp (the same move behind a stop with an
old stamp fired too). No stamp and no trigger is a timer that never ran: its
first elapse is its first slot, measured 2026-10-17, and nothing fires.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

REPO_UNITS = Path(__file__).resolve().parents[1] / "scripts" / "systemd"
INSTALLED_UNITS = Path.home() / ".config" / "systemd" / "user"
STAMP_DIR = Path.home() / ".local" / "share" / "systemd" / "timers"
#: Exit code for "a reload would fire at least one moved timer".
WOULD_FIRE = 3

_NEXT_RE = re.compile(r"Next elapse: \w+ (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC")


@dataclass(frozen=True)
class Move:
    unit: str
    old: tuple[str, ...]
    new: tuple[str, ...]
    last_trigger: float | None
    #: The new spec's first elapse after the last trigger (None: never ran,
    #: or the spec has no elapse after it).
    first_after: float | None

    def fires(self, now: float) -> bool:
        return self.first_after is not None and self.first_after <= now


def timer_fields(text: str) -> tuple[tuple[str, ...], bool]:
    """(every OnCalendar value in file order, Persistent=true?)."""
    specs, persistent = [], False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("OnCalendar="):
            specs.append(line.partition("=")[2].strip())
        elif line.startswith("Persistent="):
            persistent = line.partition("=")[2].strip().lower() in ("true", "yes", "1", "on")
    return tuple(specs), persistent


def first_elapse_after(spec: str, base: float) -> float | None:
    """systemd's own arithmetic: the first elapse of `spec` after `base`."""
    proc = subprocess.run(
        ["systemd-analyze", "calendar", f"--base-time=@{int(base)}", spec],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "TZ": "UTC"},
    )
    m = _NEXT_RE.search(proc.stdout)
    if proc.returncode != 0 or m is None:
        return None  # a spec with no later elapse prints `Next elapse: never`
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp()


def last_trigger(unit: str, stamp_dir: Path = STAMP_DIR) -> float | None:
    """The manager's last trigger for a loaded timer, else its stamp's mtime."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "LastTriggerUSec", "--timestamp=unix"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        m = re.search(r"LastTriggerUSec=@(\d+)", proc.stdout)
        if m and int(m.group(1)) > 0:
            return float(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return (stamp_dir / f"stamp-{unit}").stat().st_mtime
    except OSError:
        return None


def moved_timers(
    repo: Path,
    installed: Path,
    last: Callable[[str], float | None] | None = None,
    elapse: Callable[[str, float], float | None] | None = None,
) -> list[Move]:
    """Every Persistent timer in `repo` whose OnCalendar differs from the
    installed copy. A timer with no installed copy is new, not moved."""
    last = last or last_trigger
    elapse = elapse or first_elapse_after
    out = []
    for path in sorted(repo.glob("*.timer")):
        new, persistent = timer_fields(path.read_text())
        try:
            old, _ = timer_fields((installed / path.name).read_text())
        except OSError:
            continue
        if not persistent or old == new:
            continue
        at = last(path.name)
        nexts = [] if at is None else [e for s in new if (e := elapse(s, at)) is not None]
        out.append(Move(path.name, old, new, at, min(nexts) if nexts else None))
    return out


def _z(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts, UTC):%m-%d %H:%M:%S}Z"


def move_line(m: Move, now: float) -> str:
    head = f"{m.unit}: OnCalendar {' + '.join(m.old) or '(none)'} -> {' + '.join(m.new)}"
    if m.last_trigger is None:
        return (
            f"{head}; never triggered (no stamp) -- nothing to catch up, the reload fires nothing"
        )
    if m.first_after is None:
        return f"{head}; last trigger {_z(m.last_trigger)}; no elapse after it -- the reload fires nothing"
    if m.fires(now):
        return (
            f"{head}; last trigger {_z(m.last_trigger)}; the new spec's first elapse after"
            f" it, {_z(m.first_after)}, is PAST -- daemon-reload WILL FIRE"
            f" {m.unit.removesuffix('.timer')}.service at once (mistakes #276)"
        )
    return (
        f"{head}; last trigger {_z(m.last_trigger)}; first elapse after it"
        f" {_z(m.first_after)}, still ahead -- the reload fires nothing"
    )


def remedy_lines(m: Move) -> list[str]:
    return [
        f"   to move it WITHOUT the run: systemctl --user stop {m.unit} && touch"
        f" {STAMP_DIR / ('stamp-' + m.unit)}  -- then promote again (measured: no fire)",
        "   to accept the run: scripts/promote.sh --fire-moved-timers",
    ]


def main() -> int:
    now = datetime.now(UTC).timestamp()
    moves = moved_timers(REPO_UNITS, INSTALLED_UNITS)
    if not moves:
        print("   no Persistent timer's OnCalendar moved")
        return 0
    rc = 0
    for m in moves:
        print("   " + move_line(m, now))
        if m.fires(now):
            rc = WOULD_FIRE
            for line in remedy_lines(m):
                print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main())
