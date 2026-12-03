"""The autoloop launcher owns its budget; the unit's TimeoutStartSec is a backstop.

Measured 2026-10-14: `scripts/autoloop.sh` ran `claude -p` with no bound of
its own, the never-stop working mode kept that one process alive across
passes, and both runs that day reached the unit's `TimeoutStartSec=3h` --
`Failed with result 'timeout'`, SIGTERM at an arbitrary point in a pass
(mistakes #122). The launcher now runs claude under `timeout` strictly
inside the unit's budget, exports `AUTOLOOP_DEADLINE` so the pass can stop
before it, and files a TERM-honoured stop as exit 0.

These tests run the real script against a fake `claude` on PATH, in a
throwaway root, so the mechanism is exercised rather than scraped. The one
scraped fact is the pair of default constants, pinned against the unit
file -- the precondition lives there (`test_unit_memory_caps` precedent).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "autoloop.sh"
PROMPT = REPO / "scripts" / "autoloop-prompt.md"
UNIT = REPO / "scripts" / "systemd" / "hyxlab-autoloop.service"

FAKE_CLAUDE = """#!/usr/bin/env bash
# Records what the launcher handed it, then behaves as FAKE_MODE says.
args="$*"; printf 'deadline=%s\\nmaxturns=%s\\nargs=%s\\n' "${AUTOLOOP_DEADLINE:-UNSET}" "${AUTOLOOP_MAX_TURNS:-UNSET}" "${args//$'\\n'/ }" > "$FAKE_OUT"
case "${FAKE_MODE:-hang}" in
  hang) exec sleep 60 ;;
  exit) exit "${FAKE_RC:-0}" ;;
  limit) echo "You've hit your weekly limit · resets 1pm (America/Chicago)"; exit 1 ;;
  auth) echo "Failed to authenticate: OAuth session expired and could not be refreshed"; exit 1 ;;
  maxturns) echo "Error: Reached max turns (${AUTOLOOP_MAX_TURNS})"; exit 1 ;;
  words) printf 'working on it\\nAPI Error: 529 overloaded_error\\n\\n   \\n'; exit 1 ;;
  rewrite) cat "$FAKE_REWRITE" > "$FAKE_SCRIPT"; exit 0 ;;
esac
"""


def _systemd_seconds(spec: str) -> int:
    """`3h`, `90min`, `45s`, `30` -> seconds. Only the units the unit uses."""
    total = 0
    for num, unit in re.findall(r"(\d+)\s*(h|min|m|s|)", spec.strip()):
        total += int(num) * {"h": 3600, "min": 60, "m": 60, "s": 1, "": 1}[unit]
    return total


def _unit_timeout_start_s() -> int:
    text = UNIT.read_text()
    m = re.search(r"^TimeoutStartSec=(.+)$", text, re.M)
    assert m, "the unit must pin TimeoutStartSec -- it is the backstop this test measures against"
    return _systemd_seconds(m.group(1))


def _script_defaults() -> tuple[int, int]:
    text = SCRIPT.read_text()
    budget = re.search(r"AUTOLOOP_BUDGET_S:-(\d+)", text)
    grace = re.search(r"AUTOLOOP_GRACE_S:-(\d+)", text)
    assert budget and grace, "the launcher must default both AUTOLOOP_BUDGET_S and AUTOLOOP_GRACE_S"
    return int(budget.group(1)), int(grace.group(1))


def _script_max_turns() -> int:
    m = re.search(r"AUTOLOOP_MAX_TURNS:-(\d+)", SCRIPT.read_text())
    assert m, "the launcher must default AUTOLOOP_MAX_TURNS"
    return int(m.group(1))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A throwaway AUTOLOOP_ROOT with the prompt, a data/ dir and a fake claude."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "data").mkdir()
    shutil.copy(PROMPT, tmp_path / "scripts" / "autoloop-prompt.md")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return tmp_path


def _run(
    root: Path, env_extra: dict[str, str], script: Path = SCRIPT
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PATH"] = f"{root / 'bin'}:{env['PATH']}"
    env["AUTOLOOP_ROOT"] = str(root)
    env["FAKE_OUT"] = str(root / "fake.out")
    env.update(env_extra)
    return subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=60)


def _fake_out(root: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (root / "fake.out").read_text().splitlines())


def test_budget_spent_is_a_designed_stop(root: Path) -> None:
    """A claude that outlives the budget is SIGTERMed, and the launcher
    exits 0 with the stop named -- so the unit lands `inactive`, not
    `failed/timeout`, and the digest's RECENT line does not file it."""
    t0 = int(time.time())
    proc = _run(root, {"AUTOLOOP_BUDGET_S": "1", "AUTOLOOP_GRACE_S": "2", "FAKE_MODE": "hang"})
    assert proc.returncode == 0, proc.stderr
    assert "budget 1s spent; bounded stop on SIGTERM" in proc.stdout
    out = _fake_out(root)
    deadline = int(out["deadline"])
    assert t0 + 1 <= deadline <= t0 + 3, (
        "AUTOLOOP_DEADLINE must be start + budget, exported to the child"
    )
    cap = _script_max_turns()
    assert f"--max-turns {cap}" in out["args"], "the cap handed to claude is the script's default"
    assert out["maxturns"] == str(cap), "AUTOLOOP_MAX_TURNS must be exported to the child"


