"""`scripts/run_window_hold.py`: the stream's flush hold under a unit's runs.

Fixture lines are the 2026-12-03 morning as the journal carries it: the
sibling's reconcile 09:52:53-10:14:33Z, QA 09:59:59-10:11:05Z, and the
stream's stats periods around them (22.6 s worst flush in the period ending
10:11:30Z). The registered use is the QA timer's move (status.md, 12-04).
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "run_window_hold", REPO / "scripts" / "run_window_hold.py"
)
rwh = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rwh  # dataclasses resolve annotations through sys.modules
spec.loader.exec_module(rwh)


def _at(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-03T{clock}+00:00")


def _stats(clock: str, flushes: int, held: float, worst: float) -> str:
    return (
        f"2026-12-03T{clock}+00:00 hyz python[1130001]: [streamd] stats {{'kalshi_trades': 1}}"
        f" (last flush 104000 rows) flush_hold={flushes}/{held}/{worst} flush_steps=0.1/1.0/6.2/21.9"
    )


def _consumed(clock: str, unit: str, wall: str) -> str:
    return (
        f"2026-12-03T{clock}+00:00 hyz systemd[758]: {unit}: Consumed 2h 1min 32.613s"
        f" CPU time over {wall} wall clock time, 12G memory peak."
    )


_PERIODS = [
    _stats("09:31:10", 19, 28.9, 1.6),
    _stats("09:36:12", 19, 29.5, 1.8),
    _stats("09:41:15", 18, 30.2, 2.1),
    _stats("09:46:18", 18, 29.9, 1.9),
    _stats("09:51:20", 18, 29.6, 1.9),
    _stats("09:56:24", 16, 59.4, 10.2),
    _stats("10:01:26", 15, 69.2, 14.4),
    _stats("10:06:28", 14, 63.1, 13.5),
    _stats("10:11:30", 13, 81.6, 22.6),
    _stats("10:16:33", 15, 52.6, 6.2),
    "-- Boot 82885aecb39b451ebcb39cca01012755 --",
    "2026-12-03T10:16:40+00:00 hyz python[1130001]: [streamd] long flush: held 22.6s for 1 rows",
]
_RUNS = [
    _consumed("10:11:05", "hyxlab-qa.service", "11min 5.326s"),
    _consumed("10:14:33", "hylshi-archive-reconcile.service", "21min 39.953s"),
    _consumed("10:05:41", "hyxlab-collect.service", "41.512s"),
    "-- No entries --",
]
QA, REC = "hyxlab-qa.service", "hylshi-archive-reconcile.service"


def test_a_wall_clock_is_summed_from_its_parts_or_is_nothing() -> None:
    assert rwh.parse_duration("21min 39.953s") == pytest.approx(1299.953)
    assert rwh.parse_duration("1h 17min 25.246s") == pytest.approx(4645.246)
    assert rwh.parse_duration("133ms") == pytest.approx(0.133)
    assert rwh.parse_duration("soon") is None


def test_periods_and_runs_are_read_from_the_two_journals() -> None:
    periods = rwh.parse_periods(_PERIODS)
    assert len(periods) == 10, "a boot marker and a `long flush:` line are not stats periods"
    assert periods[-2] == rwh.Period(_at("10:11:30"), 13, 81.6, 22.6)
    runs = rwh.parse_runs(_RUNS, {QA, REC})
    assert set(runs) == {QA, REC}, "only the units asked for"
    ((start, end),) = runs[QA]
    assert (f"{start:%H:%M:%S}", f"{end:%H:%M:%S}") == ("09:59:59", "10:11:05")
    assert rwh.parse_runs(_RUNS, {"hyxlab-nope.service"}) == {"hyxlab-nope.service": []}


def test_a_run_is_read_over_the_periods_it_shares_an_instant_with() -> None:
    periods = rwh.parse_periods(_PERIODS)
    ((start, end),) = rwh.parse_runs(_RUNS, {QA})[QA]
    r = rwh.read_run(periods, start, end)
    # (09:56:26, 10:01:26] .. (10:06:30, 10:11:30]: three periods; the one
    # ending 10:16:33 began at 10:11:33, after QA's cgroup was released.
    assert (r.periods, r.worst_s, r.most_held_s) == (3, 22.6, 81.6)
    # The baseline is the MEDIAN held of the periods that ended in the 30 min
    # before the start -- 09:31:10 .. 09:56:24, the reconcile's first one in.
    assert r.baseline_s == pytest.approx(29.75)
    assert rwh.reading_line(r) == (
        "12-03 09:59-10:11Z (11.1 min) | 3 period(s): worst flush 22.6 s, most held"
        " 81.6 s/period = x2.74 the median 29.8 of the 30 min before"
    )
    # Touching is not overlapping, at either end.
    edge = rwh.read_run(periods, _at("10:11:30"), _at("10:11:33"))
    assert edge is None, edge
    one = rwh.read_run(periods, _at("10:11:29"), _at("10:11:34"))
    assert (one.periods, one.worst_s) == (2, 22.6)


def test_a_run_is_clipped_at_the_start_of_the_run_that_began_inside_it() -> None:
    periods = rwh.parse_periods(_PERIODS)
    runs = rwh.parse_runs(_RUNS, {QA, REC})
    ((start, end),) = runs[REC]
    until = rwh.clip_for(start, end, runs[QA])
    assert f"{until:%H:%M:%S}" == "09:59:59"
    r = rwh.read_run(periods, start, end, until)
    # 09:56:24 and the period QA's start falls in (ending 10:01:26).
    assert (r.periods, r.worst_s, r.most_held_s) == (2, 14.4, 69.2)
    assert ", read to 09:59Z)" in rwh.reading_line(r)
    whole = rwh.read_run(periods, start, end)
    assert (whole.periods, whole.worst_s) == (5, 22.6)
    # Two runs began inside it: the EARLIER start is where the clean part ends.
    two = [(_at("10:05:00"), _at("10:06:00")), (_at("09:58:00"), _at("09:59:00"))]
    assert rwh.clip_for(start, end, two) == _at("09:58:00")
    # A run that began before this one, or after it ended, clips nothing.
    assert rwh.clip_for(start, end, [(_at("09:00:00"), _at("09:55:00"))]) is None
    assert rwh.clip_for(start, end, [(_at("10:14:33"), _at("10:20:00"))]) is None


def test_an_unmeasured_run_is_none_and_never_a_zero() -> None:
    periods = rwh.parse_periods(_PERIODS)
    # The stream was down across the run: no period inside it.
    assert rwh.read_run(periods, _at("12:00:00"), _at("12:10:00")) is None
    # Periods inside but none before (the stream started mid-run).
    assert rwh.read_run(periods[5:], _at("09:52:53"), _at("10:14:33")) is None
    assert rwh.summary_line([], 2) == "no measured run (2 unmeasured)"


def test_the_summary_counts_the_days_a_flush_held_a_whole_period() -> None:
    def reading(worst: float, held: float) -> rwh.Reading:
        t = datetime(2026, 12, 3, 10, tzinfo=UTC)
        return rwh.Reading(t, t, t, 3, worst, held, 30.0)

    line = rwh.summary_line([reading(4.7, 45.0), reading(15.0, 60.0), reading(22.6, 90.0)], 1)
    assert line == (
        "3 measured run(s), 1 unmeasured | worst flush: median 15.0 s, range 4.7-22.6,"
        " 15 s or more on 2 | most held: median x2.00, range x1.50-x3.00"
    )
    assert "15 s or more on 0" in rwh.summary_line([reading(14.9, 45.0)], 0)
