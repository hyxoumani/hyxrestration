"""EXP-961 — the batch-run budget measured against the journal, not the spec.

The failure this closes: `test_kalshi_batch_units_finish_before_the_live_fade_
window` compares two constants (OnCalendar + BATCH_RUN_BUDGET_H) and is green
whenever they agree, however far the real runs have drifted from the budget.
On 2026-08-03 `hyxlab-sweep` ran 10h06m38s against a written 8.0h and nothing
in the repo noticed.

Pinned here, one at a time: the wall clock must be read from the right half of
systemd's `Consumed ... over ...` line, an unreadable journal must not read as
a clean one, a breach must FAIL, and a fade-window overlap already on the
record must decay to a non-failing WATCH.
"""

from datetime import UTC, datetime, timedelta

import pytest

import collector.qa as qa
from collector.qa import BatchRun

NOW = datetime(2026, 8, 4, 10, 0, tzinfo=UTC)

# Verbatim from the journal of the run this experiment came from.
REAL_LINE = (
    "2026-08-03T21:16:38+00:00 hyz systemd[749]: hyxlab-sweep.service: "
    "Consumed 1h 12min 54.065s CPU time over 10h 6min 38.768s wall clock time, "
    "6.8G memory peak."
)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Own section record per test — the real one gates production alarms."""
    monkeypatch.setattr(qa, "STATE", tmp_path / "sections.json")
    qa._failures.clear()
    qa._skipped.clear()
    qa._passes = 0
    yield
    qa._failures.clear()
    qa._skipped.clear()


def _run(runs, now=NOW):
    qa._failures.clear()
    qa._skipped.clear()
    qa.qa_batch_run_budget(runs=runs, now=now)
    return set(qa._failures), list(qa._skipped)


def _sweep(end, wall_h):
    return BatchRun("hyxlab-sweep.timer", end, wall_h)


# --- duration parsing -------------------------------------------------------


@pytest.mark.parametrize(
    "text,secs",
    [
        ("10h 6min 38.768s", 10 * 3600 + 6 * 60 + 38.768),
        ("25min 14.784s", 25 * 60 + 14.784),
        ("1h 12min 54.065s", 3600 + 12 * 60 + 54.065),
        ("1d 0h21min", 86400 + 21 * 60),
        ("704ms", 0.704),
        ("1.5s", 1.5),
    ],
)
def test_systemd_duration_forms_seen_in_this_journal(text, secs):
    assert qa.parse_systemd_duration(text) == pytest.approx(secs)


def test_a_duration_with_no_token_is_none_not_zero():
    assert qa.parse_systemd_duration("no duration here") is None


# --- journal reading --------------------------------------------------------


def test_wall_clock_is_read_after_over_not_the_cpu_time_before_it(monkeypatch):
    """The discrimination control: the same line carries both numbers.

    A parser that grabs the first duration on the line gets 1.21h of CPU time
    and would clear even the OLD 8.0h budget while the unit really ran 10.11h.
    """
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: REAL_LINE)
    runs = qa.read_batch_runs(now=NOW)
    sweep = runs["hyxlab-sweep.timer"]
    assert len(sweep) == 1
    assert sweep[0].wall_h == pytest.approx(10.1107, abs=1e-3)
    assert sweep[0].end == datetime(2026, 8, 3, 21, 16, 38, tzinfo=UTC)
    # ...and the start is derived, so the interval is the real one.
    assert abs(sweep[0].start - datetime(2026, 8, 3, 11, 10, 0, tzinfo=UTC)) < timedelta(seconds=1)


def test_another_units_line_in_the_same_journal_is_not_counted(monkeypatch):
    """`journalctl -u X` can carry lines about other cgroups; key on the name."""
    other = REAL_LINE.replace("hyxlab-sweep.service", "hyxlab-breadth.service")
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: other)
    assert qa.read_batch_runs(now=NOW)["hyxlab-sweep.timer"] == []


def test_an_unreadable_journal_is_none_and_a_silent_unit_is_empty(monkeypatch):
    """None and [] must stay distinct: only one of them is a problem."""
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: None)
    assert qa.read_batch_runs(now=NOW)["hyxlab-sweep.timer"] is None
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: "")
    assert qa.read_batch_runs(now=NOW)["hyxlab-sweep.timer"] == []


# --- the check --------------------------------------------------------------


def test_runs_inside_budget_pass():
    failed, skipped = _run(
        {
            "hyxlab-sweep.timer": [_sweep(datetime(2026, 8, 4, 16, 17, tzinfo=UTC), 10.11)],
            "hyxlab-tradepass.timer": [
                BatchRun("hyxlab-tradepass.timer", datetime(2026, 8, 4, 9, 26, tzinfo=UTC), 2.85)
            ],
        }
    )
    assert not failed and not skipped


def _poly(end, wall_h):
    return BatchRun("hyxlab-poly-sweep.timer", end, wall_h)


def test_a_poly_sweep_past_its_wall_budget_fails_as_a_stale_budget(capsys):
    """Added 2026-10-17: the 15.5-17.4h band lived in ops.md prose and no
    check read a done line against it. A run past the budget (8.0h since
    2026-10-21, from 17.5h: three skip-era done lines at 7.00-7.72h) must
    FAIL and say so with the budget, exactly as the Kalshi sweep's breach
    does."""
    runs = {"hyxlab-poly-sweep.timer": [_poly(datetime(2026, 8, 4, 22, 15, tzinfo=UTC), 9.0)]}
    failed, _ = _run(runs)
    assert failed == {"batch units within measured run budget"}
    assert "hyxlab-poly-sweep.timer ran 9.00h (budget 8h)" in capsys.readouterr().out


def test_a_poly_sweep_inside_the_fade_window_spent_no_kalshi_quota():
    """The 2026-08-21 exemption, kept: a Polymarket run spanning 23:00-04:00Z
    is not a fade overlap (it spends none of the quota the window protects),
    so being budgeted must not make it one. 04:15Z -> 01:00Z, 20.75h, is
    over the wall budget -- the only reason it fails -- and the overlap key
    must not be recorded for it."""
    runs = {"hyxlab-poly-sweep.timer": [_poly(datetime(2026, 8, 5, 1, 0, tzinfo=UTC), 20.75)]}
    failed, _ = _run(runs)
    assert failed == {"batch units within measured run budget"}
    reported = qa._load_state(qa.STATE).get("batch-run-budget", {}).get("reported", [])
    assert "hyxlab-poly-sweep.timer@2026-08-05T01:00" not in reported, reported
    # Inside budget and inside the window (18:30Z -> 02:00Z, a DIFFERENT end
    # so the record cannot excuse it as already reported): nothing at all.
    runs = {"hyxlab-poly-sweep.timer": [_poly(datetime(2026, 8, 5, 2, 0, tzinfo=UTC), 8.0 - 0.5)]}
    failed, _ = _run(runs)
    assert not failed


def test_the_2026_08_03_sweep_breaches_the_budget_it_was_written_against(monkeypatch):
    """The regression proper: 10.11h measured against the 8.0h then on record.

    `setitem`, so the constant comes back as it was: this used to restore a
    literal 10.5 -- the budget of the day it was written -- and left every test
    after it in the process judging the Kalshi sweep against 10.5 h once the
    constant moved to 12.5 (found 2026-12-03 by a test that prints the budget).
    """
    runs = {"hyxlab-sweep.timer": [_sweep(datetime(2026, 8, 3, 21, 16, 38, tzinfo=UTC), 10.11)]}
    monkeypatch.setitem(qa.BATCH_RUN_BUDGET_H, "hyxlab-sweep.timer", 8.0)
    failed, _ = _run(runs)
    assert failed == {"batch units within measured run budget"}


def test_no_test_in_this_file_leaves_the_budget_constants_changed():
    """Runs after the test above in file order; the values are the module's own
    source, read apart from the live dict a leaking test would have rewritten."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(qa))
    (node,) = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "BATCH_RUN_BUDGET_H" for t in n.targets)
    ]
    assert ast.literal_eval(node) == qa.BATCH_RUN_BUDGET_H


