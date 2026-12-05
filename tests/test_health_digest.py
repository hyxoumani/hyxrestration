"""The digest that gives the box's one egress channel something measured to carry.

Five passes in a row built a checker and found its verdict read by nothing.
`collector.health` answers the successor question those passes kept deferring --
does any signal LEAVE this box -- by measuring that the answer is "one thing,
and it carries only prose" (`git push origin main` from `scripts/autoloop.sh`,
with `/data/` and `/reports/` gitignored so no checker OUTPUT can ride it), and
then making the autoloop's cold start read a machine-written digest.

This suite exists because the digest's whole value is that it does not LIE. Four
properties of systemd's persisted state were measured on 2026-09-06 before they
were reported, and each is a way a naive digest would report a stale fact in the
present tense. They are asserted against `judge`, which is pure, so the arms hold
regardless of what this box happens to be doing while the suite runs.

The fifth is the live defect the digest found on its first run, and it is the
reason `qa_record_path` exists at all.
"""

from __future__ import annotations

import ast
import dataclasses
import io
import json
import re
import subprocess
import tokenize
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from collector import health, qa
from collector.qa import _load_state, _prior_run

REPO = Path(__file__).resolve().parent.parent
NOW = 1_788_704_400.0  # 2026-09-06 09:20:00 CDT, the moment the fields below were read


def svc(**over: str) -> dict[str, str]:
    """A healthy exited oneshot, as `systemctl show --timestamp=unix` rendered it."""
    base = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "SubState": "dead",
        "Result": "success",
        "NRestarts": "0",
        "ExecMainStatus": "0",
        "ExecMainStartTimestamp": "@1788704100",
        "ExecMainExitTimestamp": "@1788704132",
        "WorkingDirectory": "/home/devs/workspace/hyxrestration-stable",
    }
    return base | over


def timer(**over: str) -> dict[str, str]:
    base = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "Result": "success",
        "LastTriggerUSec": "@1788704100",
        "NextElapseUSecRealtime": "@1788704400",
    }
    return base | over


# --------------------------------------------------------------------------
# (1) `Result` is the PRIOR run's while a unit is in flight.
# --------------------------------------------------------------------------


def test_a_unit_in_flight_is_running_not_its_previous_result() -> None:
    """Measured: hyxlab-sweep, poly-sweep and autoloop all read
    ActiveState=activating with Result=success -- success belonging to the
    PREVIOUS run, with today's still executing. Reporting that as the current
    result would misreport exactly the long multi-hour units whose failures
    matter most."""
    h = health.judge(
        "hyxlab-sweep.service",
        svc(ActiveState="activating", Result="success", ExecMainExitTimestamp=""),
        timer(NextElapseUSecRealtime=""),
        NOW,
    )
    assert h.state == "RUNNING"
    assert "success" not in h.detail, "a run in flight must quote no result at all"


def test_a_running_unit_that_previously_failed_still_reads_running() -> None:
    """The same field, the other way round: a unit whose LAST run failed but
    which is running NOW is not currently failed. If RUNNING were decided after
    the result arm, every retry of a failing unit would read FAILED forever."""
    h = health.judge(
        "hyxlab-sweep.service",
        svc(
            ActiveState="activating",
            Result="exit-code",
            ExecMainStatus="1",
            ExecMainExitTimestamp="",
        ),
        timer(NextElapseUSecRealtime=""),
        NOW,
    )
    assert h.state == "RUNNING"


# --------------------------------------------------------------------------
# (2) `ExecMainStatus=0` is a default, not a measurement.
# --------------------------------------------------------------------------


def test_exit_status_is_only_read_once_the_unit_has_exited() -> None:
    """Every unit that has never exited reports ExecMainStatus=0 -- the daemons
    up since 08-29 do, and so would a unit that has never run. The status is a
    measurement only when ExecMainExitTimestamp is populated."""
    never_exited = svc(ExecMainExitTimestamp="", ExecMainStatus="0", ActiveState="inactive")
    h = health.judge("hyxlab-qa.service", never_exited, timer(LastTriggerUSec=""), NOW)
    assert h.state == "NEVER-RAN", f"a unit with no trigger and no exit is not a pass: {h}"


def test_a_scheduled_first_run_is_not_a_fault() -> None:
    """A timer with no trigger and a next elapse still AHEAD is a new unit
    waiting for its first slot -- `hyxlab-atlas.timer` on 2026-10-17, enabled
    38h before its Monday 02:48Z slot, and `hyxlab-divergence` across three
    digests in 2026-09. Printing those as ATTENTION outranks the ladder for
    a unit whose schedule is on the same line; the manager has it covered,
    and the LATE arm catches the slot going by. The verdict says WHEN."""
    never = svc(ExecMainExitTimestamp="", ExecMainStatus="0", ActiveState="inactive")
    h = health.judge(
        "hyxlab-atlas.service",
        never,
        timer(LastTriggerUSec="", NextElapseUSecRealtime=f"@{int(NOW) + 38 * 3600}"),
        NOW,
    )
    assert h.state == "FIRST-DUE", h
    assert h.ok, "a scheduled first run must not be counted against the box"
    assert "38.0h" in h.detail, h.detail
    # The slot already passed without a trigger: that is the fault the arm
    # exists for, and a next elapse in the past must not excuse it.
    h = health.judge(
        "hyxlab-atlas.service",
        never,
        timer(LastTriggerUSec="", NextElapseUSecRealtime=f"@{int(NOW) - 3600}"),
        NOW,
    )
    assert h.state == "NEVER-RAN", h
    assert not h.ok


def test_a_unit_run_by_hand_before_its_first_slot_says_when_it_ran() -> None:
    """`hyxlab-econwatch` on 2026-11-24: started by hand at 20:40Z, 7 h before
    its first slot, so the timer had no trigger and the service had an exit.
    The digest printed `OK ... last ran never` -- the timer's stamp under the
    service's name."""
    h = health.judge(
        "hyxlab-econwatch.service",
        svc(ExecMainExitTimestamp=f"@{int(NOW) - 120}", ExecMainStatus="0", ActiveState="inactive"),
        timer(LastTriggerUSec="", NextElapseUSecRealtime=f"@{int(NOW) + 7 * 3600}"),
        NOW,
    )
    assert h.state == "OK", h
    assert "never" not in h.detail, h.detail


def test_a_nonzero_status_on_a_unit_that_never_exited_is_not_a_failure() -> None:
    """The gate itself, exercised. Without it the reported failure would rest on
    a field that was never written by a run -- ExecMainStatus carries whatever
    the manager last put there, and "never exited" is precisely the case where
    that is not a measurement. The manager's own word for this unit is success."""
    h = health.judge(
        "hyxlab-qa.service",
        svc(ExecMainStatus="1", ExecMainExitTimestamp="", Result="success"),
        timer(),
        NOW,
    )
    assert h.state != "FAILED", f"a status no run wrote must not condemn the unit: {h}"


def test_a_nonzero_exit_with_a_success_result_is_still_a_failure() -> None:
    h = health.judge("hyxlab-qa.service", svc(ExecMainStatus="1"), timer(), NOW)
    assert h.state == "FAILED"
    assert "exit=1" in h.detail


def test_a_failed_result_is_a_failure() -> None:
    h = health.judge("hyxlab-qa.service", svc(Result="exit-code", ExecMainStatus="1"), timer(), NOW)
    assert h.state == "FAILED"


# --------------------------------------------------------------------------
# (3) An empty NextElapseUSecRealtime is not a broken timer.
# --------------------------------------------------------------------------


def test_lateness_is_never_asked_of_a_running_service() -> None:
    """systemd clears the next elapse while the triggered service is active --
    that is why `list-timers` prints `-` for the sweeps. A staleness rule reading
    next-elapse alone would fire on every long sweep, daily, on a healthy box."""
    h = health.judge(
        "hyxlab-poly-sweep.service",
        svc(ActiveState="activating", ExecMainExitTimestamp=""),
        timer(NextElapseUSecRealtime="", LastTriggerUSec="@1788668109"),
        NOW,
    )
    assert h.state == "RUNNING"


def test_an_idle_timer_with_no_next_elapse_is_reported() -> None:
    """The same emptiness with the service IDLE is the anomaly: an active timer
    the manager has scheduled nothing for."""
    h = health.judge("hyxlab-qa.service", svc(), timer(NextElapseUSecRealtime=""), NOW)
    assert h.state == "NO-NEXT"


def test_an_idle_timer_past_its_own_next_elapse_is_late() -> None:
    overdue = NOW - health.LATE_SLACK_S - 60
    h = health.judge("hyxlab-qa.service", svc(), timer(NextElapseUSecRealtime=f"@{overdue}"), NOW)
    assert h.state == "LATE"


def test_the_late_slack_is_one_period_of_the_fastest_timer() -> None:
    """The slack is derived, not picked: one full period of the shortest cadence
    in the tree. Below one period, ordinary scheduling jitter could cross it;
    at one period a stopped timer still shows up within a single missed cycle."""
    cadences = [
        line.split("=", 1)[1].strip()
        for f in sorted((REPO / "scripts/systemd").glob("hyxlab-*.timer"))
        for line in f.read_text().splitlines()
        if line.startswith("OnCalendar=")
    ]
    assert "*:0/5 UTC" in cadences, (
        f"the 5-minute cadence this slack is derived from is gone: {cadences}"
    )
    assert health.LATE_SLACK_S == 300.0


def test_a_timer_that_is_off_is_not_a_late_service() -> None:
    h = health.judge("hyxlab-qa.service", svc(), timer(ActiveState="inactive"), NOW)
    assert h.state == "TIMER-OFF"


# --------------------------------------------------------------------------
# (4) An uninstalled unit answers quietly.
# --------------------------------------------------------------------------


def test_a_unit_the_manager_never_heard_of_reads_unloaded() -> None:
    """`systemctl show` on an unknown name exits 0 with LoadState=not-found.
    Since the set is discovered from the REPO, a unit committed but never
    promoted must read UNLOADED rather than silently drop out of the digest."""
    h = health.judge(
        "hyxlab-new.service", {"LoadState": "not-found", "ActiveState": "inactive"}, timer(), NOW
    )
    assert h.state == "UNLOADED"


def test_show_on_an_unknown_unit_does_not_raise() -> None:
    if not health.discover_units():
        pytest.skip("no vendored units")
    props = health.show("hyxlab-definitely-not-a-unit.service")
    assert props.get("LoadState") in ("not-found", None) or props == {}


# --------------------------------------------------------------------------
# Daemons have no cadence to be late for.
# --------------------------------------------------------------------------


def test_a_daemon_is_judged_by_activestate_alone() -> None:
    up = health.judge(
        "hyxlab-stream.service",
        svc(ActiveState="active", SubState="running", ExecMainExitTimestamp=""),
        None,
        NOW,
    )
    assert up.state == "OK"
    assert "restarts" in up.detail
    down = health.judge(
        "hyxlab-stream.service", svc(ActiveState="failed", Result="oom-kill"), None, NOW
    )
    assert down.state == "DOWN"
    assert "oom-kill" in down.detail


# --------------------------------------------------------------------------
# (5) THE LIVE DEFECT: qa's record is relative to the tree qa ran in.
# --------------------------------------------------------------------------


def test_the_qa_record_is_read_from_the_units_working_directory() -> None:
    """Measured 2026-09-06: the dev tree's record read 09-05T20:25Z (a hand run)
    while production's read 09-06T10:00Z, on the same morning. `qa.STATE` is a
    RELATIVE path, so a digest reading its own CWD reports a record the timer
    never wrote -- and the dev copy is the one a naive reader prints."""
    p = health.qa_record_path(svc(WorkingDirectory="/home/devs/workspace/hyxrestration-stable"))
    assert p == Path("/home/devs/workspace/hyxrestration-stable/reports/qa/sections.json")
    assert str(p).startswith("/home/devs/workspace/hyxrestration-stable"), (
        "must not fall back to CWD"
    )


def test_an_optional_working_directory_prefix_is_stripped() -> None:
    """systemd prefixes WorkingDirectory with `-` when the directory is allowed
    to be missing. Left in place it makes every path relative and wrong."""
    assert health.qa_record_path(svc(WorkingDirectory="-/tmp/x")) == Path(
        "/tmp/x/reports/qa/sections.json"
    )


def test_a_unit_without_a_working_directory_falls_back_to_this_repo() -> None:
    assert health.qa_record_path(svc(WorkingDirectory="")).is_relative_to(health.REPO)


def test_the_record_path_tracks_qas_own_constant() -> None:
    """Spelled once. If qa moves its record, the digest follows it."""
    # The shipped constant: conftest's `_redirect_qa_state` patches `qa.STATE`
    # into tmp_path for every test, and an absolute path swallows the `/x`.
    from tests.conftest import QA_STATE_SHIPPED as STATE

    assert str(health.qa_record_path(svc(WorkingDirectory="/x"))) == str(Path("/x") / STATE)


# --------------------------------------------------------------------------
# The arm qa cannot have: the run STARTED but its record did not land here.
# --------------------------------------------------------------------------


def _record(at: str, failures: list[str] | None = None, skipped: list[str] | None = None) -> dict:
    return {"run": {"last_run": at, "failures": failures or [], "skipped": skipped or []}}


def test_a_record_older_than_the_units_own_start_is_called_stale() -> None:
    """qa reads its record from inside the process that writes it, so it cannot
    notice that the manager started a run whose record never landed here. The
    unit's start time and the record's timestamp are two independent facts about
    the same run; this is the only place both are in hand."""
    now = datetime(2026, 9, 6, 14, 20, tzinfo=UTC)
    line = health.judge_qa(
        _record("2026-09-05T20:25:25+00:00"),
        svc(ExecMainStartTimestamp=f"@{datetime(2026, 9, 6, 10, 0, tzinfo=UTC).timestamp()}"),
        now,
    )
    assert "RECORD-STALE" in line
    assert "13.6h AFTER" in line


def test_a_record_written_by_the_units_own_run_is_not_stale() -> None:
    now = datetime(2026, 9, 6, 14, 20, tzinfo=UTC)
    start = datetime(2026, 9, 6, 10, 0, tzinfo=UTC)
    line = health.judge_qa(
        _record("2026-09-06T10:00:00.318298+00:00"),
        svc(ExecMainStartTimestamp=f"@{start.timestamp()}"),
        now,
    )
    assert "RECORD-STALE" not in line
    assert "09-06 10:00Z" in line


def test_the_record_lag_slack_is_wider_than_a_runs_own_startup() -> None:
    """`_record_run` stores main()'s `now`, taken before any check runs, so the
    record is the unit's start plus interpreter startup -- sub-second in
    production. The slack must be far above that and far below the daily cadence
    it must not confuse."""
    assert 60 < health.QA_RECORD_LAG_S < 24 * 3600 / 2


def test_the_qa_verdict_reports_an_unexpected_skip_as_not_a_full_pass() -> None:
    now = datetime(2026, 9, 6, 14, 20, tzinfo=UTC)
    start = f"@{datetime(2026, 9, 6, 10, 0, tzinfo=UTC).timestamp()}"
    skipped = health.judge_qa(
        _record("2026-09-06T10:00:00+00:00", skipped=["fade-window"]),
        svc(ExecMainStartTimestamp=start),
        now,
    )
    assert "NOT a full pass" in skipped and "fade-window" in skipped
    failed = health.judge_qa(
        _record("2026-09-06T10:00:00+00:00", failures=["stream"], skipped=["fade-window"]),
        svc(ExecMainStartTimestamp=start),
        now,
    )
    assert "FAILURES" in failed, "a failure must not be hidden behind a skip"


def test_the_standing_skip_alone_does_not_make_the_run_partial() -> None:
    """`collect-skips` is SKIPPED on every run of a healthy box, so a verdict
    that called it partial read `NOT a full pass` every night forever -- the
    alarm fatigue qa refuses to manufacture, reintroduced by its reader."""
    now = datetime(2026, 9, 6, 14, 20, tzinfo=UTC)
    line = health.judge_qa(
        _record("2026-09-06T10:00:00+00:00", skipped=[qa.COLLECT_SKIP_SECTION]),
        svc(ExecMainStartTimestamp=f"@{datetime(2026, 9, 6, 10, 0, tzinfo=UTC).timestamp()}"),
        now,
    )
    assert "NOT a full pass" not in line
    assert "clean" in line
    assert qa.COLLECT_SKIP_SECTION in line, "quiet is not the same as unreported"


def test_a_real_skip_beside_the_standing_one_still_reads_partial() -> None:
    """The masking half: before this, adding a genuinely new skip changed only
    the contents of a list inside a phrase that was already there every night."""
    now = datetime(2026, 9, 6, 14, 20, tzinfo=UTC)
    line = health.judge_qa(
        _record("2026-09-06T10:00:00+00:00", skipped=[qa.COLLECT_SKIP_SECTION, "batch-run-budget"]),
        svc(ExecMainStartTimestamp=f"@{datetime(2026, 9, 6, 10, 0, tzinfo=UTC).timestamp()}"),
        now,
    )
    assert "NOT a full pass" in line
    assert "batch-run-budget" in line
    assert "skipped ['batch-run-budget']" in line, "the standing name must not pad the partial list"


def test_the_standing_set_is_exactly_the_skip_qa_never_ages() -> None:
    """The premise the digest's quiet arm rests on. Every OTHER `_skipped.append`
    name means something could not be MEASURED, so its presence is news; this one
    is the only site deliberately exempt from `_skip_age_h`. Read from the source
    so a fifth skip added tomorrow fails here instead of being silently quieted."""
    src = Path(qa.__file__).read_text()
    appended = set(
        re.findall(r"_skipped\.append\(\s*(?:\"([^\"]+)\"|([A-Z_][A-Z_0-9]*))\s*\)", src)
    )
    names = {a or b for a, b in appended}
    assert "COLLECT_SKIP_SECTION" in names, (
        "the standing skip must be appended by its constant, not a literal"
    )
    assert frozenset({qa.COLLECT_SKIP_SECTION}) == qa.STANDING_SKIPS
    assert len(names) > 1, "the scan must actually be finding the other skip sites"


def test_an_absent_record_is_reported_not_treated_as_clean() -> None:
    assert "no run on record" in health.judge_qa({}, svc(), datetime.now(UTC))


# --------------------------------------------------------------------------
# The premise this whole module rests on, so it fails the day it stops holding.
# --------------------------------------------------------------------------


def test_the_unit_set_is_discovered_not_enumerated() -> None:
    """The defect `test_lint_scope.py` closed for Python and `test_shell_lint.py`
    for shell: an enumerated list cannot fail on the day something is added to it."""
    src = (REPO / "collector/health.py").read_text()
    assert 'glob("hyxlab-*.service")' in src
    on_disk = {p.name for p in (REPO / "scripts/systemd").glob("hyxlab-*.service")}
    assert {u for u, _ in health.discover_units()} == on_disk


def test_every_timer_backed_service_is_paired_with_its_timer() -> None:
    paired = dict(health.discover_units())
    for t in (REPO / "scripts/systemd").glob("hyxlab-*.timer"):
        assert paired.get(f"{t.stem}.service") is True, (
            f"{t.name} has no service, or it was not paired"
        )


