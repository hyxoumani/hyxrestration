#!/usr/bin/env bash
# One bounded iteration of autonomous development (headless Claude Code).
# systemd timer is the while-loop; flock prevents overlapping iterations
# (and defers to any interactive session that grabs the lock first).
#
# The bound is THIS script's, not the unit's. `TimeoutStartSec=3h` on
# hyxlab-autoloop.service is the backstop, and a run that reaches it is
# filed `result=timeout` -- a FAILURE in `collector.health`'s RECENT line.
# Measured 2026-10-14: the never-stop working mode keeps ONE claude
# process alive across passes (ScheduleWakeup), so both of that day's runs
# lived the full 3h and were SIGTERMed by systemd at an arbitrary point --
# 11:15Z with a status entry uncommitted, 17:15Z five minutes after a
# commit (mistakes #122). So the launcher owns a budget strictly inside the
# unit's, exports the deadline, and files the stop as the designed one.
# The pass reads AUTOLOOP_DEADLINE (epoch seconds) and does not arm a
# wakeup it cannot finish before it -- scripts/autoloop-prompt.md.
#
# The body is ONE function and the last line calls it, then exits. bash
# reads a script by byte offset AS it executes, so a pass that commits a
# new launcher while `claude -p` runs rewrites this file under the bash
# waiting on claude, and when claude returns bash resumes at the old
# offset in the new text. Measured 2026-10-14 21:45Z: the 20:15Z run
# shipped 76a860c (this file, longer) mid-run and its own launcher died
# `line 13: syntax error near unexpected token ')'`, exit 2, unit `failed`
# (mistakes #123; tests/test_autoloop_budget.py replays it). A function is
# parsed whole before any of it runs, and `exit` on the call's own line
# keeps bash from reading past it. An editor that renames a new file over
# the path leaves the old inode to the running copy; one that truncates in
# place does not -- the script must not depend on which one was used.
#
# A refused call is not a crash. When the account is over its Claude usage
# limit, `claude -p` prints one line (`You've hit your weekly limit · resets
# 1pm (America/Chicago)`) and exits 1 -- the same status as any failure --
# and the digest's RECENT line filed both 2026-10-24 runs as `exit-code/1`
# (08:28Z mid-pass after 13 min of work, 14:15Z at the first call), which
# reads as the launcher or the pass having broken. Nothing in this repo can
# fix a usage limit; it is a USER item with a reset time, and the timer is
# its retry. So the launcher keeps a copy of claude's output
# (`data/autoloop.last.out`, the whole run's text, overwritten each run),
# and on a non-zero exit whose output carries the limit sentinel it names
# the refusal and exits 75 (EX_TEMPFAIL) -- the status `collector.collect`
# and `collector.breadth` already use for "declined, try again later", and
# the one `collector.health` documents as a skip, not a crash. Any other
# non-zero exit still passes through unchanged.
#
# An expired credential is the same shape with a different owner. When the
# box's OAuth session has lapsed, `claude -p` prints `Failed to authenticate:
# OAuth session expired and could not be refreshed` and exits 1 at the first
# call; three consecutive runs (2026-11-04 14:15Z, 20:15Z, 2026-11-05 02:15Z)
# were filed `exit-code/1 x3` as a launcher crash while nothing in this repo
# had broken and nothing in it can log back in (mistakes #157). That is the
# working mode's "user-only credential -- stop and NAME it", so the launcher
# names it: the same sentinel grep against the kept output, exit 75, with
# the line that says whose item it is.
#
# The turn cap is the run's SECOND budget, and until 2026-12-03 only this
# file knew its number. `claude -p --max-turns N` ends the process after N
# assistant turns wherever it is -- between a tool call and its result --
# printing `Error: Reached max turns (N)` and exiting 1. Both 12-03 runs
# (02:15Z, 08:15Z) ended there: exactly 120 turns each, the last one an
# unanswered tool call, 99 and 71 minutes into a 170-minute budget, filed
# `exit-code/1` with the pass given no number to stop before (mistakes
# #269). The cap stays where it has been since 2026-07-12: it bounds what
# one run SPENDS on an account with a weekly limit (reached 2026-11-27),
# and raising it is the user's call, not a pass's. What changes is that it
# is no longer private: exported (`AUTOLOOP_MAX_TURNS`), countable by the
# pass from its own transcript (`scripts/autoloop_turns.py`), and a run
# that reaches it anyway is named as cut mid-work and keeps its exit 1 --
# that one IS a failure, and the next pass reads `git status` first.
set -euo pipefail