def test_no_completed_run_reads_unverified_never_pass(capsys):
    failed, skipped = _run({"hyxlab-sweep.timer": None, "hyxlab-tradepass.timer": None})
    assert not failed
    assert skipped == ["batch-run-budget"]
    assert "UNVERIFIED" in capsys.readouterr().out


def test_one_unmeasured_unit_does_not_hide_behind_a_measured_one(capsys):
    failed, skipped = _run(
        {
            "hyxlab-sweep.timer": [_sweep(datetime(2026, 8, 4, 16, 17, tzinfo=UTC), 10.11)],
            "hyxlab-tradepass.timer": None,
        }
    )
    assert not failed and not skipped
    assert "UNMEASURED: hyxlab-tradepass.timer" in capsys.readouterr().out


# --- fade-window overlap ----------------------------------------------------


def test_the_real_08_03_interval_did_not_touch_the_fade_window():
    """It ended 21:16:38Z. Close — 1h43m — but clear, and clear is a pass."""
    assert (
        qa._fade_overlap_h(
            datetime(2026, 8, 3, 11, 10, tzinfo=UTC),
            datetime(2026, 8, 3, 21, 16, 38, tzinfo=UTC),
        )
        == 0
    )


def test_a_run_ending_after_midnight_is_measured_against_the_prior_days_window():
    """The 07-29 poly-sweep shape: 05:00Z start, 05:22Z finish the NEXT day.

    Naive same-day arithmetic scores this 0 — the window it crossed opened on
    the day before it ended.
    """
    overlap = qa._fade_overlap_h(
        datetime(2026, 7, 29, 5, 0, tzinfo=UTC),
        datetime(2026, 7, 30, 5, 22, tzinfo=UTC),
    )
    assert overlap == pytest.approx(5.0)  # the whole 23:00-04:00Z window


def test_an_overlapping_run_fails_once_then_decays_to_a_watch(capsys):
    runs = {
        "hyxlab-sweep.timer": [
            _sweep(datetime(2026, 8, 4, 1, 0, tzinfo=UTC), 9.0)  # 16:00Z -> 01:00Z
        ]
    }
    failed, _ = _run(runs)
    assert failed == {"batch units within measured run budget"}

    failed, _ = _run(runs)
    assert not failed
    out = capsys.readouterr().out
    assert "WATCH" in out and "already reported" in out


def test_a_budget_breach_keeps_failing_even_once_reported():
    """Unlike an overlap, this one is repairable — so it must not decay.

    The wall is the constant plus 1.5 h, not a literal: at 12.0 h this passed
    from 2026-08-14 on only because the test above it had left the budget at 10.5.
    """
    wall_h = qa.BATCH_RUN_BUDGET_H["hyxlab-sweep.timer"] + 1.5
    runs = {"hyxlab-sweep.timer": [_sweep(datetime(2026, 8, 4, 16, 17, tzinfo=UTC), wall_h)]}
    assert _run(runs)[0] == {"batch units within measured run budget"}
    assert _run(runs)[0] == {"batch units within measured run budget"}


# --- EXP-1351: an aborted run is not a fast run ----------------------------
#
# Found 2026-08-22 from live data. `read_batch_runs` parsed only systemd's
# `Consumed ... over ...` line, which systemd emits for FAILED runs exactly as
# it does for successful ones. So the 08-20 sweep — which hit Kalshi's designed
# `ABORT after 25 consecutive series errors` and exited 75/TEMPFAIL 1h21m in,
# having swept 7,744 of ~46,000 markets — entered the measurement set as a
# 1.36h "completed run".
#
# That error only ever points one way. An abort TRUNCATES wall clock, so a
# unit that dies early always looks further inside its budget than a unit that
# does the work. A sweep that aborted after ten minutes every night for a week
# would report `worst 0.17h/12.5h` and pass, clean and green, while the archive
# rotted. The budget check cannot tell "fast because healthy" from "fast
# because it died" — and the second is the one worth an alarm.
#
# The same blindness misdiagnosed the breach it DID catch. 08-21 ran 14.64h
# against the 12.5h budget because it carried 08-20's unswept backlog; the
# check reported it as a stale constant and told the operator to re-measure,
# which is the one repair that would have made things worse.

FAILED_RUN_LINES = (
    "2026-08-20T02:31:42+00:00 hyz systemd[755]: hyxlab-sweep.service: "
    "Main process exited, code=exited, status=75/TEMPFAIL\n"
    "2026-08-20T02:31:42+00:00 hyz systemd[755]: hyxlab-sweep.service: "
    "Failed with result 'exit-code'.\n"
    "2026-08-20T02:31:42+00:00 hyz systemd[755]: "
    "Failed to start hyxlab daily incremental sweep.\n"
    "2026-08-20T02:31:42+00:00 hyz systemd[755]: hyxlab-sweep.service: "
    "Consumed 15min 47.891s CPU time over 1h 21min 41.815s wall clock time, "
    "7.3G memory peak."
)

GOOD_RUN_LINES = (
    "2026-08-19T15:39:23+00:00 hyz systemd[755]: "
    "Finished hyxlab daily incremental sweep.\n"
    "2026-08-19T15:39:23+00:00 hyz systemd[755]: hyxlab-sweep.service: "
    "Consumed 1h 18min 36.877s CPU time over 9h 29min 22.930s wall clock time, "
    "8.6G memory peak."
)


def _aborted(end, wall_h):
    return BatchRun("hyxlab-sweep.timer", end, wall_h, ok=False)


def test_the_08_20_abort_is_read_off_the_journal_as_a_failed_run(monkeypatch):
    """The `Consumed` line alone cannot tell the two apart; the exit does."""
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: FAILED_RUN_LINES)
    sweep = qa.read_batch_runs(now=datetime(2026, 8, 21, tzinfo=UTC))["hyxlab-sweep.timer"]
    assert len(sweep) == 1
    assert sweep[0].ok is False
    assert sweep[0].wall_h == pytest.approx(1.3616, abs=1e-3)


def test_a_run_that_finished_is_read_as_ok(monkeypatch):
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: GOOD_RUN_LINES)
    sweep = qa.read_batch_runs(now=datetime(2026, 8, 20, tzinfo=UTC))["hyxlab-sweep.timer"]
    assert len(sweep) == 1
    assert sweep[0].ok is True


def test_one_runs_failure_does_not_leak_onto_the_next_run(monkeypatch):
    """Both runs sit in one journal read; the flag must reset at each Consumed."""
    monkeypatch.setattr(
        qa, "_journal", lambda unit, since, until: FAILED_RUN_LINES + "\n" + GOOD_RUN_LINES
    )
    sweep = qa.read_batch_runs(now=datetime(2026, 8, 21, tzinfo=UTC))["hyxlab-sweep.timer"]
    assert [r.ok for r in sweep] == [False, True]


def test_an_abort_cannot_make_the_budget_look_safer(capsys):
    """The dangerous direction. A unit dying at 10 min must never read green.

    This is the whole point: every one of these runs is far inside 12.5h, and
    a check that measures wall clock without reading the exit passes all of
    them while the sweep does no work at all.
    """
    runs = {
        "hyxlab-sweep.timer": [
            _aborted(datetime(2026, 8, d, 6, 20, tzinfo=UTC), 0.17) for d in (18, 19, 20)
        ]
    }
    failed, _ = _run(runs, now=datetime(2026, 8, 21, tzinfo=UTC))
    assert failed == {"batch units within measured run budget"}
    assert "3 aborted" in capsys.readouterr().out


def test_a_breach_after_an_abort_is_attributed_to_catch_up_not_a_stale_budget(capsys):
    """The live 08-20/08-21 pair, verbatim. Still FAILS — but says why.

    The repair the bare breach implies (re-measure the constant upward) would
    bake a one-off backlog into the budget and blind it to real drift.
    """
    runs = {
        "hyxlab-sweep.timer": [
            _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36),
            _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64),
        ]
    }
    failed, _ = _run(runs, now=datetime(2026, 8, 22, tzinfo=UTC))
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "catch-up" in out and "08-20" in out