def test_the_digest_opens_no_database() -> None:
    """Ops rule / mistakes #20: an ad-hoc reader that takes a writer lock can
    kill the daemon it is reporting on. A health report must not be able to hurt
    the thing it watches, so it reads the manager and one JSON file."""
    tree = ast.parse((REPO / "collector/health.py").read_text())
    names = {
        n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module
    } | {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "duckdb" not in names
    # No CALL to anything named like a connect, and no such name imported. Until
    # 2026-11-20 this was a substring scan of the whole source, which the
    # HOSTNET line's `CONNECTED_GLOBAL` (NetworkManager's own state name, in a
    # string) failed without opening anything.
    called = {
        f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        for f in (n.func for n in ast.walk(tree) if isinstance(n, ast.Call))
    }
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not [
        x for x in called | imported if "connect" in x.lower() or x in ("Store", "open_retry")
    ]


def _code_only(path: Path) -> str:
    """A file's CODE, with comments and string literals removed.

    The naive version of this scan read raw text and matched the word "webhook"
    in `health.py`'s own docstring -- the file that DOCUMENTS the measurement
    became the counter-example to it, the moment it was committed. That is the
    self-match trap the ops rules already name for `pkill -f`. Stripping
    comments and literals asks the question of the code instead, which is what
    "does anything notify" actually means; a notifier needs an import and a
    call, neither of which survives as a comment.
    """
    src = path.read_text(errors="ignore")
    if path.suffix != ".py":
        return "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            out.append(tok.string)
    return " ".join(out)


def test_nothing_in_this_tree_notifies_off_box() -> None:
    """The measurement the digest's design rests on: no smtp, no webhook, no
    mail, no push client anywhere. The day one appears, this pass's conclusion
    ("the git push is the whole egress") needs re-deciding rather than
    inherited. Asserted over CODE -- see `_code_only` for why that matters."""
    files = subprocess.run(
        ["git", "ls-files", "*.py", "*.sh", "*.service", "*.timer"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    hits = []
    for f in files:
        if f.startswith("phase0/"):
            continue
        low = _code_only(REPO / f).lower()
        for token in (
            "smtplib",
            "sendmail",
            "webhook",
            "ntfy.sh",
            "pushover",
            "api.telegram",
            "hooks.slack",
        ):
            if token in low:
                hits.append((f, token))
    assert not hits, f"something notifies off-box now; the digest's premise has changed: {hits}"


def test_the_premise_scan_still_sees_a_real_notifier(tmp_path: Path) -> None:
    """The stripper must not have turned the scan into something that passes by
    matching nothing. A notifier in CODE is still caught; the same word in a
    docstring is not."""
    real = tmp_path / "real.py"
    real.write_text("import smtplib\nsmtplib.SMTP('x')\n")
    assert "smtplib" in _code_only(real)
    prose = tmp_path / "prose.py"
    prose.write_text('"""No smtplib here, only talk of it."""\n# and a webhook comment\nx = 1\n')
    assert "smtplib" not in _code_only(prose) and "webhook" not in _code_only(prose)


def test_checker_output_cannot_ride_the_push() -> None:
    """`/data/` and `/reports/` are gitignored, rooted, on purpose. That is why
    the digest is an INPUT the autoloop reads rather than a file that leaves."""
    ignore = (REPO / ".gitignore").read_text().splitlines()
    assert "/data/" in ignore and "/reports/" in ignore
    from collector.qa import STATE

    assert subprocess.run(["git", "check-ignore", "-q", str(STATE)], cwd=REPO).returncode == 0, (
        "qa's record is committed now — the digest's premise has changed"
    )


def test_the_autoloop_prompt_reads_the_digest() -> None:
    """The digest's ONLY consumer. Without this line it is the fifth unread
    verdict in a row, which is the exact defect this pass exists to answer."""
    prompt = (REPO / "scripts/autoloop-prompt.md").read_text()
    assert "collector.health" in prompt, "the autoloop no longer reads the digest"


def test_the_autoloop_is_the_only_thing_that_pushes() -> None:
    loop = (REPO / "scripts/autoloop.sh").read_text()
    assert "origin main" in loop


# --------------------------------------------------------------------------
# qa's own parser is reused, not reimplemented -- and reusing it changed nothing.
# --------------------------------------------------------------------------


def test_qa_parser_is_unchanged_when_called_the_old_way(tmp_path: Path) -> None:
    """`_load_state(path)` and `_prior_run(state)` gained parameters so a reader
    outside the process can name another tree's record. Defaulted, they must
    behave exactly as before."""
    assert _load_state(tmp_path / "nope.json") == {}
    assert _prior_run({}) is None
    assert _prior_run({"run": {"last_run": "not-a-date"}}) is None
    rec = _record("2026-09-06T10:00:00+00:00", skipped=["collect-skips"])
    parsed = _prior_run(rec)
    assert parsed is not None and parsed.skipped == ("collect-skips",)


def test_a_naive_timestamp_in_the_record_still_reads_as_utc() -> None:
    """sections.json has carried both forms; the digest must not shift by the
    box's offset when it meets the older one."""
    parsed = _prior_run(_record("2026-09-06T10:00:00"))
    assert parsed is not None and parsed.at.tzinfo is not None
    assert parsed.at == datetime(2026, 9, 6, 10, 0, tzinfo=UTC)


def test_load_state_reads_the_path_it_is_given(tmp_path: Path) -> None:
    p = tmp_path / "sections.json"
    p.write_text(json.dumps(_record("2026-09-06T10:00:00+00:00")))
    assert _load_state(p)["run"]["last_run"].startswith("2026-09-06")


# --------------------------------------------------------------------------
# End to end, against this box.
# --------------------------------------------------------------------------


def test_the_digest_runs_and_reports_every_vendored_unit() -> None:
    rows = health.report()
    assert {r.unit for r in rows} == {u for u, _ in health.discover_units()}
    assert all(r.state for r in rows)


def test_the_digest_exits_zero_even_with_a_failing_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is a report, not a gate. A gate whose failure nothing reads is the
    defect this pass exists to answer."""
    monkeypatch.setattr(
        health,
        "report",
        lambda *a, **k: [health.UnitHealth("hyxlab-x.service", "FAILED", "exit=1")],
    )
    health.main()  # must not raise SystemExit


# --- OOM attribution -------------------------------------------------------
# `Result=oom-kill` names the verb, never the culprit. These arms are the real
# kernel lines from 2026-09-07 12:50:38-39, when a global OOM killed three
# hyxlab batch units and then the 24 GiB stranger that had actually exhausted
# the box. The digest reported "FAILED result=oom-kill, exit=9" and nothing
# else, and reading that as a poly-sweep fault cost a whole pass.

OOM_LINES = """\
2026-09-07T12:50:38-05:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/hyxlab-poly-sweep.service,task=python,pid=3235032,uid=1000
2026-09-07T12:50:38-05:00 hyz kernel: Out of memory: Killed process 3235032 (python) total-vm:8630308kB, anon-rss:341160kB, file-rss:8kB, shmem-rss:0kB, UID:1000 pgtables:2520kB oom_score_adj:500
2026-09-07T12:50:39-05:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/hyxlab-breadth.service,task=python,pid=3991282,uid=1000
2026-09-07T12:50:39-05:00 hyz kernel: Out of memory: Killed process 3991282 (python) total-vm:559068kB, anon-rss:272276kB, file-rss:8kB, shmem-rss:0kB, UID:1000 pgtables:848kB oom_score_adj:500
2026-09-07T12:50:39-05:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/app-org.chromium.Chromium-305403.scope,task=python,pid=3990817,uid=1000
2026-09-07T12:50:39-05:00 hyz kernel: Out of memory: Killed process 3990817 (python) total-vm:26683232kB, anon-rss:25213472kB, file-rss:8kB, shmem-rss:0kB, UID:1000 pgtables:51152kB oom_score_adj:0
"""


def test_parse_kernel_oom_joins_cgroup_and_footprint_on_pid():
    victims = health.parse_kernel_oom(OOM_LINES)
    assert [v.owner for v in victims] == [
        "hyxlab-poly-sweep.service",
        "hyxlab-breadth.service",
        "app-org.chromium.Chromium-305403.scope",
    ]
    assert [v.anon_kb for v in victims] == [341160, 272276, 25213472]
    assert [v.adj for v in victims] == [500, 500, 0]


def test_bystander_is_named_as_one():
    """The whole point: the failing unit's footprint next to the episode's real hog."""
    note = health.oom_attribution(health.parse_kernel_oom(OOM_LINES), "hyxlab-poly-sweep.service")
    assert note.startswith("OOM BYSTANDER: held 333 MiB anon (adj=500)")
    assert "24.0 GiB" in note and "app-org.chromium.Chromium-305403.scope" in note


def test_a_unit_that_was_the_memory_is_not_excused():
    """Symmetry arm: the attribution must be able to convict, or it is a whitewash."""
    note = health.oom_attribution(
        health.parse_kernel_oom(OOM_LINES), "app-org.chromium.Chromium-305403.scope"
    )
    assert "this unit WAS the memory" in note and "24.0 GiB" in note


def test_a_separate_episode_is_not_borrowed_as_an_excuse():
    """A stranger's kill hours later must not be quoted as this unit's alibi."""
    later = OOM_LINES.replace("2026-09-07T12:50:39", "2026-09-07T18:50:39")
    note = health.oom_attribution(health.parse_kernel_oom(later), "hyxlab-poly-sweep.service")
    assert "this unit WAS the memory" in note, note


def test_attribution_is_silent_rather_than_wrong_when_the_journal_is_gone():
    """Journald rotates. No record must mean no claim -- not an invented one."""
    assert health.parse_kernel_oom("") == []
    assert health.oom_attribution([], "hyxlab-poly-sweep.service") == ""
    assert health.oom_attribution(health.parse_kernel_oom(OOM_LINES), "hyxlab-qa.service") == ""


def test_judge_appends_attribution_only_to_the_failure_it_explains():
    victims = health.parse_kernel_oom(OOM_LINES)
    note = health.oom_attribution(victims, "hyxlab-poly-sweep.service")
    h = health.judge(
        "hyxlab-poly-sweep.service", svc(Result="oom-kill", ExecMainStatus="9"), timer(), NOW, note
    )
    assert h.state == "FAILED" and "OOM BYSTANDER" in h.detail
    # A healthy unit carries no note even if the kernel log is full of them.
    assert health.judge("hyxlab-poly-sweep.service", svc(), timer(), NOW).state == "OK"


# --------------------------------------------------------------------------
# (7) The faults that left no trace: a cadenced unit's failure is erased by its
#     own next success, so the digest's six-hour reader finds nothing to read.
#     Fixtures are VERBATIM records from this box's journal, 2026-09-08.
# --------------------------------------------------------------------------

FAIL_ID = "d9b373ed55a64feb8242e02dbe79a49c"
START_FAIL_ID = "be02cf6855d2428ba40df7e9d022f03d"
# 2026-09-08 14:19Z, the moment the section below was measured.
FAIL_NOW = datetime(2026, 9, 8, 14, 19, tzinfo=UTC)


def jrec(unit: str, us: int, result: str = "exit-code", mid: str = FAIL_ID) -> str:
    return json.dumps(
        {
            "MESSAGE_ID": mid,
            "USER_UNIT": unit,
            "MESSAGE": f"{unit}: Failed with result '{result}'.",
            "__REALTIME_TIMESTAMP": str(us),
        }
    )


# The real 24h window: five in-scope failures, two strangers, one duplicate id.
JOURNAL = "\n".join(
    [
        jrec("hyxlab-poly-sweep.service", 1788803438908394, "oom-kill"),
        jrec("hyxlab-breadth.service", 1788803438966480, "oom-kill"),
        jrec("hyxlab-collect.service", 1788803438979683, "oom-kill"),
        jrec("app-org.chromium.Chromium-305403.scope", 1788803440647878, "oom-kill"),
        jrec("hylshi-cli-products.service", 1788858086720797),
        jrec("hyxlab-qa.service", 1788861607714922),
        jrec("hyxlab-breadth.service", 1788871650593392),
    ]
)
HYXLAB_UNITS = {u for u, _ in health.discover_units()}


def test_a_failure_a_later_success_erased_is_still_reported():
    """THE DEFECT, end to end. `hyxlab-breadth` timed out against Kalshi at
    09-08 12:47Z and succeeded five minutes later, so `Result` reads success and
    the unit row says OK -- correctly. Measured on this box: five in-scope
    failures in 24h, of which the digest showed ONE. Four were unrecoverable."""
    failures = health.parse_unit_failures(JOURNAL, HYXLAB_UNITS)
    assert len(failures) == 5
    # The box as it actually read: breadth back to OK, qa still in ATTENTION.
    rows = [
        health.UnitHealth("hyxlab-breadth.service", "OK", ""),
        health.UnitHealth("hyxlab-qa.service", "FAILED", "result=exit-code"),
    ]
    lines = health.failure_history_lines(failures, rows, FAIL_NOW)
    breadth = next(ln for ln in lines if "hyxlab-breadth" in ln)
    assert "2x in 24h" in breadth and "CLEARED" in breadth
    assert "exit-code 09-08 12:47Z" in breadth and "oom-kill 09-07 17:50Z" in breadth
    assert "4 on units now healthy (invisible above)" in lines[-1]


def test_each_failure_is_counted_once_though_systemd_logs_it_twice():
    """(1) Every failure emits BOTH `Failed with result` and `Failed to start`.
    Reading both -- or matching the word "Failed" -- doubles every count, which
    would turn one flaky night into a fabricated trend."""
    doubled = JOURNAL + "\n" + jrec("hyxlab-qa.service", 1788861607714999, mid=START_FAIL_ID)
    assert len(health.parse_unit_failures(doubled, HYXLAB_UNITS)) == 5


def test_attribution_reads_user_unit_because_the_manager_is_the_logger():
    """(2) The user manager logs ABOUT the unit, so `_SYSTEMD_USER_UNIT` is
    `init.scope` and `UNIT` is unset. A reader keying on either sees nothing."""
    rec = json.dumps(
        {
            "MESSAGE_ID": FAIL_ID,
            "USER_UNIT": "hyxlab-qa.service",
            "UNIT": None,
            "_SYSTEMD_USER_UNIT": "init.scope",
            "MESSAGE": "hyxlab-qa.service: Failed with result 'exit-code'.",
            "__REALTIME_TIMESTAMP": "1788861607714922",
        }
    )
    (only,) = health.parse_unit_failures(rec, HYXLAB_UNITS)
    assert only.unit == "hyxlab-qa.service" and only.result == "exit-code"


def test_another_projects_units_are_not_this_projects_health():
    """(3) The same journal holds `hylshi-*` and a Chromium scope. Both are in
    the fixture and neither may appear -- the `SYSTEMD_UNIT_PATH` lesson."""
    names = {f.unit for f in health.parse_unit_failures(JOURNAL, HYXLAB_UNITS)}
    assert not any("hylshi" in n or "chromium" in n.lower() for n in names)
    # And the scope is DISCOVERED, so a unit added tomorrow is covered by it.
    assert {u for u, _ in health.discover_units()} == HYXLAB_UNITS


def test_a_clean_count_states_the_window_it_actually_covered():
    """(4) journald vacuums. Reporting an empty buffer as a quiet night is the
    lie this module exists to stop telling, so a floor inside the window
    downgrades the claim instead of the count."""
    floor = FAIL_NOW.replace(hour=12)  # 12:19Z, so 2.0h of retention
    (line,) = health.failure_history_lines([], [], FAIL_NOW, floor)
    assert "0 unit failures" in line and "last 2.0h ONLY" in line
    # Retention wider than the window makes the full claim, unqualified.
    wide = FAIL_NOW.replace(day=6)
    (full,) = health.failure_history_lines([], [], FAIL_NOW, wide)
    assert "last 24h" in full and "ONLY" not in full


def test_the_window_is_at_least_the_readers_own_interval():
    """A window shorter than the six-hour autoloop would drop faults through the
    same hole this section closes. Derived from the timer, not asserted at it."""
    fires = re.findall(
        r"OnCalendar=[^\n]*?(\d\d(?:,\d\d)*):",
        (REPO / "scripts/systemd/hyxlab-autoloop.timer").read_text(),
    )
    hours = sorted(int(h) for h in fires[0].split(","))
    gap = max(b - a for a, b in zip(hours, hours[1:] + [hours[0] + 24], strict=True))
    assert gap <= health.FAILURE_WINDOW_H, f"reader fires every {gap}h"


def test_a_still_failed_unit_is_recurrence_not_a_second_alarm():
    """`hyxlab-qa` is already in ATTENTION. The line must not restate the fault
    -- what it adds is how OFTEN, which the unit row cannot carry."""
    failures = health.parse_unit_failures(JOURNAL, HYXLAB_UNITS)
    rows = [health.UnitHealth("hyxlab-qa.service", "FAILED", "result=exit-code")]
    qa_line = next(
        ln for ln in health.failure_history_lines(failures, rows, FAIL_NOW) if "hyxlab-qa" in ln
    )
    assert "still failed" in qa_line and "CLEARED" not in qa_line


def test_the_section_prints_even_when_nothing_failed():
    """An absent section and a broken reader look identical. Zero is a fact."""
    assert "0 unit failures" in health.failure_history_lines([], [], FAIL_NOW)[-1]


def test_an_unparseable_record_is_skipped_not_raised():
    """The 09-06 rule: a new reader must not be able to take the digest down."""
    junk = "\n".join(
        [
            "not json at all",
            json.dumps({"MESSAGE_ID": FAIL_ID, "USER_UNIT": "hyxlab-qa.service"}),  # no timestamp
            json.dumps({"MESSAGE_ID": FAIL_ID}),  # no unit
            jrec("hyxlab-qa.service", 1788861607714922),
        ]
    )
    assert len(health.parse_unit_failures(junk, HYXLAB_UNITS)) == 1
    assert health.parse_unit_failures("", HYXLAB_UNITS) == []


def test_a_result_systemd_words_differently_is_kept_not_dropped():
    """The result is a label, not a whitelist: an unrecognised message must
    still be COUNTED. Losing a failure to a wording change is the bug."""
    odd = json.dumps(
        {
            "MESSAGE_ID": FAIL_ID,
            "USER_UNIT": "hyxlab-qa.service",
            "MESSAGE": "hyxlab-qa.service: something new systemd says.",
            "__REALTIME_TIMESTAMP": "1788861607714922",
        }
    )
    (only,) = health.parse_unit_failures(odd, HYXLAB_UNITS)
    assert only.result == "failed"


def test_the_journal_read_asks_for_the_field_it_filters_on():
    """Caught in production 2026-09-08: `--output-fields` restricts what comes
    BACK, so a list without MESSAGE_ID makes every record arrive missing the key
    the parser branches on -- and the section reports a clean box, silently."""
    src = (REPO / "collector/health.py").read_text()
    # The read in question is the one that MATCHES on MESSAGE_ID server-side;
    # other journal reads in the module carry their own field lists.
    m = re.search(
        r'f"MESSAGE_ID=\{UNIT_FAILURE_MESSAGE_ID\}".*?"--output-fields=([A-Z_,a-z]+)"', src, re.S
    )
    assert m is not None
    fields = m.group(1).split(",")
    assert "MESSAGE_ID" in fields and "USER_UNIT" in fields
    assert "__REALTIME_TIMESTAMP" in fields


def test_the_message_id_match_is_pushed_down_to_journalctl():
    """It is an INDEXED field. Filtering in Python instead makes the cheapest
    fact in the digest cost a full journal scan."""
    src = (REPO / "collector/health.py").read_text()
    assert 'f"MESSAGE_ID={UNIT_FAILURE_MESSAGE_ID}"' in src


def test_the_digest_still_exits_zero_with_failures_in_the_window():
    """This section adds no gate. A report that starts failing is a report that
    stops being read (and `promote.sh` branches on `--drift-only`, not on this)."""
    assert health.cli([]) == 0


# --------------------------------------------------------------------------
# The finding that reached no reader: qa's own `prior QA run was read`.
#
# `qa._own_findings` strips that check out of the record's `failures` list --
# correctly, or one unread failure re-arms the report of itself, every day,
# forever. `judge_qa` read `failures`. So the digest could not name that check
# on ANY run, and the run it fires on is by construction the run where every
# other check is green: `FAILED hyxlab-qa.service` from the unit line, `clean`
# from the QA line, and no name between them.
#
# MEASURED, not hypothesised: the 2026-09-10 10:00Z run journalled 6 FAILURES
# and recorded 5. The sixth was this one.
# --------------------------------------------------------------------------


def _unread_record(at: str, unread: str, **kw) -> dict:
    rec = _record(at, **kw)
    rec["run"]["unread"] = unread
    return rec


def test_the_digest_names_the_check_qa_keeps_off_its_own_failure_list() -> None:
    """The whole defect, in the shape it lands in: every section green, the run
    exits 1 on `prior QA run was read` alone, and `failures` is empty."""
    now = datetime(2026, 9, 11, 14, 0, tzinfo=UTC)
    line = health.judge_qa(
        _unread_record(
            "2026-09-11T10:00:00+00:00",
            "prior run FAILED ['collection continuous over last 24h'] and is"
            " green today — nothing read it",
            skipped=["collect-skips"],
        ),
        svc(Result="exit-code", ExecMainStatus="1"),
        now,
    )
    assert "UNREAD" in line
    assert "prior QA run was read" in line
    assert "collection continuous over last 24h" in line


def test_a_run_that_exited_one_is_never_called_clean() -> None:
    """`clean` sat directly under the unit line reading FAILED. The verdict word
    must not contradict the two lines around it."""
    line = health.judge_qa(
        _unread_record("2026-09-11T10:00:00+00:00", "QA DID NOT RUN — ..."),
        svc(Result="exit-code", ExecMainStatus="1"),
        datetime(2026, 9, 11, 14, 0, tzinfo=UTC),
    )
    assert "clean" not in line
    assert "no check failed" in line


def test_the_unread_line_survives_a_run_that_also_failed_other_checks() -> None:
    """Independent of what the other sections found, so it must not be
    suppressed under a failure list -- that hides it on exactly the busy run
    nobody re-reads."""
    line = health.judge_qa(
        _unread_record(
            "2026-09-11T10:00:00+00:00",
            "prior run SKIPPED ['collect-skips'] and ran today — nothing read it",
            failures=["stream fresh (trades < 5 min old)"],
        ),
        svc(Result="exit-code", ExecMainStatus="1"),
        datetime(2026, 9, 11, 14, 0, tzinfo=UTC),
    )
    assert "FAILURES ['stream fresh (trades < 5 min old)']" in line
    assert "UNREAD" in line and "collect-skips" in line


def test_a_run_with_nothing_unread_reads_exactly_as_before() -> None:
    """The field is additive. An empty `unread` must not perturb the verdict."""
    line = health.judge_qa(
        _unread_record("2026-09-11T10:00:00+00:00", ""),
        svc(),
        datetime(2026, 9, 11, 14, 0, tzinfo=UTC),
    )
    assert "clean" in line
    assert "UNREAD" not in line


def test_a_record_predating_the_field_reads_as_a_pass_not_a_finding() -> None:
    """Every record on disk today lacks the key. The conservative direction is a
    digest that stays silent about one historical run, never one that invents a
    finding for it -- which is how a check gets switched off."""
    parsed = _prior_run(_record("2026-09-10T10:00:00+00:00"))
    assert parsed is not None and parsed.unread == ""
    assert "UNREAD" not in health.judge_qa(
        _record("2026-09-10T10:00:00+00:00"), svc(), datetime(2026, 9, 10, 14, 0, tzinfo=UTC)
    )


def test_a_non_string_unread_does_not_crash_the_digest() -> None:
    """Same posture as the rest of the parser: a hand-edited or older-format
    record reads as absent rather than taking the only reader down with it."""
    assert _prior_run({"run": {"last_run": "2026-09-10T10:00:00+00:00", "unread": 7}}).unread == ""


# --------------------------------------------------------------------------
# A failure the manager FORGOT (2026-10-05): the 09:01Z boot's catch-up sweeps
# failed on DNS, the box rebooted at 09:17Z, and the fresh manager answered
# `Result=success` with no ExecMain timestamps. The persisted timer stamp said
# the slot was taken, so both read OK and the failure section said CLEARED.
# --------------------------------------------------------------------------

BOOT_FAIL = datetime.fromtimestamp(1_788_704_100.4, UTC)


def _forgotten() -> dict[str, str]:
    return svc(ExecMainStartTimestamp="", ExecMainExitTimestamp="")


def test_a_failure_the_manager_forgot_is_not_ok() -> None:
    raw = health.judge("hyxlab-sweep.service", _forgotten(), timer(), NOW)
    assert raw.state == "OK"  # the defect: judge alone cannot see it
    fails = [health.UnitFailure("hyxlab-sweep.service", BOOT_FAIL, "exit-code")]
    row = health.outlived_by_failure(raw, _forgotten(), timer(), fails)
    assert row.state == "FAILED" and "journal" in row.detail
    (line, _) = health.failure_history_lines(fails, [row], FAIL_NOW)
    assert "still failed" in line


def test_a_run_started_after_the_failure_clears_it() -> None:
    fails = [health.UnitFailure("hyxlab-sweep.service", BOOT_FAIL, "exit-code")]
    later = timer(LastTriggerUSec="@1788704300", NextElapseUSecRealtime="@1788790800")
    raw = health.judge("hyxlab-sweep.service", _forgotten(), later, NOW)
    assert health.outlived_by_failure(raw, _forgotten(), later, fails).state == "OK"


def test_another_units_failure_is_not_this_ones() -> None:
    fails = [health.UnitFailure("hyxlab-qa.service", BOOT_FAIL, "exit-code")]
    raw = health.judge("hyxlab-sweep.service", _forgotten(), timer(), NOW)
    assert health.outlived_by_failure(raw, _forgotten(), timer(), fails) is raw


def test_a_restarted_daemon_clears_its_own_failure() -> None:
    up = svc(ActiveState="active", SubState="running", ExecMainStartTimestamp="@1788704200")
    fails = [health.UnitFailure("hyxlab-stream.service", BOOT_FAIL, "signal")]
    raw = health.judge("hyxlab-stream.service", up, None, NOW)
    assert health.outlived_by_failure(raw, up, None, fails).state == "OK"


# 2026-10-07 15:31Z, verbatim fields: collect refused by a sibling project's
# read-only attach. The manager logs the exit and the failure as two records
# of ONE invocation; only the first carries the status.
EXIT_ID = "98e322203f7a4ed290d09fe03c09fe15"


def exit_rec(unit: str, inv: str, status: str, code: str = "exited") -> str:
    return json.dumps(
        {
            "MESSAGE_ID": EXIT_ID,
            "USER_UNIT": unit,
            "USER_INVOCATION_ID": inv,
            "EXIT_CODE": code,
            "EXIT_STATUS": status,
            "MESSAGE": f"{unit}: Main process exited, code={code}, status={status}/TEMPFAIL",
            "__REALTIME_TIMESTAMP": "1791473462000000",
        }
    )


def fail_rec(unit: str, inv: str, result: str = "exit-code") -> str:
    rec = json.loads(jrec(unit, 1791473462000100, result))
    rec["USER_INVOCATION_ID"] = inv
    return json.dumps(rec)


def test_a_designed_skip_is_labelled_apart_from_a_crash():
    """Both read `exit-code`; the exit record of the SAME invocation says 75."""
    journal = "\n".join(
        [
            exit_rec("hyxlab-collect.service", "870eb6f9", "75"),
            fail_rec("hyxlab-collect.service", "870eb6f9"),
            exit_rec("hyxlab-breadth.service", "aaaa", "1"),
            fail_rec("hyxlab-breadth.service", "aaaa"),
        ]
    )
    collect, breadth = sorted(
        health.parse_unit_failures(journal, HYXLAB_UNITS), key=lambda f: f.unit, reverse=True
    )
    assert (collect.unit, collect.status) == ("hyxlab-collect.service", "75")
    assert breadth.status == "1"
    lines = health.failure_history_lines([collect, breadth], [], FAIL_NOW)
    assert any("exit-code/75 " in ln and "hyxlab-collect" in ln for ln in lines)
    assert any("exit-code/1 " in ln and "hyxlab-breadth" in ln for ln in lines)


def test_an_exit_record_is_context_never_a_failure_of_its_own():
    """A unit that exited 0 also logs `Main process exited`; it must not count,
    and an exit with no matching failure must not lend its status elsewhere."""
    journal = "\n".join(
        [
            exit_rec("hyxlab-collect.service", "other", "75"),
            fail_rec("hyxlab-collect.service", "870eb6f9"),
        ]
    )
    (only,) = health.parse_unit_failures(journal, HYXLAB_UNITS)
    assert only.status is None and only.label == "exit-code"


def test_a_signal_death_carries_no_exit_status():
    """`code=killed status=9` beside `oom-kill` is the same fact said twice."""
    journal = "\n".join(
        [
            exit_rec("hyxlab-stream.service", "k", "9", code="killed"),
            fail_rec("hyxlab-stream.service", "k", "oom-kill"),
        ]
    )
    (only,) = health.parse_unit_failures(journal, HYXLAB_UNITS)
    assert only.label == "oom-kill"


def test_the_journal_read_asks_for_the_exit_record_and_its_join_key():
    src = (REPO / "collector/health.py").read_text()
    assert 'f"MESSAGE_ID={UNIT_EXIT_MESSAGE_ID}"' in src
    m = re.search(
        r'f"MESSAGE_ID=\{UNIT_FAILURE_MESSAGE_ID\}".*?"--output-fields=([A-Z_,a-z]+)"', src, re.S
    )
    assert m is not None
    fields = m.group(1).split(",")
    assert {"USER_INVOCATION_ID", "EXIT_CODE", "EXIT_STATUS"} <= set(fields)


def test_a_crash_loop_folds_but_keeps_its_count_and_its_interruption():
    """2026-10-07: 189 streamd failures, one `exit-code/1` among 188 OOM kills,
    printed as 189 timestamps on one line. The fold must keep the total, keep
    the odd one out IN ORDER, and leave short runs verbatim."""
    base = datetime(2026, 10, 7, 11, 12, tzinfo=UTC)
    unit = "hyxlab-stream.service"
    fails = [health.UnitFailure(unit, base + timedelta(minutes=i), "oom-kill") for i in range(4)]
    fails.append(health.UnitFailure(unit, base + timedelta(minutes=4), "exit-code", "1"))
    fails += [
        health.UnitFailure(unit, base + timedelta(minutes=5 + i), "oom-kill") for i in range(2)
    ]
    (line, _) = health.failure_history_lines(list(reversed(fails)), [], FAIL_NOW)
    assert "7x in 24h" in line
    assert line.endswith(
        "oom-kill x4 10-07 11:12Z..11:15Z, exit-code/1 10-07 11:16Z, "
        "oom-kill 10-07 11:17Z, oom-kill 10-07 11:18Z"
    )
    # A run crossing midnight names the day it ended on.
    late = [
        health.UnitFailure(
            unit, base.replace(hour=23, minute=58) + timedelta(minutes=i), "oom-kill"
        )
        for i in range(3)
    ]
    (line, _) = health.failure_history_lines(late, [], FAIL_NOW)
    assert "oom-kill x3 10-07 23:58Z..10-08 00:00Z" in line


# ---- KALSHI429: both ledgers of the one bucket (mistakes #145) ----------------


def _jl(**fields: object) -> str:
    return json.dumps(fields)


def test_kalshi_429_is_counted_per_unit_and_only_for_kalshi() -> None:
    out = "\n".join(
        [
            _jl(
                MESSAGE="[kalshi] WARNING: rate-limit retry in 5s for .../markets: HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-collect.service",
            ),
            _jl(
                MESSAGE="[kalshi] WARNING: rate-limit retry in 5s for .../candlesticks: HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-sweep.service",
            ),
            _jl(
                MESSAGE="[kalshi] WARNING: rate-limit retry in 5s for .../markets: HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-sweep.service",
            ),
            # Polymarket's bucket, not Kalshi's: the poly sweep's own 429 wording.
            _jl(
                MESSAGE="[poly] trades_tail 0xabc stopped early at 500 prints (non-list body, status 429)",
                _SYSTEMD_USER_UNIT="hyxlab-poly-sweep.service",
            ),
            # A unit that merely TALKS about 429s in prose.
            _jl(
                MESSAGE="[collect] kalshi_req=65 kalshi_429=0",
                _SYSTEMD_USER_UNIT="hyxlab-collect.service",
            ),
            "-- No entries --",
            _jl(MESSAGE=None, _SYSTEMD_USER_UNIT="hyxlab-stream.service"),
        ]
    )
    assert health.parse_kalshi_429(out) == {"hyxlab-collect.service": 1, "hyxlab-sweep.service": 2}
    assert health.parse_kalshi_429("-- No entries --\n") == {}


def test_sibling_trace_counts_slots_and_429s_since_the_window() -> None:
    lines = [
        _jl(ts=100.0, lane="collector", kind="slot", wait_s=0.5),
        _jl(ts=101.0, lane="collector", kind="429"),
        _jl(ts=99.0, lane="collector", kind="429"),  # before the window
        _jl(ts=102.0, lane="collector", kind="defer"),  # neither a grant nor a refusal
        "not json",
        _jl(ts="102", kind="slot"),  # a string ts is not a time
        "[]",
    ]
    assert health.parse_sibling_trace(lines, since_ts=100.0) == (1, 1)


def test_sibling_trace_is_read_across_rotations_and_absent_is_none(tmp_path: Path) -> None:
    base = tmp_path / "public_api_governor.trace.jsonl"
    assert health.read_sibling_429(0.0, base) is None, "no file must read as unknown, not as zero"
    base.write_text(_jl(ts=10.0, kind="slot") + "\n" + _jl(ts=11.0, kind="429") + "\n")
    base.with_name(base.name + ".1").write_text(
        _jl(ts=5.0, kind="slot") + "\n" + _jl(ts=6.0, kind="429") + "\n"
    )
    base.with_name(base.name + ".2").write_text(_jl(ts=1.0, kind="429") + "\n")
    assert health.read_sibling_429(0.0, base) == (3, 2)
    assert health.read_sibling_429(5.5, base) == (2, 1)
    assert health.sibling_trace_paths(base) == [
        base,
        base.with_name(base.name + ".1"),
        base.with_name(base.name + ".2"),
    ]


def test_the_sibling_trace_is_split_by_the_caller_each_record_names(tmp_path: Path) -> None:
    # The governor is shared by every sibling job; the row called all of it
    # `family-books` while that collector was dead (mistakes #274).
    lines = [
        _jl(ts=100.0, lane="collector", caller="family_book_collector", kind="slot"),
        _jl(ts=100.5, lane="collector", caller="family_book_collector", kind="429"),
        _jl(ts=101.0, lane="backfill", caller="trade_history_backfill", kind="slot"),
        _jl(ts=101.5, lane="backfill", caller="trade_history_backfill", kind="slot"),
        _jl(ts=99.0, lane="backfill", caller="trade_history_backfill", kind="slot"),  # older
        _jl(ts=102.0, lane="backfill", caller="coinrace_capture", kind="defer"),  # neither
        _jl(ts=103.0, kind="slot"),  # a record from before the field existed
        _jl(ts=104.0, caller="", kind="429"),
        _jl(ts=105.0, caller=7, kind="slot"),
        "not json",
    ]
    callers = health.parse_sibling_callers(lines, since_ts=100.0)
    assert callers == {
        "family_book_collector": (1, 1),
        "trade_history_backfill": (0, 2),
        health.SIBLING_UNNAMED: (1, 2),
    }
    assert health.sibling_totals(callers) == health.parse_sibling_trace(lines, 100.0) == (2, 5)
    # Across rotations the callers are summed by name, and absent stays None.
    base = tmp_path / "public_api_governor.trace.jsonl"
    assert health.read_sibling_callers(0.0, base) is None
    base.write_text(_jl(ts=10.0, caller="a", kind="slot") + "\n")
    base.with_name(base.name + ".1").write_text(
        _jl(ts=5.0, caller="a", kind="429") + "\n" + _jl(ts=6.0, caller="b", kind="slot") + "\n"
    )
    assert health.read_sibling_callers(0.0, base) == {"a": (1, 1), "b": (0, 1)}
    assert health.read_sibling_callers(5.5, base) == {"a": (0, 1), "b": (0, 1)}


def test_the_callers_clause_names_the_largest_and_sums_the_rest() -> None:
    callers = {
        "family_book_collector": (210, 45201),
        "trade_history_backfill": (1, 8271),
        "coinrace_capture": (33, 7664),
        "lip_book_recorder": (0, 5311),
        "outcome_bank": (7, 1081),
    }
    assert health.sibling_callers_clause(callers) == (
        " (by caller: family_book_collector 45,201 req / 210 x 429, "
        "trade_history_backfill 8,271 req / 1 x 429, coinrace_capture 7,664 req / 33 x 429, "
        "+2 more caller(s) 6,392 req / 7 x 429)"
    )
    # Ranked by grants, then refusals, then name: a caller that only ever got
    # refused still outranks one that did nothing more.
    tied = {"b": (0, 5), "a": (0, 5), "c": (2, 5), "z": (9, 0)}
    assert health.sibling_callers_clause(tied, top=2) == (
        " (by caller: c 5 req / 2 x 429, a 5 req / 0 x 429, +2 more caller(s) 5 req / 9 x 429)"
    )
    assert health.sibling_callers_clause({"a": (0, 5)}) == " (by caller: a 5 req / 0 x 429)"
    assert health.sibling_callers_clause({}) == "" and health.sibling_callers_clause(None) == ""
    # On the line it sits with the sibling's total, before the host's (#95).
    line = health.kalshi_429_line({}, (251, 67528), 24, Path("/x"), callers=callers)
    assert line == (
        "24h: hyxlab 0 | sibling 251 x 429 of 67528 requests"
        + health.sibling_callers_clause(callers)
        + " | host 251"
    )
    seen = {line}
    for name in callers:
        for bump in ((1, 0), (0, 1)):
            moved = {**callers, name: (callers[name][0] + bump[0], callers[name][1] + bump[1])}
            seen.add(health.kalshi_429_line({}, (251, 67528), 24, Path("/x"), callers=moved))
    # Three named callers x two fields, and the summed rest's two fields.
    assert len(seen) == 9
    assert "by caller" not in health.kalshi_429_line({}, None, 24, Path("/x"), callers=callers)


def test_kalshi_429_line_carries_both_ledgers_and_names_an_absent_one() -> None:
    counts = {
        "hyxlab-collect.service": 18,
        "hyxlab-sweep.service": 104,
        "hyxlab-breadth.service": 4,
    }
    line = health.kalshi_429_line(counts, (41, 14619), hours=24, trace_dir=Path("/x"))
    assert line == (
        "24h: hyxlab 126 (hyxlab-sweep.service 104, hyxlab-collect.service 18, "
        "hyxlab-breadth.service 4) | sibling 41 x 429 of 14619 requests | host 167"
    )
    # Every field moves the line (#95): a renderer that drops one reads the same.
    base = health.kalshi_429_line(counts, (41, 14619), hours=24, trace_dir=Path("/x"))
    assert (
        health.kalshi_429_line(
            {**counts, "hyxlab-collect.service": 19}, (41, 14619), 24, Path("/x")
        )
        != base
    )
    assert health.kalshi_429_line(counts, (42, 14619), 24, Path("/x")) != base
    assert health.kalshi_429_line(counts, (41, 14620), 24, Path("/x")) != base
    assert health.kalshi_429_line(counts, (41, 14619), 12, Path("/x")) != base
    absent = health.kalshi_429_line(counts, None, hours=24, trace_dir=Path("/x"))
    assert "sibling trace absent (/x)" in absent and "host" not in absent, (
        "no total from one ledger"
    )
    unread = health.kalshi_429_line(None, (41, 14619), hours=24, trace_dir=Path("/x"))
    assert unread.startswith("24h: hyxlab journal unreadable |") and "host" not in unread
    assert (
        health.kalshi_429_line({}, (0, 100), 24, Path("/x"))
        == "24h: hyxlab 0 | sibling 0 x 429 of 100 requests | host 0"
    )


def test_the_digest_prints_the_kalshi429_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(health, "read_kalshi_429", lambda: {"hyxlab-collect.service": 2})
    monkeypatch.setattr(health, "read_sibling_callers", lambda since: {"a_job": (3, 40)})
    monkeypatch.setattr(health, "discover_units", lambda: [])
    monkeypatch.setattr(health, "read_unit_failures", lambda units: [])
    monkeypatch.setattr(health, "live_cgmem", lambda units: [])
    monkeypatch.setattr(health, "journal_floor", lambda: None)
    monkeypatch.setattr(health, "drift_report", lambda: [])
    monkeypatch.setattr(health, "show", lambda unit: {})
    monkeypatch.setattr(health, "judge_qa", lambda rec, svc, now: "QA (stubbed)")
    health.main()
    out = capsys.readouterr().out
    assert (
        "KALSHI429  (host)  24h: hyxlab 2 (hyxlab-collect.service 2) | sibling 3 x 429 of 40 requests"
        " (by caller: a_job 40 req / 3 x 429) | host 5" in out
    )


# ---- KALSHI429 by the hour (status 2026-10-28 20:xxZ) --------------------------


def _jlt(ts_s: float, **fields) -> str:
    return json.dumps({"__REALTIME_TIMESTAMP": str(int(ts_s * 1e6)), **fields})


_H = 1_793_200_000 - (1_793_200_000 % 3600)  # an exact UTC hour boundary, 2026-10-28


def test_collect_cycles_are_binned_by_hour_with_failing_and_429_counts() -> None:
    out = "\n".join(
        [
            _jlt(_H + 10, MESSAGE="[collect] ... timings={'kalshi_req': 65, 'kalshi_429': 0, ...}"),
            _jlt(
                _H + 310, MESSAGE="[collect] ... timings={'kalshi_req': 67, 'kalshi_429': 2, ...}"
            ),
            _jlt(
                _H + 3610, MESSAGE="[collect] ... timings={'kalshi_req': 66, 'kalshi_429': 1, ...}"
            ),
            _jlt(_H + 3620, MESSAGE="[collect] no counter on this line"),
            "-- No entries --",
        ]
    )
    cycles = health.parse_collect_cycles(out)
    assert cycles == {health._hour_key(_H): (2, 1, 2), health._hour_key(_H + 3600): (1, 1, 1)}


def test_hourly_429s_keep_the_venue_predicate_and_the_unit() -> None:
    out = "\n".join(
        [
            _jlt(
                _H + 1,
                MESSAGE="[kalshi] WARNING: ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-sweep.service",
            ),
            _jlt(
                _H + 2,
                MESSAGE="[kalshi] WARNING: ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-collect.service",
            ),
            _jlt(
                _H + 3,
                MESSAGE="[poly] trades_tail stopped early (status 429)",
                _SYSTEMD_USER_UNIT="hyxlab-poly-sweep.service",
            ),
        ]
    )
    assert health.parse_kalshi_429_hourly(out) == {
        health._hour_key(_H): {"hyxlab-sweep.service": 1, "hyxlab-collect.service": 1}
    }


def test_active_hours_name_only_the_sweep_units_not_systemd_edges() -> None:
    out = "\n".join(
        [
            _jlt(_H + 1, _SYSTEMD_USER_UNIT="init.scope"),  # `Started hyxlab-sweep.service`
            _jlt(_H + 2, _SYSTEMD_USER_UNIT="hyxlab-sweep.service"),
            _jlt(_H + 3700, _SYSTEMD_USER_UNIT="hyxlab-poly-sweep.service"),
            _jlt(_H + 3701, _SYSTEMD_USER_UNIT="hyxlab-collect.service"),
        ]
    )
    assert health.parse_active_hours(out) == {
        health._hour_key(_H): {"hyxlab-sweep.service"},
        health._hour_key(_H + 3600): {"hyxlab-poly-sweep.service"},
    }


def test_sibling_trace_hourly_bins_grants_and_429s_since_the_window(tmp_path: Path) -> None:
    lines = [
        json.dumps({"ts": _H - 1, "kind": "slot"}),  # before the window
        json.dumps({"ts": _H + 1, "kind": "slot"}),
        json.dumps({"ts": _H + 2, "kind": "429"}),
        json.dumps({"ts": _H + 3, "kind": "yield"}),
        json.dumps({"ts": _H + 3601, "kind": "slot"}),
        "garbage",
    ]
    assert health.parse_sibling_trace_hourly(lines, since_ts=_H) == {
        health._hour_key(_H): (1, 1),
        health._hour_key(_H + 3600): (0, 1),
    }
    base = tmp_path / "t.jsonl"
    assert health.read_sibling_429_hourly(0.0, base) is None, "no trace must read as unknown"
    base.write_text("\n".join(lines[:3]) + "\n")
    (tmp_path / "t.jsonl.1").write_text(lines[4] + "\n")
    assert health.read_sibling_429_hourly(_H, base) == {
        health._hour_key(_H): (1, 1),
        health._hour_key(_H + 3600): (0, 1),
    }


def test_hourly_lines_carry_every_term_and_name_each_absence() -> None:
    now = datetime.fromtimestamp(_H + 3600 + 100, UTC)
    h0 = health._hour_key(_H)
    cycles = {h0: (12, 3, 5)}
    ours = {h0: {"hyxlab-sweep.service": 4, "hyxlab-collect.service": 5}}
    active = {h0: {"hyxlab-sweep.service"}}
    sibling = {h0: (7, 2190)}
    lines = health.kalshi_429_hourly_lines(cycles, ours, active, sibling, now, hours=2)
    assert len(lines) == 3 and lines[0].startswith("KALSHI429 by the hour, last 2h")
    assert "collect 12 cyc  3 fail ( 75% clean)   5 x 429" in lines[1]
    assert "sweeps   4 other   5" in lines[1]
    assert "sibling  2190 req   7 x 429" in lines[1]
    assert lines[1].endswith("sweeps sweep")
    # the hour with no rows: each ledger's absence named, never printed as zero
    assert (
        "collect --" in lines[2] and "sibling --" in lines[2] and lines[2].endswith("sweeps idle")
    )
    # perturbation: every term moves the line (#95 -- a scan of the source cannot prove this)
    base = lines[1]
    for c, o, a, s in [
        ({h0: (12, 4, 5)}, ours, active, sibling),
        ({h0: (12, 3, 6)}, ours, active, sibling),
        ({h0: (11, 3, 5)}, ours, active, sibling),
        (cycles, {h0: {"hyxlab-sweep.service": 5, "hyxlab-collect.service": 5}}, active, sibling),
        (cycles, {h0: {"hyxlab-sweep.service": 4, "hyxlab-collect.service": 6}}, active, sibling),
        (cycles, ours, {h0: {"hyxlab-poly-sweep.service"}}, sibling),
        (cycles, ours, active, {h0: (8, 2190)}),
        (cycles, ours, active, {h0: (7, 2191)}),
    ]:
        assert health.kalshi_429_hourly_lines(c, o, a, s, now, hours=2)[1] != base
    # unreadable ledgers are named on every line, not rendered as a clean hour
    blind = health.kalshi_429_hourly_lines(None, None, None, None, now, hours=2)
    for ln in blind[1:]:
        assert "collect journal unreadable" in ln and "journal unreadable" in ln
        assert "sibling trace absent" in ln and ln.endswith("sweeps unknown")


def test_the_hourly_table_splits_each_sibling_hour_by_caller(tmp_path: Path) -> None:
    """#274's NOT-done: the 24h row names the sibling's callers and the hourly
    table printed one number an hour, which on 12-04 06Z read `2094 req` with
    the sibling's collector dead and a backfill making 1,410 of them."""

    def rec(dt: float, kind: str, caller: str | None) -> str:
        body = {"ts": _H + dt, "kind": kind}
        if caller is not None:
            body["caller"] = caller
        return json.dumps(body)

    lines = [
        rec(-1, "slot", "backfill"),  # before the window
        *[rec(10 + i, "slot", "backfill") for i in range(5)],
        rec(20, "429", "backfill"),
        *[rec(30 + i, "slot", "coinrace") for i in range(3)],
        rec(40, "429", "coinrace"),
        rec(41, "429", "coinrace"),
        rec(50, "slot", "lip"),
        rec(51, "slot", None),
        rec(52, "slot", ""),
        rec(53, "yield", "lip"),
        rec(3601, "slot", "lip"),
        "garbage",
    ]
    h0, h1 = health._hour_key(_H), health._hour_key(_H + 3600)
    by_hour = health.parse_sibling_callers_hourly(lines, since_ts=_H)
    assert by_hour == {
        h0: {
            "backfill": (1, 5),
            "coinrace": (2, 3),
            "lip": (0, 1),
            health.SIBLING_UNNAMED: (0, 2),
        },
        h1: {"lip": (0, 1)},
    }
    # The totals are the sum over callers, and the one-number reader is that sum.
    assert health.sibling_hour_totals(by_hour) == {h0: (3, 11), h1: (0, 1)}
    assert health.parse_sibling_trace_hourly(lines, since_ts=_H) == {h0: (3, 11), h1: (0, 1)}
    # Rotated files merge per caller; no trace at all is unknown, never idle.
    base = tmp_path / "t.jsonl"
    assert health.read_sibling_callers_hourly(0.0, base) is None
    base.write_text("\n".join(lines[:8]) + "\n")
    (tmp_path / "t.jsonl.1").write_text("\n".join(lines[8:]) + "\n")
    assert health.read_sibling_callers_hourly(_H, base) == by_hour
    assert health.read_sibling_429_hourly(_H, base) == {h0: (3, 11), h1: (0, 1)}

    # The clause: top two by grants, the rest summed, as req/429s.
    assert health.sibling_hour_callers_clause(by_hour[h0]) == (
        " (backfill 5/1, coinrace 3/2, +2 more 3/0)"
    )
    assert health.sibling_hour_callers_clause(by_hour[h1]) == " (lip 1/0)"
    assert health.sibling_hour_callers_clause(by_hour[h0], top=4).endswith(
        "(no caller) 2/0, lip 1/0)"
    ), "ties in grants break on refusals, then on the name"
    assert health.sibling_hour_callers_clause(None) == ""
    assert health.sibling_hour_callers_clause({}) == ""

    now = datetime.fromtimestamp(_H + 2 * 3600 + 100, UTC)
    totals = health.sibling_hour_totals(by_hour)
    table = health.kalshi_429_hourly_lines({}, {}, {}, totals, now, hours=3, callers=by_hour)
    assert "sibling grants / 429s (its callers, req/429s) | sweeps logging)" in table[0]
    assert "| sibling    11 req   3 x 429 (backfill 5/1, coinrace 3/2, +2 more 3/0) |" in table[1]
    assert "| sibling     1 req   0 x 429 (lip 1/0) |" in table[2]
    assert "| sibling -- |" in table[3], "an hour with no trace row is still an absence"
    # Without the split the table is what it was, header included.
    plain = health.kalshi_429_hourly_lines({}, {}, {}, totals, now, hours=3)
    assert "callers" not in plain[0] and "| sibling    11 req   3 x 429 |" in plain[1]
    # An hour the split does not cover prints its total bare, not a wrong name.
    partial = health.kalshi_429_hourly_lines(
        {}, {}, {}, totals, now, hours=3, callers={h1: by_hour[h1]}
    )
    assert "| sibling    11 req   3 x 429 |" in partial[1] and "(lip 1/0)" in partial[2]
    # Perturbation: each caller term moves the hour's line (#95).
    for moved in (
        {**by_hour[h0], "backfill": (1, 6)},
        {**by_hour[h0], "backfill": (2, 5)},
        {**by_hour[h0], "coinrace": (2, 4)},
        {**by_hour[h0], "lip": (0, 2)},
        {**by_hour[h0], "lip": (1, 1)},
    ):
        got = health.kalshi_429_hourly_lines(
            {}, {}, {}, totals, now, hours=3, callers={**by_hour, h0: moved}
        )
        assert got[1] != table[1], moved


def test_the_hourly_cli_reads_the_trace_once_and_passes_the_split(monkeypatch, capsys) -> None:
    h0 = health._hour_key(_H)
    seen: list[float] = []
    monkeypatch.setattr(health, "read_kalshi_429_hourly", lambda hours: ({}, {}, {}))
    monkeypatch.setattr(
        health,
        "read_sibling_callers_hourly",
        lambda since: seen.append(since) or {h0: {"backfill": (1, 5)}},
    )
    monkeypatch.setattr(
        health, "read_sibling_429_hourly", lambda *a, **k: pytest.fail("a second trace read")
    )
    assert health.kalshi_429_hourly_main(2) == 0
    assert len(seen) == 1
    assert "(its callers, req/429s)" in capsys.readouterr().out
    monkeypatch.setattr(health, "read_sibling_callers_hourly", lambda since: None)
    assert health.kalshi_429_hourly_main(2) == 0
    assert "sibling trace absent" in capsys.readouterr().out


def test_429_pairing_names_the_sibling_job_behind_the_nearest_refusal(monkeypatch, capsys) -> None:
    ours = "\n".join(
        [
            _jlt(
                _H + 2.0,
                MESSAGE="[kalshi] ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-collect.service",
            ),
            _jlt(
                _H + 100.0,
                MESSAGE="[kalshi] ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-sweep.service",
            ),
        ]
    )
    events = health.parse_kalshi_429_events(ours)
    trace = [
        json.dumps({"ts": _H + 1.0, "kind": "429", "caller": "coinrace"}),
        json.dumps({"ts": _H + 1.0, "kind": "429", "caller": "backfill"}),
        json.dumps({"ts": _H + 1.5, "kind": "slot", "caller": "coinrace"}),
        json.dumps({"ts": _H + 90.0, "kind": "429"}),
        json.dumps({"ts": _H - 5.0, "kind": "429", "caller": "coinrace"}),  # before the window
    ]
    callers = health.parse_sibling_429_callers(trace, since_ts=_H)
    assert callers == [
        (_H + 1.0, "backfill"),
        (_H + 1.0, "coinrace"),
        (_H + 90.0, health.SIBLING_UNNAMED),
    ]
    assert health.parse_sibling_429_events(trace, since_ts=_H) == [_H + 1.0, _H + 1.0, _H + 90.0]
    sib = [ts for ts, _ in callers]
    lines = health.kalshi_429_pair_lines(events, sib, hours=1, callers=callers)
    # Two jobs refused in the same instant are both the nearest one.
    assert lines[1].endswith("nearest sibling 429    -1.0s (backfill+coinrace)  <- same event")
    assert lines[2].endswith("nearest sibling 429   -10.0s ((no caller))")
    assert lines[-1].endswith(
        "sibling 429s in window: 3 (by caller: (no caller) 1, backfill 1, coinrace 1)"
    )
    # Without the names the table is what it was.
    plain = health.kalshi_429_pair_lines(events, sib, hours=1)
    assert plain[1].endswith("-1.0s  <- same event") and plain[-1].endswith("in window: 3")
    # Most refused first on the summary.
    more = [*callers, (_H + 95.0, "coinrace")]
    assert health.kalshi_429_pair_lines(events, [ts for ts, _ in more], hours=1, callers=more)[
        -1
    ].endswith("(by caller: coinrace 2, (no caller) 1, backfill 1)")

    # The CLI reads the trace once, with the names.
    monkeypatch.setattr(health, "_journal_hourly", lambda args, hours: ours)
    monkeypatch.setattr(health, "read_sibling_429_callers", lambda since: callers)
    monkeypatch.setattr(
        health, "read_sibling_429_events", lambda *a, **k: pytest.fail("a second trace read")
    )
    assert health.kalshi_429_pairs_main(1) == 0
    assert "(backfill+coinrace)  <- same event" in capsys.readouterr().out
    monkeypatch.setattr(health, "read_sibling_429_callers", lambda since: None)
    assert health.kalshi_429_pairs_main(1) == 0
    assert "sibling trace absent; 2 hyxlab 429(s) unpaired" in capsys.readouterr().out


def test_the_pairs_reader_merges_rotated_traces_with_their_callers(tmp_path: Path) -> None:
    base = tmp_path / "t.jsonl"
    assert health.read_sibling_429_callers(0.0, base) is None
    assert health.read_sibling_429_events(0.0, base) is None
    base.write_text(json.dumps({"ts": _H + 9.0, "kind": "429", "caller": "lip"}) + "\n")
    (tmp_path / "t.jsonl.1").write_text(
        json.dumps({"ts": _H + 1.0, "kind": "429", "caller": "coinrace"}) + "\n"
    )
    assert health.read_sibling_429_callers(_H, base) == [(_H + 1.0, "coinrace"), (_H + 9.0, "lip")]
    assert health.read_sibling_429_events(_H, base) == [_H + 1.0, _H + 9.0]


def test_cli_hourly_flag_parses_hours_and_rejects_nonsense(monkeypatch, capsys) -> None:
    seen: list[int] = []
    monkeypatch.setattr(health, "kalshi_429_hourly_main", lambda hours: seen.append(hours) or 0)
    assert health.cli(["--kalshi429-hourly"]) == 0
    assert health.cli(["--kalshi429-hourly", "6"]) == 0
    assert seen == [health.KALSHI_429_HOURLY_H, 6]
    assert health.cli(["--kalshi429-hourly", "zero"]) == health.USAGE_ERROR
    assert health.cli(["--kalshi429-hourly", "0"]) == health.USAGE_ERROR
    assert health.cli(["--kalshi429-hourly", "6", "7"]) == health.USAGE_ERROR
    assert "usage:" in capsys.readouterr().err


def test_429_pairing_by_the_second_names_the_same_event_and_each_absence() -> None:
    ours = "\n".join(
        [
            _jlt(
                _H + 2.0,
                MESSAGE="[kalshi] ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-collect.service",
            ),
            _jlt(
                _H + 100.0,
                MESSAGE="[kalshi] ... HTTP 429",
                _SYSTEMD_USER_UNIT="hyxlab-sweep.service",
            ),
            _jlt(
                _H + 50.0,
                MESSAGE="[poly] status 429",
                _SYSTEMD_USER_UNIT="hyxlab-poly-sweep.service",
            ),
        ]
    )
    events = health.parse_kalshi_429_events(ours)
    assert events == [(_H + 2.0, "hyxlab-collect.service"), (_H + 100.0, "hyxlab-sweep.service")]
    trace = [
        json.dumps({"ts": _H + 1.0, "kind": "429"}),
        json.dumps({"ts": _H + 1.5, "kind": "slot"}),
        json.dumps({"ts": _H + 90.0, "kind": "429"}),
        json.dumps({"ts": _H - 5.0, "kind": "429"}),  # before the window
    ]
    sib = health.parse_sibling_429_events(trace, since_ts=_H)
    assert sib == [_H + 1.0, _H + 90.0]
    assert health.nearest_delta(_H + 2.0, sib) == -1.0
    assert health.nearest_delta(_H + 100.0, sib) == -10.0
    assert health.nearest_delta(_H, []) is None
    lines = health.kalshi_429_pair_lines(events, sib, hours=1)
    assert "collect" in lines[1] and "-1.0s  <- same event" in lines[1]
    assert "sweep" in lines[2] and "-10.0s" in lines[2] and "same event" not in lines[2]
    assert (
        lines[-1]
        == "paired inside 2s: 1/2 = 50%; inside 30s: 2/2 = 100%; sibling 429s in window: 2"
    )
    assert "inside 5s: 1/2" in health.kalshi_429_pair_lines(events, sib, 1, burst_s=5.0)[-1]
    # perturbation: the window, a shifted sibling, a dropped event each move the summary
    assert health.kalshi_429_pair_lines(events, sib, 1, window_s=10.0)[-1].startswith(
        "paired inside 10s: 2/2"
    )
    assert health.kalshi_429_pair_lines(events, [_H + 90.0], 1)[-1].startswith(
        "paired inside 2s: 0/2"
    )
    assert health.kalshi_429_pair_lines(events[:1], sib, 1)[-1].startswith(
        "paired inside 2s: 1/1 = 100%"
    )
    assert health.kalshi_429_pair_lines(events, [], 1)[1].endswith("sibling: none in window")
    assert health.kalshi_429_pair_lines(None, sib, 1) == [lines[0], "hyxlab journal unreadable"]
    assert (
        health.kalshi_429_pair_lines(events, None, 1)[1]
        == "sibling trace absent; 2 hyxlab 429(s) unpaired"
    )


def test_cli_pairs_flag_shares_the_hours_parse(monkeypatch) -> None:
    seen: list[int] = []
    monkeypatch.setattr(health, "kalshi_429_pairs_main", lambda hours: seen.append(hours) or 0)
    assert health.cli(["--kalshi429-pairs", "3"]) == 0
    assert health.cli(["--kalshi429-pairs"]) == 0
    assert seen == [3, health.KALSHI_429_HOURLY_H]
    assert health.cli(["--kalshi429-pairs", "x"]) == health.USAGE_ERROR


# ---- SOCKTHR: placing a nonzero sock_throttled (status 2026-10-30 08:15Z) -----
# The CGMEM line's `sock_throttled` is a lifetime count; the ops rule says a
# nonzero increment is the cue to read that period's GAP lines. This block is
# that read, done by the digest. Fixture lines are copied from the real
# `journalctl --user -u hyxlab-stream.service --utc -o short-iso` output of
# 2026-10-30 (#99: a fixture must emit what the tool emits, offset included).

_WARN_0504 = (
    "2026-10-30T05:04:59+00:00 hyz python[3842435]: [streamd] 05:04:59 WARNING "
    "sock_throttled +41 this period: the cgroup's memory pressure clamped this daemon's "
    "sockets (reclaim with a cost -- check the next GAP lines and the stall ledger)"
)


def _gap(ts: str) -> str:
    return f"{ts} hyz python[3842435]: [streamd] {ts[11:19]} kalshi/books GAP (dead_air)"


def test_a_throttle_period_is_paired_with_the_gap_lines_around_it() -> None:
    lines = [
        _gap("2026-10-30T04:50:00+00:00"),  # two periods earlier: neither bucket
        _gap("2026-10-30T05:01:30+00:00"),  # inside the period the warning closes
        _WARN_0504,
        _gap("2026-10-30T05:07:00+00:00"),  # the following period
        _gap("2026-10-30T05:07:30+00:00"),
        _gap("2026-10-30T05:20:00+00:00"),  # later: neither bucket
    ]
    (p,) = health.parse_sock_throttle_periods(lines)
    assert p.delta == 41
    assert p.at == datetime(2026, 10, 30, 5, 4, 59, tzinfo=UTC)
    assert (p.gaps_in_period, p.gaps_after) == (1, 2)


def test_a_warning_from_before_this_run_is_not_this_runs_counter() -> None:
    """The cgroup counter resets with the unit; a warning older than the
    unit's start was a previous run's, and placing today's 41 on it would
    be a WRONG placement, worse than an unplaceable one."""
    earlier = _WARN_0504.replace("2026-10-30T05:04:59", "2026-10-29T22:00:00")
    floor = datetime(2026, 10, 29, 23, 0, tzinfo=UTC)
    assert health.parse_sock_throttle_periods([earlier, _WARN_0504], floor) == [
        health.ThrottlePeriod(datetime(2026, 10, 30, 5, 4, 59, tzinfo=UTC), 41, 0, 0)
    ]


def test_journalctls_own_sentinel_lines_place_nothing() -> None:
    """`-- No entries --` and the boot marker have no timestamp (#99); they
    must parse to no period, not to a crash or a phantom one."""
    assert health.parse_sock_throttle_periods("-- No entries --\n") == []
    assert health.parse_sock_throttle_periods(["-- Boot 1234 --", ""]) == []


def _throttled(unit: str = "hyxlab-stream.service", n: int | None = 41) -> health.CgMem:
    return health.CgMem(
        unit=unit,
        anon=1,
        peak=1,
        cap=2,
        max_events=1,
        oom_kill=0,
        sock_throttled=n,
        stall_full_us=0,
        uptime_s=3600.0,
    )


def test_the_line_says_unplaceable_rather_than_clean() -> None:
    assert "journal unreadable (unplaceable)" in health.sock_throttle_line(_throttled(), None)
    assert "0 WARNING lines" in health.sock_throttle_line(_throttled(), [])
    assert "unplaceable" in health.sock_throttle_line(_throttled(), [])
    other = health.sock_throttle_line(_throttled("hyxlab-poly-sweep.service"), [])
    assert "no per-period instrument" in other and "unplaceable" in other


def test_a_count_the_warnings_do_not_add_up_to_is_said() -> None:
    p = health.ThrottlePeriod(datetime(2026, 10, 30, 5, 4, 59, tzinfo=UTC), 30, 0, 0)
    line = health.sock_throttle_line(_throttled(), [p])
    assert line.startswith(
        "41 in 1 period(s): 10-30 05:04Z +30 (GAP lines: 0 in period, 0 in the next)"
    )
    assert "+11 unaccounted" in line
    assert "unaccounted" not in health.sock_throttle_line(
        _throttled(), [p, health.ThrottlePeriod(p.at, 11, 0, 0)]
    )


def test_the_period_is_streamds_stats_cadence() -> None:
    """Pinned, not imported (the digest imports no daemon); this keeps the pin
    honest when STATS_SECS moves."""
    from collector import streamd

    assert health.SOCKTHR_PERIOD_S == streamd.STATS_SECS


def test_the_digest_prints_sockthr_only_for_a_throttled_unit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[tuple[str, float | None]] = []

    def fake_read(unit: str, uptime_s: float | None):
        asked.append((unit, uptime_s))
        return [health.ThrottlePeriod(datetime(2026, 10, 30, 5, 4, 59, tzinfo=UTC), 41, 0, 0)]

    monkeypatch.setattr(health, "read_sock_throttle_periods", fake_read)
    monkeypatch.setattr(
        health,
        "live_cgmem",
        lambda units: [_throttled(), _throttled("hyxlab-shadow.service", 0)],
    )
    monkeypatch.setattr(health, "read_kalshi_429", lambda: {})
    monkeypatch.setattr(health, "read_sibling_callers", lambda since: {})
    monkeypatch.setattr(health, "discover_units", lambda: [])
    monkeypatch.setattr(health, "read_unit_failures", lambda units: [])
    monkeypatch.setattr(health, "journal_floor", lambda: None)
    monkeypatch.setattr(health, "drift_report", lambda: [])
    monkeypatch.setattr(health, "show", lambda unit: {})
    monkeypatch.setattr(health, "judge_qa", lambda rec, svc, now: "QA (stubbed)")
    health.main()
    out = capsys.readouterr().out
    assert asked == [("hyxlab-stream.service", 3600.0)]
    sockthr = [ln for ln in out.splitlines() if ln.startswith("SOCKTHR")]
    assert len(sockthr) == 1 and "hyxlab-stream.service" in sockthr[0]
    assert (
        "41 in 1 period(s): 10-30 05:04Z +41 (GAP lines: 0 in period, 0 in the next)" in sockthr[0]
    )


def test_the_journal_read_is_scoped_to_the_unit_this_run_and_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`-u` and `--grep` push the filter into journalctl (indexed field, no
    full scan); `--utc` so the rendered clock is the one every other line in
    the digest uses (#143); the span covers the run so the floor can drop
    the previous run's warnings rather than the read missing this run's."""
    seen: dict[str, object] = {}

    def fake_journal(args: list[str], hours: int) -> str:
        seen["args"], seen["hours"] = args, hours
        return _WARN_0504 + "\n"

    monkeypatch.setattr(health, "_journal_hourly", fake_journal)
    out = health.read_sock_throttle_periods("hyxlab-stream.service", 17.2 * 3600)
    args = seen["args"]
    assert args[args.index("-u") + 1] == "hyxlab-stream.service"
    assert "--utc" in args and any(a.startswith("--grep=") for a in args)
    assert seen["hours"] == 18
    # The real line above is in the past relative to a floor of now-17.2h only
    # if now is within 17.2h of it; the parser is exercised either way.
    assert isinstance(out, list)
    monkeypatch.setattr(health, "_journal_hourly", lambda args, hours: None)
    assert health.read_sock_throttle_periods("hyxlab-stream.service", None) is None


# --------------------------------------------------------------------------
# HOSTMEM: the host's memory, which no per-unit CGMEM line can show. The
# 2026-11-01 12:12-13:41Z storm killed 50 processes, none ours, and cost the
# stream 66 GAP lines; the two terms that explained it (a 20 GiB stranger and
# 21 GiB of tmpfs Shmem) were in no digest line. Real lines, pure functions.
# --------------------------------------------------------------------------
HOST_OOM_LINES = """\
2026-11-01T12:12:18+00:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/kubepods.slice/kubepods-besteffort.slice/pod82d.slice/cri-containerd-cd42.scope,task=grafana,pid=3194325,uid=472
2026-11-01T12:12:18+00:00 hyz kernel: Out of memory: Killed process 3194325 (grafana) total-vm:1712772kB, anon-rss:157440kB, file-rss:8kB, shmem-rss:0kB, UID:472 pgtables:1020kB oom_score_adj:1000
2026-11-01T12:12:18+00:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/kubepods.slice/kubepods-besteffort.slice/pod82d.slice/cri-containerd-1db4.scope,task=python,pid=3193932,uid=472
2026-11-01T12:12:18+00:00 hyz kernel: Out of memory: Killed process 3193932 (python) total-vm:106184kB, anon-rss:73800kB, file-rss:4kB, shmem-rss:0kB, UID:472 pgtables:268kB oom_score_adj:1000
2026-11-01T12:16:42+00:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/kubepods.slice/kubepods-besteffort.slice/pod82d.slice/cri-containerd-f732.scope,task=grafana,pid=3460682,uid=472
2026-11-01T12:16:42+00:00 hyz kernel: Out of memory: Killed process 3460682 (grafana) total-vm:1708124kB, anon-rss:156620kB, file-rss:8kB, shmem-rss:0kB, UID:472 pgtables:980kB oom_score_adj:1000
2026-11-01T13:40:57+00:00 hyz kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=user.slice,mems_allowed=0,global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/app-org.chromium.Chromium-2810.scope,task=python,pid=3844911,uid=1000
2026-11-01T13:40:57+00:00 hyz kernel: Out of memory: Killed process 3844911 (python) total-vm:21500000kB, anon-rss:21092160kB, file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:41000kB oom_score_adj:0
"""
MEMINFO = """\
MemTotal:       63335732 kB
MemFree:         5000000 kB
MemAvailable:   25086968 kB
Cached:         43698316 kB
Shmem:          22400800 kB
Hugepagesize:       2048 kB
"""
MOUNTS_TMPFS = (
    "tmpfs /tmp tmpfs rw,nosuid,nodev,nr_inodes=1048576 0 0\n/dev/nvme0n1p2 /home btrfs rw 0 0\n"
)
MOUNTS_DISK = "/dev/nvme0n1p2 / btrfs rw 0 0\n/dev/nvme0n1p2 /tmp btrfs rw 0 0\n"
UNITS = {"hyxlab-stream.service", "hyxlab-collect.service"}


def _hm(**over) -> health.HostMem:
    base = dict(
        total_kb=63335732,
        available_kb=25086968,
        shmem_kb=22400800,
        tmp_is_tmpfs=True,
        tmp_used_b=22 * 2**30,
        tmp_size_b=31 * 2**30,
        psi_full_us=3_742_486_406,
    )
    return health.HostMem(**(base | over))


def test_meminfo_is_parsed_as_kb_per_key() -> None:
    mem = health.parse_meminfo(MEMINFO)
    assert mem["MemTotal"] == 63335732 and mem["Shmem"] == 22400800
    assert health.parse_meminfo("") == {}


def test_tmp_mount_kind_is_read_from_the_mount_table_not_assumed() -> None:
    assert health.mount_is_tmpfs(MOUNTS_TMPFS) is True
    assert health.mount_is_tmpfs(MOUNTS_DISK) is False
    # No mount line of its own: /tmp is a directory on its parent's filesystem.
    assert health.mount_is_tmpfs("/dev/nvme0n1p2 / btrfs rw 0 0\n") is None
    # A prefix match is not a match.
    assert health.mount_is_tmpfs("tmpfs /tmpx tmpfs rw 0 0\n") is None


def test_oom_kills_cluster_into_episodes_by_time_gap() -> None:
    victims = health.parse_kernel_oom(HOST_OOM_LINES)
    assert len(victims) == 4
    episodes = health.oom_episodes(victims)
    assert [len(e) for e in episodes] == [2, 1, 1]
    # One continuous storm when the gaps are inside the episode bound.
    assert len(health.oom_episodes(victims, episode_s=2 * 3600)) == 1
    assert health.oom_episodes([]) == []


def test_the_host_line_names_the_largest_victim_and_clears_our_units() -> None:
    line = health.host_memory_line(health.parse_kernel_oom(HOST_OOM_LINES), UNITS, _hm())
    assert line.startswith("24h: 4 kernel OOM kill(s) in 3 episode(s), none a hyxlab unit;")
    assert (
        "largest python 20.1 GiB anon (adj=0, app-org.chromium.Chromium-2810.scope) at 11-01 13:40Z"
        in line
    )
    assert "MemAvailable 23.9 GiB of 60.4 GiB, Shmem 21.4 GiB" in line
    assert "(/tmp is tmpfs: 22.0 GiB used of 31.0 GiB is RAM, not disk)" in line
    assert line.endswith("| memory PSI full 3742s lifetime")


def test_the_host_line_convicts_when_a_victim_is_ours() -> None:
    """Symmetry arm: the clearance must be able to fail."""
    mine = HOST_OOM_LINES.replace("app-org.chromium.Chromium-2810.scope", "hyxlab-stream.service")
    line = health.host_memory_line(health.parse_kernel_oom(mine), UNITS, _hm())
    assert "hyxlab victims: ['hyxlab-stream.service']" in line
    assert "none a hyxlab unit" not in line


def test_an_unread_kernel_journal_is_not_a_quiet_one() -> None:
    quiet = health.host_memory_line([], UNITS, _hm())
    unread = health.host_memory_line(None, UNITS, _hm())
    assert quiet.startswith("24h: 0 kernel OOM kills |")
    assert unread.startswith("24h: kernel journal UNREAD (no claim about OOM kills) |")


def test_shmem_is_called_ram_only_when_tmp_really_is_tmpfs() -> None:
    victims = health.parse_kernel_oom(HOST_OOM_LINES)
    on_disk = health.host_memory_line(victims, UNITS, _hm(tmp_is_tmpfs=False))
    assert "Shmem 21.4 GiB (/tmp on disk)" in on_disk and "RAM" not in on_disk
    unknown = health.host_memory_line(victims, UNITS, _hm(tmp_is_tmpfs=None))
    assert "Shmem 21.4 GiB |" in unknown and "/tmp" not in unknown
    # Unread terms print as unread, never as a zero.
    blind = health.host_memory_line(
        victims, UNITS, _hm(available_kb=None, shmem_kb=None, psi_full_us=None)
    )
    assert "MemAvailable unread" in blind and "Shmem" not in blind
    assert blind.endswith("| memory PSI unread") and " 0" not in blind.split("|", 1)[1]


def test_every_host_term_moves_the_line() -> None:
    """Perturbation (#95): a renderer that reads a field into a local and drops
    it passes every source scan. Bump each term and the line must change."""
    victims = health.parse_kernel_oom(HOST_OOM_LINES)
    base = health.host_memory_line(victims, UNITS, _hm())
    assert health.host_memory_line(victims[:-1], UNITS, _hm()) != base
    # Each bump lands at the line's printed resolution (0.1 GiB), so a change
    # that stays inside the rounding is not what this test is about.
    for field, bumped in [
        ("available_kb", 2**20),
        ("total_kb", 2**20),
        ("shmem_kb", 2**20),
        ("tmp_used_b", 2**30),
        ("tmp_size_b", 2**30),
        ("psi_full_us", 10_000_000),
    ]:
        hm = _hm(**{field: getattr(_hm(), field) + bumped})
        assert health.host_memory_line(victims, UNITS, hm) != base, field
    assert health.host_memory_line(victims, UNITS, _hm(), window_h=48) != base


# HOSTFS: the shared filesystem against the HOST's threshold. 2026-11-04
# 07:16Z the kubelet began evicting on ephemeral-storage at `usage=85
# highThreshold=85` while QA's headroom check read 381 GB free against a 90 GB
# floor. Real lines, pure functions.
# --------------------------------------------------------------------------
KUBELET_LINES = """\
2026-11-04T08:31:25+00:00 hyz kubelet[1270]: I1104 02:31:25.240306    1270 image_gc_manager.go:395] "Disk usage on image filesystem is over the high threshold, trying to free bytes down to the low threshold" usage=85 highThreshold=85 amountToFree=89929754214 lowThreshold=80
2026-11-04T07:16:37+00:00 hyz kubelet[1270]: I1104 01:16:37.177227    1270 eviction_manager.go:381] "Eviction manager: attempting to reclaim" resourceName="ephemeral-storage"
2026-11-04T08:37:07+00:00 hyz kubelet[1270]: I1104 02:37:07.301162    1270 eviction_manager.go:381] "Eviction manager: attempting to reclaim" resourceName="ephemeral-storage"
2026-11-04T08:37:07+00:00 hyz kubelet[1270]: I1104 02:37:07.332308    1270 eviction_manager.go:392] "Eviction manager: must evict pod(s) to reclaim" resourceName="ephemeral-storage"
2026-11-04T08:37:07+00:00 hyz kubelet[1270]: I1104 02:37:07.332690    1270 eviction_manager.go:410] "Eviction manager: pods ranked for eviction" pods=["argocd/argocd-repo-server-fb87d8994-l4qc6"]
2026-11-04T09:00:50+00:00 hyz kubelet[1270]: I1104 03:00:50.318162    1270 eviction_manager.go:381] "Eviction manager: attempting to reclaim" resourceName="ephemeral-storage"
"""
_FS = health.HostFs(free_b=275_000_000_000, size_b=1_900_000_000_000)
# The 2026-11-06 02:20Z production reading: 8 hourly ceilings since the +30 GB
# rise of the 19Z floor (a deletion that was not ours), 56.6 GB/day.
_PACE = health.FsPace(
    n=288, hours=8, span_h=6.4167, burn_b_per_day=56.63e9, reset_b=30_441_439_232, rise_b=None
)


def test_the_fs_line_reads_the_kubelet_against_the_filesystem() -> None:
    kube = health.parse_kubelet(KUBELET_LINES)
    assert [r for _, r in kube.reclaims] == ["ephemeral-storage"] * 3
    assert (kube.gc_usage_pct, kube.gc_high_pct, kube.gc_low_pct) == (85, 85, 80)
    line = health.host_fs_line(_FS, kube, _PACE)
    assert line.startswith("275 GB free of 1,900 GB (85.5% used) | 24h: 3 kubelet eviction")
    assert "attempt(s) on ephemeral-storage, 11-04 07:16Z -> 09:00Z" in line
    assert (
        "; image GC: usage 85% vs high 85% -- ABOVE the kubelet's threshold by 10 GB (frees to 80%)"
        " | pace: net burn 57 GB/day over 6.4h of hourly ceilings since a +30 GB rise, full in 4.9 d"
    ) in line
    assert line.endswith("full in 4.9 d")


# One real line of each outcome kind, 2026-11-13 14:15-14:18Z (mistakes #190).
KUBELET_OUTCOMES = (
    KUBELET_LINES
    + """\