def test_child_exit_code_passes_through(root: Path) -> None:
    """A claude that finishes inside the budget reports ITS exit code; the
    budget wrapper adds nothing on the normal path."""
    ok = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "0"})
    assert ok.returncode == 0, ok.stderr
    assert "bounded stop" not in ok.stdout
    bad = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "3"})
    assert bad.returncode == 3, bad.stderr


BARE_PATH = "/usr/local/bin:/usr/bin:/bin"


def _run_bare(root: Path, home: Path) -> subprocess.CompletedProcess:
    """The launcher as the lingering user manager starts it before any login:
    systemd's default PATH, no ~/.local/bin on it."""
    env = {
        "PATH": BARE_PATH,
        "HOME": str(home),
        "AUTOLOOP_ROOT": str(root),
        "FAKE_OUT": str(root / "fake.out"),
        "FAKE_MODE": "exit",
        "FAKE_RC": "0",
    }
    assert shutil.which("claude", path=BARE_PATH) is None, "vacuous: claude is on the bare PATH"
    return subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)


def test_launcher_finds_claude_when_the_manager_path_lacks_local_bin(root: Path) -> None:
    """Measured 2026-11-28: boot 18:58Z, first login 20:54Z, and the 20:15Z run
    between them exited 127 on `timeout: failed to run command 'claude'` --
    the user manager's PATH gains ~/.local/bin only when a login session
    imports it (mistakes #254). The launcher falls back to the installer's
    location."""
    home = root / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    shutil.copy(root / "bin" / "claude", home / ".local" / "bin" / "claude")
    proc = _run_bare(root, home)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert _fake_out(root)["deadline"].isdigit(), "the fallback binary must be the one that ran"


def test_launcher_names_a_missing_claude_itself(root: Path) -> None:
    home = root / "home"
    home.mkdir()
    proc = _run_bare(root, home)
    assert proc.returncode == 127, (proc.stdout, proc.stderr)
    assert "[autoloop] no claude executable" in proc.stdout
    assert str(home / ".local" / "bin" / "claude") in proc.stdout
    assert not (root / "fake.out").exists()