def test_a_catch_up_breach_fails_once_then_decays_to_a_watch(capsys):
    """The half of the attribution that was computed and then thrown away.

    `_catch_up_abort` certifies the constant is NOT stale, so neither repair a
    breach implies — re-measure, or make the unit faster — applies to this run.
    The work it was catching up on is already burned off, yet the run sits in
    the 7-day lookback for a week. Live case: the 09-11 sweep ran 16.66h after
    the 09-10 07:45Z abort and QA went red on it with nothing to do.
    """
    runs = {
        "hyxlab-sweep.timer": [
            _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36),
            _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64),
        ]
    }
    now = datetime(2026, 8, 22, tzinfo=UTC)
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}

    failed, _ = _run(runs, now=now)
    assert not failed
    out = capsys.readouterr().out
    assert "WATCH" in out and "catch-up" in out and "already reported" in out
    # ...and the breach itself is still SAID, not silently dropped.
    assert "14.64h" in out


def test_a_catch_up_breach_is_loud_on_the_day_it_first_appears(capsys):
    """The sequence production actually runs, where nothing else is fresh.

    The abort is reported the day it happens; the catch-up run that follows it
    lands a day later. So on the day the breach first exists, its abort is
    already on the record and cannot raise the alarm for it — only the breach's
    own key can. The previous test cannot see this: it shows both on the same
    day, where the abort's own FAIL would mask a catch-up that never fired.
    """
    abort = _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36)
    day1 = {"hyxlab-sweep.timer": [abort]}
    assert _run(day1, now=datetime(2026, 8, 21, tzinfo=UTC))[0]
    capsys.readouterr()

    day2 = {"hyxlab-sweep.timer": [abort, _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64)]}
    failed, _ = _run(day2, now=datetime(2026, 8, 22, tzinfo=UTC))
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "FAIL" in out and "14.64h" in out and "catch-up" in out


def _missed_slot_runs():
    """The Kalshi sweep around the 11-28 poweroff, from the journal: on its
    slot 11-27, the box off at the 11-28 06:10Z slot, the catch-up at boot."""
    return {
        "hyxlab-sweep.timer": [
            _sweep(datetime(2026, 11, 27, 15, 48, tzinfo=UTC), 9.65),
            _sweep(datetime(2026, 11, 29, 8, 5, tzinfo=UTC), 13.11),
        ]
    }


def test_a_breach_after_a_missed_slot_is_a_catch_up_not_a_stale_budget(capsys):
    """mistakes #256: no run failed, so `_catch_up_abort` had nothing to point
    at, and a 36.8 h backlog read as a constant gone stale for a week."""
    now = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    assert _run(_missed_slot_runs(), now=now)[0] == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "catch-up after a missed slot: started 36.8h after the prior run's start" in out
    assert "(11-27 06:09Z) against a 24h cadence" in out

    assert not _run(_missed_slot_runs(), now=now)[0]  # reported once, then a WATCH
    out = capsys.readouterr().out
    assert "WATCH" in out and "13.11h" in out and "already reported" in out


def test_a_breach_on_its_own_slot_is_still_a_stale_budget(capsys):
    """The control: the same wall one cadence after the prior start never decays."""
    runs = {
        "hyxlab-sweep.timer": [
            _sweep(datetime(2026, 11, 27, 15, 48, tzinfo=UTC), 9.65),
            _sweep(datetime(2026, 11, 28, 19, 16, tzinfo=UTC), 13.11),  # started 06:09Z
        ]
    }
    now = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}
    assert "catch-up" not in capsys.readouterr().out


def test_the_missed_slot_gap_is_start_to_start_and_needs_a_predecessor():
    runs = _missed_slot_runs()["hyxlab-sweep.timer"]
    assert qa._catch_up_missed_slot(runs[1], runs) is runs[0]
    assert qa._catch_up_missed_slot(runs[1], runs[1:]) is None  # nothing visible before it
    # A hand restart 40 min after an abort starts 26.8 h after the abort did: on schedule.
    abort = BatchRun(
        "hyxlab-sweep.timer", datetime(2026, 11, 26, 8, 16, tzinfo=UTC), 2.11, ok=False
    )
    rerun = _sweep(datetime(2026, 11, 26, 18, 28, tzinfo=UTC), 9.53)
    prior = _sweep(datetime(2026, 11, 25, 17, 27, tzinfo=UTC), 11.29)
    assert qa._catch_up_missed_slot(abort, [prior, abort]) is None
    assert qa._catch_up_missed_slot(rerun, [prior, abort, rerun]) is None


def test_a_stale_budget_breach_never_decays(capsys):
    """The discrimination control: only the certified-not-stale half decays.

    A constant that is wrong today is still wrong tomorrow, and the repair is
    available — so this one must stay red until someone makes it.
    """
    runs = {"hyxlab-sweep.timer": [_sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64)]}
    now = datetime(2026, 8, 22, tzinfo=UTC)
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}
    assert "catch-up" not in capsys.readouterr().out


def test_a_second_catch_up_breach_on_a_new_date_fails_again(capsys):
    """Decay is per-run: a unit that aborts and overruns again is fresh news."""
    first_abort = _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36)
    first = _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64)
    now = datetime(2026, 8, 24, tzinfo=UTC)
    runs = [first_abort, first]
    assert _run({"hyxlab-sweep.timer": list(runs)}, now=now)[0]
    assert not _run({"hyxlab-sweep.timer": list(runs)}, now=now)[0]

    runs += [
        _aborted(datetime(2026, 8, 22, 7, 40, tzinfo=UTC), 1.5),
        _sweep(datetime(2026, 8, 23, 21, 0, tzinfo=UTC), 14.9),
    ]
    failed, _ = _run({"hyxlab-sweep.timer": list(runs)}, now=now)
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "14.90h" in out and "08-22 07:40Z abort" in out


def test_a_decayed_catch_up_does_not_mask_a_new_stale_budget_breach(capsys):
    """A WATCH-ed catch-up must not take an unrelated live breach down with it."""
    runs = {
        "hyxlab-sweep.timer": [
            _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36),
            _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64),
        ]
    }
    now = datetime(2026, 8, 24, tzinfo=UTC)
    _run(runs, now=now)
    runs["hyxlab-tradepass.timer"] = [
        BatchRun("hyxlab-tradepass.timer", datetime(2026, 8, 23, 12, 0, tzinfo=UTC), 5.0)
    ]
    failed, _ = _run(runs, now=now)
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "hyxlab-tradepass.timer ran 5.00h" in out


def test_a_breach_with_no_abort_before_it_still_reads_as_a_stale_budget(capsys):
    """The discrimination control — attribution must not fire on every breach."""
    runs = {
        "hyxlab-sweep.timer": [
            _sweep(datetime(2026, 8, 20, 16, 0, tzinfo=UTC), 9.0),
            _sweep(datetime(2026, 8, 21, 20, 48, tzinfo=UTC), 14.64),
        ]
    }
    failed, _ = _run(runs, now=datetime(2026, 8, 22, tzinfo=UTC))
    assert failed == {"batch units within measured run budget"}
    assert "catch-up" not in capsys.readouterr().out


def test_an_aborted_run_still_counts_against_the_fade_window(capsys):
    """It died at 01:00Z — the quota it spent in the window was still spent."""
    runs = {"hyxlab-sweep.timer": [_aborted(datetime(2026, 8, 4, 1, 0, tzinfo=UTC), 9.0)]}
    failed, _ = _run(runs)
    assert failed == {"batch units within measured run budget"}
    assert "fade window" in capsys.readouterr().out


def test_a_unit_whose_only_runs_aborted_is_not_reported_as_within_budget(capsys):
    """No healthy run means no measurement — that is UNVERIFIED, not a pass."""
    failed, skipped = _run(
        {
            "hyxlab-sweep.timer": [_aborted(datetime(2026, 8, 4, 8, 0, tzinfo=UTC), 1.0)],
            "hyxlab-tradepass.timer": None,
        }
    )
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "hyxlab-sweep.timer" in out and "aborted" in out