2026-11-13T14:15:59+00:00 hyz kubelet[1270]: E1113 08:15:59.946695    1270 eviction_manager.go:633] "Eviction manager: pod failed to evict" err="timeout waiting to kill pod" pod="monitoring/monitoring-grafana-bbb4d5b7c-qd94g"
2026-11-13T14:16:16+00:00 hyz kubelet[1270]: I1113 08:16:16.694423    1270 eviction_manager.go:635] "Eviction manager: pod is evicted successfully" pod="argocd/argocd-dex-server-6fb56f4676-fpdss"
2026-11-13T14:17:16+00:00 hyz kubelet[1270]: I1113 08:17:16.694423    1270 eviction_manager.go:635] "Eviction manager: pod is evicted successfully" pod="argocd/argocd-application-controller-0"
2026-11-13T14:17:46+00:00 hyz kubelet[1270]: I1113 08:17:46.694423    1270 eviction_manager.go:635] "Eviction manager: pod is evicted successfully" pod="argocd/argocd-application-controller-0"
2026-11-13T14:18:12+00:00 hyz kubelet[1270]: I1113 08:18:12.106086    1270 eviction_manager.go:444] "Eviction manager: unable to evict any pods from the node"
2026-11-13T14:18:22+00:00 hyz kubelet[1270]: I1113 08:18:22.918134    1270 eviction_manager.go:388] "Eviction manager: able to reduce resource pressure without evicting pods." resourceName="ephemeral-storage"
"""
)


def test_the_fs_line_says_what_the_eviction_attempts_led_to() -> None:
    """An attempt count is the pressure's duration; the outcomes are its cost."""
    kube = health.parse_kubelet(KUBELET_OUTCOMES)
    assert len(kube.reclaims) == 3  # outcome lines are not attempts
    assert (len(kube.evicted), kube.stuck_n, kube.relieved_n, kube.failed_n) == (3, 1, 1, 1)
    line = health.host_fs_line(_FS, kube, _PACE)
    assert (
        "-> 09:00Z = 3 pod(s) evicted (2 distinct name(s)), 1 pass(es) with no evictable "
        "pod left, 1 relieved without evicting, 1 failed eviction(s); image GC:"
    ) in line
    # Attempts with no outcome line say zero of each, not nothing.
    bare = health.host_fs_line(_FS, health.parse_kubelet(KUBELET_LINES), _PACE)
    assert "= 0 pod(s) evicted (0 distinct name(s)), 0 pass(es)" in bare
    # A quiet window has no outcome clause to print.
    assert "evicted (" not in health.host_fs_line(_FS, health.parse_kubelet(""))
    # Perturbation (#95): each outcome term moves the line.
    for change in (
        {"evicted": kube.evicted + ("a/b",)},
        {"evicted": kube.evicted + (kube.evicted[0],)},
        {"stuck_n": 2},
        {"relieved_n": 2},
        {"failed_n": 2},
    ):
        assert health.host_fs_line(_FS, dataclasses.replace(kube, **change), _PACE) != line, change