def test_usage_limit_refusal_is_filed_as_a_skip_not_a_crash(root: Path) -> None:
    """Over the account's usage limit, `claude -p` prints one line and exits 1
    -- the status of any crash. Both 2026-10-24 runs reached the digest's
    RECENT line as `exit-code/1`. The launcher recognises the sentinel in the
    output it kept and exits 75 (EX_TEMPFAIL, the repo's "declined, retry
    later" status) with the refusal named; a 1 WITHOUT the sentinel is still
    a 1, because that one IS a crash."""
    proc = _run(root, {"FAKE_MODE": "limit"})
    assert proc.returncode == 75, (proc.stdout, proc.stderr)
    assert "claude REFUSED (usage limit" in proc.stdout
    assert "hit your weekly limit" in proc.stdout, "the refusal line itself must reach the journal"
    assert "exit 75 (EX_TEMPFAIL), not 1" in proc.stdout
    kept = (root / "data" / "autoloop.last.out").read_text()
    assert "hit your weekly limit" in kept, "the run's output is kept on disk for the next pass"
    plain = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "1"})
    assert plain.returncode == 1, plain.stderr
    assert "REFUSED" not in plain.stdout


def test_expired_credential_refusal_is_filed_as_a_user_item_not_a_crash(root: Path) -> None:
    """With the box's OAuth session lapsed, `claude -p` prints one line and
    exits 1 at the first call; 2026-11-04 14:15Z, 20:15Z and 11-05 02:15Z all
    reached the digest as `exit-code/1 x3` -- a launcher crash, to the reader
    -- while the only fix was a login nobody in this repo can do (mistakes
    #157). The launcher names the owner and exits 75, exactly as it does for
    the usage limit; the kept output carries the venue's own line."""
    proc = _run(root, {"FAKE_MODE": "auth"})
    assert proc.returncode == 75, (proc.stdout, proc.stderr)
    assert "claude REFUSED (expired credential, a USER item" in proc.stdout
    assert "OAuth session expired" in proc.stdout, "the refusal line itself must reach the journal"
    assert "exit 75 (EX_TEMPFAIL), not 1" in proc.stdout
    kept = (root / "data" / "autoloop.last.out").read_text()
    assert "Failed to authenticate" in kept


def test_turn_cap_reached_is_named_as_a_pass_cut_mid_work(root: Path) -> None:
    """`claude -p --max-turns N` ends the process after N assistant turns
    wherever it is, prints `Error: Reached max turns (N)` and exits 1
    (measured 2026-12-03 with N=1 from a scratch directory). Both 12-03 runs
    ended that way at N=120 with a tool call unanswered and over an hour of
    budget left, and the digest's RECENT line carried only the launcher's
    opening `budget ... deadline` line (mistakes #269). The exit stays 1 --
    work WAS cut -- but the launcher says what cut it and what it leaves."""
    proc = _run(root, {"FAKE_MODE": "maxturns", "AUTOLOOP_MAX_TURNS": "7"})
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    last = proc.stdout.strip().splitlines()[-1]
    assert last.startswith("[autoloop] turn cap 7 reached with "), last
    assert "Reached max turns (7)" in last, "claude's own line must reach the journal"
    assert "CUT mid-work" in last and "git status" in last
    assert "--max-turns 7" in _fake_out(root)["args"], "the env override reaches claude"
    plain = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "1"})
    assert "turn cap" not in plain.stdout, "a 1 without the sentinel is not blamed on the cap"


TURNS = REPO / "scripts" / "autoloop_turns.py"


def _transcript(directory: Path, name: str, rows: list[dict]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + '{"type": "assist')
    return path


def _assistant(msg_id: str, **extra: object) -> dict:
    return {"type": "assistant", "message": {"id": msg_id, "content": []}, **extra}