main() {
  ROOT="${AUTOLOOP_ROOT:-/home/devs/workspace/hyxrestration}"
  cd "$ROOT"
  exec 9>data/autoloop.lock
  flock -n 9 || { echo "[autoloop] another iteration or session holds the lock; skipping"; return 0; }
  # Fast-forward only, never a rebase. A rebase REWRITES every local commit
  # that is not on origin, and a plain one flattens merges: on 2026-11-25
  # 14:15:00Z this line replayed two unpushed merge commits that
  # scripts/promote.sh had already moved `stable` onto (promoted 11:05Z,
  # never pushed), so `stable` stopped being an ancestor of `main` and the
  # next promote's `merge --ff-only main` could only fail (mistakes #243).
  # `--rebase=merges` is not the fix either: it keeps the merges but still
  # rewrites promoted commits the moment origin has one of its own. A
  # history that cannot fast-forward is the pass's to read, so say so.
  git pull --ff-only --quiet origin main \
    || echo "[autoloop] origin/main did not fast-forward (diverged or unreachable); main left as it is -- the pass reconciles, the launcher never rewrites local commits"

  # The user manager's PATH is not a login shell's. After a reboot the
  # lingering manager starts with systemd's default PATH, and ~/.local/bin
  # arrives only when the first login session imports its environment: on
  # 2026-11-28 the box booted 18:58Z, the user logged in 20:54Z, and the
  # 20:15Z run between them died `timeout: failed to run command 'claude'`,
  # exit 127 (mistakes #254). So the launcher resolves the binary itself --
  # PATH first, then where the installer puts it -- and names what it could
  # not find rather than leaving the sentence to `timeout`.
  local claude_bin
  claude_bin=$(command -v claude || true)
  [ -n "$claude_bin" ] || claude_bin="${HOME}/.local/bin/claude"
  if [ ! -x "$claude_bin" ]; then
    echo "[autoloop] no claude executable: not on PATH (${PATH}) and not at ${claude_bin} -- exit 127"
    return 127
  fi

  # 170 min + 5 min TERM->KILL grace = 175 min < the unit's 3h
  # (tests/test_autoloop_budget.py pins the sum against the unit file).
  BUDGET_S="${AUTOLOOP_BUDGET_S:-10200}"
  GRACE_S="${AUTOLOOP_GRACE_S:-300}"
  AUTOLOOP_DEADLINE=$(( $(date +%s) + BUDGET_S ))
  export AUTOLOOP_DEADLINE
  # The second budget (see the header): a spend bound, exported so the pass
  # can plan against it -- `python scripts/autoloop_turns.py` reads what is left.
  AUTOLOOP_MAX_TURNS="${AUTOLOOP_MAX_TURNS:-120}"
  export AUTOLOOP_MAX_TURNS
  echo "[autoloop] budget ${BUDGET_S}s; deadline $(date -u -d "@${AUTOLOOP_DEADLINE}" +%H:%M:%SZ) (AUTOLOOP_DEADLINE=${AUTOLOOP_DEADLINE})"

  # The limit message is one line of claude's own output; `tee` keeps it
  # flowing to the journal while the file keeps it for the exit below.
  local capture="data/autoloop.last.out"
  : > "$capture"
  local rc=0
  timeout --signal=TERM --kill-after="$GRACE_S" "$BUDGET_S" \
    "$claude_bin" -p "$(cat scripts/autoloop-prompt.md)" \
    --dangerously-skip-permissions \
    --max-turns "$AUTOLOOP_MAX_TURNS" 2>&1 | tee "$capture" || rc=$?

  case "$rc" in
    0) return 0 ;;
    124) echo "[autoloop] budget ${BUDGET_S}s spent; bounded stop on SIGTERM (the timer is the next wakeup)"
         return 0 ;;
    137) echo "[autoloop] budget ${BUDGET_S}s spent and SIGTERM ignored for ${GRACE_S}s; SIGKILLed -- a finding, not a stop"
         return 137 ;;
  esac
  local limit_line
  if limit_line=$(grep -m1 -E "hit your (weekly|usage|session|daily|monthly) limit|usage limit" "$capture"); then
    echo "[autoloop] claude REFUSED (usage limit, a USER item; the timer is the retry): ${limit_line} -- exit 75 (EX_TEMPFAIL), not ${rc}"
    return 75
  fi
  local auth_line
  if auth_line=$(grep -m1 -E "Failed to authenticate|OAuth session expired|Not logged in|run /login" "$capture"); then
    echo "[autoloop] claude REFUSED (expired credential, a USER item: re-authenticate claude on this box -- no pass can; the timer is the retry): ${auth_line} -- exit 75 (EX_TEMPFAIL), not ${rc}"
    return 75
  fi
  local turns_line
  if turns_line=$(grep -m1 -E "Reached max turns" "$capture"); then
    echo "[autoloop] turn cap ${AUTOLOOP_MAX_TURNS} reached with $(( AUTOLOOP_DEADLINE - $(date +%s) ))s of the ${BUDGET_S}s budget left (${turns_line}): the pass was CUT mid-work at an arbitrary tool call -- the next pass reads git status before anything else; exit ${rc}, a failure, not a stop"
    return "$rc"
  fi
  # Any other non-zero exit: claude's last words, said by THIS process. `tee`
  # already sent them to the journal, but as the unit empties -- and a line
  # from a child that has exited carries no unit field, so no unit-scoped
  # read returns it (both 12-03 `Reached max turns` lines; mistakes #269).
  # The next sentence nobody has a sentinel for must not hide the same way.
  local last_line
  last_line=$(grep -v '^[[:space:]]*$' "$capture" | tail -n 1 | cut -c1-300 || true)
  echo "[autoloop] claude exited ${rc}; its last line: ${last_line:-<printed nothing>}"
  return "$rc"
}

main "$@"; exit "$?"