_BLIND = (
    "2026-11-13T{hm}:17-06:00 hyz kubelet[3089]: E1113 17:37:16.337210    3089 "
    'eviction_manager.go:297] "Eviction manager: failed to get summary stats" '
    'err="failed to get node info: node \\"hyz\\" not found"\n'
)


def test_an_eviction_manager_that_cannot_see_is_not_a_quiet_one() -> None:
    """11-13 23:37Z: the control plane stayed down after a reboot, the kubelet
    logged this line every 10 s instead of an attempt, and the window's last
    eviction read as the pressure ending (mistakes #193). The fixture is the
    journal's own line, local offset included."""
    blind_only = health.parse_kubelet(_BLIND.format(hm="17:37") + _BLIND.format(hm="20:40"))
    assert len(blind_only.blind) == 2 and not blind_only.reclaims
    line = health.host_fs_line(_FS, blind_only, _PACE)
    assert "kubelet quiet" not in line
    assert (
        "| 24h: no kubelet eviction attempt (0 eviction attempts); eviction manager BLIND "
        "since 11-13 23:37Z: 2 pass(es) could not read node stats (last 02:40Z) -- it can "
        "neither attempt nor evict, so no attempt after that is not relief"
    ) in line
    # After real attempts: the tail is the state now, said after the outcomes.
    after = health.parse_kubelet(KUBELET_OUTCOMES + _BLIND.format(hm="17:37"))
    aline = health.host_fs_line(_FS, after, _PACE)
    assert "failed eviction(s); eviction manager BLIND since 11-13 23:37Z: 1 pass(es)" in aline
    # A blind pass an attempt FOLLOWED is counted, not called the present state.
    before = health.parse_kubelet(
        _BLIND.format(hm="17:37").replace("2026-11-13", "2026-01-01") + KUBELET_OUTCOMES
    )
    assert before.blind and not before.blind_tail
    bline = health.host_fs_line(_FS, before, _PACE)
    assert "BLIND since" not in bline
    assert "; 1 blind pass(es) earlier in the window, each followed by an attempt" in bline
    # No blind line, no clause: every older line is unchanged.
    assert "blind" not in health.host_fs_line(_FS, health.parse_kubelet(KUBELET_OUTCOMES)).lower()
    # Perturbation (#95): the count and both ends move the line.
    for change in (
        {"blind": blind_only.blind + (blind_only.blind[-1] + 600,)},
        {"blind": (blind_only.blind[0] - 600,) + blind_only.blind[1:]},
        {"blind": blind_only.blind[:1] + (blind_only.blind[0] + 60,)},
    ):
        assert health.host_fs_line(_FS, dataclasses.replace(blind_only, **change), _PACE) != line