def test_an_unnamed_failure_has_its_last_words_quoted_by_the_launcher(root: Path) -> None:
    """A non-zero exit with no sentinel still passes through unchanged -- but
    the launcher's own process says what claude said last. `tee` writes the
    same line to the journal as the unit empties, where it arrives with no
    unit field: both 2026-12-03 `Error: Reached max turns (120)` lines were
    invisible to `journalctl --user-unit` and to the digest (mistakes #269)."""
    proc = _run(root, {"FAKE_MODE": "words"})
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert proc.stdout.strip().splitlines()[-1] == (
        "[autoloop] claude exited 1; its last line: API Error: 529 overloaded_error"
    ), proc.stdout
    silent = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "3"})
    assert silent.returncode == 3
    assert silent.stdout.strip().splitlines()[-1] == (
        "[autoloop] claude exited 3; its last line: <printed nothing>"
    ), silent.stdout
    # The named exits keep their own last line; a clean exit prints neither.
    for mode in ("limit", "auth", "maxturns"):
        assert "its last line:" not in _run(root, {"FAKE_MODE": mode}).stdout, mode
    assert "its last line:" not in _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "0"}).stdout


def test_a_pass_can_count_the_turns_it_has_spent(tmp_path: Path) -> None:
    """The cap is a budget only if the pass can read what is left of it. The
    reading comes from the run's own transcript: distinct assistant message
    ids -- one message is written as several entries (thinking, then each tool
    call) and is ONE turn; a sub-agent's messages are not the run's; the last
    line may be half-written. Both cut 12-03 transcripts read exactly 120 on
    this count against `--max-turns 120`."""
    home = tmp_path / "home"
    root = tmp_path / "proj"
    root.mkdir()
    directory = home / ".claude" / "projects" / str(root.resolve()).replace("/", "-")
    old = _transcript(directory, "old.jsonl", [_assistant(f"o{i}") for i in range(50)])
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    rows = [
        {"type": "user", "message": {"content": "go"}},
        _assistant("m1"),
        _assistant("m1"),
        _assistant("m2"),
        _assistant("side", isSidechain=True),
        _assistant("m3"),
    ]
    _transcript(directory, "new.jsonl", rows)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "AUTOLOOP_ROOT": str(root)}
    run = [shutil.which("python3") or "python3", str(TURNS)]
    capped = subprocess.run(
        run, env={**env, "AUTOLOOP_MAX_TURNS": "20"}, capture_output=True, text=True
    )
    assert capped.returncode == 0, capped.stderr
    assert capped.stdout.startswith("turns: 3 used of 20 (17 left) -- session new"), capped.stdout
    assert "UNDER 15" not in capped.stdout
    tight = subprocess.run(
        run, env={**env, "AUTOLOOP_MAX_TURNS": "10"}, capture_output=True, text=True
    )
    assert "turns: 3 used of 10 (7 left) -- UNDER 15: commit" in tight.stdout, tight.stdout
    bare = subprocess.run(run, env=env, capture_output=True, text=True)
    assert "turns: 3 used, cap UNKNOWN" in bare.stdout, "an unset cap is said, never read as no cap"
    empty = subprocess.run(
        run, env={**env, "AUTOLOOP_ROOT": str(tmp_path)}, capture_output=True, text=True
    )
    assert empty.returncode == 1 and "turns: UNREAD" in empty.stdout


def test_prompt_names_the_turn_cap() -> None:
    """The pass is told the second budget exists and how to read it."""
    text = PROMPT.read_text()
    assert "AUTOLOOP_MAX_TURNS" in text
    assert "scripts/autoloop_turns.py" in text


def test_lock_holder_skips(root: Path) -> None:
    """The flock guard is unchanged: a held lock skips with exit 0 and never
    reaches claude."""
    lock = root / "data" / "autoloop.lock"
    with open(lock, "w") as fh:
        import fcntl

        fcntl.flock(fh, fcntl.LOCK_EX)
        proc = _run(root, {"FAKE_MODE": "exit"})
    assert proc.returncode == 0
    assert "holds the lock; skipping" in proc.stdout
    assert not (root / "fake.out").exists()


