"""How many assistant turns this headless run has spent, against the launcher's cap.

`scripts/autoloop.sh` runs `claude -p --max-turns N`, and the CLI ends the
process at turn N wherever it is -- between a tool call and its result,
exit 1. A pass can read the wall deadline (`AUTOLOOP_DEADLINE`, `date +%s`)
but had no reading of this second budget, and both 2026-12-03 runs were cut
by it mid-work with over an hour of wall budget left (mistakes #269).

The count is taken from the run's own transcript: distinct assistant message
ids in the newest session file of this project. That is the CLI's own unit
as far as it was measured -- both cut runs read exactly 120 against
`--max-turns 120` -- and one message with five parallel tool calls is one
turn. Sub-agent (sidechain) messages are not the run's turns.

    python scripts/autoloop_turns.py            # turns: 34 used of 120 (86 left) ...

Stdlib only; reads one file, attaches nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path


def project_dir(root: Path, home: Path) -> Path:
    """Where the CLI keeps a project's session transcripts: the absolute
    project path with every `/` turned into `-`."""
    return home / ".claude" / "projects" / str(root.resolve()).replace("/", "-")


def newest_transcript(directory: Path) -> Path | None:
    files = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def turns_used(transcript: Path) -> int:
    ids: set[str] = set()
    with transcript.open(errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # the line being written right now
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            msg_id = (row.get("message") or {}).get("id")
            if msg_id:
                ids.add(msg_id)
    return len(ids)


def render(used: int, cap: int | None, transcript: Path, now: float) -> str:
    age = max(0.0, now - transcript.stat().st_mtime)
    src = f"session {transcript.stem[:8]}, transcript written {age:.0f}s ago"
    if cap is None:
        return (
            f"turns: {used} used, cap UNKNOWN (AUTOLOOP_MAX_TURNS unset: not under the"
            f" launcher, or under one that predates the export) -- {src}"
        )
    left = cap - used
    verdict = "" if left > 15 else " -- UNDER 15: commit what is in flight and end the turn"
    return f"turns: {used} used of {cap} ({left} left){verdict} -- {src}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=os.environ.get("AUTOLOOP_ROOT", os.getcwd()))
    ap.add_argument("--dir", default=None, help="transcript directory (default: derived)")
    args = ap.parse_args()
    directory = Path(args.dir) if args.dir else project_dir(Path(args.root), Path.home())
    transcript = newest_transcript(directory) if directory.is_dir() else None
    if transcript is None:
        print(f"turns: UNREAD -- no session transcript under {directory}")
        return 1
    cap_env = os.environ.get("AUTOLOOP_MAX_TURNS", "")
    cap = int(cap_env) if cap_env.isdigit() else None
    print(render(turns_used(transcript), cap, transcript, time.time()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