def test_an_abort_fails_once_then_decays_to_a_watch(capsys):
    """Same policy as the fade overlap, for the same reason.

    An abort is a past event: the sweep already did not run, and no repair
    un-runs it. It sits in the 7-day lookback for a week, so a permanent FAIL
    here is precisely the noise this check's docstring refuses to create. It
    must be loud the first time and quiet — but still SAID — afterwards.
    """
    runs = {"hyxlab-sweep.timer": [_aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36)]}
    now = datetime(2026, 8, 21, tzinfo=UTC)
    assert _run(runs, now=now)[0] == {"batch units within measured run budget"}

    failed, _ = _run(runs, now=now)
    assert not failed
    out = capsys.readouterr().out
    assert "WATCH" in out and "aborted" in out and "already reported" in out


def test_a_second_abort_on_a_new_date_fails_again(capsys):
    """Decay is per-run, not per-check: a fresh abort is fresh news."""
    now = datetime(2026, 8, 22, tzinfo=UTC)
    first = _aborted(datetime(2026, 8, 20, 7, 31, tzinfo=UTC), 1.36)
    assert _run({"hyxlab-sweep.timer": [first]}, now=now)[0]
    assert not _run({"hyxlab-sweep.timer": [first]}, now=now)[0]

    second = _aborted(datetime(2026, 8, 21, 7, 40, tzinfo=UTC), 1.5)
    failed, _ = _run({"hyxlab-sweep.timer": [first, second]}, now=now)
    assert failed == {"batch units within measured run budget"}
    assert "08-21 07:40Z" in capsys.readouterr().out


def test_a_reported_catch_up_stays_one_after_its_abort_leaves_the_lookback(capsys):
    """An abort always ENDS before the catch-up it certifies, so it ages out first.

    Live case: the 09-10 07:45Z abort left the 7-day read at 09-17 10:00Z while
    the 09-11 22:49Z catch-up it certified was still in it. With no sibling
    left to certify it, the run re-classified as a stale budget and QA went red
    for a constant nobody could repair. The certification was made while the
    abort was visible and is on the record; losing the witness does not revoke it.
    """
    abort = _aborted(datetime(2026, 9, 10, 7, 45, tzinfo=UTC), 1.58)
    catch_up = _sweep(datetime(2026, 9, 11, 22, 49, tzinfo=UTC), 16.66)
    assert _run({"hyxlab-sweep.timer": [abort, catch_up]}, now=datetime(2026, 9, 12, tzinfo=UTC))[0]
    capsys.readouterr()

    failed, _ = _run({"hyxlab-sweep.timer": [catch_up]}, now=datetime(2026, 9, 17, 10, tzinfo=UTC))
    assert not failed
    out = capsys.readouterr().out
    assert "WATCH" in out and "catch-up" in out and "16.66h" in out and "already reported" in out


def test_an_unrecorded_breach_with_no_abort_in_view_still_fails(capsys):
    """The control: only a RECORDED catch-up survives its abort ageing out."""
    runs = {"hyxlab-sweep.timer": [_sweep(datetime(2026, 9, 11, 22, 49, tzinfo=UTC), 16.66)]}
    failed, _ = _run(runs, now=datetime(2026, 9, 17, 10, tzinfo=UTC))
    assert failed == {"batch units within measured run budget"}
    assert "catch-up" not in capsys.readouterr().out


# --- #118: a failure with no `Consumed` line ---------------------------------
#
# Live case, verbatim. The 10-05 sweep exited 1 at boot before its cgroup did
# any work, so systemd wrote no `Consumed` line, and the failure flag rode on
# to the 10-06 run: a CLEAN 18.94h finish (`'aborted': False` in its own done
# line) read as an abort for five QA runs. On 10-12 the 10-05 line left the
# 7-day read, the flag stopped leaking, and the same run flipped to a stale-
# budget FAIL -- for a run that was in truth catching up the missed day.

BOOT_FAIL_THEN_CLEAN_RUN = (
    "2026-10-05T04:01:39-05:00 hyz systemd[765]: Starting hyxlab daily incremental sweep...\n"
    "2026-10-05T04:01:39-05:00 hyz systemd[765]: hyxlab-sweep.service: "
    "Main process exited, code=exited, status=1/FAILURE\n"
    "2026-10-05T04:01:39-05:00 hyz systemd[765]: hyxlab-sweep.service: "
    "Failed with result 'exit-code'.\n"
    "-- Boot b626d443e4b54894aa5a8b952c609d9b --\n"
    "2026-10-06T01:10:00-05:00 hyz systemd[759]: Starting hyxlab daily incremental sweep...\n"
    "2026-10-06T20:06:38-05:00 hyz systemd[759]: Finished hyxlab daily incremental sweep.\n"
    "2026-10-06T20:06:38-05:00 hyz systemd[759]: hyxlab-sweep.service: Consumed 2h 53min "
    "43.660s CPU time over 18h 56min 37.744s wall clock time, 14.8G memory peak."
)

QA_10_12 = datetime(2026, 10, 12, 10, 0, tzinfo=UTC)


def _sweep_journal(text):
    return lambda unit, since, until: text if unit == "hyxlab-sweep.service" else ""


def test_a_failure_with_no_consumed_line_does_not_leak_onto_the_next_run(monkeypatch):
    monkeypatch.setattr(qa, "_journal", _sweep_journal(BOOT_FAIL_THEN_CLEAN_RUN))
    sweep = qa.read_batch_runs(now=QA_10_12)["hyxlab-sweep.timer"]
    assert [(r.ok, round(r.wall_h, 2)) for r in sweep] == [(False, 0.0), (True, 18.94)]
    assert sweep[0].end == datetime(2026, 10, 5, 9, 1, 39, tzinfo=UTC)


@pytest.mark.parametrize("boundary", ["-- Boot", "Starting"])
def test_each_run_boundary_closes_a_cgroupless_failure(monkeypatch, boundary):
    """Either boundary alone must close it -- a reboot need not precede a start."""
    lines = [
        ln
        for ln in BOOT_FAIL_THEN_CLEAN_RUN.splitlines()
        if not (ln.startswith("-- Boot") if boundary == "Starting" else "T01:10:00" in ln)
    ]
    monkeypatch.setattr(qa, "_journal", _sweep_journal("\n".join(lines)))
    sweep = qa.read_batch_runs(now=QA_10_12)["hyxlab-sweep.timer"]
    assert [r.ok for r in sweep] == [False, True]


def test_a_cgroupless_failure_at_the_end_of_the_read_is_still_an_abort(monkeypatch):
    head = "\n".join(BOOT_FAIL_THEN_CLEAN_RUN.splitlines()[:3])
    monkeypatch.setattr(qa, "_journal", _sweep_journal(head))
    sweep = qa.read_batch_runs(now=QA_10_12)["hyxlab-sweep.timer"]
    assert [(r.ok, r.wall_h) for r in sweep] == [(False, 0.0)]


def test_the_read_reaches_behind_the_lookback_for_the_catch_up_witness(monkeypatch):
    seen = []
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: seen.append(since) or "")
    qa.read_batch_runs(now=QA_10_12)
    days = qa.BATCH_RUN_LOOKBACK_DAYS + qa.BATCH_RUN_CONTEXT_DAYS
    assert set(seen) == {QA_10_12 - timedelta(days=days)}
    assert qa.BATCH_RUN_CONTEXT_DAYS >= 1


def test_the_10_12_reading_is_a_catch_up_not_a_stale_budget(monkeypatch, capsys):
    """The 10-05 abort sits behind the lookback yet still certifies 10-06."""
    monkeypatch.setattr(qa, "_journal", _sweep_journal(BOOT_FAIL_THEN_CLEAN_RUN))
    _run(None, now=QA_10_12)
    out = capsys.readouterr().out
    assert "catch-up after the 10-05 09:01Z abort" in out
    # The context abort is a witness only: not counted, not reported.
    assert "aborted (" not in out and "ABORTED" not in out