def test_budget_plus_grace_sits_inside_the_unit_backstop() -> None:
    """The designed stop must land BEFORE the unit's TimeoutStartSec, kill
    grace included, or the backstop fires first and the run is a failure
    again. Read from the unit file, where the precondition lives."""
    budget, grace = _script_defaults()
    backstop = _unit_timeout_start_s()
    assert backstop > 0
    assert budget + grace < backstop, (
        f"budget {budget}s + grace {grace}s = {budget + grace}s must be < TimeoutStartSec {backstop}s"
    )
    # And not so far inside that the timer's 6h cadence idles: the budget is
    # most of the backstop, not a token fraction of it.
    assert budget >= backstop * 0.8


def test_prompt_names_the_deadline() -> None:
    """The variable the launcher exports is the one the pass is told to read."""
    text = PROMPT.read_text()
    assert "AUTOLOOP_DEADLINE" in text
    assert "date +%s" in text


def test_in_place_rewrite_during_the_run_does_not_break_the_launcher(root: Path) -> None:
    """bash reads a script by byte offset AS it executes. A pass that commits
    a new launcher while `claude -p` runs rewrites the file under the bash
    that is waiting on claude; when claude returns, bash resumes at the old
    offset in the NEW text. Measured 2026-10-14 21:45Z: the 20:15Z run
    shipped 76a860c (this script, longer) and its own launcher died
    `line 13: syntax error near unexpected token ')'`, exit 2, unit
    `failed` (mistakes #123). The fake claude here replays that: it
    overwrites the running copy IN PLACE (same inode, so no rename saves
    it) with a valid launcher that has a long comment block prepended, the
    shape of the real commit, and exits 0. The launcher must still take
    its normal path and exit 0."""
    copy = root / "scripts" / "autoloop.sh"
    shutil.copy(SCRIPT, copy)
    copy.chmod(copy.stat().st_mode | stat.S_IXUSR)
    # ONE comment line, longer than the launcher: wherever bash resumes
    # inside it, the remainder is `)))...` with no `#` before it. Sixty
    # short lines looked the same and were not -- an unwrapped launcher
    # passed when its offset landed exactly on a line's `#` (1 in 71).
    body = SCRIPT.read_text().split("\n", 1)[1]
    # Derived, not a constant: the launcher outgrew a fixed 8000 on 2026-12-03.
    pad = len(SCRIPT.read_bytes()) + 2000
    prepended = "#!/usr/bin/env bash\n# " + ")" * pad + "\n" + body
    rewrite = root / "rewrite.sh"
    rewrite.write_text(prepended)
    rewrite.chmod(rewrite.stat().st_mode | stat.S_IXUSR)
    # The rewrite is itself a correct launcher: a FRESH run of it is fine.
    fresh = _run(root, {"FAKE_MODE": "exit", "FAKE_RC": "0"}, script=rewrite)
    assert fresh.returncode == 0, fresh.stderr
    proc = _run(
        root,
        {"FAKE_MODE": "rewrite", "FAKE_REWRITE": str(rewrite), "FAKE_SCRIPT": str(copy)},
        script=copy,
    )
    assert copy.read_text() == prepended, "the fake must have rewritten the running copy"
    assert proc.returncode == 0, f"rc={proc.returncode}\nstderr={proc.stderr}"
    assert "syntax error" not in proc.stderr


UNITS_DIR = REPO / "scripts" / "systemd"
LONG_RUN_S = 3600
PARSED_WHOLE_LAST_LINE = 'main "$@"; exit "$?"'


def _long_running_shell_launchers() -> list[tuple[str, Path]]:
    """(unit name, repo path) for every ExecStart that is a shell script on a
    unit that lives an hour or more: `Type=simple` daemons, or oneshots whose
    `TimeoutStartSec` is at least LONG_RUN_S. Paths are mapped from whichever
    worktree the unit names back into this repo."""
    found = []
    for unit in sorted(UNITS_DIR.glob("*.service")):
        text = unit.read_text()
        simple = re.search(r"^Type=simple$", text, re.M) is not None
        m = re.search(r"^TimeoutStartSec=(.+)$", text, re.M)
        long_oneshot = m is not None and _systemd_seconds(m.group(1)) >= LONG_RUN_S
        if not (simple or long_oneshot):
            continue
        for exe in re.findall(r"^ExecStart=(\S+)", text, re.M):
            if exe.endswith(".sh"):
                rel = exe.split("/scripts/", 1)[1]
                found.append((unit.name, REPO / "scripts" / rel))
    return found


