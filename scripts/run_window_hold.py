#!/usr/bin/env python3
"""What the stream daemon's flush hold did under a unit's runs, run by run.

The digest's STREAMHOLD row places a flush of 15 s or more against the batch
runs it overlaps; it cannot say what a run costs on the days no flush reached
15 s, and a pre-registered change to a unit's timer is judged on exactly
those days too. This reads the two journals the row reads and prints, for
every completed run of each unit named: the worst single flush and the most
held seconds in any 300 s stats period that overlaps the run, and that
against the median period of the 30 minutes before the run started.

    scripts/run_window_hold.py hyxlab-qa.service --since "2026-11-22 00:00"
    scripts/run_window_hold.py hylshi-archive-reconcile.service \\
        --since "2026-11-22 00:00" --until-start-of hyxlab-qa.service

A stats line's stamp is the END of its period, so a period overlaps a run
when (stamp - 300 s, stamp] and [start, end] share an instant. A run with no
stats period inside it, or none in the 30 minutes before it (the stream was
down), prints as unmeasured and is left out of the summary -- never a zero.
`--until-start-of U` clips each run at the start of U's run that began inside
it: the part of the reconcile before QA, as mistakes #275 read it.

Journal only; nothing is attached. Registered use: docs/wiki/status.md,
2026-12-04 (the QA timer's move to 17:10Z).
"""

from __future__ import annotations

import argparse
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# `python scripts/run_window_hold.py` puts scripts/ on sys.path, not the repo.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyxlab.journalscope import user_scope  # noqa: E402

STREAM_UNIT = "hyxlab-stream.service"
#: The stream daemon's stats cadence: a line's stamp closes this much time.
PERIOD_S = 300.0
#: The baseline is the median period that ENDED in this long before the run.
BASELINE_S = 1800.0
#: `streamd`'s own floor for a `long flush:` line: one whole flush period.
LONG_FLUSH_S = 15.0

_HOLD_RE = re.compile(r"flush_hold=(\d+)/([0-9.]+)/([0-9.]+)")
_RUN_RE = re.compile(r"\s(\S+\.service): Consumed .*? over (.+?) wall clock time")
_DUR_RE = re.compile(r"([0-9.]+)\s*(h|min|ms|s)\b")
_DUR_S = {"h": 3600.0, "min": 60.0, "s": 1.0, "ms": 0.001}


@dataclass(frozen=True)
class Period:
    end: datetime
    flushes: int
    held_s: float
    worst_s: float


@dataclass(frozen=True)
class Reading:
    start: datetime
    end: datetime
    #: The part of the run that was read (`end` unless clipped).
    until: datetime
    periods: int
    worst_s: float
    most_held_s: float
    baseline_s: float


def _stamp(line: str) -> datetime | None:
    try:
        return datetime.fromisoformat(line.split(" ", 1)[0])
    except ValueError:
        return None  # `-- Boot ... --`, `-- No entries --`


def parse_duration(text: str) -> float | None:
    """systemd's `1h 17min 25.246s` / `133ms` -> seconds; None when no part of
    it parses (a wall clock that cannot be read is not a zero-length run)."""
    parts = _DUR_RE.findall(text)
    if not parts:
        return None
    return sum(float(v) * _DUR_S[u] for v, u in parts)


def parse_periods(lines: list[str]) -> list[Period]:
    out = []
    for line in lines:
        ts, m = _stamp(line), _HOLD_RE.search(line)
        if ts is not None and m is not None:
            out.append(Period(ts, int(m.group(1)), float(m.group(2)), float(m.group(3))))
    return out


def parse_runs(lines: list[str], units: set[str]) -> dict[str, list[tuple[datetime, datetime]]]:
    """Completed runs by unit, from the manager's `Consumed ... over <wall>
    wall clock time` line: its stamp is the run's end."""
    out: dict[str, list[tuple[datetime, datetime]]] = {u: [] for u in units}
    for line in lines:
        ts, m = _stamp(line), _RUN_RE.search(line)
        if ts is None or m is None or m.group(1) not in units:
            continue
        wall = parse_duration(m.group(2))
        if wall is not None:
            out[m.group(1)].append((ts - timedelta(seconds=wall), ts))
    return out


