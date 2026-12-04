#!/usr/bin/env bash
# Promote dev main -> stable deployment worktree and restart the daemons.
#
# The systemd units (collect/sweep/stream) run from
# /home/devs/workspace/hyxrestration-stable, a git worktree pinned to the
# `stable` branch, so working-tree churn in the dev checkout can never
# break running data capture. This script is the ONLY supported way to
# ship collection-side changes: it refuses to promote unless the full
# suite is green in the dev tree.
#
# A PROMOTE IS NOT ONE INDIVISIBLE ACT (EXP-961). Restarting a daemon costs
# whatever that daemon had accumulated. The rule: restart a daemon only when
# the promotion actually moves code that daemon RUNS. `--restart-all` forces
# the old behaviour.
#
# RE-COSTED 2026-08-23. The original rationale was that an unbroken
# `hyxlab-shadow` run is "the scarcest asset in the archive" because
# `shadow_settlements` was 0 rows. That premise is dead:
# `shadow_settlements` now holds 2,190 rows across 4 runs (509/112/1324/245),
# so settlements are no longer scarce and protecting the guard on those
# grounds would be paying a premium for something the archive already has.
# The guard still earns its place, for a DIFFERENT asset: contiguous
# DURATION. The diurnal analyses (`simulator/shadow_diurnal.py`) are judged
# on per-hour draw counts and pairwise day agreement, and read UNDERPOWERED
# below ~3 spanned days with 3 draws per hour — a restart resets that clock
# to zero no matter how many settlements are already banked. So the cost of
# a needless restart is measured in DAYS OF SPAN, not in settlement rows,
# and the 2026-08-23 promote that killed a 2d18h run lost exactly that and
# nothing else. Re-derive this cost again if the analyses change shape.
#
# RE-COSTED AGAIN 2026-09-18, taking that last sentence up: the cost was
# right and its THRESHOLD was a different quantity. "~3 spanned days" is
# `MIN_DAYS`, the PROFILE floor. The run is accumulated for its LEVEL
# SHAPE, which needs the `panel_days_needed` PANEL days the run itself
# publishes — 10 over a 24-hour clock, and panel days lag wall days by a
# non-constant 1.0–1.6. Measured over the 54-run ledger: NO run has ever
# reached 10, and the age-only guard waved through the 2026-09-07 promote
# that killed one at 8. The guard now asks the run for its own number
# (bound 14b in restart_decision.sh); the 3-day constant survives as the
# FLOOR, where bound 7 puts it.
set -euo pipefail

DEV=/home/devs/workspace/hyxrestration
STABLE=/home/devs/workspace/hyxrestration-stable

usage() {
    cat <<'EOF'
Usage: scripts/promote.sh [--restart-all] [--restart-young] [--defer=UNIT[,UNIT]] [--units-only]
                          [--fire-moved-timers]

Promote dev main -> the stable worktree: full dev-tree suite, fast-forward
stable, sync deps, install units, restart daemons whose code moved.

  --restart-all        restart every daemon even if its code did not move
  --restart-young      restart hyxlab-shadow even if its run still owes panel days
  --defer=UNIT[,UNIT]  promote, but leave the named daemon(s) on old code
  --units-only         re-install unit files and reload; no tests, no ff, no restart
  --fire-moved-timers  proceed although the reload will fire a moved Persistent timer
  -h, --help           print this and exit 0 without doing anything
EOF
}

FORCE_RESTART=0
RESTART_YOUNG=0
UNITS_ONLY=0
FIRE_MOVED=0
DEFER=""
# UNKNOWN FLAGS REFUSE, BEFORE ANYTHING RUNS (EXP-2305). This loop used to
# have no `*)` arm, so any word it did not know was silently dropped and the
# script went on to a FULL promote: on 2026-11-08 `promote.sh --help` ran the
# dev-tree suite and would have fast-forwarded stable and restarted daemons had
# a test not been red. Both arms exit here, ahead of the `cd`, the tests and
# every systemctl call; tests/test_promote_usage.py runs them in a sandbox.
for arg in "$@"; do
    case "$arg" in
        -h|--help) usage; exit 0 ;;
        --restart-all|--restart-young|--units-only|--fire-moved-timers|--defer=?*) ;;
        *) echo "promote.sh: unknown argument: $arg" >&2; usage >&2; exit 2 ;;
    esac