def test_long_running_shell_launchers_are_parsed_whole() -> None:
    """bash reads a script by offset as it runs (mistakes #123), so a shell
    script that a unit keeps alive for hours must be one function called on
    its last line with `exit` on that line -- parsed whole before anything
    runs, and never read past. Enumerated from the unit files, so the next
    hour-long launcher is bound the day it is wired, not the day it dies."""
    launchers = _long_running_shell_launchers()
    assert ("hyxlab-autoloop.service", SCRIPT) in launchers, (
        "vacuity guard: the autoloop launcher is the measured case and must be found"
    )
    for unit, path in launchers:
        lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
        assert lines[-1] == PARSED_WHOLE_LAST_LINE, (
            f"{unit} runs {path.relative_to(REPO)} for >= {LONG_RUN_S}s; its last "
            f"line must be {PARSED_WHOLE_LAST_LINE!r}, got {lines[-1]!r}"
        )
        assert re.search(r"^main\(\) \{$", path.read_text(), re.M), f"{path}: no main() body"


def _git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _root_with_unpushed_merge(root: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    """Give the throwaway root an origin and a local merge commit that is not
    on it -- main as it stood on 2026-11-25 between the promote and the pull."""
    origin = tmp_path_factory.mktemp("origin")
    _git(origin, "init", "-q", "--bare")
    _git(root, "checkout", "-q", "-b", "main")
    _git(root, "commit", "-q", "--allow-empty", "-m", "base")
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "-q", "origin", "main")
    _git(root, "checkout", "-q", "-b", "feature")
    _git(root, "commit", "-q", "--allow-empty", "-m", "feature work")
    _git(root, "checkout", "-q", "main")
    _git(root, "commit", "-q", "--allow-empty", "-m", "main work")
    _git(root, "merge", "-q", "--no-ff", "feature", "-m", "merge feature")
    return _git(root, "rev-parse", "HEAD")


def test_launcher_never_rewrites_unpushed_local_commits(
    root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The launcher's pull must leave a local merge that origin lacks exactly
    as it is: promote.sh may already have moved `stable` onto it, and a
    rewritten main can no longer be fast-forwarded to (mistakes #243)."""
    head = _root_with_unpushed_merge(root, tmp_path_factory)
    proc = _run(root, {"FAKE_MODE": "exit"})
    assert proc.returncode == 0, proc.stderr
    assert _git(root, "rev-parse", "HEAD") == head, (
        "the launcher rewrote local history; `stable` is no longer an ancestor of main"
    )


def test_launcher_names_a_history_it_could_not_fast_forward(
    root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Origin gaining a commit of its own beside the local merge is diverged:
    the launcher leaves main alone and says so, and the pass still runs."""
    head = _root_with_unpushed_merge(root, tmp_path_factory)
    other = tmp_path_factory.mktemp("other")
    _git(other, "clone", "-q", _git(root, "remote", "get-url", "origin"), ".")
    _git(other, "checkout", "-q", "main")
    _git(other, "commit", "-q", "--allow-empty", "-m", "remote work")
    _git(other, "push", "-q", "origin", "main")
    proc = _run(root, {"FAKE_MODE": "exit"})
    assert proc.returncode == 0, proc.stderr
    assert _git(root, "rev-parse", "HEAD") == head
    assert "did not fast-forward" in proc.stdout
    assert (root / "fake.out").exists(), "the pass must still run on a diverged main"