def test_a_context_run_is_never_a_verdict(capsys):
    """A breach that ended before the lookback is out of scope, as before."""
    old = _sweep(QA_10_12 - timedelta(days=8), 18.0)
    failed, _ = _run({"hyxlab-sweep.timer": [old]}, now=QA_10_12)
    assert "18.00h" not in capsys.readouterr().out
    assert failed == set()


# --- the done line's segments ride the breach line ---------------------------
# The 2026-10-22 poly run breached 8.0h by 10 min, and the whole excess lived
# in `closed_fetched` (1,604 markets vs 1,056-1,225 on the three prior lines;
# 322 of them the one-day repair re-fetch of mistakes #131). Read bare, the
# breach line called the budget stale on a day it was right; the decomposition
# is what tells universe growth (open), backlog or repair (closed_fetched) and
# archive contention (flush) apart, and it has to be ON the line.

# Verbatim from the journal, the done + attach_wait + Finished + Consumed quartet.
POLY_10_22_LINES = (
    '2026-10-22T12:25:38+00:00 hyz python[1692960]: [poly] done: {"markets": 18789, '
    '"errors": 9, "skipped_resolved": 10896, "n_prices": 806685, "n_trades": 1285866, '
    '"segments": {"open": {"markets": 6289, "prices": 475984, "trades": 4626211, '
    '"wall_min": 236.4}, "closed_fetched": {"markets": 1604, "prices": 330701, '
    '"trades": 1159628, "wall_min": 134.0}, "closed_skipped": {"markets": 10896, '
    '"prices": 0, "trades": 0, "wall_min": 0.0}}, "flush_min": 115.8, "n_tail_stops": 16, '
    '"elapsed_min": 486.3, "error_classes": {"ReadTimeout": 9}, "http_retries": '
    '{"keyset_page": 0, "keyset_restart": 0, "tail_truncated": 16, "tail_truncated_empty": 7, '
    '"total": 0}, "keyset_budget_frac": 0.0}\n'
    "2026-10-22T12:25:38+00:00 hyz python[1692960]: [poly] attach_wait: on hyxlab.duckdb "
    "754 attaches, 15 contended, worst attach 2.0s of 42.0s elapsed\n"
    "2026-10-22T12:25:38+00:00 hyz systemd[758]: Finished hyxlab polymarket daily archival sweep.\n"
    "2026-10-22T12:25:38+00:00 hyz systemd[758]: hyxlab-poly-sweep.service: Consumed 2h 53min "
    "56.058s CPU time over 8h 10min 25.218s wall clock time, 6G memory peak.\n"
)
POLY_10_22_CLAUSE = (
    " [open 6,289 mkts 236.4 min; closed_fetched 1,604 mkts 134.0 min; "
    "closed_skipped 10,896 mkts 0.0 min; flush 115.8 min]"
)
QA_10_23 = datetime(2026, 10, 23, 10, 0, tzinfo=UTC)


def _poly_journal(text):
    return lambda unit, since, until: text if unit == "hyxlab-poly-sweep.service" else ""


def test_the_10_22_poly_done_line_is_read_onto_its_run(monkeypatch):
    monkeypatch.setattr(qa, "_journal", _poly_journal(POLY_10_22_LINES))
    (run,) = qa.read_batch_runs(now=QA_10_23)["hyxlab-poly-sweep.timer"]
    assert run.ok and round(run.wall_h, 2) == 8.17
    assert run.segments == POLY_10_22_CLAUSE


def test_the_10_22_breach_line_carries_the_segments(monkeypatch, capsys):
    monkeypatch.setattr(qa, "_journal", _poly_journal(POLY_10_22_LINES))
    failed, _ = _run(None, now=QA_10_23)
    assert failed == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert "hyxlab-poly-sweep.timer ran 8.17h (budget 8h), 10-22 04:15Z -> 10-22 12:25Z" in out
    assert POLY_10_22_CLAUSE in out


def test_a_done_line_describes_only_the_consumed_line_that_follows_it(monkeypatch):
    """Two runs in one read: the first's done line must not ride on to the
    second (which here printed none -- a boundary or a kill between them)."""
    second = (
        "2026-10-23T04:15:00+00:00 hyz systemd[758]: Starting hyxlab polymarket daily "
        "archival sweep...\n"
        "2026-10-23T11:00:00+00:00 hyz systemd[758]: hyxlab-poly-sweep.service: Consumed 2h "
        "CPU time over 6h 45min wall clock time, 6G memory peak.\n"
    )
    monkeypatch.setattr(qa, "_journal", _poly_journal(POLY_10_22_LINES + second))
    first, nxt = qa.read_batch_runs(now=QA_10_23 + timedelta(days=1))["hyxlab-poly-sweep.timer"]
    assert first.segments == POLY_10_22_CLAUSE
    assert nxt.segments == ""


def test_a_unit_with_no_done_line_renders_no_brackets(monkeypatch, capsys):
    """The Kalshi sweep prints no `done:` JSON; its breach line is unchanged."""
    monkeypatch.setattr(qa, "_journal", lambda unit, since, until: REAL_LINE)
    (run,) = qa.read_batch_runs(now=NOW)["hyxlab-sweep.timer"]
    assert run.segments == ""
    _run(None, now=NOW)
    assert "[" not in capsys.readouterr().out.split("10-03 21:16Z")[0].split("->")[-1]


@pytest.mark.parametrize(
    "done,clause",
    [
        ({}, ""),
        ({"segments": {}}, ""),
        ({"flush_min": 12.34}, " [flush 12.3 min]"),
        ({"flush_min": 12.34, "flush_lock_min": 3.21}, " [flush 12.3 min (lock 3.2 min)]"),
        ({"flush_min": 12.34, "flush_lock_min": "x"}, " [flush 12.3 min]"),
        # The burst's statements ride the flush, largest first; zeros and
        # junk are left out.
        (
            {
                "flush_min": 92.6,
                "flush_lock_min": 10.8,
                "flush_steps_min": {"open": 0.1, "prices": 8.12, "trades": 55.04, "close": 0.0},
            },
            " [flush 92.6 min (lock 10.8 min) = trades 55.0, prices 8.1, open 0.1]",
        ),
        ({"flush_min": 1.0, "flush_steps_min": {"trades": "x", "close": 0.0}}, " [flush 1.0 min]"),
        ({"flush_min": 1.0, "flush_steps_min": 7}, " [flush 1.0 min]"),
        ({"segments": {"open": {"markets": "x", "wall_min": 1.0}}}, ""),
        (
            {"segments": {"open": {"markets": 10, "wall_min": 2.0}}, "flush_min": None},
            " [open 10 mkts 2.0 min]",
        ),
        # A class carries its per-market rate, the only term of its wall
        # that moves when the UNIT slows rather than the enumeration grows;
        # a class with no markets has no rate to print.
        (
            {"by_class": {"ladder": {"n": 2, "wall_s": 120.0, "markets": 400}}},
            " [ladder 2 series/400 mkts 2.0 min (0.300 s/mkt)]",
        ),
        (
            {"by_class": {"dense": {"n": 0, "wall_s": 0.0, "markets": 0}}},
            " [dense 0 series/0 mkts 0.0 min]",
        ),
        # The Kalshi sweep's queue on the writer flock rides after its classes.
        (
            {
                "by_class": {"dense": {"n": 0, "wall_s": 0.0, "markets": 0}},
                "lock_wait": {"n": 8718, "min": 41.26, "worst_s": 94.06, "long_n": 31},
            },
            " [dense 0 series/0 mkts 0.0 min; writer-lock queue 41.3 min (worst 94.1 s)]",
        ),
        ({"lock_wait": {"min": "x", "worst_s": 1.0}}, ""),
        ({"lock_wait": 3}, ""),
    ],
)
def test_segments_clause_leaves_out_what_it_cannot_render(done, clause):
    assert qa._segments_clause(done) == clause