def test_a_quiet_kubelet_and_an_unread_one_are_different_lines() -> None:
    quiet = health.host_fs_line(_FS, health.parse_kubelet(""))
    unread = health.host_fs_line(_FS, None)
    assert "| 24h: kubelet quiet (0 eviction attempts) |" in quiet
    assert "| 24h: kubelet journal UNREAD (no claim about evictions) |" in unread
    blind = health.host_fs_line(health.HostFs(None, None), health.parse_kubelet(KUBELET_LINES))
    assert blind.startswith("data fs unread |") and "threshold by" not in blind
    # Below the threshold is said as below, with the distance.
    roomy = health.host_fs_line(
        health.HostFs(free_b=400_000_000_000, size_b=1_900_000_000_000),
        health.parse_kubelet(KUBELET_LINES),
    )
    assert "below the kubelet's threshold by 115 GB" in roomy


def test_a_quiet_window_still_reads_the_configured_threshold() -> None:
    """The kubelet logs its thresholds only while ABOVE them (11-06 15:15Z:
    `full in 18.5 d` with the threshold ~8 d away, the GC lines aged out)."""
    roomy = health.HostFs(free_b=400_000_000_000, size_b=1_900_000_000_000)
    quiet = health.parse_kubelet("", config=(85, 80))
    line = health.host_fs_line(roomy, quiet, _PACE)
    assert (
        "| 24h: kubelet quiet (0 eviction attempts); image GC: high 85% configured"
        " (no GC line in 24h) -- below the kubelet's threshold by 115 GB (frees to 80%) | "
    ) in line
    assert line.endswith("threshold in 2.0 d")