def read_run(
    periods: list[Period], start: datetime, end: datetime, until: datetime | None = None
) -> Reading | None:
    """One run against the stats periods; None when it is unmeasured."""
    stop = end if until is None else min(end, until)
    width = timedelta(seconds=PERIOD_S)
    inside = [p for p in periods if p.end - width < stop and p.end > start]
    before = [p.held_s for p in periods if start - timedelta(seconds=BASELINE_S) < p.end <= start]
    if not inside or not before:
        return None
    return Reading(
        start,
        end,
        stop,
        len(inside),
        max(p.worst_s for p in inside),
        max(p.held_s for p in inside),
        statistics.median(before),
    )


def clip_for(
    start: datetime, end: datetime, others: list[tuple[datetime, datetime]]
) -> datetime | None:
    """The start of the first other run that BEGAN inside this one."""
    inside = [o for o, _ in others if start < o < end]
    return min(inside) if inside else None


def reading_line(r: Reading) -> str:
    clipped = "" if r.until == r.end else f", read to {r.until:%H:%M}Z"
    return (
        f"{r.start:%m-%d %H:%M}-{r.end:%H:%M}Z ({(r.end - r.start).total_seconds() / 60:.1f} min"
        f"{clipped}) | {r.periods} period(s): worst flush {r.worst_s:.1f} s, most held"
        f" {r.most_held_s:.1f} s/period = x{r.most_held_s / r.baseline_s:.2f} the median"
        f" {r.baseline_s:.1f} of the 30 min before"
    )


def summary_line(readings: list[Reading], unmeasured: int) -> str:
    if not readings:
        return f"no measured run ({unmeasured} unmeasured)"
    worst = sorted(r.worst_s for r in readings)
    ratio = sorted(r.most_held_s / r.baseline_s for r in readings)
    long_n = sum(w >= LONG_FLUSH_S for w in worst)
    return (
        f"{len(readings)} measured run(s), {unmeasured} unmeasured | worst flush: median"
        f" {statistics.median(worst):.1f} s, range {worst[0]:.1f}-{worst[-1]:.1f},"
        f" {LONG_FLUSH_S:.0f} s or more on {long_n} | most held: median"
        f" x{statistics.median(ratio):.2f}, range x{ratio[0]:.2f}-x{ratio[-1]:.2f}"
    )


def _journal(since: str, args: list[str]) -> list[str]:
    # `--since` parses a bare stamp in the box's LOCAL zone (ops.md): suffix it.
    proc = subprocess.run(
        [
            "journalctl",
            "--no-pager",
            "--utc",
            "-o",
            "short-iso",
            "--since",
            f"{since} UTC",
            *user_scope(args),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode not in (0, 1):
        raise SystemExit(f"journalctl failed ({proc.returncode}): {proc.stderr.strip()[:200]}")
    return proc.stdout.splitlines()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("units", nargs="+", help="unit(s) whose runs are read")
    ap.add_argument("--since", required=True, help='UTC, e.g. "2026-11-22 00:00"')
    ap.add_argument("--until-start-of", metavar="UNIT", help="clip each run at UNIT's start")
    args = ap.parse_args()
    periods = parse_periods(_journal(args.since, ["-u", STREAM_UNIT, "--grep=flush_hold="]))
    wanted = set(args.units) | ({args.until_start_of} if args.until_start_of else set())
    # No unit named: `user_scope` pins the read to this uid, every unit's lines.
    runs = parse_runs(
        _journal(args.since, [r"--grep=\.service: Consumed .* wall clock time"]), wanted
    )
    print(f"[run-window-hold] {len(periods)} stats period(s) since {args.since}Z")
    for unit in args.units:
        print(f"== {unit}")
        readings, unmeasured = [], 0
        for start, end in runs[unit]:
            until = clip_for(start, end, runs.get(args.until_start_of, []))
            r = read_run(periods, start, end, until)
            if r is None:
                unmeasured += 1
                print(
                    f"  {start:%m-%d %H:%M}-{end:%H:%M}Z UNMEASURED (no stats period in or before it)"
                )
                continue
            readings.append(r)
            print("  " + reading_line(r))
        print("  " + summary_line(readings, unmeasured))


if __name__ == "__main__":
    main()