done
for arg in "$@"; do
    case "$arg" in
        --restart-all) FORCE_RESTART=1 ;;
        # --restart-young: restart hyxlab-shadow even though its live run
        # still owes its panel days (bounds 14/14b; see young_run_guard in
        # restart_decision.sh). Without it, such a run is DEFERRED
        # automatically, because 2026-09-02's measurement found all 15
        # day-starved runs were stopped, not starved, and 19 promotes did
        # the stopping — and 2026-09-18's found the guard's own threshold
        # was too low to catch two more of them.
        --restart-young) RESTART_YOUNG=1 ;;
        # --defer=UNIT[,UNIT]: promote everything but leave the named
        # daemon(s) running old code until their next natural break.
        # For when the guard is RIGHT that code the daemon runs moved,
        # but the daemon only reads through it and what it has
        # accumulated is worth more than the new code (2026-08-04: a
        # store-kernel speedup fired the shadow restart rule while
        # shadow was ~24h into the first run ever positioned to observe
        # a settlement — the third pass forced to decompose by hand, so
        # the exception is now stated to the script, not run around it).
        --defer=*) DEFER="${arg#--defer=}" ;;
        # --units-only: re-install the unit FILES and reload, nothing else.
        # The unit-drift check (collector.health, 2026-09-06) detects four ways
        # the manager's loaded units can disagree with this repo and repaired
        # none of them: the repair was `cp` + `daemon-reload` buried in the
        # happy path below, so fixing a hand-edited unit meant promoting CODE --
        # tests, a fast-forward of stable, and a daemon restart that costs days
        # of shadow span. This mode is that repair with nothing else attached.
        --units-only) UNITS_ONLY=1 ;;
        # --fire-moved-timers: the check below found a Persistent timer whose
        # moved OnCalendar the reload will fire at once, and the operator
        # wants that run. Without it such a promote refuses before it moves
        # anything (mistakes #276).
        --fire-moved-timers) FIRE_MOVED=1 ;;
    esac
done
# A --defer NAME THAT MATCHES NOTHING REFUSES, BEFORE ANYTHING RUNS (mistakes
# #180). The deferral below compares full unit names, so on 2026-11-11
# `--defer=hyxlab-stream,hyxlab-shadow` (no `.service`) matched neither: the
# promote ran clean and restarted the stream it had been told to leave alone,
# with no line saying the flag had done nothing. A bare name gains its suffix;
# a name with no unit file in the repo is a typo, and a typo exits 2 here.
if [[ "$DEFER" != "" ]]; then
    _norm=""
    IFS=, read -ra _defer_names <<< "$DEFER"
    for u in "${_defer_names[@]}"; do
        [[ "$u" == *.service ]] || u="$u.service"
        if [[ ! -f "$DEV/scripts/systemd/$u" ]]; then
            echo "promote.sh: --defer names no unit in scripts/systemd/: $u" >&2
            exit 2
        fi
        _norm="${_norm:+$_norm,}$u"
    done
    DEFER="$_norm"
fi

# A MOVED PERSISTENT TIMER IS CHECKED BEFORE ANYTHING MOVES (mistakes #276).
# `install_units` reloads the manager, and a reload fires a Persistent timer
# whose new OnCalendar has an elapse between its LAST TRIGGER and now -- the
# 12h sweep or QA, against the live archives, at promote time. The rule that
# guarded this was prose in two places and half wrong (it reasoned about
# "today"; systemd has no today). scripts/timer_move_check.py does systemd's
# own arithmetic (`systemd-analyze calendar --base-time=<last trigger>`) on
# every timer whose OnCalendar differs from the installed copy and exits 3
# when one would fire; any other non-zero exit is the check itself failing,
# which refuses too -- a guard that cannot run has not passed.
check_moved_timers() {
    echo "== moved Persistent timers: would the reload fire one? =="
    local rc=0
    .venv/bin/python scripts/timer_move_check.py || rc=$?
    if ((rc == 0)); then return 0; fi
    if ((FIRE_MOVED)); then
        echo "   --fire-moved-timers: proceeding; any service named above runs at the reload"
        return 0
    fi
    echo "promote.sh: refusing (timer check exit $rc) -- nothing has been moved" >&2
    exit "$rc"
}