def test_a_logged_threshold_wins_over_the_configured_one() -> None:
    kube = health.parse_kubelet(KUBELET_LINES, config=(70, 60))
    assert (kube.high_pct, kube.low_pct) == (85, 80)
    assert "usage 85% vs high 85%" in health.host_fs_line(_FS, kube)


def test_no_config_and_no_gc_line_makes_no_threshold_claim() -> None:
    quiet = health.host_fs_line(_FS, health.parse_kubelet(""), _PACE)
    assert "threshold" not in quiet.split(" | ")[1] and quiet.endswith("full in 4.9 d")


def test_kubelet_config_thresholds_default_when_the_keys_are_absent(tmp_path) -> None:
    # This box's file sets neither key (read 2026-11-06); the kubelet's defaults apply.
    assert health.parse_kubelet_config("kind: KubeletConfiguration\ncgroupDriver: systemd\n") == (
        85,
        80,
    )
    assert health.parse_kubelet_config(
        "imageGCHighThresholdPercent: 90\nimageGCLowThresholdPercent: 70\n"
    ) == (90, 70)
    assert health.read_kubelet_config(str(tmp_path / "absent.yaml")) is None
    f = tmp_path / "config.yaml"
    f.write_text("imageGCHighThresholdPercent: 75\n")
    assert health.read_kubelet_config(str(f)) == (75, 80)


def test_every_fs_term_moves_the_line() -> None:
    """Perturbation (#95): bump each term and the line must change."""
    kube = health.parse_kubelet(KUBELET_LINES)
    base = health.host_fs_line(_FS, kube)
    assert health.host_fs_line(health.HostFs(_FS.free_b + 10**10, _FS.size_b), kube) != base
    assert health.host_fs_line(health.HostFs(_FS.free_b, _FS.size_b + 10**11), kube) != base
    fewer = health.KubeletPressure(kube.reclaims[:-1], 85, 85, 80)
    assert health.host_fs_line(_FS, fewer) != base
    for field in ("gc_usage_pct", "gc_high_pct", "gc_low_pct"):
        bumped = health.KubeletPressure(
            kube.reclaims,
            *[
                getattr(kube, f) + (1 if f == field else 0)
                for f in ("gc_usage_pct", "gc_high_pct", "gc_low_pct")
            ],
        )
        assert health.host_fs_line(_FS, bumped) != base, field
    assert health.host_fs_line(_FS, kube, window_h=48) != base
    quiet = health.parse_kubelet("", config=(85, 80))
    qbase = health.host_fs_line(_FS, quiet)
    assert health.host_fs_line(_FS, dataclasses.replace(quiet, cfg_high_pct=86)) != qbase
    assert health.host_fs_line(_FS, dataclasses.replace(quiet, cfg_low_pct=81)) != qbase
    # The pace half: every FsPace field the clause reads, and its three states.
    base = health.host_fs_line(_FS, kube, _PACE)
    for field, bump in (("span_h", 1.0), ("burn_b_per_day", 1e9), ("reset_b", 10**9)):
        bumped = dataclasses.replace(_PACE, **{field: getattr(_PACE, field) + bump})
        assert health.host_fs_line(_FS, kube, bumped) != base, field
    with_rise = dataclasses.replace(_PACE, rise_b=5 * 10**9)
    assert health.host_fs_line(_FS, kube, with_rise) != base
    for field, bump in (("rise_b", 10**9),):
        _PACE_R = with_rise
        bumped = dataclasses.replace(_PACE_R, **{field: getattr(_PACE_R, field) + bump})
        assert health.host_fs_line(_FS, kube, bumped) != health.host_fs_line(_FS, kube, _PACE_R)
    # The summed frees and the gross they imply: each GB changes the line.
    with_freed = dataclasses.replace(with_rise, freed_b=12 * 10**9)
    assert health.host_fs_line(_FS, kube, with_freed) != health.host_fs_line(_FS, kube, with_rise)
    bumped = dataclasses.replace(with_freed, freed_b=with_freed.freed_b + 10**9)
    assert health.host_fs_line(_FS, kube, bumped) != health.host_fs_line(_FS, kube, with_freed)
    assert health.host_fs_line(_FS, kube, dataclasses.replace(_PACE, reset_b=None)) != base
    assert health.host_fs_line(_FS, kube, None) != base
    assert health.host_fs_line(_FS, kube, health.fs_pace([])) != base


# The pace clause itself. Real 5-min cadence, real churn shape: a sibling's
# spill file written then unlinked inside one hour DIPS free space by tens of
# GB and back (measured 2026-11-06: 569.9 -> 551.8 -> 564.9 GB across 05:21,
# 05:30, 05:40Z), and must not move the hourly ceiling or the pace.
# --------------------------------------------------------------------------
_T0 = 1_793_898_000.0  # 2026-11-05 17:00Z: hour-aligned, so each ceiling is a whole hour
# Under pure burn an hour's ceiling is its FIRST sample, so N hours of samples
# span N whole hours of ceilings.


def _series(hours: float, burn_gb_day: float, start_gb: float = 600.0, step_s: float = 300.0):
    n = int(hours * 3600 / step_s)
    return [
        (_T0 + i * step_s, int((start_gb - burn_gb_day * i * step_s / 86400.0) * 1e9))
        for i in range(n + 1)
    ]


def test_fs_free_series_parses_the_collectors_json_lines() -> None:
    lines = "\n".join(
        [
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": "1793931329530163",
                    "MESSAGE": "[collect] 2026-11-06T02:15:29+00:00 {...} fs_free_b=577187274752",
                }
            ),
            json.dumps({"__REALTIME_TIMESTAMP": "1793931029530163", "MESSAGE": "x fs_free_b=None"}),
            json.dumps(
                {"__REALTIME_TIMESTAMP": "1793930729530163", "MESSAGE": "fs_free_b=577287274752"}
            ),
            "not json",
        ]
    )
    got = health.parse_fs_free_series(lines)
    assert got == [(1793930729.530163, 577287274752), (1793931329.530163, 577187274752)]
    assert health.parse_fs_free_series("") == []


def test_hourly_ceilings_are_immune_to_dips_inside_the_hour() -> None:
    clean = _series(12, 60.0)
    churned = list(clean)
    # A 35 GB spill unlinked 20 minutes after it appeared, twice, and a 41 GB
    # dip the width of one sample (the 11-06 07:30Z shape): a temporary can
    # only LOWER a reading, so none of them move a ceiling. Mid-hour, so the
    # hour's natural maximum (its first sample) is untouched; churn over an
    # hour's START shifts the ceiling to a later instant, by the burn of the
    # churn's duration -- the jitter `FS_PACE_MIN_H` is sized against.
    for i in (3, 4, 5, 6, 63, 64, 65, 100):
        ts, free = churned[i]
        churned[i] = (ts, free - 35_000_000_000 if i != 100 else free - 41_000_000_000)
    assert health.hourly_ceilings(churned) == health.hourly_ceilings(clean)
    # The minimum -- the first cut's floor (mistakes #162) -- IS the churn.
    floor_of = lambda s: min(f for _, f in s[:12])  # noqa: E731
    assert floor_of(churned) < floor_of(clean) - 30_000_000_000
    pace = health.fs_pace(churned)
    assert pace.reset_b is None and pace.rise_b is None and pace.hours == 13
    assert pace.burn_b_per_day is not None and abs(pace.burn_b_per_day / 1e9 - 60.0) < 0.5
    # Endpoints are medians of three ceilings: 1:00 and 11:00 of a 0..12h series.
    assert abs(pace.span_h - 10.0) < 0.01
    # The dip's width at the hour's START: 1:00 and 1:05 dipped, the ceiling
    # moves to 1:10 and the span shrinks by those ten minutes, no more.
    started = list(clean)
    for i in (12, 13):
        ts, free = started[i]
        started[i] = (ts, free - 35_000_000_000)
    assert abs(health.fs_pace(started).span_h - (10.0 - 10 / 60)) < 0.01


def test_one_low_ceiling_at_an_end_does_not_carry_the_endpoint() -> None:
    """Measured 2026-11-06: one hour's ceiling can sit ~20 GB under its
    neighbours' (a spill present the whole hour). As an endpoint of a 12h span
    that is +40 GB/day of error; the median of three ends ignores it."""
    series = _series(12, 60.0)
    low = [(t, f - 20_000_000_000 if 11 * 3600 <= t - _T0 < 12 * 3600 else f) for t, f in series]
    pace = health.fs_pace(low)
    assert pace.burn_b_per_day is not None and abs(pace.burn_b_per_day / 1e9 - 60.0) < 0.5


def test_a_deletion_restarts_the_pace_and_a_recurring_free_does_not() -> None:
    before = _series(12, 60.0, start_gb=300.0)
    # The user deletes 290 GB (97% of free); the burn continues at 60 from there.
    after = [
        (ts + 12 * 3600 + 300, free + 290_000_000_000)
        for ts, free in _series(10, 60.0, start_gb=270.0)
    ]
    pace = health.fs_pace(before + after)
    # Ceiling to ceiling, the rise reads half an hour of burn short (11:00 ->
    # 12:05); the hour of the deletion holds the post-deletion 12:05 sample as
    # its ceiling, so the reset is read AT that hour: 11 post-reset hours,
    # 12..22, whose end medians (13:05, 21:05) span 8h -- over the 6h floor.
    assert pace.reset_b is not None and 284.0 < pace.reset_b / 1e9 < 290.0
    assert pace.hours == 11 and pace.burn_b_per_day is not None
    assert abs(pace.burn_b_per_day / 1e9 - 60.0) < 0.5
    # The endpoint method would have read this as not filling at all.
    assert before[0][1] < after[-1][1]
    # A 15 GB free (5% of 300) is what image GC and a slot rotation do several
    # times a day: it stays INSIDE the span, nets into the burn (25 GB of fall
    # over the 10h medians less 15 freed = 24 GB/day net), and is named.
    freed = [(t, f + 15_000_000_000 if t - _T0 >= 7 * 3600 else f) for t, f in before]
    p2 = health.fs_pace(freed)
    assert p2.reset_b is None and p2.rise_b is not None
    assert 12.0 < p2.rise_b / 1e9 < 15.1
    assert p2.burn_b_per_day is not None and abs(p2.burn_b_per_day / 1e9 - 24.0) < 0.5
    # ... and the gross adds the free back. A ceiling sees the free net of
    # that hour's burn (12.5 of the 15 GB), so the gross reads 24 + 12.5 /
    # 10h = 54 GB/day: a lower bound on the pace without the deletion.
    assert p2.freed_b == p2.rise_b
    assert p2.gross_b_per_day is not None and abs(p2.gross_b_per_day / 1e9 - 54.0) < 0.5
    assert pace.freed_b == 0 and pace.gross_b_per_day == pace.burn_b_per_day
    assert p2.burn_b_per_day is not None and 0 < p2.burn_b_per_day < 60e9


def test_a_spill_lifting_near_full_does_not_restart_the_pace() -> None:
    """2026-11-16 20:15Z: `pace: unresolved (8 hourly ceiling(s) over 4.8h
    since a +14 GB rise, under 6h)` at ~2 d from full. The rise was the
    sibling's nightly spill lifting -- 11% of the 124 GB then free, under 3% of
    the 577 GB the 10% rule was measured at."""
    # 14h at 58 GB/day from 158 GB, a 16 GB spill present through hours 3..7.
    base = _series(14, 58.0, start_gb=158.0)
    spilled = [(t, f - 16_000_000_000 if 3 * 3600 <= t - _T0 < 8 * 3600 else f) for t, f in base]
    pace = health.fs_pace(spilled)
    assert pace.reset_b is None and pace.hours == 15
    assert pace.burn_b_per_day is not None and abs(pace.burn_b_per_day / 1e9 - 58.0) < 0.5
    # Vacuity guard: without the absolute floor this rise IS a reset ...
    old = health.fs_pace(spilled, reset_floor_b=0)
    assert old.reset_b is not None and old.hours == 7
    # ... and a deletion above the floor still restarts the series near full.
    freed = [(t, f + 60_000_000_000 if t - _T0 >= 8 * 3600 else f) for t, f in base]
    assert health.fs_pace(freed).reset_b is not None