def test_an_unparseable_done_line_reads_as_no_segments(monkeypatch):
    bad = POLY_10_22_LINES.replace('"flush_min": 115.8', '"flush_min": 115.8 oops')
    monkeypatch.setattr(qa, "_journal", _poly_journal(bad))
    (run,) = qa.read_batch_runs(now=QA_10_23)["hyxlab-poly-sweep.timer"]
    assert run.ok and run.segments == ""


# The Kalshi sweep's done line is a dict REPR (single quotes, tuples), not
# JSON, decomposed by `by_class` with `wall_s`. Verbatim from 10-20 20:31Z.
KALSHI_10_20_LINES = (
    "2026-10-20T20:31:25+00:00 hyz python[1500000]: [sweep] done: {'series': 4031, "
    "'markets': 68689, 'candles': 195594, 'errors': 0, 'lock_skips': 0, 'truncated': 2, "
    "'aborted': False, 'tapes_skipped': 56326, 'elapsed_min': 696.8, 'slowest': "
    "[('KXETHD', 3061.7, 6940), ('KXETH', 3001.4, 6940), ('KXBTC15M', 2862.6, 96)], "
    "'by_class': {'ladder': {'n': 33, 'wall_s': 29728.4, 'markets': 64175}, 'dense': "
    "{'n': 1, 'wall_s': 2862.6, 'markets': 96, 'tickers': ['KXBTC15M']}, 'small': "
    "{'n': 3997, 'wall_s': 9218.7, 'markets': 4418}}}\n"
    "2026-10-20T20:31:26+00:00 hyz systemd[758]: hyxlab-sweep.service: Consumed 1h 50min "
    "CPU time over 12h 50min 12.000s wall clock time, 6G memory peak.\n"
)


def test_the_kalshi_sweeps_dict_repr_done_line_is_read_too(monkeypatch, capsys):
    monkeypatch.setattr(qa, "_journal", _sweep_journal(KALSHI_10_20_LINES))
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    (run,) = qa.read_batch_runs(now=now)["hyxlab-sweep.timer"]
    assert run.segments == (
        " [ladder 33 series/64,175 mkts 495.5 min (0.463 s/mkt); "
        "dense 1 series/96 mkts 47.7 min (29.819 s/mkt); "
        "small 3,997 series/4,418 mkts 153.6 min (2.087 s/mkt)]"
    )
    failed, _ = _run(None, now=now)
    assert failed == {"batch units within measured run budget"}
    assert "10-20 07:41Z -> 10-20 20:31Z" + run.segments in capsys.readouterr().out


def test_a_done_line_that_is_neither_json_nor_a_literal_reads_as_no_segments(monkeypatch):
    bad = KALSHI_10_20_LINES.replace("'aborted': False", "'aborted': os.system('x')")
    monkeypatch.setattr(qa, "_journal", _sweep_journal(bad))
    (run,) = qa.read_batch_runs(now=datetime(2026, 10, 21, 10, 0, tzinfo=UTC))["hyxlab-sweep.timer"]
    assert run.segments == ""


# ---- a run the HOST cut (mistakes #260) --------------------------------------
#
# The real shape, 2026-11-30: the poly sweep started on its slot, its last
# journal record is 3.66 h in, and the next record of the unit is the next
# boot's marker. No failure result, no `Consumed` line -- the manager died
# with the host (and the journal had stopped hours before it, #261).
POWEROFF_CUT_RUN = """\
2026-11-29T22:15:00-06:00 hyz systemd[777]: Starting hyxlab polymarket daily archival sweep...
2026-11-29T22:15:01-06:00 hyz python[1526317]: [poly] enumerating markets via Gamma (volume-desc)...
2026-11-30T01:54:48-06:00 hyz python[1526317]: [poly] flush failed, batch held: FATAL Error: Failed to create checkpoint
-- Boot 82885aecb39b451ebcb39cca01012755 --
2026-11-30T22:15:00-06:00 hyz systemd[758]: Starting hyxlab polymarket daily archival sweep...
2026-11-30T22:15:00-06:00 hyz python[458415]: [poly] enumerating markets via Gamma (volume-desc)...
"""
QA_12_01 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _poly_journal(text):
    return lambda unit, since, until: text if unit == "hyxlab-poly-sweep.service" else ""


def test_a_run_cut_by_a_poweroff_is_an_abort_ending_at_its_last_record(monkeypatch):
    monkeypatch.setattr(qa, "_journal", _poly_journal(POWEROFF_CUT_RUN))
    runs = qa.read_batch_runs(now=QA_12_01)["hyxlab-poly-sweep.timer"]
    # One run: the cut one. The run in flight after the boot has no end yet.
    assert [(r.ok, r.end) for r in runs] == [(False, datetime(2026, 11, 30, 7, 54, 48, tzinfo=UTC))]
    assert runs[0].wall_h == pytest.approx(3.663, abs=1e-3)
    assert qa.poly_cut_runs(now=QA_12_01) == runs


def test_the_cut_runs_stats_group_votes_on_neither_side_of_the_universe_ratio(monkeypatch):
    """The 12-01 QA printed `last completed sweep 2026-11-30 04:15Z enumerated
    2907 markets vs prior-10d peak 19359` off this group."""
    monkeypatch.setattr(qa, "_journal", _poly_journal(POWEROFF_CUT_RUN))
    groups = [(datetime(2026, 11, 30, 4, 15, 1), 2907), (datetime(2026, 11, 29, 4, 15, 2), 19359)]
    kept, cut = qa._split_cut_runs(groups, qa.poly_cut_runs(now=QA_12_01))
    assert kept == groups[1:]
    assert [(ts, n) for ts, n, _ in cut] == groups[:1]


def test_a_start_followed_by_a_start_with_no_boot_between_is_still_no_run(monkeypatch):
    """Only the boot marker is evidence of a reset: without it the missing
    accounting can be a journal line dropped on a full disk."""
    text = "\n".join(ln for ln in POWEROFF_CUT_RUN.splitlines() if not ln.startswith("-- Boot"))
    monkeypatch.setattr(qa, "_journal", _poly_journal(text))
    assert qa.read_batch_runs(now=QA_12_01)["hyxlab-poly-sweep.timer"] == []


def test_a_boot_marker_after_a_run_that_closed_cuts_nothing(monkeypatch):
    text = GOOD_RUN_LINES.rstrip("\n") + "\n-- Boot 82885aecb39b451ebcb39cca01012755 --\n"
    monkeypatch.setattr(qa, "_journal", _sweep_journal(text))
    sweep = qa.read_batch_runs(now=datetime(2026, 8, 20, tzinfo=UTC))["hyxlab-sweep.timer"]
    assert [r.ok for r in sweep] == [True]


# --- a backlog one catch-up run did not finish (2026-12-03) -----------------
#
# The sweep's per-series budgets cut a series that is too far behind and leave
# the rest for the next run, so a two-day outage is more than one long run.
# Walls are the journal's and the backlog is `sweep_log`'s: the 12-01 abort,
# the 12-02 catch-up (7 series cut, 294.8 h of close-time behind between
# them), and the run after it on its own slot.


def _left(end, wall_h, truncated, backlog_h, ok=True):
    return BatchRun(
        "hyxlab-sweep.timer", end, wall_h, ok=ok, truncated=truncated, backlog_h=backlog_h
    )


ABORT_12_01 = BatchRun(
    "hyxlab-sweep.timer", datetime(2026, 12, 1, 15, 31, tzinfo=UTC), 9.35, ok=False
)
CATCH_UP_12_02 = _left(datetime(2026, 12, 2, 21, 58, tzinfo=UTC), 15.82, 7, 294.8)
QA_12_04 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def _second_day(truncated=7, backlog_h=229.6, wall_h=15.5):
    return _left(datetime(2026, 12, 3, 21, 40, tzinfo=UTC), wall_h, truncated, backlog_h)