install_units() {
    echo "== install systemd units (repo scripts/systemd/ is canonical) =="
    cp "$DEV"/scripts/systemd/hyxlab-* ~/.config/systemd/user/
    systemctl --user daemon-reload
    # A NEW timer ships installed and INERT without this, and nothing catches
    # it: `enable` is what writes the timers.target.wants symlink, and the
    # unit-drift check compares unit TEXT, so it read 23/23 green on a box
    # where the unit just installed would never fire. Measured 2026-09-10 --
    # `hyxlab-divergence.timer` promoted clean, `is-enabled` said `disabled`,
    # and it had to be enabled by hand.
    #
    # WHICH UNITS, AND WHY THE FILE DECIDES (2026-09-11). This said "timers
    # only", on the reasoning that a timer-triggered .service must not be
    # enabled -- it would then also start at boot, outside its schedule. True,
    # but it is a proxy: `enable` does one thing, create the symlinks a unit's
    # `[Install]` section names, so a unit with no `[Install]` cannot be enabled
    # at all (systemd calls it `static`) and a timer-backed .service here has
    # none. Selecting on `[Install]` therefore excludes exactly the same nine
    # services -- measured over all 23 vendored files -- and additionally covers
    # the three DAEMONS (stream/shadow/simui), which do have one and which the
    # timer glob silently omitted. Same rule as `health._wants_enabling`, so the
    # INERT verdict this repairs and the repair itself cannot disagree.
    #
    # `--now` for timers only. Enabling a daemon writes its boot symlink, which
    # is the state being repaired; STARTING one the operator stopped is a side
    # effect a unit-file repair has no business having, and these daemons own
    # DuckDB files under a lock (see .claude/rules/ops.md). The restart stage
    # below is where a daemon is deliberately brought up.
    #
    # `enable` is idempotent: on an already-enabled, already-active unit both
    # halves are no-ops. What is NOT a no-op is the `daemon-reload` above on
    # a `Persistent=true` timer whose OnCalendar MOVED: systemd re-derives the
    # schedule, and if the new elapse for today lies between the timer's
    # stamp (its last trigger) and now, Persistent counts it as missed and
    # fires the service AT PROMOTE TIME. Measured 2026-10-17 08:27:58Z:
    # tradepass moved 06:35 -> 06:37Z after its 06:35Z run, stamp 06:35Z <
    # 06:37Z < now, one extra (empty, 0.6s) run. Harmless for an idempotent
    # retro-pass; for the 12h sweep or QA it would be a surprise run against
    # the live archives. The test is the timer's LAST TRIGGER, not today:
    # the reload fires whenever the new time's first occurrence after the
    # last trigger is already past. Measured 2026-12-04 on a throwaway timer
    # (mistakes #276): last trigger yesterday, new time LATER than the old
    # one and still ahead today -> fired at reload (yesterday's new time was
    # missed). So a move later in the day is safe only after today's old
    # time has fired and before the new one; a move earlier, only before the
    # new time on the day after the last trigger. With no safe window: stop
    # the timer and `touch` its stamp
    # (~/.local/share/systemd/timers/stamp-<unit>) BEFORE this script; the
    # reload and the timers' enable below then start it from that stamp
    # (measured: no fire; without the touch it fires).
    echo "== enable the repo's installable units (idempotent; a new one is inert until enabled) =="
    local timers=() svcs=()
    for f in "$DEV"/scripts/systemd/hyxlab-*; do
        grep -qxF '[Install]' "$f" || continue
        case "$f" in
            *.timer) timers+=("$(basename "$f")") ;;
            *) svcs+=("$(basename "$f")") ;;
        esac
    done
    systemctl --user enable --now "${timers[@]}"
    if ((${#svcs[@]})); then systemctl --user enable "${svcs[@]}"; fi
}

cd "$DEV"

if ((UNITS_ONLY)); then
    # The gate here is deliberately NOT the full suite. What this mode installs
    # is unit FILES, and the two suites that read unit files are the ones that
    # gate them; the full suite is the gate on CODE, which this mode does not
    # move. And it deliberately EXCLUDES tests/test_unit_drift.py, whose live
    # arm asserts the installed units already match the repo: a repair that
    # gates on the check it exists to satisfy can only ever run on a box that
    # does not need it.
    echo "== unit-file gates (dev tree) =="
    .venv/bin/python -m pytest tests/test_systemd_units.py tests/test_systemd_verify.py -q
    check_moved_timers
    install_units
    # A `cp` that exits 0 is not evidence the box is fixed. Two of the four
    # drift states -- SHADOWED (the winning copy is in a directory this script
    # does not own) and DROP-IN (an override that survives every fragment
    # rewrite) -- are untouched by the copy above, so a mode that stopped here
    # would report success on a box still running units nothing has read.
    # It asks the judge again instead, and reports what SURVIVED the repair.
    echo "== verify: does the manager now hold what the repo contains? =="
    rc=0
    .venv/bin/python -m collector.health --drift-only || rc=$?
    case "$rc" in
        0) echo "   units-only: clean — the manager holds this repo's units" ;;
        2) echo "   units-only: FAILED — the states above CANNOT be cleared by a"
           echo "               re-install (a shadowing copy lives outside"
           echo "               ~/.config/systemd/user; a drop-in overrides the"
           echo "               fragment without touching it). Operator decision:"
           echo "               deleting a file this repo did not install."
           echo "               Procedure: docs/wiki/unit-drift-runbook.md" ;;
        *) echo "   units-only: FAILED — repairable drift SURVIVED its own repair;"
           echo "               the cp, the daemon-reload or the enable did not take." ;;
    esac
    exit "$rc"