def test_the_full_horizon_is_charged_the_windows_largest_dip() -> None:
    """The threshold was crossed by the floor, not the level (#189); the last
    byte is too. 130 GB at 55 GB/day is 2.4 d to full and 1.9 d to the first
    failed write when a 26 GB spill recurs nightly."""
    base = _series(14, 58.0, start_gb=158.0)
    # One 5-min sample 26 GB under its hour's ceiling, and a smaller one.
    dipped = [
        (t, f - (26_000_000_000 if i == 40 else 9_000_000_000 if i == 90 else 0))
        for i, (t, f) in enumerate(base)
    ]
    pace = health.fs_pace(dipped)
    # (plus the 0.8 GB the hour had burned by then: the ceiling is its first sample)
    assert 26.0 <= pace.dip_max_b / 1e9 < 27.0 and pace.reset_b is None
    # An hour's own burn is a fall under its ceiling too: 58 / 24 = 2.4 GB.
    assert 2.0 < health.fs_pace(base).dip_max_b / 1e9 < 2.5
    fs = health.HostFs(free_b=130_000_000_000, size_b=1_999_000_000_000)
    p = dataclasses.replace(_PACE, burn_b_per_day=55e9, reset_b=None, dip_max_b=26_000_000_000)
    assert health.host_fs_line(fs, None, p).endswith(
        "full in 2.4 d, first ENOSPC in 1.9 d at the window's largest dip (26 GB)"
    )
    # Each GB of dip moves the line; under a GB it is jitter and silent.
    assert "first ENOSPC in 1.6 d" in health.host_fs_line(
        fs, None, dataclasses.replace(p, dip_max_b=40_000_000_000)
    )
    assert "ENOSPC" not in health.host_fs_line(fs, None, dataclasses.replace(p, dip_max_b=10**8))
    # A dip the level no longer covers is not a negative number of days.
    tight = health.HostFs(free_b=20_000_000_000, size_b=1_999_000_000_000)
    assert "first ENOSPC NOW at" in health.host_fs_line(tight, None, p)
    # The gross horizon is charged the same dip; a threshold horizon is not.
    g = dataclasses.replace(p, freed_b=14_000_000_000, rise_b=14_000_000_000, span_h=24.0)
    assert "gross burn 69 GB/day -> full in 1.9 d, first ENOSPC in 1.5 d" in health.host_fs_line(
        fs, None, g
    )
    roomy = health.HostFs(free_b=400_000_000_000, size_b=1_900_000_000_000)
    assert "ENOSPC" not in health.host_fs_line(roomy, health.parse_kubelet(KUBELET_LINES), p)


def test_a_short_span_is_unresolved_not_a_number() -> None:
    short = health.fs_pace(_series(3, 60.0))
    assert short.burn_b_per_day is None and short.hours == 4 and abs(short.span_h - 3.0) < 0.01
    assert health.fs_pace(_series(0.5, 60.0)).hours == 1
    assert health.fs_pace([]) == health.FsPace(0, 0, 0.0, None, None, None, 0)
    assert health.fs_pace([]).gross_b_per_day is None
    # Six ceilings (5h of samples) is enough for two medians but not for 6h.
    six = health.fs_pace(_series(5, 60.0))
    assert six.hours == 6 and six.burn_b_per_day is None and abs(six.span_h - 3.0) < 0.01
    flat = health.fs_pace(_series(12, 0.0))
    assert flat.burn_b_per_day == 0.0
    freeing = health.fs_pace(_series(12, -2.0))
    assert freeing.burn_b_per_day is not None and freeing.burn_b_per_day < 0


def test_an_unresolved_pace_after_a_cleanup_says_how_much_of_it_is_gone() -> None:
    """2026-11-23: the user freed 96 GB at 21:05Z and 29 GB of it was gone by
    02:15Z behind `pace: unresolved (... since a +95 GB rise, under 6h)`
    (mistakes #237). Too short for a rate; not too short for a fall."""
    before = _series(3, 10.0, start_gb=6.0)
    # +96 GB, then 5 h at 144 GB/day (6 GB an hour).
    after = [(t + 3 * 3600 + 300, f) for t, f in _series(5, 144.0, start_gb=100.0)]
    pace = health.fs_pace(before + after)
    assert pace.burn_b_per_day is None and pace.reset_b is not None
    assert pace.fall_b is not None and abs(pace.fall_b / 1e9 - 30.0) < 0.6
    assert abs(pace.fall_h - 4.9) < 0.1
    kube = health.parse_kubelet(KUBELET_LINES)
    line = health.host_fs_line(_FS, kube, pace)
    assert "under 6h); 30 GB of that rise is already gone (" in line, line
    assert line.endswith(
        "(31% in 4.9h, first ceiling after it to the newest -- a fall, not a rate)"
    )
    # Each field moves the line (watch the perturbation land in the text).
    assert "40 GB of that rise" in health.host_fs_line(
        _FS, kube, dataclasses.replace(pace, fall_b=40_000_000_000)
    )
    assert "in 2.5h" in health.host_fs_line(_FS, kube, dataclasses.replace(pace, fall_h=2.5))
    # No cleanup, no clause: a short span with no reset stays a bare unresolved,
    # and a level that held (or rose) since the cleanup is not "gone".
    assert "gone" not in health.host_fs_line(_FS, kube, health.fs_pace(_series(3, 60.0)))
    assert "gone" not in health.host_fs_line(_FS, kube, dataclasses.replace(pace, fall_b=10**8))
    # Once the span resolves the rate takes over and the fall is not repeated.
    assert "gone" not in health.host_fs_line(_FS, kube, _PACE)


def test_the_pace_clause_names_every_state() -> None:
    kube = health.parse_kubelet(KUBELET_LINES)
    roomy = health.HostFs(free_b=400_000_000_000, size_b=1_900_000_000_000)
    # Below the threshold: days to the threshold (115 GB away at 56.6/day).
    assert health.host_fs_line(roomy, kube, _PACE).endswith(
        "pace: net burn 57 GB/day over 6.4h of hourly ceilings since a +30 GB rise, threshold in 2.0 d"
    )
    # Above it: days to FULL. No kubelet line at all: days to full too.
    assert health.host_fs_line(_FS, kube, _PACE).endswith("full in 4.9 d")
    assert health.host_fs_line(_FS, None, _PACE).endswith("full in 4.9 d")
    assert health.host_fs_line(_FS, kube, None).endswith("| pace: collect journal UNREAD over 24h")
    assert health.host_fs_line(_FS, kube, health.fs_pace([])).endswith(
        "| pace: no fs_free_b samples in 24h"
    )
    assert health.host_fs_line(_FS, kube, health.fs_pace(_series(3, 60.0))).endswith(
        "| pace: unresolved (4 hourly ceiling(s) over 3.0h, under 6h)"
    )
    assert health.host_fs_line(_FS, kube, health.fs_pace(_series(12, -2.0))).endswith(
        "| pace: not filling (net) over 10.0h of hourly ceilings"
    )
    no_reset = dataclasses.replace(_PACE, reset_b=None)
    assert "since a" not in health.host_fs_line(_FS, kube, no_reset)
    # An in-span rise is named after the horizon; under 1 GB it is jitter and silent.
    risen = dataclasses.replace(_PACE, rise_b=30_000_000_000)
    assert health.host_fs_line(_FS, kube, risen).endswith(
        "full in 4.9 d; largest in-span ceiling rise +30 GB"
    )
    assert "in-span" not in health.host_fs_line(_FS, kube, dataclasses.replace(_PACE, rise_b=10**8))
    # The 2026-11-06 03:10Z production line: a sub-10% deletion inside a short
    # post-reset span reads as not filling, and the clause shows the rise.
    live = dataclasses.replace(_PACE, burn_b_per_day=-3e10, rise_b=30_441_439_232)
    assert health.host_fs_line(_FS, kube, live).endswith(
        "not filling (net) over 6.4h of hourly ceilings since a +30 GB rise;"
        " largest in-span ceiling rise +30 GB"
    )
    # The 2026-11-08 02:15Z production line: a sibling deleted 59 GB of agent
    # worktrees in three steps (+19.9, +21.3, +7.4 GB), each under the 10%
    # reset, and the net read 22 GB/day / 8.4 d. The sum and the gross pace
    # it implies are named, each GB of free moving the line.
    split = dataclasses.replace(
        _PACE, span_h=23.1, burn_b_per_day=22e9, reset_b=None, rise_b=24e9, freed_b=38e9
    )
    gross_h = health.host_fs_line(_FS, kube, split)
    assert gross_h.endswith(
        "net burn 22 GB/day over 23.1h of hourly ceilings, full in 12.5 d;"
        " in-span ceiling rises +38 GB (largest +24 GB), gross burn 61 GB/day -> full in 4.5 d"
    ), gross_h
    assert "gross burn" in health.host_fs_line(_FS, health.parse_kubelet(""), split)
    # A net that is NEGATIVE next to in-span frees still prices the gross.
    neg = dataclasses.replace(split, burn_b_per_day=-5e9)
    assert "not filling (net)" in health.host_fs_line(_FS, kube, neg)
    assert "gross burn 34 GB/day" in health.host_fs_line(_FS, kube, neg)
    # An unread filesystem still gets the burn, with no horizon to divide into.
    blind = health.host_fs_line(health.HostFs(None, None), kube, _PACE)
    assert blind.endswith(
        "| pace: net burn 57 GB/day over 6.4h of hourly ceilings since a +30 GB rise"
    )