def test_the_second_day_of_a_backlog_is_a_catch_up_carried_over(capsys):
    runs = {"hyxlab-sweep.timer": [ABORT_12_01, CATCH_UP_12_02, _second_day()]}
    assert _run(runs, now=QA_12_04)[0] == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert (
        "hyxlab-sweep.timer ran 15.50h (budget 12.5h), 12-03 06:10Z -> 12-03 21:40Z — catch-up "
        "carried over: the run ending 12-02 21:58Z was itself a catch-up and left 7 truncated "
        "series 295 h behind between them; this one left 7 series 230 h behind, not a stale "
        "budget"
    ) in out
    assert "catch-up after the 12-01 15:31Z abort" in out  # the first day keeps its own witness

    assert not _run(runs, now=QA_12_04)[0]  # reported once, then a WATCH
    out = capsys.readouterr().out
    assert "WATCH" in out and "15.50h" in out and "catch-up carried over" in out


def test_a_backlog_that_did_not_shrink_behind_a_catch_up_is_a_stale_budget(capsys):
    """The bound: a budget the listings outgrew leaves as much or more owed."""
    for backlog_h in (294.8, 340.0):
        runs = {"hyxlab-sweep.timer": [ABORT_12_01, CATCH_UP_12_02, _second_day(7, backlog_h)]}
        _run(runs, now=QA_12_04)
        capsys.readouterr()
        assert _run(runs, now=QA_12_04)[0] == {"batch units within measured run budget"}
        assert "carried over" not in capsys.readouterr().out


def test_the_same_series_count_with_fewer_hours_owed_is_still_a_shrinking_backlog():
    """12-03 as it happened: seven series cut on both days. A count of
    truncated series, or of markets walked, sits on a plateau while several
    series are at their budget; the hours are what fall."""
    second = _second_day(truncated=7, backlog_h=229.6)
    assert qa._catch_up_carried(second, [ABORT_12_01, CATCH_UP_12_02, second]) is CATCH_UP_12_02


def test_the_last_day_of_a_catch_up_leaves_nothing_and_is_still_carried():
    done = _second_day(truncated=0, backlog_h=0.0, wall_h=13.0)
    assert qa._catch_up_carried(done, [ABORT_12_01, CATCH_UP_12_02, done]) is CATCH_UP_12_02


def test_a_catch_up_that_left_nothing_carried_nothing(capsys):
    done = _left(CATCH_UP_12_02.end, 15.82, 0, 0.0)
    runs = {"hyxlab-sweep.timer": [ABORT_12_01, done, _second_day(0, 0.0)]}
    _run(runs, now=QA_12_04)
    assert _run(runs, now=QA_12_04)[0] == {"batch units within measured run budget"}
    assert "carried over" not in capsys.readouterr().out


def test_truncation_on_an_ordinary_day_certifies_nothing(capsys):
    """A series at its budget every day (KXSOLE through 11-26) is not a backlog
    witness: the run before the breach has to be a catch-up itself."""
    ordinary = _left(datetime(2026, 12, 2, 17, 30, tzinfo=UTC), 11.3, 7, 294.8)
    runs = {"hyxlab-sweep.timer": [ordinary, _second_day()]}
    assert qa._catch_up_carried(runs["hyxlab-sweep.timer"][1], runs["hyxlab-sweep.timer"]) is None
    _run(runs, now=QA_12_04)
    assert _run(runs, now=QA_12_04)[0] == {"batch units within measured run budget"}
    assert "catch-up" not in capsys.readouterr().out


def test_a_backlog_is_carried_run_to_run_only_while_it_keeps_falling():
    third = _left(datetime(2026, 12, 4, 19, 40, tzinfo=UTC), 13.5, 5, 160.0)
    chain = [ABORT_12_01, CATCH_UP_12_02, _second_day(), third]
    assert qa._catch_up_carried(third, chain) is chain[2]
    assert qa._catch_up_witness(third, chain) is chain[2]
    stalled = _left(third.end, 13.5, 5, 229.6)
    assert qa._catch_up_witness(stalled, [*chain[:3], stalled]) is None
    # the chain needs its root in the read: without the abort nothing is certified
    assert qa._catch_up_witness(third, chain[1:]) is None


def test_an_unread_backlog_certifies_nothing():
    """`None` is the archive section not having run -- never zero hours owed."""
    second = _second_day()
    for prior in (
        BatchRun("hyxlab-sweep.timer", CATCH_UP_12_02.end, 15.82),
        _left(CATCH_UP_12_02.end, 15.82, 7, None),
    ):
        assert qa._catch_up_carried(second, [ABORT_12_01, prior, second]) is None
    unread = _second_day(backlog_h=None)
    assert qa._catch_up_carried(unread, [ABORT_12_01, CATCH_UP_12_02, unread]) is None


def test_the_run_straight_after_an_abort_keeps_the_aborts_clause():
    """Order of the arms: the abort is the nearer witness when both could speak."""
    rerun = _left(datetime(2026, 12, 2, 21, 58, tzinfo=UTC), 15.82, 7, 294.8)
    assert qa._catch_up_carried(rerun, [ABORT_12_01, rerun]) is None
    assert "after the 12-01 15:31Z abort" in qa._catch_up_clause(rerun, [ABORT_12_01, rerun])
    # an abort that cut series before it died is still not a run that "left a
    # backlog": what it left is everything (itself behind an abort, so it would
    # pass as a certified carrier if its exit were not read)
    earlier = BatchRun(
        "hyxlab-sweep.timer", datetime(2026, 11, 30, 6, 18, tzinfo=UTC), 0.15, ok=False
    )
    cut_abort = _left(ABORT_12_01.end, 9.35, 3, 400.0, ok=False)
    assert qa._catch_up_witness(cut_abort, [earlier, cut_abort]) is earlier
    assert qa._catch_up_carried(rerun, [earlier, cut_abort, rerun]) is None


def test_the_carried_clause_moves_with_each_number_it_prints():
    second = _second_day()
    base = qa._catch_up_clause(second, [ABORT_12_01, CATCH_UP_12_02, second])
    variants = [
        (_second_day(backlog_h=228.0), CATCH_UP_12_02),
        (_second_day(truncated=6), CATCH_UP_12_02),
        (second, _left(CATCH_UP_12_02.end, 15.82, 7, 296.0)),
        (second, _left(CATCH_UP_12_02.end, 15.82, 6, 294.8)),
        (second, _left(CATCH_UP_12_02.end - timedelta(minutes=1), 15.82, 7, 294.8)),
    ]
    for run, prior in variants:
        assert qa._catch_up_clause(run, [ABORT_12_01, prior, run]) not in ("", base)


# `sweep_log` as it stood 2026-12-03 20:18Z for the two runs (naive UTC, as the
# table keeps it): swept_at, max_close. KXXRP/KXXRPD had not been reached on
# the second day when it was read.
SWEEP_LOG_TRUNCATED = [
    ("2026-12-01 08:55", "2026-12-01 07:00"),  # inside the ABORTED 12-01 run
    ("2026-12-02 12:46", "2026-11-30 22:00"),  # KXETHD
    ("2026-12-02 15:00", "2026-11-30 21:00"),  # KXNASDAQ100U
    ("2026-12-02 16:24", "2026-12-01 10:00"),  # KXPLATINUMH
    ("2026-12-02 18:16", "2026-11-30 16:00"),  # KXSOLD
    ("2026-12-02 19:15", "2026-11-30 17:00"),  # KXSOLE
    ("2026-12-02 21:14", "2026-12-01 04:00"),  # KXXRP
    ("2026-12-02 21:48", "2026-12-01 04:00"),  # KXXRPD
    ("2026-12-03 13:09", "2026-12-02 05:00"),
    ("2026-12-03 14:25", "2026-12-01 21:00"),
    ("2026-12-03 15:23", "2026-12-02 12:00"),
    ("2026-12-03 16:59", "2026-12-02 03:00"),
    ("2026-12-03 18:10", "2026-12-02 04:00"),
]


def _truncations():
    out = []
    for at, mc in SWEEP_LOG_TRUNCATED:
        a, m = datetime.fromisoformat(at), datetime.fromisoformat(mc)
        out.append((a, (a - m).total_seconds() / 3600.0))
    return out