fi

echo "== tests (dev tree) =="
.venv/bin/python -m pytest tests/ -q

check_moved_timers

echo "== what this promotion moves =="
# Computed BEFORE the fast-forward, while stable still points at the
# currently-deployed commit.
CHANGED=$(git -C "$STABLE" diff --name-only HEAD main || true)
printf '%s\n' "${CHANGED:-(nothing)}" | sed 's/^/   /'

# Each daemon's ExecStart module, plus everything it imports.
# hyxlab-stream: collector.streamd | hyxlab-shadow: simulator.shadow
# hyxlab-simui is the third Type=simple unit and is deliberately NOT in
# the restart list: it holds a live paper-trading session that a restart
# would drop (tests/test_systemd_units.py pins that exclusion). But it is
# also `Restart=always` running from stable, which makes it the one
# daemon with NO path to new code at all — it ran whatever it started
# with from its install (2026-08-20) through every promotion, silently,
# because "not restarted" was implemented as "not mentioned". It is now
# mentioned: the operator is told its code moved and restarts it when the
# UI is idle. Its closure root is `simulator.simui.__main__`, not
# `simulator.simui` — `python -m PKG` executes the package's __main__,
# and rooting at a docstring-only __init__.py is a rule that always
# answers no.
# needs_restart (scripts/restart_decision.sh, EXP-1276) intersects CHANGED
# with the daemon's static import closure via scripts/daemon_imports.py —
# the old directory regexes survive only as the fallback if the tool errors.
# (Three promotions on 2026-08-12 hit the regexes' coarseness: sweep-only /
# venue-only changes demanded hand-verified --defer=hyxlab-stream.service.)
source "$DEV/scripts/restart_decision.sh"