def test_the_digest_prints_the_pace_from_the_one_renderer(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostmem", lambda: _hm())
    monkeypatch.setattr(health, "read_hostfs", lambda: _FS)
    monkeypatch.setattr(health, "read_kubelet_window", lambda: health.parse_kubelet(KUBELET_LINES))
    monkeypatch.setattr(health, "read_fs_free_series", lambda hours=24: _series(12, 60.0))
    health.main()
    out = capsys.readouterr().out
    hostfs = [ln for ln in out.splitlines() if ln.startswith("HOSTFS")]
    assert (
        len(hostfs) == 1
        and "pace: net burn 60 GB/day over 10.0h of hourly ceilings, full in 4.6 d" in hostfs[0]
    )


def test_the_live_fs_reader_never_raises_and_the_digest_prints_it(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert health.read_hostfs("/nonexistent/path") == health.HostFs(None, None)
    real = health.read_hostfs(".")
    assert real.size_b and real.free_b is not None
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostmem", lambda: _hm())
    monkeypatch.setattr(health, "read_hostfs", lambda: _FS)
    monkeypatch.setattr(health, "read_kubelet_window", lambda: health.parse_kubelet(KUBELET_LINES))
    health.main()
    out = capsys.readouterr().out
    assert "HOSTFS     (host)" in out
    assert "3 kubelet eviction attempt(s) on ephemeral-storage" in out


def test_the_live_host_reader_never_raises_and_the_digest_prints_it(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hm = health.read_hostmem(tmp_path="/nonexistent/path")
    assert hm.tmp_used_b is None and hm.tmp_is_tmpfs is None
    real = health.read_hostmem()
    assert real.total_kb is not None  # /proc/meminfo exists on every Linux box
    # The digest renders the line from the same function the tests exercised.
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    monkeypatch.setattr(health, "read_hostmem", lambda: _hm())
    health.main()
    out = capsys.readouterr().out
    assert "HOSTMEM    (host)" in out
    assert "kernel journal UNREAD" in out and "Shmem 21.4 GiB (/tmp is tmpfs" in out


CAP_OOM_LINES = """\
2026-11-12T13:02:42+00:00 hyz kernel: oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=user.slice,mems_allowed=0,oom_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/hylshi-slot-testbomb-b7e640c4bd49.scope,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/hylshi-slot-testbomb-b7e640c4bd49.scope,task=python,pid=1284644,uid=1000
2026-11-12T13:02:42+00:00 hyz kernel: Memory cgroup out of memory: Killed process 1284644 (python) total-vm:631768kB, anon-rss:261528kB, file-rss:8264kB, shmem-rss:0kB, UID:1000 pgtables:588kB oom_score_adj:200
"""


def _both(text):
    return health.parse_kernel_oom(text) + health.parse_kernel_oom(text, cap=True)


def test_a_cgroup_cap_kill_is_not_a_host_oom_but_is_not_silence_either():
    # 2026-11-12: 36 of these in 24h under a line reading "0 kernel OOM kills".
    assert health.parse_kernel_oom(CAP_OOM_LINES) == []
    line = health.host_memory_line(_both(CAP_OOM_LINES), UNITS, _hm())
    assert line.startswith(
        "24h: 0 kernel OOM kills (+1 kill(s) at a cgroup's own memory.max, none a hyxlab unit; "
        "largest python 255 MiB anon in hylshi-slot-testbomb-b7e640c4bd49.scope) |"
    )


def test_a_cap_kill_in_a_hyxlab_cgroup_is_named():
    mine = CAP_OOM_LINES.replace("hylshi-slot-testbomb-b7e640c4bd49.scope", "hyxlab-stream.service")
    line = health.host_memory_line(_both(mine), UNITS, _hm())
    assert "hyxlab victims: ['hyxlab-stream.service']" in line


def test_cap_kills_leave_the_global_half_of_the_line_unchanged():
    base = health.host_memory_line(health.parse_kernel_oom(HOST_OOM_LINES), UNITS, _hm())
    mixed = health.host_memory_line(_both(HOST_OOM_LINES + CAP_OOM_LINES), UNITS, _hm())
    head = base.split(" | ")[0]
    assert mixed.startswith(head + " (+1 kill(s)")


def _naive_dips(samples: list[tuple[float, int]]) -> list[int]:
    """Each sample under its own clock hour's ceiling, whenever taken."""
    ceil: dict[int, int] = {}
    for ts, free in samples:
        ceil[int(ts) // 3600] = max(ceil.get(int(ts) // 3600, 0), free)
    return [ceil[int(ts) // 3600] - free for ts, free in samples]


# 2026-12-04 22:55Z .. 12-05 02:00Z as the collector sampled it (epoch s, GB):
# ~1.4 GB/h of burn and one unattributed +9.9 GB rise at 00:50:40Z -> 00:55:29Z.
_RISE_1205 = [
    (1796424926, 29.01), (1796425231, 28.90), (1796425536, 28.78), (1796425824, 28.66),
    (1796426132, 28.53), (1796426436, 28.41), (1796426731, 28.29), (1796427031, 28.16),
    (1796427331, 28.04), (1796427631, 27.91), (1796427931, 27.79), (1796428231, 27.69),
    (1796428531, 27.58), (1796428831, 27.46), (1796429137, 27.33), (1796429431, 27.18),
    (1796429731, 27.05), (1796430031, 26.91), (1796430331, 26.78), (1796430631, 26.55),
    (1796430924, 26.37), (1796431224, 26.13), (1796431524, 25.89), (1796431840, 26.03),
    (1796432129, 35.93), (1796432429, 36.19), (1796432745, 35.68), (1796433034, 35.48),
    (1796433334, 35.27), (1796433624, 35.58), (1796433924, 35.35), (1796434224, 35.59),
    (1796434524, 35.26), (1796434824, 35.00), (1796435124, 34.74), (1796435424, 35.02),
    (1796435724, 34.72), (1796436024, 34.85),
]  # fmt: skip


def test_a_rise_under_the_pace_reset_is_not_a_dip_either() -> None:
    """mistakes #281: `first ENOSPC in 0.6 d at the window's largest dip
    (10 GB)` for a day, on a disk a day from full. The 10 GB was a rise of
    9.9 GB at 26 GB free -- under the 50 GB floor of the reset rule #214's
    fix borrowed -- seen from the eleven samples of its clock hour that
    preceded it. Nothing fell and came back."""
    samples = [(t, int(g * 1e9)) for t, g in _RISE_1205]
    pace = health.fs_pace(samples)
    # The pace's own rule is unchanged: this rise does not reset the burn.
    assert pace.reset_b is None
    # Vacuity guard: against its own hour's ceiling the rise IS a 10 GB dip.
    assert 9.5e9 < max(_naive_dips(samples)) < 10.5e9
    # What is left is the burn since the previous hour's ceiling.
    assert pace.dip_max_b / 1e9 < 3.2
    # The other arm: the same level reached by falling 9.9 GB and coming
    # back is a dip, measured from the level it left.
    there = [(t, int((g + 9.9 if t < 1796431500 else g) * 1e9)) for t, g in _RISE_1205]
    assert 9.5e9 < max(health.sample_dips(there)) < 11.5e9
    # ... and so is one that straddles the hour: the ceiling it returns to
    # is taken after the dipped samples, the level it left an hour before.
    t0 = 1796425200
    assert t0 % 3600 == 0
    gb = [30.0] * 11 + [30.0, 20.0, 20.0, 20.0, 30.0] + [30.0] * 8
    gb[11], gb[12] = 20.0, 20.0  # down from 23:55 through 00:10, back at 00:15
    straddle = [(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate(gb)]
    assert health.sample_dips(straddle)[10:16] == [0] + [10_000_000_000] * 4 + [0]


def test_a_spill_measured_at_its_onset_is_not_measured_again_when_it_lifts() -> None:
    """A level that fell in one hour and returns in a later one is charged
    where the ceiling precedes the sample -- once, at its true depth."""
    t0 = 1796425200
    gb = [30.0] * 6 + [20.0] * 24 + [30.0] * 6  # down at :30, up two hours later
    dips = health.sample_dips([(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate(gb)])
    assert max(dips) == 10_000_000_000
    assert dips[6:12] == [10_000_000_000] * 6 and not any(dips[12:])


def test_a_dip_returns_to_the_level_seen_before_it_in_its_own_hour() -> None:
    """The level before a sample is also this hour's earlier samples: in the
    read's first hour there is no previous ceiling, and after a rise the
    previous hour's is the wrong, lower one."""
    t0 = 1796425200
    first = [(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate([30.0, 20.0, 31.0])]
    assert health.sample_dips(first) == [0, 10_000_000_000, 0]
    after_rise = [30.0] * 12 + [40.0, 35.0, 41.0]
    dips = health.sample_dips([(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate(after_rise)])
    assert dips[12:] == [0, 5_000_000_000, 0]
    # And it returns no further than it does: a level that comes back to 28
    # was not 30 deep because the hour before had been.
    burn = [30.0] * 12 + [28.0, 25.0, 28.5]
    dips = health.sample_dips([(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate(burn)])
    assert dips[12:] == [500_000_000, 3_500_000_000, 0]


def test_a_sample_taken_before_a_cleanup_is_not_a_dip() -> None:
    """mistakes #214: `first ENOSPC NOW at the window's largest dip (105 GB)`
    with 103 GB free. The 105 GB was the user's cleanup, seen from the
    samples of the same clock hour that preceded it: nothing came back."""
    # 2026-11-18 23:00Z .. 11-19 01:55Z shaped as the collector sampled it:
    # ~35 GB burning 1.4 GB/h, +104 GB between the 00:10Z and 00:15Z samples,
    # then one real 12 GB transient at 01:30Z.
    t0 = 1795042800
    assert t0 % 3600 == 0
    gb = [36.3 - 0.117 * i for i in range(15)] + [139.2 - 0.6 * i for i in range(21)]
    gb[30] -= 12.0
    samples = [(t0 + 300 * i, int(g * 1e9)) for i, g in enumerate(gb)]
    pace = health.fs_pace(samples)
    assert pace.reset_b is not None and pace.reset_b > 100e9
    # The largest dip is the transient, not the cleanup ...
    assert 12.0 <= pace.dip_max_b / 1e9 < 19.0
    # ... and the floor (the last pre-cleanup sample) sat under the level it
    # had burned from, not under the post-cleanup ceiling.
    assert pace.floor_ts == t0 + 300 * 14 and pace.floor_dip_b / 1e9 < 2.0
    fs = health.HostFs(free_b=103_000_000_000, size_b=1_999_000_000_000)
    p = dataclasses.replace(pace, burn_b_per_day=74e9)
    line = health.host_fs_line(fs, None, p)
    assert "first ENOSPC in 1." in line and "NOW" not in line
    # Vacuity guard: against its own hour's ceiling the cleanup IS the dip.
    assert max(_naive_dips(samples)) > 100e9
    # A real dip of the same size is still a dip: the level was there BEFORE.
    back = [(t, f - (80_000_000_000 if i in (20, 21) else 0)) for i, (t, f) in enumerate(samples)]
    assert health.fs_pace(back).dip_max_b >= 80e9


# 2026-11-13 07:15-07:40Z as the collector sampled it (GB): a sibling job's
# DuckDB spill takes the disk through the kubelet's line and hands it back.
_DIP = [
    (1794554100 + 300 * i, int(g * 1e9))
    for i, g in enumerate([313.0, 305.3, 316.1, 297.0, 315.3, 315.0])
]
_FS13 = health.HostFs(free_b=310_000_000_000, size_b=1_999_000_000_000)


def test_the_fs_line_names_a_floor_that_crossed_while_the_level_did_not() -> None:
    """mistakes #189: `below the kubelet's threshold by 11 GB` beside 36
    eviction attempts. The level never crossed; a five-minute dip did."""
    pace = health.fs_pace(_DIP)
    assert (pace.floor_b, pace.floor_dip_b) == (297_000_000_000, 19_100_000_000)
    line = health.host_fs_line(_FS13, health.parse_kubelet(KUBELET_LINES), pace)
    assert "-- below the kubelet's threshold by 10 GB (frees to 80%)" in line
    assert (
        "; 24h floor (lowest 5-min sample) 297 GB at 11-13 07:30Z,"
        " 19 GB under that hour's ceiling -- PAST the threshold by 3 GB | pace:"
    ) in line
    # The other arm: the same window without the dip is short of the line.
    calm = health.fs_pace([s for s in _DIP if s[1] > 300e9])
    assert "-- 5 GB short of the threshold | pace:" in health.host_fs_line(
        _FS13, health.parse_kubelet(KUBELET_LINES), calm
    )
    # The floor is a window fact, not a post-reset one, and no samples is no clause.
    assert health.fs_pace([]).floor_b is None
    assert "floor" not in health.host_fs_line(
        _FS13, health.parse_kubelet(KUBELET_LINES), health.fs_pace([])
    )


# --------------------------------------------------------------------------
# What the journal knows about a unit's RUNS (mistakes #195). 2026-11-14: the
# host crashed at ~04:25Z. Fields verbatim from that night's journal, ids
# shortened: divergence failed at 01:56Z and FINISHED at 04:14Z from a hand
# start; the poly sweep started at 04:15Z in the boot that died and has no
# close record of any kind.
# --------------------------------------------------------------------------

DEAD_BOOT = "44bf13e13de44840b00fa43130c81426"
LIVE_BOOT = "b7fa80fc5bf74c219877f17cfd98488a"
JOB_START = "7d4958e842da4a758f6c1cdc7b36dcc5"
JOB_DONE = "39f53479d3a045ac8e11786248231fbf"
JOB_FAIL = "d9b373ed55a64feb8242e02dbe79a49c"
DIV, POLY = "hyxlab-divergence.service", "hyxlab-poly-sweep.service"
T_0120, T_0156, T_0357, T_0414, T_0415 = (
    1_794_619_200,
    1_794_621_394,
    1_794_628_653,
    1_794_629_647,
    1_794_629_700,
)


def _job(mid: str, unit: str, at: int, inv: str, boot: str = DEAD_BOOT, **over: str) -> str:
    rec = {
        "MESSAGE_ID": mid,
        "USER_UNIT": unit,
        "__REALTIME_TIMESTAMP": str(at * 1_000_000),
        "USER_INVOCATION_ID": inv,
        "_BOOT_ID": boot,
        **over,
    }
    return json.dumps(rec)


CRASH_NIGHT = "\n".join(
    [
        _job(JOB_START, DIV, T_0120, "aa"),
        _job(JOB_FAIL, DIV, T_0156, "aa"),
        _job(JOB_START, DIV, T_0357, "bb"),
        _job(JOB_DONE, DIV, T_0414, "bb", JOB_RESULT="done"),
        _job(JOB_START, POLY, T_0415, "cc"),
        _job(JOB_START, "hylshi-lake-nightly.service", T_0415, "dd"),
    ]
)


def _crash_jobs() -> list[health.UnitJob]:
    return health.parse_unit_jobs(CRASH_NIGHT, {DIV, POLY})


def test_job_records_pair_into_invocations() -> None:
    failed, finished, cut = _crash_jobs()  # the sibling's unit is out of scope
    assert (failed.unit, failed.ok, finished.ok, cut.ok) == (DIV, False, True, None)
    assert finished.ended.timestamp() == T_0414 and cut.ended is None
    assert cut.boot == DEAD_BOOT
    assert health.parse_unit_jobs("junk\n[1]\n" + CRASH_NIGHT, {POLY}) == [cut]


def test_a_failure_the_journal_saw_finish_afterwards_is_cleared() -> None:
    """The manager forgot, the timer never knew (a hand start), the journal did."""
    fails = [health.UnitFailure(DIV, datetime.fromtimestamp(T_0156, UTC), "exit-code", "1")]
    stale = timer(LastTriggerUSec=f"@{T_0120}", NextElapseUSecRealtime=f"@{T_0120 + 86400}")
    raw = health.judge(DIV, _forgotten(), stale, T_0415 + 4 * 3600)
    assert raw.state == "OK"
    assert health.outlived_by_failure(raw, _forgotten(), stale, fails).state == "FAILED"
    assert health.outlived_by_failure(raw, _forgotten(), stale, fails, _crash_jobs()) is raw
    # ...and only a finish AFTER the failure counts: without the 04:14Z close
    # the same journal leaves it failed.
    earlier = [j for j in _crash_jobs() if j.ok is not True]
    assert health.outlived_by_failure(raw, _forgotten(), stale, fails, earlier).state == "FAILED"


def test_a_run_the_boot_ended_under_is_not_ok() -> None:
    took_slot = timer(LastTriggerUSec=f"@{T_0415}", NextElapseUSecRealtime=f"@{T_0415 + 86400}")
    raw = health.judge(POLY, _forgotten(), took_slot, T_0415 + 4 * 3600)
    assert raw.state == "OK"  # the defect: the persisted stamp says the slot was taken
    row = health.cut_by_reset(raw, _forgotten(), _crash_jobs(), LIVE_BOOT)
    assert row.state == "CUT" and not row.ok and "11-14 04:15Z" in row.detail


def test_a_run_still_open_in_the_running_boot_is_left_alone() -> None:
    raw = health.UnitHealth(POLY, "OK", "x")
    assert health.cut_by_reset(raw, _forgotten(), _crash_jobs(), DEAD_BOOT) is raw
    assert health.cut_by_reset(raw, _forgotten(), _crash_jobs(), "") is raw  # boot unknown


def test_a_later_run_supersedes_the_cut_one() -> None:
    raw = health.UnitHealth(POLY, "OK", "x")
    rerun = svc(ExecMainStartTimestamp=f"@{T_0415 + 14472}")
    assert health.cut_by_reset(raw, rerun, _crash_jobs(), LIVE_BOOT) is raw
    again = _crash_jobs() + [
        health.UnitJob(POLY, datetime.fromtimestamp(T_0415 + 14472, UTC), LIVE_BOOT)
    ]
    assert health.cut_by_reset(raw, _forgotten(), again, LIVE_BOOT) is raw


def test_a_finished_or_failed_last_run_is_never_cut() -> None:
    raw = health.UnitHealth(DIV, "OK", "x")
    assert health.cut_by_reset(raw, _forgotten(), _crash_jobs(), LIVE_BOOT) is raw
    failed = health.UnitHealth(POLY, "FAILED", "x")
    assert health.cut_by_reset(failed, _forgotten(), _crash_jobs(), LIVE_BOOT) is failed


# --- HOSTIO: host IO stall by hour, from the collector's `io_full_us=` -------


def _io_journal(samples):
    return "\n".join(
        json.dumps(
            {"__REALTIME_TIMESTAMP": str(int(ts * 1e6)), "MESSAGE": f"[collect] x io_full_us={us}"}
        )
        for ts, us in samples
    )


def test_io_full_series_parses_and_skips_none():
    text = _io_journal([(7200.0, 500), (6900.0, 100)]) + "\n" + _io_journal([(7500.0, None)])
    assert health.parse_io_full_series(text) == [(6900.0, 100), (7200.0, 500)]


def test_io_stall_splits_an_interval_across_the_hour_edge():
    # 600 s interval, 60 s of stall, straddling 3600: 300 s each side.
    by_hour = health.io_stall_by_hour([(3300.0, 0), (3900.0, 60_000_000)])
    assert by_hour == {0: (30.0, 300.0), 1: (30.0, 300.0)}


def test_io_stall_reboot_interval_is_unmeasured_not_negative():
    by_hour = health.io_stall_by_hour([(0.0, 9_000_000), (300.0, 1_000_000), (600.0, 4_000_000)])
    assert by_hour == {0: (3.0, 300.0)}


def test_host_io_line_unmeasured_never_reads_as_quiet():
    assert "journal unreadable" in health.host_io_line(None)
    for samples in ([], [(0.0, 5)]):
        line = health.host_io_line(samples)
        assert "UNMEASURED" in line and "%" not in line


def _hourly_io(shares):
    """5-min samples over len(shares) clock hours with the given stall share."""
    samples, us, t = [(0.0, 0)], 0, 0.0
    for share in shares:
        for _ in range(12):
            t += 300.0
            us += int(share * 300 * 1e6)
            samples.append((t, us))
    return samples


def test_host_io_line_names_pressured_hours_and_prices_the_stream_hold():
    samples = _hourly_io([0.005, 0.10, 0.004])
    hold = health.StreamHold(
        3,
        3,
        60,
        0.0,
        0.0,
        None,
        0,
        0.0,
        None,
        by_hour={0: (20, 30.0), 1: (20, 60.0), 2: (20, 32.0)},
    )
    line = health.host_io_line(samples, hold)
    assert "PRESSURED: 1 of 3 judged hour(s) at or over 3%: 01-01 01Z 10%" in line
    assert "busiest hour 01-01 01Z 10.0%" in line
    assert "stream flush hold 3.00 s/flush in those hour(s), 1.55 in the other judged hours" in line
    # Perturbation: a quieter hour 1 takes the flag AND the stream clause away.
    calm = health.host_io_line(_hourly_io([0.005, 0.02, 0.004]), hold)
    assert "PRESSURED" not in calm and "stream flush hold" not in calm
    assert "no hour at or over 3% of 3 judged" in calm


def test_host_io_line_does_not_judge_an_hour_on_one_interval():
    line = health.host_io_line([(3300.0, 0), (3900.0, 300_000_000)])
    assert "50.00%" in line and "no clock hour with 15 min measured yet" in line


# --- HOSTTCP: host TCP loss by hour, from the collector's `net=` -------------
# sample: (ts, iface, rx_b, tx_b, sent, resent, syn retries, received, out of order)


def _net_journal(samples):
    return "\n".join(
        json.dumps(
            {
                "__REALTIME_TIMESTAMP": str(int(s[0] * 1e6)),
                "MESSAGE": f"[collect] x io_full_us=5 net={'/'.join(str(v) for v in s[1:])}",
            }
        )
        for s in samples
    )


def test_net_series_parses_and_skips_none_and_other_shapes():
    a, b = (6900.0, "enp7s0", 1, 2, 3, 4, 5, 6, 7), (7200.0, "enp7s0", 9, 8, 7, 6, 5, 6, 7)
    text = _net_journal([b, a])
    for msg in (
        "[collect] x net=None",
        "[collect] x net=enp7s0/1/2/3/4",
        "x net=e/1/2/3/4/5/6/7/8",
    ):
        text += "\n" + json.dumps({"__REALTIME_TIMESTAMP": "1", "MESSAGE": msg})
    assert health.parse_net_series(text) == [a, b]


def test_net_by_hour_splits_at_the_hour_edge_and_takes_syn_retries_out():
    by_hour = health.net_by_hour(
        [(3300.0, "e", 0, 0, 0, 0, 0, 0, 0), (3900.0, "e", 6000, 0, 1000, 50, 40, 2000, 20)]
    )
    half = health.NetHour(500.0, 5.0, 20.0, 1000.0, 10.0, 3000.0, 300.0)
    assert by_hour == {0: half, 1: half}


def test_net_by_hour_drops_route_changes_and_resets():
    # The route moved to WiFi and back, then the box rebooted: only an
    # interval on one interface with rising counters is one path's reading.
    by_hour = health.net_by_hour(
        [
            (0.0, "e", 100, 0, 100, 1, 0, 100, 0),
            (300.0, "w", 900, 0, 200, 2, 0, 200, 0),
            (600.0, "w", 1900, 0, 300, 4, 1, 400, 8),
            (900.0, "e", 5000, 0, 400, 5, 1, 500, 9),
            (1200.0, "e", 5, 0, 3, 0, 0, 2, 0),
        ]
    )
    assert by_hour == {0: health.NetHour(100.0, 1.0, 1.0, 200.0, 8.0, 1000.0, 300.0)}


def test_host_tcp_line_unmeasured_never_reads_as_clean():
    one = (0.0, "e", 1, 1, 1, 1, 0, 1, 0)
    assert "journal unreadable" in health.host_tcp_line(None)
    for samples in ([], [one], [one, (300.0, "w", 2, 2, 2, 2, 0, 2, 0)]):
        line = health.host_tcp_line(samples)
        assert "UNMEASURED" in line and "%" not in line


def _hourly_net(ofo_shares, resent_shares=None, iface="enp7s0", syn=700):
    """5-min samples over len(shares) clock hours: per interval 100k segments
    sent, 200k received, 600 MB in, `syn` SYN retries, the given shares
    received out of order / resent (SYN retries on top)."""
    resent_shares = resent_shares or [0.0] * len(ofo_shares)
    s = [0.0, iface, 0, 0, 0, 0, 0, 0, 0]
    samples = [tuple(s)]
    for ofo, res in zip(ofo_shares, resent_shares, strict=True):
        for _ in range(12):
            s[0] += 300.0
            s[2] += 600_000_000
            s[4] += 100_000
            s[5] += int(res * 100_000) + syn
            s[6] += syn
            s[7] += 200_000
            s[8] += int(ofo * 200_000)
            samples.append(tuple(s))
    return samples


def test_host_tcp_line_names_the_worst_hour_of_each_side_against_the_median():
    line = health.host_tcp_line(_hourly_net([0.007, 0.05, 0.007], [0.0001, 0.0001, 0.003]))
    assert "3.0 h measured on enp7s0" in line
    assert "153,600 of 7,200,000 TCP segments received arrived out of order (2.133%)" in line
    assert "3,840 of 3,600,000 sent were resent (0.107%), SYN retries apart" in line
    assert "(25,200 = 140/min to a peer that did not answer: not path loss)" in line
    assert (
        "inbound: worst hour 01-01 01Z 5.000% out of order (x7.1 the median hour's 0.700%)" in line
    )
    assert "at 2.00 MB/s received against a median 2.00" in line
    assert "outbound: worst hour 01-01 02Z 0.300% resent (x30.0 the median hour's 0.010%)" in line
    # Perturbation: a clean hour moves each side's figure, and the SYN
    # retries alone never read as resends.
    calm = health.host_tcp_line(_hourly_net([0.007] * 3))
    assert "5.000%" not in calm and "0 of 3,600,000 sent were resent (0.000%)" in calm
    assert "0.000% resent (median 0)" in calm
    assert health.host_tcp_line(_hourly_net([0.007] * 3, syn=0)) != calm
    # A window that crossed a route change says the hours are two paths.
    mixed = _hourly_net([0.007, 0.007]) + [
        (s[0] + 7200.0, *s[1:]) for s in _hourly_net([0.03, 0.03], iface="wlp6s0")
    ]
    assert "on enp7s0, wlp6s0 (the route CHANGED" in health.host_tcp_line(mixed)
    assert "closed no interval" not in health.host_tcp_line(mixed)


def test_host_tcp_line_one_stray_sample_is_not_a_route_change():
    # 2026-11-26 21:45Z: one collector cycle sampled inside a NetworkManager
    # probe blip (default route on WiFi for seconds). Every measured interval
    # was on the wired interface; the row said the route CHANGED for 24 h.
    base = _hourly_net([0.007, 0.007, 0.007])
    blip = ((base[12][0] + base[13][0]) / 2, "wlp6s0", 5, 5, 5, 0, 0, 5, 0)
    line = health.host_tcp_line(sorted([*base, blip]))
    assert "measured on enp7s0 (1 sample(s) on wlp6s0 closed no interval" in line
    assert "CHANGED" not in line
    # The two intervals touching it are dropped: the measured span says so.
    assert "2.9 h measured" in line and "3.0 h measured" in health.host_tcp_line(base)
    # Two such samples in a row DO close an interval: that is a route.
    stay = (blip[0] + 60.0, "wlp6s0", 6, 6, 6, 0, 0, 6, 0)
    assert "on enp7s0, wlp6s0 (the route CHANGED" in health.host_tcp_line(
        sorted([*base, blip, stay])
    )


def test_host_tcp_interval_clause_names_what_the_hour_dilutes():
    # 2026-11-26 23Z: two 5-min intervals at 6.5% and 10.5% out of order, each
    # followed by stream timeouts, inside an hour that read 2.4% (x1.7).
    base = _hourly_net([0.01, 0.01, 0.01])
    assert health.net_interval_clause(base) == (
        "by collector interval (starts): worst 01-01 00:00Z 1.000% out of order "
        "(x1.0 the median interval's 1.000%); 0 of 36 at or over 5%"
    )

    def lossy(samples, i, extra):
        # interval i (0-based) gets `extra` more out-of-order arrivals
        return [(*s[:8], s[8] + (extra if k > i else 0)) for k, s in enumerate(samples)]

    one = lossy(base, 15, 18_000)  # 2,000 + 18,000 of 200,000 = 10%
    clause = health.net_interval_clause(one)
    assert "worst 01-01 01:15Z 10.000% out of order (x10.0 the median interval's 1.000%)" in clause
    assert "1 of 36 at or over 5%: 01-01 01:15Z 10.0% -- read STREAMPING" in clause
    assert clause in health.host_tcp_line(one)
    # The hour it sits in is diluted to under 2%: the clause is the reading.
    assert "worst hour 01-01 01Z 1.750% out of order" in health.host_tcp_line(one)
    # At the bar counts, under it does not; five over name the newest four.
    assert "1 of 36 at or over 5%" in health.net_interval_clause(lossy(base, 3, 8_000))
    assert "0 of 36 at or over 5%" in health.net_interval_clause(lossy(base, 3, 7_999))
    five = base
    for i in (2, 5, 8, 20, 30):
        five = lossy(five, i, 10_000)
    assert "5 of 36 at or over 5%: 1 earlier, then 01-01 00:25Z 6.0%, " in (
        health.net_interval_clause(five)
    )
    # A dropped interval (route flip) and a sub-cycle pair are not readings.
    assert health.net_interval_clause(base[:1]) == "by collector interval: none measured"
    twin = [base[0], (base[0][0] + 5.0, *base[1][1:]), *base[2:]]
    assert "of 35 at or over" in health.net_interval_clause(twin)


def test_host_tcp_line_does_not_judge_on_one_hour():
    line = health.host_tcp_line(_hourly_net([0.01]))
    assert "under 2 clock hours with 15 min measured yet" in line and "worst hour" not in line


def test_stream_hold_files_each_line_under_its_periods_hour():
    lines = [
        # stamped 2 min into 11Z: the period's middle is in 10Z
        "2026-11-25T11:02:00+00:00 hyz python[1]: [stream] stats {} (last flush 5 rows)"
        " flush_hold=20/60.0/4.0",
        "2026-11-25T11:07:00+00:00 hyz python[1]: [stream] stats {} (last flush 5 rows)"
        " flush_hold=20/30.0/2.0",
    ]
    hold = health.parse_stream_hold(lines)
    h11 = int(datetime(2026, 11, 25, 11, tzinfo=UTC).timestamp()) // 3600
    assert hold.by_hour == {h11 - 1: (20, 60.0), h11: (20, 30.0)}