def test_a_runs_backlog_is_the_rows_cut_inside_its_own_interval():
    first = BatchRun("hyxlab-sweep.timer", datetime(2026, 12, 2, 21, 58, 59, tzinfo=UTC), 15.816)
    n, hours = qa.run_backlog(first, _truncations())
    assert n == 7
    # 38.77 + 42.00 + 30.40 + 50.27 + 50.25 + 41.23 + 41.80
    assert hours == pytest.approx(294.72, abs=0.01)
    second = BatchRun("hyxlab-sweep.timer", datetime(2026, 12, 3, 20, 18, tzinfo=UTC), 14.13)
    n, hours = qa.run_backlog(second, _truncations())
    # 32.15 + 41.42 + 27.38 + 37.98 + 38.17
    assert (n, round(hours, 1)) == (5, 177.1)
    # a run that cut nothing left nothing; an unread archive left an unknown
    quiet = BatchRun("hyxlab-sweep.timer", datetime(2026, 11, 27, 15, 48, tzinfo=UTC), 9.65)
    assert qa.run_backlog(quiet, _truncations()) == (0, 0.0)
    assert qa.run_backlog(first, None) == (None, None)


def test_the_interval_is_closed_at_both_ends_and_exact():
    run = BatchRun("hyxlab-sweep.timer", datetime(2026, 12, 2, 20, 0, tzinfo=UTC), 2.0)
    rows = [
        (datetime(2026, 12, 2, 17, 59, 59), 1.0),
        (datetime(2026, 12, 2, 18, 0, 0), 2.0),
        (datetime(2026, 12, 2, 20, 0, 0), 4.0),
        (datetime(2026, 12, 2, 20, 0, 1), 8.0),
    ]
    assert qa.run_backlog(run, rows) == (2, 6.0)


def test_only_the_kalshi_sweeps_runs_carry_a_backlog():
    sweep = BatchRun("hyxlab-sweep.timer", datetime(2026, 12, 2, 21, 58, 59, tzinfo=UTC), 15.816)
    poly = BatchRun("hyxlab-poly-sweep.timer", datetime(2026, 12, 2, 12, 46, tzinfo=UTC), 8.5)
    runs = {"hyxlab-sweep.timer": [sweep], "hyxlab-poly-sweep.timer": [poly], "x.timer": None}
    out = qa.with_backlog(runs, _truncations())
    assert out["hyxlab-sweep.timer"][0].truncated == 7
    assert out["hyxlab-sweep.timer"][0].backlog_h == pytest.approx(294.72, abs=0.01)
    assert out["hyxlab-poly-sweep.timer"] == [poly] and out["x.timer"] is None
    unread = qa.with_backlog(runs, None)
    assert unread["hyxlab-sweep.timer"][0].backlog_h is None
    assert qa.with_backlog({"hyxlab-sweep.timer": None}, []) == {"hyxlab-sweep.timer": None}


def _sweep_log_conn(rows):
    import duckdb

    conn = duckdb.connect(":memory:")
    conn.execute(
        "CREATE TABLE sweep_log (series VARCHAR, swept_at TIMESTAMP, min_close TIMESTAMP, "
        "max_close TIMESTAMP, n_markets INTEGER, n_candles INTEGER, status VARCHAR, note VARCHAR)"
    )
    conn.executemany("INSERT INTO sweep_log VALUES (?, ?, NULL, ?, 0, 0, ?, ?)", rows)
    return conn


def test_truncations_are_read_from_the_log_without_repairs_or_other_statuses():
    now = datetime(2026, 12, 4, 10, 0)
    conn = _sweep_log_conn(
        [
            ("KXSOLD", "2026-12-02 18:16", "2026-11-30 16:00", "truncated", "budget 8000 markets"),
            ("KXETH", "2026-12-02 11:19", "2026-12-02 10:00", "ok", None),
            ("KXSOLE", "2026-12-02 19:15", "2026-11-30 17:00", "truncated", None),
            ("KXBTC", "2026-12-02 09:00", "2026-11-30 09:00", "truncated", "repair pass (x)"),
            ("KXERR", "2026-12-02 09:30", None, "truncated", None),
            ("KXOLD", "2026-11-20 09:30", "2026-11-18 09:30", "truncated", None),
        ]
    )
    got = qa.read_sweep_truncations(conn, now)
    assert got == [
        (datetime(2026, 12, 2, 18, 16), pytest.approx(50.267, abs=0.001)),
        (datetime(2026, 12, 2, 19, 15), pytest.approx(50.25)),
    ]
    # the reach is the batch read's own: lookback plus the context days
    edge = now - timedelta(days=qa.BATCH_RUN_LOOKBACK_DAYS + qa.BATCH_RUN_CONTEXT_DAYS)
    conn = _sweep_log_conn(
        [
            ("A", edge + timedelta(minutes=1), edge - timedelta(hours=5), "truncated", None),
            ("B", edge - timedelta(minutes=1), edge - timedelta(hours=5), "truncated", None),
        ]
    )
    assert [at for at, _ in qa.read_sweep_truncations(conn, now)] == [edge + timedelta(minutes=1)]


def test_the_check_reads_the_backlog_the_archive_section_left(monkeypatch, capsys):
    """End to end on the journal path: `qa_batch_run_budget()` with no runs
    passed reads the journal and takes the backlog the archive section read
    inside its hold; with that section not run, the same journal is a stale
    budget."""
    journal = (
        "2026-12-01T15:31:00+00:00 hyz systemd[758]: hyxlab-sweep.service: Failed with result "
        "'exit-code'.\n"
        "2026-12-01T15:31:00+00:00 hyz systemd[758]: hyxlab-sweep.service: Consumed 28min "
        "1.276s CPU time over 9h 21min 971ms wall clock time, 4G memory peak.\n"
        "2026-12-02T06:10:00+00:00 hyz systemd[758]: Starting hyxlab daily incremental sweep...\n"
        "2026-12-02T21:58:59+00:00 hyz systemd[758]: hyxlab-sweep.service: Consumed 1h 3min "
        "31.612s CPU time over 15h 48min 58.854s wall clock time, 4G memory peak.\n"
        "2026-12-03T06:10:00+00:00 hyz systemd[758]: Starting hyxlab daily incremental sweep...\n"
        "2026-12-03T20:18:00+00:00 hyz systemd[758]: hyxlab-sweep.service: Consumed 1h 1min "
        "CPU time over 14h 8min 0.000s wall clock time, 4G memory peak.\n"
    )
    monkeypatch.setattr(qa, "_journal", _sweep_journal(journal))
    monkeypatch.setattr(qa, "_sweep_truncations", _truncations())
    assert _run(None, now=QA_12_04)[0] == {"batch units within measured run budget"}
    out = capsys.readouterr().out
    assert (
        "catch-up carried over: the run ending 12-02 21:58Z was itself a catch-up and left 7 "
        "truncated series 295 h behind between them; this one left 5 series 177 h behind"
    ) in out
    assert not _run(None, now=QA_12_04)[0]
    capsys.readouterr()

    qa.STATE.unlink()
    monkeypatch.setattr(qa, "_sweep_truncations", None)
    _run(None, now=QA_12_04)
    capsys.readouterr()
    assert _run(None, now=QA_12_04)[0] == {"batch units within measured run budget"}
    assert "carried over" not in capsys.readouterr().out


def test_the_archive_section_clears_and_then_sets_the_backlog(monkeypatch):
    """A stale reading from an earlier call must not survive an unreachable
    archive: `qa_archive` resets it before the hold, and `_archive_checks`
    is the only writer (read from the source: the section needs a full
    archive to run)."""
    import inspect

    section = inspect.getsource(qa.qa_archive)
    assert section.index("_sweep_truncations = None") < section.index("with _held_ro(path)")
    assert "_sweep_truncations = read_sweep_truncations(conn, now)" in inspect.getsource(
        qa._archive_checks
    )