echo "== fast-forward stable -> main =="
git -C "$STABLE" merge --ff-only main

echo "== sync stable venv deps =="
"$STABLE/.venv/bin/pip" install -q -r "$DEV/scripts/requirements-stable.txt"

echo "== smoke-import in stable venv =="
# pandas: imported by DuckDB's binding, never by us -- absent, every bound
# value costs two failed imports (mistakes #212).
(cd "$STABLE" && .venv/bin/python -c "import pandas, collector.streamd, collector.collect, collector.sweep, simulator.shadow, simulator.simui.server")

install_units

# The full path installed unit files and never looked back -- the same defect
# `--units-only` was built to answer on 2026-09-07, left in place on the one
# mode that moves units as a SIDE EFFECT of moving code. It is asked here, and
# BEFORE the restarts: a daemon restarted onto new code while its unit did not
# take is the expensive way to learn that the `cp` or the reload failed
# (EXP-961 prices a needless restart in days of shadow span).
echo "== verify: does the manager now hold what was just promoted? =="
if ! .venv/bin/python -m collector.health --drift-only; then
    echo "   ABORT — the units above are NOT what this promotion installed."
    echo "           \`stable\` is already fast-forwarded and the code is in place;"
    echo "           NO daemon was restarted, so they still run the old code."
    echo "           Fix the units (promote.sh --units-only, or the operator case"
    echo "           it prints) and re-run this script."
    exit 1
fi

echo "== restart daemons whose code moved (timers pick up new code on next run) =="
RESTART=()
needs_restart collector.streamd '^(collector|hyxlab)/' && RESTART+=(hyxlab-stream.service)
needs_restart simulator.shadow '^(simulator|strategies|hyxlab)/' && RESTART+=(hyxlab-shadow.service)
if needs_restart simulator.simui.__main__ '^(simulator|strategies|hyxlab)/'; then
    echo "   NOTICE: hyxlab-simui.service executes changed code and is NOT auto-restarted"
    echo "           (it holds a live paper session). Restart it when the UI is idle:"
    echo "           systemctl --user restart hyxlab-simui.service"
fi
# Bounds 14/14b: the closure guard asks "did the code move"; this asks
# "what is the run you are about to kill still owing". A shadow run below
# the age FLOOR or short of its own PANEL requirement is deferred unless
# the operator says otherwise, and the deferral is printed with the
# number that decided it, so it is recorded the same way an explicit
# --defer is.
if [[ " ${RESTART[*]} " == *" hyxlab-shadow.service "* ]] \
   && young_run_guard hyxlab-shadow.service "$(unit_age_s hyxlab-shadow.service)"; then
    DEFER="${DEFER:+$DEFER,}hyxlab-shadow.service"
fi
if [[ -n "$DEFER" ]]; then
    KEPT=()
    for u in "${RESTART[@]}"; do
        if [[ ",$DEFER," == *",$u,"* ]]; then
            echo "   DEFERRED: $u — its code moved but its restart is deferred;"
            echo "             it runs OLD code until its next restart. Record this."
            deferred_consumer_hazard "$u" "$DEFER" "${RESTART[@]}" || true
        else
            KEPT+=("$u")
        fi
    done
    RESTART=()
    ((${#KEPT[@]})) && RESTART=("${KEPT[@]}")
fi
if ((${#RESTART[@]})); then
    echo "   restarting: ${RESTART[*]}"
    systemctl --user restart "${RESTART[@]}"
    sleep 3
    systemctl --user is-active "${RESTART[@]}"
else
    echo "   none — no daemon's code moved (use --restart-all to force)"
fi
for u in hyxlab-stream.service hyxlab-shadow.service hyxlab-simui.service; do
    printf '   %-24s %s  since %s\n' "$u" \
        "$(systemctl --user is-active "$u")" \
        "$(systemctl --user show "$u" -p ActiveEnterTimestamp --value)"
done

echo "== promoted: $(git -C "$STABLE" log --oneline -1) =="
