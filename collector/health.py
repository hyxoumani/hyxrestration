"""What the checkers already decided, read back for the one channel that leaves this box.

    python -m collector.health

Why this exists (2026-09-06). Five status passes in a row built a checker
and then discovered its verdict was read by nothing: qa's `sys.exit(1)`
set a `failed` state nothing queried, its `NOT a full pass` line exits 0,
the shell gate and the unit gate are consumed by a test run. The
`qa_prior_run` pass closed the smallest version of that loop by making the
NEXT qa run the reader, and immediately opened the honest successor -- the
new line is read by nothing either. Three passes carried the question
forward unanswered: **does any signal LEAVE this box?**

Measured 2026-09-06, and the answer has two halves.

**NOTHING NOTIFIES.** The tree contains no smtp, no webhook, no mail, no
push client of any kind -- zero hits across `*.py`, `*.sh` and `*.service`.
`collector.backup` defaults `--dest` to `data/backups`, and
`HYXLAB_BACKUP_DIR` (the documented off-box hook, named in
`hyxlab-backup.service`'s own Description) is set nowhere, so even the
backups stay on the disk they protect.

**ONE THING LEAVES, AND IT CARRIES ONLY PROSE.** `scripts/autoloop.sh`
pushes to `origin main` every six hours. That is the whole egress. And
`/data/` and `/reports/` are gitignored -- rooted, deliberately -- so no
checker's OUTPUT can ride it. What leaves is exactly what an agent typed
into `docs/wiki/status.md` from memory.

So the smallest honest egress is not a new channel. It is a machine-written
INPUT to the channel that already exists: a digest the autoloop reads at
cold start, next to status.md, so the line that does leave is derived from
the manager's own persisted state instead of from recall. That is the
"a file the autoloop reads" option those three passes named, and it is
preferred to a `WantedBy` on a checker unit for the reason the readback
pass gave: another reader inside journald is another unread verdict.

This module therefore RUNS NO CHECK. It re-reads what the manager and qa
already wrote down. Four properties of that state had to be measured before
they could be reported, and each one is a way a naive digest would lie.

**(1) `Result` IS THE PRIOR RUN'S WHILE A UNIT IS IN FLIGHT.** At 09:15Z
`hyxlab-sweep`, `hyxlab-poly-sweep` and `hyxlab-autoloop` all read
`ActiveState=activating` with `Result=success` -- success belonging to
yesterday's run, with today's still executing. A digest that printed that
would report a stale fact in the present tense, on exactly the long
multi-hour units whose failures matter most. RUNNING is its own state here
and no result is quoted in it.

**(2) `ExecMainStatus=0` IS A DEFAULT, NOT A MEASUREMENT.** Every unit that
has never exited reports 0 -- including `hyxlab-stream` and `hyxlab-shadow`,
which have been up since 08-29, and including a unit that has never run at
all. The exit status is quoted only when `ExecMainExitTimestamp` is
populated, which is the field that distinguishes "exited cleanly" from
"never exited".

**(3) AN EMPTY `NextElapseUSecRealtime` IS NOT A BROKEN TIMER.** systemd
clears the next elapse while the triggered service is still active; that is
why `systemctl list-timers` prints `-` for the sweeps. A staleness rule
reading next-elapse alone would fire on every long sweep -- daily, on a
healthy box, which is the noise that trains an operator to stop reading.
Lateness is asked ONLY of a service that is not currently running.

**(4) AN UNINSTALLED UNIT ANSWERS QUIETLY.** `systemctl show` on a name the
manager has never heard of exits 0 and reports `LoadState=not-found`. Since
the unit set is discovered from `scripts/systemd/` -- the repo's canonical
copies, the set `promote.sh` installs -- a unit committed but never promoted
reads UNLOADED rather than vanishing from the digest.

**(5) THE INSTALLED UNITS WERE OWNED BY NOBODY, AND A FILE DIFF CANNOT
ANSWER IT.** Added 2026-09-06 as the unit-gate pass's named successor:
`test_systemd_units.py` greps the REPO's unit files and
`test_systemd_verify.py` parses them, `promote.sh` copies them into
`~/.config/systemd/user/` and never looks back, so between two promotes
nothing checks that what the manager LOADED is what the repo contains.
The obvious check -- diff the repo file against the installed file -- is
clean in three of the four states that matter, each measured against a
throwaway probe unit (never a hyxlab unit): a copy in a higher-priority
search-path directory is what actually loaded while both diffed files are
correct (`FragmentPath`); an ACTIVE unit whose fragment was edited without
a `daemon-reload` keeps reporting the OLD text -- what a promote whose
reload failed leaves behind -- and only `NeedDaemonReload=yes` says so;
and a `<unit>.d/*.conf` drop-in replaces `ExecStart` outright with the
fragment byte-identical (`DropInPaths`), which is a live practice on this
box. Reported as a second section rather than as a sixth checker, for the
reason this module exists: another verdict nothing reads is not a check.

The digest opens no DuckDB. A health report that took the archive lock to
say things look fine would be able to hurt the thing it watches (ops rule,
mistakes #20); everything here comes from the manager and from one JSON
file. The digest exits 0 unconditionally: a gate whose failure nothing reads
is the defect this pass exists to answer, and the digest's only job is to be
READ. Its one sub-command does not, and the difference is the same rule read
forward -- `--drift-only` exists BECAUSE it has a caller that branches on the
status (`promote.sh --units-only`, 2026-09-07), which is what separates a gate
from another unread verdict.
"""

from __future__ import annotations

import ast
import bisect
import json
import os
import re
import subprocess
import sys
import time as _time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from collector import rawsizes
from collector.qa import (
    DISK_RISE_RESET_FRAC,
    KALSHI_MAINT_PAD_H,
    STANDING_SKIPS,
    _load_state,
    _prior_run,
    kalshi_closure_windows,
    parse_systemd_duration,
)
from collector.qa import QA_RUN_CHECK as QA_UNREAD_CHECK
from collector.qa import STATE as QA_STATE
from hyxlab import lagledger
from hyxlab.journalscope import user_scope

REPO = Path(__file__).resolve().parent.parent
UNIT_DIR = REPO / "scripts/systemd"

# The properties the digest reads. Named once so the `systemctl show` call and
# the pure verdict function cannot drift apart.
PROPS = (
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "NRestarts",
    "ExecMainStatus",
    "ExecMainStartTimestamp",
    "ActiveEnterTimestamp",
    "ExecMainExitTimestamp",
    "LastTriggerUSec",
    "NextElapseUSecRealtime",
    "WorkingDirectory",
    "FragmentPath",
    "DropInPaths",
    "NeedDaemonReload",
    "UnitFileState",
    "ControlGroup",
)

# Where `promote.sh` installs: `cp "$DEV"/scripts/systemd/hyxlab-* ~/.config/systemd/user/`.
# The drift arms compare the manager's loaded unit against this repo's copies, and
# `hyxlab-autoloop.service` sets `WorkingDirectory` to the DEV tree -- the same tree
# promote.sh copies FROM -- so the digest's reader compares against the right source.
INSTALL_DIR = Path.home() / ".config/systemd/user"

# WHAT THE BOX IS SUPPOSED TO BE RUNNING (2026-09-08).
# `promote.sh` installs from the DEV tree, but only AFTER fast-forwarding the
# `stable` branch, so between an edit and its promotion the correct contents of
# INSTALL_DIR are `stable`'s copies, not this working tree's. Judging the box
# against the dev tree alone made every unpromoted unit edit read DRIFT -- and
# since `tests/test_unit_drift.py` has a live arm on that verdict and
# `promote.sh` gates on the full suite, the only way to install a unit change
# was through a suite that could not go green until it was installed. Measured
# 2026-09-08 by appending one comment line to `scripts/systemd/hyxlab-backup.service`:
# the live arm failed instantly, uncommitted, with no daemon involved.
# The ref, not the worktree path: `git show stable:...` answers "what was last
# promoted" from either checkout, needs no hardcoded second path, and in the
# STABLE worktree itself resolves to that tree's own HEAD -- so there, where any
# difference really IS a fault, PENDING-PROMOTE cannot fire at all.
DEPLOY_REF = "stable"

# WHICH DRIFT STATES A RE-INSTALL CAN ACTUALLY CLEAR (2026-09-07).
# The unit-drift pass detected four states and repaired none: the repair --
# `cp` + `daemon-reload` -- existed only inside `promote.sh`'s happy path, so
# the only way to fix drift was to promote CODE. `promote.sh --units-only` is
# that repair on its own, and the point of naming these sets is that it must
# not claim to have done more than it did.
#   DRIFT            the installed file's text is wrong -> the `cp` rewrites it.
#   STALE-IN-MEMORY  the manager holds older text than the disk -> `daemon-reload`
#                    re-reads it. This is precisely the state a promote whose
#                    reload failed leaves behind, so re-running the reload IS the
#                    repair.
# and the two it cannot, both for structural reasons, not for want of trying:
#   SHADOWED         the winning copy is in a HIGHER-priority search-path
#                    directory that this repo does not own -- copying into
#                    INSTALL_DIR again leaves exactly the same file loaded. The
#                    repair is deleting someone else's file, which is an operator
#                    decision, not a script's.
#   DROP-IN          a `<unit>.d/*.conf` overrides directives WITHOUT touching
#                    the fragment, so it survives every fragment rewrite by
#                    construction. Same call, same reason.
#   UNREADABLE       the loaded fragment could not be read at all; a script that
#                    overwrites a path it cannot read is guessing.
# A naive `--units-only` would run the `cp`, reload, exit 0, and leave a SHADOWED
# box reporting success -- the same shape of lie the digest was built to stop
# telling. So the repair re-runs the judge and reports what SURVIVED it.
REPAIRABLE = ("DRIFT", "STALE-IN-MEMORY", "INERT")
# Where the person this verdict is handed to finds the procedure. A remedy that
# points at source ("see health.py") asks the operator to derive the steps from
# the code that just declined to take them.
OPERATOR_REMEDY = "OPERATOR — docs/wiki/unit-drift-runbook.md"
UNREPAIRABLE = ("SHADOWED", "DROP-IN", "UNREADABLE")
# The states that are not a fault to be repaired at all: agreement, an
# uninstalled unit, and a box correctly running the last promotion while this
# checkout is ahead of it. PENDING-PROMOTE is REPORTED (it is the "committed but
# not promoted" fact you want at cold start) and is not counted as agreement --
# it is simply not something a repair could act on, because nothing is broken.
NOT_A_FAULT = ("OK", "SKIP", "PENDING-PROMOTE")

# `--drift-only` exit codes. The digest itself still exits 0 unconditionally --
# it is a report -- but this mode has a CALLER that reads the status
# (`promote.sh --units-only`), which is the whole difference between a gate and
# an unread verdict.
DRIFT_CLEAN, DRIFT_REPAIRABLE, DRIFT_OPERATOR = 0, 1, 2
# A usage error is not a drift verdict. Sharing `2` would make a mistyped flag
# print promote.sh's "needs an operator" paragraph about a box that is fine.
USAGE_ERROR = 64  # EX_USAGE

# The unit whose record carries qa's verdict, and the record itself. `QA_STATE`
# is imported rather than spelled out so the path cannot drift from the writer's.
QA_UNIT = "hyxlab-qa.service"

# How far qa's recorded timestamp may sit from the unit's START before the digest
# calls the record stale. `_record_run` stores `main()`'s `now`, taken before any
# check runs, so record ~= unit start + interpreter startup -- sub-second in
# production (measured: start 10:00:00, record 10:00:00.318). Ten minutes is
# orders of magnitude above that and orders of magnitude below the daily cadence
# it must not confuse.
QA_RECORD_LAG_S = 600.0

# How far past systemd's OWN computed next elapse an idle timer must sit before
# the digest calls it LATE. The shortest cadence in the tree is `OnCalendar=*:0/5 UTC`
# (hyxlab-collect, 5 min), so one full period of the fastest timer is both larger
# than any scheduling jitter and small enough that a stopped timer shows up within
# one missed cycle. Applies only when the service is idle -- see (3) above.
LATE_SLACK_S = 300.0

# States that mean the unit is executing right now. `activating` is the one that
# matters: a Type=oneshot service sits in it for its whole run.
BUSY = ("active", "activating", "reloading", "deactivating")


@dataclass(frozen=True)
class UnitDrift:
    """One unit file's agreement with the repo. `state` is the word; `detail` says
    what the manager reported that the repo does not contain."""

    unit: str
    state: str
    detail: str

    @property
    def ok(self) -> bool:
        """The manager holds THIS REPO's text. Deliberately narrower than
        `fault`: the digest counts `ok` under the words "match the repo", and a
        PENDING-PROMOTE unit does not match it -- it matches what was promoted."""
        return self.state == "OK"

    @property
    def fault(self) -> bool:
        """Something the repo did not do happened to this unit.

        The gate reads THIS, not `not ok`. A unit whose installed text is
        exactly what `promote.sh` last shipped is not a fault however far the
        dev tree has moved ahead of it; calling it one is what deadlocked the
        promote (see DEPLOY_REF)."""
        return self.state not in NOT_A_FAULT


@dataclass(frozen=True)
class UnitHealth:
    """One unit's verdict. `state` is the word; `detail` is what it was read from."""

    unit: str
    state: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.state in ("OK", "RUNNING", "FIRST-DUE")


def discover_units() -> list[tuple[str, bool]]:
    """Every vendored service, and whether a timer drives it.

    Discovered from `scripts/systemd/`, never enumerated -- the same reason
    `test_shell_lint.py` globs and `promote.sh` copies a glob: a list cannot
    fail on the day a unit is added to it.
    """
    out = []
    for svc in sorted(UNIT_DIR.glob("hyxlab-*.service")):
        out.append((svc.name, (UNIT_DIR / f"{svc.stem}.timer").exists()))
    return out


def _epoch(raw: str) -> float | None:
    """`--timestamp=unix` renders a set timestamp as `@<epoch>` and an unset one
    as the empty string. Anything else is treated as unset rather than guessed at."""
    raw = raw.strip()
    if not raw.startswith("@"):
        return None
    try:
        return float(raw[1:])
    except ValueError:
        return None


def show(unit: str) -> dict[str, str]:
    """The manager's persisted view of one unit. An unknown unit is not an
    error (see (4)) -- it comes back with `LoadState=not-found`."""
    cmd = ["systemctl", "--user", "show", "--timestamp=unix", unit]
    cmd += [f"--property={p}" for p in PROPS]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return {}
    props = {}
    for line in proc.stdout.splitlines():
        key, _, val = line.partition("=")
        props[key] = val
    return props


def _with_oom(detail: str, note: str) -> str:
    return f"{detail} — {note}" if note else detail


def _until(ts: float, now: float) -> str:
    """`_age` for a future instant: how long until it, in the same units."""
    h = (ts - now) / 3600.0
    return f"{h:.1f}h" if h >= 1 else f"{(ts - now) / 60.0:.0f}m"


def _age(ts: float | None, now: float) -> str:
    if ts is None:
        return "never"
    h = (now - ts) / 3600.0
    return f"{h:.1f}h ago" if h >= 1 else f"{(now - ts) / 60.0:.0f}m ago"


# --- live cgroup memory -----------------------------------------------------
# The ops rule: a capped unit's health is `memory.events`, never `MemoryPeak`.
# `scripts/cgmem.sh` publishes that at STOP (ExecStopPost is the last reader
# before the cgroup is removed), which covers every oneshot and covers a
# daemon only when it dies. A healthy daemon never stops -- `hyxlab-shadow`
# was 209h up on 2026-10-14 -- so its verdict was reachable only by hand.
# The cgroup is kernel state under /sys/fs/cgroup, readable by this user with
# no lock and no process touched, so the digest reads it for every unit the
# manager says is RUNNING. Measured 2026-10-14 02:20Z, the first such reading:
# stream peak 2.0G == cap 2.0G with 37,742 `max` events and anon 162M
# (reclaim, 89h up); shadow 1.0G == 1.0G, 986 events, anon 257M; simui 34M of
# 1.0G, 0 events. All three oom_kill 0.
CGROUP_ROOT = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class CgMem:
    """One running unit's cgroup memory counters. `None` is a counter the
    kernel did not expose (never 0: a zero is a measurement), except `cap`,
    where `None` means `memory.max` reads `max`, i.e. uncapped."""

    unit: str
    anon: int | None
    peak: int | None
    cap: int | None
    max_events: int | None
    oom_kill: int | None
    #: Times the kernel throttled the cgroup's SOCKETS under memory
    #: pressure. `max` says reclaim happened; this says it had a cost, and
    #: on a daemon that receives for a living it is the counter that tells
    #: harmless page-cache reclaim from a daemon slowed by its own cap.
    #: Cumulative over the run -- the timed increment is on streamd's own
    #: stats line (`SockThrottleWatch`); measured 2026-10-14: 441 on the
    #: stream's 10-10..10-14 run, 0 on the next, read by nobody until now.
    sock_throttled: int | None = None
    #: `memory.pressure` `full ... total=` -- microseconds EVERY runnable task
    #: in the cgroup spent stalled on memory (PSI). This is the COST of the
    #: reclaim that `max_events` only counts: measured 2026-10-14 15:07Z, the
    #: stream's 43,761 `max` events (all accrued at boot; flat 90s later with
    #: file cache at 833M of 2G) cost 0.14s of full stall over a 36-minute
    #: run, and poly-sweep's 5.18M events cost 27.9s over 10.8h (0.07%). A
    #: count of events says reclaim HAPPENED; this says what it took.
    stall_full_us: int | None = None
    #: Seconds since the unit entered `active` (systemd's clock), the base
    #: the stall is a share of. None when the manager did not say.
    uptime_s: float | None = None
    #: `io.pressure` `some ... total=` -- microseconds at least one task of
    #: THIS unit waited on IO. The host's figure (`HOSTIO`) is every tenant's
    #: waiting on every kind of IO, a network mount included: measured
    #: 2026-12-03 21:04Z, 35.7% of 120 s host-wide against 0.2% in the
    #: stream's own cgroup -- the rest was one `cp` of a backup slot to the
    #: NAS, waiting on the network with the NVMe 18% busy. `some`, not
    #: `full`: a daemon whose flush thread waits while its receive loop runs
    #: is waiting, and `full` would not count it.
    io_some_us: int | None = None


def _int_or_none(text: str | None) -> int | None:
    if text is None:
        return None
    text = text.strip()
    return int(text) if text.isdigit() else None


def parse_cgmem(
    unit: str,
    stat_text: str | None,
    events_text: str | None,
    peak_text: str | None,
    max_text: str | None,
    pressure_text: str | None = None,
    uptime_s: float | None = None,
    io_pressure_text: str | None = None,
) -> CgMem:
    """Pure: the files' contents -> counters. `memory.stat` and
    `memory.events` are `name value` lines; `memory.peak` and `memory.max`
    are one integer, or the word `max` for no cap; `memory.pressure` is
    `some avg10=.. avg60=.. avg300=.. total=<us>` then the same for `full`."""

    def table(text: str | None) -> dict[str, int]:
        out: dict[str, int] = {}
        for line in (text or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                out[parts[0]] = int(parts[1])
        return out

    stat = table(stat_text)
    events = table(events_text)
    return CgMem(
        unit=unit,
        anon=stat.get("anon"),
        peak=_int_or_none(peak_text),
        cap=_int_or_none(max_text),
        max_events=events.get("max"),
        oom_kill=events.get("oom_kill"),
        sock_throttled=events.get("sock_throttled"),
        stall_full_us=_psi_full_total(pressure_text),
        uptime_s=uptime_s,
        io_some_us=_psi_total(io_pressure_text, "some"),
    )


def _psi_full_total(text: str | None) -> int | None:
    return _psi_total(text, "full")


def _psi_total(text: str | None, kind: str) -> int | None:
    """`total=` (microseconds) of a pressure file's `some` or `full` line."""
    for line in (text or "").splitlines():
        parts = line.split()
        if parts and parts[0] == kind:
            for kv in parts[1:]:
                k, _, v = kv.partition("=")
                if k == "total" and v.isdigit():
                    return int(v)
    return None


def read_cgmem(
    unit: str, control_group: str, root: Path = CGROUP_ROOT, uptime_s: float | None = None
) -> CgMem | None:
    """Read one unit's cgroup under `root`; None if the directory is gone
    (the unit stopped between `show` and this read -- normal, not a fault)."""
    d = root / control_group.lstrip("/")
    if not control_group or not d.is_dir():
        return None
    return parse_cgmem(
        unit,
        _read(d / "memory.stat"),
        _read(d / "memory.events"),
        _read(d / "memory.peak"),
        _read(d / "memory.max"),
        _read(d / "memory.pressure"),
        uptime_s,
        _read(d / "io.pressure"),
    )


def _mib(n: int | None) -> str:
    if n is None:
        return "?"
    return f"{n / 2**30:.1f}G" if n >= 2**30 else f"{n // 2**20}M"


def _stall_words(stall_us: int | None, uptime_s: float | None) -> str:
    """PSI full stall as seconds and, when the uptime is known, as a share
    of it -- the number that says whether `N reclaim events` cost anything.
    `?` for an unmeasured stall; a share is never printed over an unknown
    base (0.14s over `?` is not 0.00%)."""
    if stall_us is None:
        return "memory stall ?"
    out = f"memory stall {stall_us / 1e6:.1f}s"
    if uptime_s is not None and uptime_s > 0:
        out += f" ({100.0 * stall_us / 1e6 / uptime_s:.2f}% of {uptime_s / 3600:.1f}h)"
    return out


def _io_wait_words(io_us: int | None, uptime_s: float | None) -> str:
    """The unit's own IO wait as seconds and, when the uptime is known, as a
    share of it (the base is the one the memory stall prints). `?` when the
    cgroup exposed no `io.pressure`; never a share over an unknown base."""
    if io_us is None:
        return "io wait ?"
    out = f"io wait {io_us / 1e6:.1f}s"
    if uptime_s is not None and uptime_s > 0:
        out += f" ({100.0 * io_us / 1e6 / uptime_s:.2f}%)"
    return out


def judge_cgmem(c: CgMem) -> UnitHealth:
    """Render the ops rule: `oom_kill > 0` is the fault; `peak == cap` with
    `max > 0` is reclaim and is said so in words, because the number alone
    reads as a footprint at the cap (mistakes: ops.md `MemoryPeak`)."""
    if c.cap is None:
        shape = f"peak {_mib(c.peak)}, uncapped"
    elif c.peak is not None and c.peak >= c.cap:
        shape = (
            f"peak {_mib(c.peak)} == cap {_mib(c.cap)} "
            f"({c.max_events if c.max_events is not None else '?'} reclaim events, not kills)"
        )
    else:
        shape = f"peak {_mib(c.peak)} of cap {_mib(c.cap)} (cap never reached)"
    sock = "?" if c.sock_throttled is None else str(c.sock_throttled)
    if c.sock_throttled:
        sock += " (reclaim clamped its sockets)"
    detail = (
        f"anon {_mib(c.anon)}, {shape}, oom_kill {c.oom_kill if c.oom_kill is not None else '?'}"
        f", sock_throttled {sock}, {_io_wait_words(c.io_some_us, c.uptime_s)}"
        f", {_stall_words(c.stall_full_us, c.uptime_s)}"
    )
    state = "OOM-KILLED" if c.oom_kill else "CGMEM"
    return UnitHealth(c.unit, state, detail)


def live_cgmem(units: list[str] | None = None) -> list[CgMem]:
    """Counters for every unit the manager reports BUSY with a cgroup. A
    unit that is idle has no cgroup; `cgmem.sh` already published its last."""
    names = units if units is not None else [u for u, _ in discover_units()]
    out: list[CgMem] = []
    for unit in names:
        props = show(unit)
        if props.get("ActiveState") not in BUSY:
            continue
        # A daemon's base is when it became active; a RUNNING oneshot never
        # enters `active` (it is `activating` for its whole run, so that
        # field is empty) and its base is the main process's start.
        since = _epoch(props.get("ActiveEnterTimestamp", "")) or _epoch(
            props.get("ExecMainStartTimestamp", "")
        )
        uptime = None if since is None else max(0.0, _time.time() - since)
        c = read_cgmem(unit, props.get("ControlGroup", ""), uptime_s=uptime)
        if c is not None:
            out.append(c)
    return out


# --- SOCKTHR: where a nonzero sock_throttled landed, and what followed -------
# `sock_throttled` on the CGMEM line is a LIFETIME count for the run, and the
# ops rule (.claude/rules/ops.md, mistakes #121) says a nonzero increment is
# the cue to read that period's GAP lines and the stall ledger before calling
# the cap sized right. Until 2026-10-30 that read was a hand grep: the
# 08:15Z pass found `sock_throttled 41` on the digest and spent three journal
# reads locating ONE period (05:00-05:05Z) with zero GAP lines around it.
# streamd prints a `WARNING sock_throttled +N this period` line at the END of
# the stats period the throttles landed in, on its own line precisely so a
# grep finds the period; this block does that grep, pairs each warning with
# the GAP lines inside its own period and the next, and says when the
# counter cannot be placed (a run older than the journal, or a unit with no
# per-period instrument) rather than printing a count the reader must chase.

#: streamd's `STATS_SECS`: the warning closes a period this long. Pinned here
#: rather than imported -- the digest opens no DB and imports no daemon.
SOCKTHR_PERIOD_S = 300.0
#: Units that print the per-period WARNING line. Any other throttled unit is
#: reported as unplaceable, not as clean.
SOCKTHR_PUBLISHERS = frozenset({"hyxlab-stream.service"})

_SOCKTHR_WARN_RE = re.compile(r"WARNING sock_throttled \+(\d+) this period")
_SOCKTHR_GAP_RE = re.compile(r"\bGAP \(")


@dataclass(frozen=True)
class ThrottlePeriod:
    #: When the WARNING line printed -- the END of the period it reports.
    at: datetime
    delta: int
    #: GAP lines inside the period the warning closes, (at - period, at].
    gaps_in_period: int
    #: GAP lines in the following period, (at, at + period].
    gaps_after: int


def _short_iso_ts(line: str) -> datetime | None:
    """`journalctl -o short-iso` leads with `YYYY-MM-DDTHH:MM:SS+HHMM` (or
    `+HH:MM`); systemd's own `-- No entries --`/`-- Boot ...` lines have none."""
    head = line.split(" ", 1)[0]
    try:
        ts = datetime.fromisoformat(head)
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else None


def parse_sock_throttle_periods(
    lines: list[str] | str,
    floor: datetime | None = None,
    period_s: float = SOCKTHR_PERIOD_S,
) -> list[ThrottlePeriod]:
    """Pure: one unit's `-o short-iso` lines -> its throttle periods. `floor`
    is the unit's own start; a warning before it belongs to an earlier run
    whose counter the cgroup has since reset, and is dropped. GAP lines are
    counted around each warning, never attributed to the counter -- a GAP in
    the period is EVIDENCE the throttle cost something, not proof."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    warns: list[tuple[datetime, int]] = []
    gaps: list[datetime] = []
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        m = _SOCKTHR_WARN_RE.search(line)
        if m:
            if floor is None or ts >= floor:
                warns.append((ts, int(m.group(1))))
        elif _SOCKTHR_GAP_RE.search(line):
            gaps.append(ts)
    out: list[ThrottlePeriod] = []
    for at, delta in warns:
        before = sum(1 for g in gaps if (at - g).total_seconds() < period_s and g <= at)
        after = sum(1 for g in gaps if 0 < (g - at).total_seconds() <= period_s)
        out.append(ThrottlePeriod(at, delta, before, after))
    return out


def read_sock_throttle_periods(unit: str, uptime_s: float | None) -> list[ThrottlePeriod] | None:
    """The unit's own journal, this run only, the two line kinds the parser
    reads -- `--grep` pushes the match into journalctl. `--utc` is for the
    rendered line (#143); the parser keys on the offset either way. None when
    the journal is unreadable, which the renderer says rather than hides."""
    span_h = 24 if uptime_s is None else max(1, int(uptime_s // 3600) + 1)
    text = _journal_hourly(
        [
            "-u",
            unit,
            "--utc",
            r"--grep=sock_throttled \+[0-9]+ this period|GAP \(",
            "-o",
            "short-iso",
        ],
        span_h,
    )
    if text is None:
        return None
    floor = None if uptime_s is None else datetime.now(UTC) - timedelta(seconds=uptime_s)
    return parse_sock_throttle_periods(text, floor)


def sock_throttle_line(c: CgMem, periods: list[ThrottlePeriod] | None) -> str:
    """Render one throttled unit. Three honest shapes: the periods with their
    GAP counts; `unplaceable` when the counter exists but nothing in this
    run's journal can place it; `journal unreadable` when the read failed.
    A count the per-period lines do not add up to is said as `unaccounted`
    -- the counter outlives the journal's retention, not the reverse."""
    n = c.sock_throttled or 0
    if c.unit not in SOCKTHR_PUBLISHERS:
        return f"{n} throttles; no per-period instrument on this unit (unplaceable)"
    if periods is None:
        return f"{n} throttles; journal unreadable (unplaceable)"
    if not periods:
        return (
            f"{n} throttles; 0 WARNING lines in this run's journal "
            "(unplaceable: counter predates the line, or the journal rotated)"
        )
    parts = [
        f"{p.at:%m-%d %H:%M}Z +{p.delta} (GAP lines: {p.gaps_in_period} in period, "
        f"{p.gaps_after} in the next)"
        for p in periods
    ]
    seen = sum(p.delta for p in periods)
    out = f"{n} in {len(periods)} period(s): " + "; ".join(parts)
    if seen != n:
        out += f"; {n - seen:+d} unaccounted by the WARNING lines"
    return out


# --- STREAMFLOW: did the stream RECEIVE anything, round by round ------------
# The stream daemon's only end-to-end liveness numbers are on its own stats
# line, printed every `STATS_SECS`: the cumulative RECEIVED counters in the
# stats dict (`kalshi_books_events`, `kalshi_trades`, `kalshi_ticker`,
# `poly_events`, ...) and `(last flush N rows)`, the rows the flush tick
# just before the line landed. Every other instrument on the unit is
# partial: GAP lines name a shard that has NOTICED it is dead, the stall
# ledger a refused flush, CGMEM a cap -- none says "nothing arrived on any
# channel". On 2026-11-09 the host's router dropped twice in ~17 min; every
# established WS socket black-holed until its keepalive ping timed out, and
# the 10:33Z pass read the GAP lines (last at 10:07Z) and wrote "established
# shards keep flowing" while the 10:29:15Z stats line already said the round
# received 25% of the median and its last tick landed 20 rows (mistakes
# #168). This block reads what the daemon wrote: the received events per
# round (the DIFFERENCE of consecutive lines' counters -- the quantity with
# a span), the median, every round under `STREAMFLOW_LOW_FRAC` of it, and
# the rounds whose last tick was dead (an INSTANT sample, said as one).
#
# Two populations, named apart (#92: name a span a span). A round's received
# total is the whole period; a round under `STREAMFLOW_DEAD_FRAC` is dead
# air across most of it, and `n` consecutive dead rounds prove at least the
# span between their line times and at most that plus a period either side
# (#93). The last-tick count is one `FLUSH_SECS` tick at the round's END; 20
# rows there proves the stream was dead AT THAT INSTANT and nothing about
# the rest of the round -- the first cut of this block read the daemon's old
# label `flushed N this round` as a round total and published "dead air
# 5.2..15.2 min" for an outage whose rounds received 62% and 25%.

#: streamd's `STATS_SECS`, pinned here like SOCKTHR_PERIOD_S (no daemon import).
STREAMFLOW_PERIOD_S = 300.0
#: A round under this fraction of its NEIGHBOURS' median (the
#: `STREAMFLOW_LOCAL_ROUNDS` rounds either side, itself excluded) is LOW. The
#: comparison is local because the stream is diurnal: on 2026-11-09, a routine
#: Monday, the quiet 08-09Z rounds sat at 48-50% of the 24h median and a
#: global 50% tier named 09:01Z LOW with 0 GAP lines, while the real outage
#: round (10:29Z) was 23% of the day and 37% of its neighbours. A local
#: median hides nothing a global one shows -- the DEAD tier below stays on
#: the day's median precisely so a long dead stretch cannot lower its own bar.
STREAMFLOW_LOW_FRAC = 0.50
STREAMFLOW_LOCAL_ROUNDS = 6
#: A round under this fraction is dead air across the period; the same floor
#: applied to the last-tick row count marks a dead INSTANT.
STREAMFLOW_DEAD_FRAC = 0.10
STREAMFLOW_WINDOW_H = 24
#: A CHANNEL is starved in a round when it received under this fraction of
#: its own window median while the round's TOTAL was not low. The total is a
#: sum, and a sum hides one term falling when another rises: measured
#: 2026-11-21 17:05Z -> 20:37Z, `kalshi_books_events` went 4.9k -> 13k/s (a
#: Saturday slate) on a WiFi path that could not carry it, the single ticker
#: connection hit `keepalive ping timeout` once a minute (92/119/76 an hour,
#: in 57-59 distinct minutes of each) and `kalshi_ticker` fell 2,500/s ->
#: 100-300/s -- for 3.5 h this row read `no round under 50% of its
#: neighbours` (mistakes #228). 25% sits well under the diurnal trough the
#: LOW tier's comment measured (48-50% of the day).
STREAMFLOW_STARVED_FRAC = 0.25
#: A channel whose median round is under this many events is too thin and
#: bursty for a share of its median to mean anything (`poly_trades` ~260 a
#: round, `kalshi_lifecycle` ~1,200 in bursts).
STREAMFLOW_STARVED_MIN_MEDIAN = 5_000
#: Rounds a channel must be starved in before it is named. REPLAYED
#: 2026-11-21 over 14 d of journal at 12 h checkpoints (27 windows): without
#: this floor 12 windows named a channel for 1-5 scattered rounds (trades in
#: the 08-10Z trough and Thursday closures, one poly round), none an event;
#: the 11-21 starvation is 30 rounds. With it, 25 windows are clean, one names
#: the ticker (11-21) and one named `poly_events` for 14 rounds on 11-19
#: 15:38-20:14Z -- chased the same day and excluded, see
#: STREAMFLOW_STARVED_SKIP. 8 rounds is 40 min at the nominal period.
STREAMFLOW_STARVED_MIN_ROUNDS = 8
#: Counters the starved clause does not read. `poly_events` counts ROWS and
#: two tokens of one market decide its level: measured 2026-11-21 on the Sat
#: backup slot across the 11-20 07:56Z low -> high switch (no connection
#: event near it), 20 min each side: 88,296 rows -> 261,998 over the same
#: 100 tokens, and one market's pair went 152 -> 91,022 rows each, 98% of
#: them `snap` (the venue re-sends that book whole). The level is that
#: market's trading, bimodal at ~18k and ~66k a round, and the 14 rounds the
#: replay named on 11-19 were its quiet mode. A share of such a median says
#: nothing about the path (mistakes #229).
STREAMFLOW_STARVED_SKIP = ("poly_events",)
# A dead last tick is the 15 s flush before the stats line; a no-path span
# within one flush period of the instant is its cause.
STREAMFLOW_TICK_PAD_S = 15.0
STREAMFLOW_UNIT = "hyxlab-stream.service"
#: streamd's `LONG_FLUSH_HOLD_S` (= its `FLUSH_SECS`), pinned here like the
#: period (no daemon import); `tests/test_health_streamhold.py` ties the two.
STREAMHOLD_LONG_S = 15.0
#: The stats-dict counters that count RECEIVED events (not drops, not
#: bookkeeping). Missing keys read as 0, so an older line still parses.
STREAMFLOW_RECV_KEYS = (
    "kalshi_lifecycle",
    "kalshi_trades",
    "kalshi_ticker",
    "kalshi_books_events",
    "poly_events",
    "poly_trades",
)

#: Both labels: `last flush N rows` (since 2026-11-09) and the misnamed
#: `flushed N this round` the journal still holds for a day.
_STREAMFLOW_LINE_RE = re.compile(
    r" stats (\{.*\}) \((?:last flush (\d+) rows|flushed (\d+) this round)\)"
)


@dataclass(frozen=True)
class FlowRound:
    #: When the stats line printed -- the END of the round it closes.
    at: datetime
    #: Received events, summed over STREAMFLOW_RECV_KEYS, since the previous line.
    received: int
    #: Rows the flush tick just before the line landed -- an instant, not a span.
    last_tick: int
    #: Per-key received deltas, for the LOW line's split.
    by_key: dict[str, int]
    #: GAP lines inside the round, (at - period, at], and in the next period.
    gaps_in_period: int
    gaps_after: int
    #: The LOW tier's bar: the lower of the median received over the
    #: `STREAMFLOW_LOCAL_ROUNDS` rounds before and the same after (itself
    #: excluded). 0 when the round has no neighbour.
    local: int = 0


@dataclass(frozen=True)
class DeadEpisode:
    rounds: tuple[FlowRound, ...]
    period_s: float

    @property
    def first(self) -> datetime:
        return self.rounds[0].at

    @property
    def last(self) -> datetime:
        return self.rounds[-1].at

    @property
    def dead_lower_s(self) -> float:
        """The dead air the samples PROVE: first round end -> last round end."""
        return (self.last - self.first).total_seconds()

    @property
    def dead_upper_s(self) -> float:
        """The most dead air consistent with them: one period either side."""
        return self.dead_lower_s + 2 * self.period_s

    @property
    def gaps(self) -> int:
        return sum(r.gaps_in_period for r in self.rounds) + self.rounds[-1].gaps_after


@dataclass(frozen=True)
class ChannelStarve:
    key: str
    #: The channel's median received per round over the window.
    median: int
    #: Rounds it sat under `STREAMFLOW_STARVED_FRAC` of that while the total held.
    rounds: tuple[FlowRound, ...]
    #: The newest round in the window, starved or not: is it still going on?
    newest: FlowRound


@dataclass(frozen=True)
class StreamFlow:
    rounds: int
    median_received: int
    median_tick: int
    #: Widest spacing between consecutive stats lines actually observed --
    #: the instrument's measured resolution, beside the nominal period.
    sample_gap_max_s: float | None
    dead: tuple[DeadEpisode, ...]
    low: tuple[FlowRound, ...]
    dead_ticks: tuple[FlowRound, ...]
    starved: tuple[ChannelStarve, ...] = ()


def _parse_stats_dict(text: str) -> dict | None:
    try:
        d = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return d if isinstance(d, dict) else None


def parse_stream_flow(
    lines: list[str] | str,
    floor: datetime | None = None,
    period_s: float = STREAMFLOW_PERIOD_S,
    dead_frac: float = STREAMFLOW_DEAD_FRAC,
    low_frac: float = STREAMFLOW_LOW_FRAC,
    local_rounds: int = STREAMFLOW_LOCAL_ROUNDS,
    starved_frac: float = STREAMFLOW_STARVED_FRAC,
    starved_min_median: int = STREAMFLOW_STARVED_MIN_MEDIAN,
    starved_min_rounds: int = STREAMFLOW_STARVED_MIN_ROUNDS,
) -> StreamFlow | None:
    """Pure: the unit's `-o short-iso` lines -> its flow reading, or None when
    the window holds fewer than two stats lines (one line has no delta).
    `floor` drops lines from an earlier run; a counter that FALLS between two
    lines is a restart inside the window and that pair yields no round."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    samples: list[tuple[datetime, dict[str, int], int]] = []
    gaps: list[datetime] = []
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        m = _STREAMFLOW_LINE_RE.search(line)
        if m:
            if floor is not None and ts < floor:
                continue
            d = _parse_stats_dict(m.group(1))
            if d is None:
                continue
            counters = {k: int(d.get(k, 0)) for k in STREAMFLOW_RECV_KEYS}
            samples.append((ts, counters, int(m.group(2) or m.group(3))))
        elif _SOCKTHR_GAP_RE.search(line):
            gaps.append(ts)
    samples.sort(key=lambda s: s[0])
    rounds: list[FlowRound] = []
    spacing: list[float] = []
    for (t0, c0, _), (t1, c1, tick) in zip(samples, samples[1:], strict=False):
        by_key = {k: c1[k] - c0[k] for k in STREAMFLOW_RECV_KEYS}
        if any(v < 0 for v in by_key.values()):
            continue  # counters reset: a restart between the two lines
        spacing.append((t1 - t0).total_seconds())
        before = sum(1 for g in gaps if g <= t1 and (t1 - g).total_seconds() < period_s)
        after = sum(1 for g in gaps if 0 < (g - t1).total_seconds() <= period_s)
        rounds.append(FlowRound(t1, sum(by_key.values()), tick, by_key, before, after))
    if not rounds:
        return None
    recv = sorted(r.received for r in rounds)
    ticks = sorted(r.last_tick for r in rounds)
    med_r, med_t = recv[len(recv) // 2], ticks[len(ticks) // 2]
    episodes: list[DeadEpisode] = []
    run: list[FlowRound] = []
    for r in rounds:
        if r.received < med_r * dead_frac:
            run.append(r)
        elif run:
            episodes.append(DeadEpisode(tuple(run), period_s))
            run = []
    if run:
        episodes.append(DeadEpisode(tuple(run), period_s))
    with_local: list[FlowRound] = []
    for i, r in enumerate(rounds):
        # The LOWER of the two sides' medians, so a diurnal step (night 3x
        # the morning) does not name the first round after the edge.
        before = sorted(x.received for x in rounds[max(0, i - local_rounds) : i])
        after = sorted(x.received for x in rounds[i + 1 : i + 1 + local_rounds])
        sides = [side[len(side) // 2] for side in (before, after) if side]
        with_local.append(replace(r, local=min(sides) if sides else 0))
    rounds = with_local
    low = tuple(r for r in rounds if med_r * dead_frac <= r.received < r.local * low_frac)
    dead_ticks = tuple(r for r in rounds if r.last_tick < med_t * dead_frac)
    starved: list[ChannelStarve] = []
    for key in STREAMFLOW_RECV_KEYS:
        if key in STREAMFLOW_STARVED_SKIP:
            continue
        per = sorted(r.by_key[key] for r in rounds)
        med_k = per[len(per) // 2]
        if med_k < starved_min_median:
            continue
        # Only rounds whose TOTAL held, against the window's median and not
        # the neighbours': a partial outage ten rounds long has low
        # neighbours on both sides, is not LOW, and has every channel down.
        hit = tuple(
            r
            for r in rounds
            if r.by_key[key] < med_k * starved_frac and r.received >= med_r * low_frac
        )
        if len(hit) >= starved_min_rounds:
            starved.append(ChannelStarve(key, med_k, hit, rounds[-1]))
    return StreamFlow(
        len(rounds),
        med_r,
        med_t,
        max(spacing) if spacing else None,
        tuple(episodes),
        low,
        dead_ticks,
        tuple(starved),
    )


def read_stream_flow(
    unit: str = STREAMFLOW_UNIT, hours: int = STREAMFLOW_WINDOW_H
) -> StreamFlow | None | str:
    """The unit's journal over the window, the two line kinds the parser
    reads. Returns the string "unreadable" when journalctl failed -- a
    missing journal and an empty one are different findings."""
    text = _journal_hourly(
        [
            "-u",
            unit,
            "--utc",
            r"--grep=\((last flush [0-9]+ rows|flushed [0-9]+ this round)\)|GAP \(",
            "-o",
            "short-iso",
        ],
        hours,
    )
    if text is None:
        return "unreadable"
    return parse_stream_flow(text)


def _mins(s: float) -> str:
    return f"{s / 60:.1f} min"


# --- STREAMHOLD: what the stream daemon's OWN writes hold its archive for ----
# Every reader of `hyxstream.duckdb` ledgers its hold and SHADOWHOLD
# differences the shadow's; the writer, which attaches the file every
# `FLUSH_SECS` for its whole life, published only rows until 2026-11-18
# (mistakes #211). Its stats line now ends `flush_hold=<flushes>/<total s>/
# <max s>` for the period the line closes, and a flush holding a whole
# flush period prints `long flush: held Ns for N rows` at its own clock time.
# This row sums the window: seconds per flush, the writer's duty on the file
# (held seconds over the seconds the carrying lines span -- lines, not the
# window, so a daemon that was down is not credited with idle time), the
# worst single flush and where to look for it. `shutdown;` lines are left
# out of the duty: they close a partial period.

_STREAMHOLD_RE = re.compile(
    r" flush_hold=(\d+)/([0-9.]+)/([0-9.]+)"
    r"(?: flush_steps=([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+))?\s*$"
)
#: The `flush_steps=` parts, in the daemon's order (`streamd.flush_steps_clause`).
STREAMHOLD_STEPS = ("staging in the hold", "load", "commit", "close")
_LONG_FLUSH_RE = re.compile(r" long flush: held ([0-9.]+)s for (\d+) rows")


@dataclass(frozen=True)
class StreamHold:
    #: Periodic stats lines in the window, and how many carry the clause.
    lines: int
    carrying: int
    flushes: int
    held_s: float
    #: The largest per-line maximum and the line that printed it (the END of
    #: the period the flush fell in -- a five-minute address, not an instant).
    worst_s: float
    worst_at: datetime | None
    #: `long flush:` lines: count, the longest, and ITS clock time.
    long_n: int
    long_worst_s: float
    long_worst_at: datetime | None
    #: Since 2026-11-19 the daemon splits its held seconds by step. Summed
    #: over the lines that carry the split, with THEIR flushes and held
    #: seconds as its base -- a window that straddles the change must not
    #: divide the new lines' parts by the old lines' flushes.
    steps_s: tuple[float, float, float, float] | None = None
    steps_flushes: int = 0
    steps_held_s: float = 0.0
    #: epoch hour -> (flushes, held seconds), each line filed under the hour
    #: its period's MIDDLE fell in (a line's stamp is the period's end). The
    #: HOSTIO row prices the hold in the disk's pressured hours against it.
    by_hour: dict[int, tuple[int, float]] = field(default_factory=dict)
    #: Every `long flush:` line as (the clock time it printed -- the END of
    #: the hold -- and the seconds held), so the row can say which of them
    #: overlap a batch run of ours (`long_flush_overlap_clause`).
    long_at: tuple[tuple[datetime, float], ...] = ()


def parse_stream_hold(lines: list[str] | str) -> StreamHold | None:
    """Pure: the unit's `-o short-iso` lines -> the window's reading, or None
    when it holds no periodic stats line at all."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    n_lines = carrying = flushes = long_n = 0
    held = worst = long_worst = 0.0
    worst_at = long_worst_at = None
    steps: list[float] | None = None
    steps_flushes, steps_held = 0, 0.0
    by_hour: dict[int, tuple[int, float]] = {}
    long_at: list[tuple[datetime, float]] = []
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        lm = _LONG_FLUSH_RE.search(line)
        if lm:
            long_n += 1
            long_at.append((ts, float(lm.group(1))))
            if float(lm.group(1)) > long_worst:
                long_worst, long_worst_at = float(lm.group(1)), ts
            continue
        if not _STREAMFLOW_LINE_RE.search(line):
            continue  # the shutdown line has no `(last flush N rows)`
        n_lines += 1
        m = _STREAMHOLD_RE.search(line)
        if not m:
            continue
        carrying += 1
        flushes += int(m.group(1))
        held += float(m.group(2))
        hour = int(ts.timestamp() - STREAMFLOW_PERIOD_S / 2) // 3600
        hf, hh = by_hour.get(hour, (0, 0.0))
        by_hour[hour] = (hf + int(m.group(1)), hh + float(m.group(2)))
        if float(m.group(3)) > worst:
            worst, worst_at = float(m.group(3)), ts
        if m.group(4) is not None:
            parts = [float(m.group(i)) for i in (4, 5, 6, 7)]
            steps = parts if steps is None else [a + b for a, b in zip(steps, parts, strict=True)]
            steps_flushes += int(m.group(1))
            steps_held += float(m.group(2))
    if n_lines == 0:
        return None
    return StreamHold(
        n_lines,
        carrying,
        flushes,
        held,
        worst,
        worst_at,
        long_n,
        long_worst,
        long_worst_at,
        None if steps is None else (steps[0], steps[1], steps[2], steps[3]),
        steps_flushes,
        steps_held,
        by_hour,
        tuple(long_at),
    )


# --- which long flushes overlap a batch run of OURS ---------------------------
# A flush that holds the stream archive for a whole flush period is the row's
# loudest clause, and until 2026-12-03 every one was traced by hand. Measured
# that day over eight QA runs (11-24..12-03): the stream's held seconds per
# 300 s period are x1.3-2.3 inside QA's eleven minutes on eight days of eight
# (71 s against 33 on 12-03, worst flush 22.6 s; 80 against 35 and 25.8 s on
# 12-01), QA reading a reflink SNAPSHOT and holding the live file under 3 s.
# The 03:30Z backup, which reads every block of its copy, does the same to
# one period a night (12.9 s on 12-03). Nothing is lost -- the rows wait in
# the daemon's buffer -- and no lever was found (mistakes #270: the user
# manager is delegated `cpu memory pids`, not `io`; the NVMe scheduler is
# `none`; deleting the snapshot in steps is worse than deleting it). So the
# row says which long flushes overlap a short batch run of ours, and a pass
# chases the ones that overlap none.
#
# "Overlap", never "because of": the reading is two intervals. A run that
# covers most of the day explains nothing by containing a flush, so only runs
# up to an hour count (both daily sweeps and the autoloop are hours long),
# and a unit that completes more often than a batch unit does -- the 5-minute
# writers, a minute apiece -- is left out by its COUNT in the window, not by
# a list of names that the next timer would not be on.
#
# The same journal holds every OTHER user unit's runs, and until 2026-12-04
# the reader matched `hyxlab-` alone. The sibling's
# `hylshi-archive-reconcile.service` starts ~09:51Z daily and runs 13-22 min:
# the one stats period under it BEFORE QA starts already holds x1.13-2.00 the
# morning's baseline on nine days of nine, and flushes of 14 s or more appear
# only where it and QA both run (mistakes #275). The row said `overlap a
# batch run of ours (hyxlab-qa.service ...)` and stopped, which is how #270
# came to call the pair's cost QA's. Every completed service run in the user
# manager's journal is read now, under the same two filters, and a run that
# is not a hyxlab unit is named in its own clause -- with how many of those
# flushes a run of ours covers too. A flush only such a run covers is PLACED,
# not excused: it leaves `chase those` because it has an address to read.
#
# One filter is new and applies to both populations: a run SHORTER than the
# hold it would be paired with is not an address. The wider read brings in
# transient units that live for a second (`run-p*.service`, 0.7 s), and a
# 20 s hold is not explained by one of those starting inside it; the cost of
# the rule is the conservative one -- the flush stays in `chase those`.

#: The longest run that counts as an explanation.
BATCH_RUN_MAX_S = 3600.0
#: More completed runs than this in the window is a cadence, not a batch unit.
BATCH_RUN_MAX_N = 6
#: The unit-name prefix that makes a run one of OURS (`scripts/systemd/`).
OWN_UNIT_PREFIX = "hyxlab-"
#: A `.scope` is a run too (the sibling's work sessions are transient scopes,
#: `hylshi-slot-<id>.scope`), and a transient unit carries an id in its NAME:
#: 474 slot scopes and ~20 `run-p<pid>-i<id>.service` units completed in one
#: 30 h read on 2026-12-04, each a "unit" that ran once. Counted by name
#: every one of them passes the cadence filter and nearly any long flush
#: overlaps one. So the count is taken over the FAMILY -- the name with its
#: ids collapsed (`_run_family`) -- and a family that completes more often
#: than a batch unit is a cadence, whatever each member is called.
_RUN_ID_RE = re.compile(r"[0-9a-f]{8,}|\d+")


def _run_family(unit: str) -> str:
    """`hylshi-slot-b460a1393312.scope` -> `hylshi-slot-#.scope`."""
    return _RUN_ID_RE.sub("#", unit)


_RUN_CONSUMED_RE = re.compile(
    r"\s([\w@.:\\-]+\.(?:service|scope)): Consumed .*? over (.+?) wall clock time"
)


@dataclass(frozen=True)
class BatchRunWindow:
    unit: str
    start: datetime
    end: datetime

    @property
    def ours(self) -> bool:
        return self.unit.startswith(OWN_UNIT_PREFIX)


def parse_batch_run_windows(
    lines: list[str] | str, exclude: tuple[str, ...] = (STREAMFLOW_UNIT,)
) -> list[BatchRunWindow]:
    """Pure: systemd's `<unit>: Consumed ... over <wall> wall clock time` lines
    (`-o short-iso`) -> the completed runs that can explain a long flush, ours
    and every other user unit's alike (`BatchRunWindow.ours` tells them
    apart). The line is written when the run's cgroup is released, so its
    stamp is the run's end and the wall clock it prints reaches back to the
    start."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    runs: dict[str, list[BatchRunWindow]] = {}
    for line in lines:
        ts = _short_iso_ts(line)
        m = _RUN_CONSUMED_RE.search(line)
        if ts is None or m is None or m.group(1) in exclude:
            continue
        wall = parse_systemd_duration(m.group(2))
        if wall is None:
            continue
        runs.setdefault(_run_family(m.group(1)), []).append(
            BatchRunWindow(m.group(1), ts - timedelta(seconds=wall), ts)
        )
    return sorted(
        (
            r
            for unit_runs in runs.values()
            if len(unit_runs) <= BATCH_RUN_MAX_N
            for r in unit_runs
            if (r.end - r.start).total_seconds() <= BATCH_RUN_MAX_S
        ),
        key=lambda r: r.start,
    )


def read_batch_run_windows(hours: int = STREAMFLOW_WINDOW_H) -> list[BatchRunWindow] | str:
    text = _journal_hourly(
        [
            "--utc",
            r"--grep=\.(service|scope): Consumed .* wall clock time",
            "-o",
            "short-iso",
        ],
        hours,
    )
    if text is None:
        return "unreadable"
    return parse_batch_run_windows(text)


# The same pairing found a second interval under the first one. The two longest
# QA-window flushes of the week (12-01 25.8 s, 12-03 22.6 s) each ALSO overlap
# a long write burst of the poly sweep on `hyxlab.duckdb` -- another file on
# the same device -- of 142 s and 94 s, the week's two longest. A burst alone
# is not it: on a quiet morning (11-25 08:21Z, 08:24Z; 65 s and 73 s) the
# stream's worst flush in the period moved 1.9 -> 3.4 s. Whether QA slows both
# or the two together make the 20 s is not separable from the journal, so the
# row prints both overlaps and claims neither as the cause.

#: `[poly] long flush: held 94.2s after ...` (the poly sweep's own flush) and
#: `[burst] long write burst: held hyxlab.duckdb 53.5s [...]` (`writer_burst`).
_SWEEP_BURST_RE = re.compile(
    r" \[(poly)\] long flush: held ([0-9.]+)s| \[(burst)\] long write burst: held \S+ ([0-9.]+)s"
)


# Each sweep prints its OWN hold only past its own floor, and the floors differ:
# `poly_sweep.LONG_FLUSH_S` is 60 s, `sweep.LONG_BURST_S` 30. A poly flush that
# held `writer.lock` for 51 s (12-03 10:33:58Z) printed nothing, and the 16.0 s
# stream flush under it read `overlap(s) none -- chase those` on two passes.
# The hold was in the journal all along, from the other side: the Kalshi sweep
# queued behind it prints `sweep._note_lock_wait`'s line when the flock is WON,
# so [print - queued, print] is a span somebody else held the writer lock.
# A witness of last resort -- it exists only when another writer was waiting --
# so it is consulted only for a flush no sweep's own line covers.
#: `[burst] long lock wait: queued 51.1s on writer.lock; last holder
#: hyxlab-poly-sweep.service pid=3433422 since 2026-12-03T10:33:58.420579+00:00`
_LOCK_WAIT_RE = re.compile(
    r" \[burst\] long lock wait: queued ([0-9.]+)s on \S+; last holder (\S*)"
)
#: The units whose bursts queue on `data/writer.lock` and print that line.
LOCK_WAIT_UNITS = (
    "hyxlab-sweep.service",
    "hyxlab-poly-sweep.service",
    "hyxlab-breadth.service",
    "hyxlab-tradepass.service",
)


@dataclass(frozen=True)
class SweepBurst:
    tag: str
    end: datetime
    held_s: float
    #: Set on a queuer's `long lock wait` line only: the unit it queued behind
    #: ("" when the holder record named none). `held_s` is then the QUEUE, a
    #: lower bound on the holder's hold.
    behind: str | None = None

    @property
    def label(self) -> str:
        if self.behind is None:
            return f"[{self.tag}]"
        return f"[lock wait behind {self.behind or 'an unrecorded holder'}]"


def parse_sweep_bursts(lines: list[str] | str) -> list[SweepBurst]:
    """Pure: the sweeps' own long-burst lines (`-o short-iso`), each printed
    when its hold on the archive ENDS."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    out = []
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        m = _SWEEP_BURST_RE.search(line)
        if m is not None:
            out.append(SweepBurst(m.group(1) or m.group(3), ts, float(m.group(2) or m.group(4))))
            continue
        w = _LOCK_WAIT_RE.search(line)
        if w is not None:
            unit = w.group(2) if w.group(2).endswith(".service") else ""
            out.append(SweepBurst("lock wait", ts, float(w.group(1)), behind=unit))
    return out


def read_sweep_bursts(hours: int = STREAMFLOW_WINDOW_H) -> list[SweepBurst] | str:
    text = _journal_hourly(
        [
            *[a for u in LOCK_WAIT_UNITS for a in ("-u", u)],
            "--utc",
            "--grep=long flush: held|long write burst: held|long lock wait: queued",
            "-o",
            "short-iso",
        ],
        hours,
    )
    if text is None:
        return "unreadable"
    return parse_sweep_bursts(text)


def _sweep_burst_clause(
    long_at: tuple[tuple[datetime, float], ...], bursts: list[SweepBurst] | str | None
) -> tuple[str, set[int]]:
    """The clause and the indexes of the long flushes that overlap a burst."""
    if bursts is None:
        return "", set()
    if isinstance(bursts, str):
        return "; overlap with the sweeps' write bursts UNREAD (journal unreadable)", set()
    hit: set[int] = set()
    seen: list[SweepBurst] = []
    for i, (end, held) in enumerate(long_at):
        start = end - timedelta(seconds=held)
        over = [b for b in bursts if start < b.end and end > b.end - timedelta(seconds=b.held_s)]
        # A holder's own line outranks a queuer's line about the same hold.
        own = [b for b in over if b.behind is None]
        for b in own or over:
            hit.add(i)
            if b not in seen:
                seen.append(b)
    if not hit:
        return "", hit
    named = ", ".join(
        f"{b.label} {b.held_s:.0f} s ending {b.end:%m-%d %H:%M:%SZ}" for b in seen[:3]
    )
    more = f", +{len(seen) - 3} more" if len(seen) > 3 else ""
    return (
        f"; {len(hit)} of them overlap a sweep's long write burst on the same device"
        f" ({named}{more}: not sufficient alone, #270)",
        hit,
    )


def _named_runs(by_run: dict[BatchRunWindow, int]) -> str:
    # To the NEAREST minute: the start is the end's stamp minus a wall clock
    # printed to the millisecond, so a run started on its 10:00:00 slot reads
    # 09:59:59.7 and would print as 09:59Z.
    half = timedelta(seconds=30)
    return ", ".join(
        f"{r.unit} {r.start + half:%m-%d %H:%MZ}-{r.end + half:%H:%MZ}"
        + (f" x{n}" if n > 1 else "")
        for r, n in sorted(by_run.items(), key=lambda kv: kv[0].start)
    )


def long_flush_overlap_clause(
    long_at: tuple[tuple[datetime, float], ...],
    runs: list[BatchRunWindow] | str | None,
    bursts: list[SweepBurst] | str | None = None,
) -> str:
    """`; N of them overlap a batch run of ours (...); J of them overlap a
    batch run that is not a hyxlab unit (...), P of those under a run of ours
    as well; K of them overlap a sweep's long write burst (...); M overlap
    none`. Empty when there is no long flush or the caller read no runs; an
    unreadable journal is said, never counted as "overlap none"."""
    if not long_at or runs is None:
        return ""
    if isinstance(runs, str):
        return "; overlap with our own batch runs UNREAD (journal unreadable)"
    burst_clause, in_burst = _sweep_burst_clause(long_at, bursts)
    by_run: dict[BatchRunWindow, int] = {}
    by_other: dict[BatchRunWindow, int] = {}
    paired = alone = 0
    for i, (end, held) in enumerate(long_at):
        start = end - timedelta(seconds=held)
        # A run shorter than the hold is not an address for it.
        hits = [
            r
            for r in runs
            if start < r.end and end > r.start and (r.end - r.start).total_seconds() >= held
        ]
        own = [r for r in hits if r.ours]
        other = [r for r in hits if not r.ours]
        # The SHORTEST overlapping run of each kind: the narrowest window is
        # the address.
        if own:
            best = min(own, key=lambda r: r.end - r.start)
            by_run[best] = by_run.get(best, 0) + 1
        if other:
            best = min(other, key=lambda r: r.end - r.start)
            by_other[best] = by_other.get(best, 0) + 1
            paired += bool(own)
        if not hits:
            alone += i not in in_burst
    other_clause = ""
    if by_other:
        both = (
            f", {paired} of those under a run of ours as well -- there the cost is the"
            " pair's (mistakes #275)"
            if paired
            else ""
        )
        other_clause = (
            f"; {sum(by_other.values())} of them overlap a batch run that is not a hyxlab"
            f" unit ({_named_runs(by_other)}){both}"
        )
    if not by_run and not by_other and not in_burst:
        return (
            f"; none of them overlaps a batch run of ours (up to {BATCH_RUN_MAX_S / 60:.0f} min)"
            f"{burst_clause}"
        )
    rest = f"; {alone} overlap(s) none -- chase those" if alone else "; none left to chase"
    if not by_run:
        return f"; none of them overlaps a batch run of ours{other_clause}{burst_clause}{rest}"
    return (
        f"; {sum(by_run.values())} of them overlap a batch run of ours ({_named_runs(by_run)}:"
        f" a measured daily cost of that run, mistakes #270){other_clause}{burst_clause}{rest}"
    )


# --- STREAMRX: whole-path silences, from the stats line's `rx_gap` ------------
# The stream daemon publishes `rx_gap=<longest s>/<silences >= 2 s>` per 300 s
# period since 2026-11-21 (mistakes #226): the longest time NO connection
# delivered a frame. A stall of the whole path under the 40 s keepalive drops
# no socket and loses no row, so nothing else in this digest sees it -- the
# first 35 min of the instrument carried the box's own WiFi scan in 7 periods
# of 7 at 4.3-7.0 s, and a clean period reads ~0.25. This row counts the
# periods whose longest silence reached `STREAMRX_STALL_S`, with the late
# event-loop wakes in those same periods beside them: a stalled LOOP reads as
# a silence too, and `loop_lag` is what tells the two apart.

#: A period's longest silence at or over this is a whole-path stall. The
#: scan's silences split in two when a few frames get through (4.3 and 4.5 s
#: on 11-21 15:32Z and 15:48Z, under the daemon's own 5 s line threshold),
#: so the bar is 4 s; ordinary periods sit at 0.25-2.0.
STREAMRX_STALL_S = 4.0
#: The stats cadence, and the longest spacing still read as ONE period (the
#: widest observed in 24h is 319 s; the loop sleeps 300 and then works).
STREAMRX_PERIOD_S = 300.0
STREAMRX_PERIOD_MAX_S = 360.0
_STREAMRX_RE = re.compile(r" loop_lag=([0-9.]+)/(\d+) rx_gap=([0-9.]+)/(\d+) ")


@dataclass(frozen=True)
class StreamRx:
    #: Periodic stats lines in the window, and how many carry `rx_gap`.
    lines: int
    carrying: int
    #: Periods whose longest silence reached STREAMRX_STALL_S, and when the
    #: first and last of them closed.
    stalled: int
    first_at: datetime | None
    last_at: datetime | None
    worst_s: float
    worst_at: datetime | None
    #: Wakes >= 1 s late the daemon counted in the STALLED periods only.
    late_wakes_in_stalled: int
    #: Stalled periods per clock hour (UTC), busiest first is the caller's job.
    by_hour: tuple[tuple[datetime, int], ...]
    #: Every carrying period as (start, end, longest silence), epoch seconds:
    #: what HOSTNET reads an offline episode against (`episode_alive_gap`).
    periods: tuple[tuple[float, float, float], ...] = ()


def parse_stream_rx(lines: list[str] | str, stall_s: float = STREAMRX_STALL_S) -> StreamRx | None:
    """Pure: the unit's `-o short-iso` lines -> the window's reading, or None
    when it holds no periodic stats line."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    n_lines = carrying = stalled = late = 0
    worst, worst_at, first_at, last_at = 0.0, None, None, None
    hours: dict[datetime, int] = {}
    periods: list[tuple[float, float, float]] = []
    prev: float | None = None
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None or not _STREAMFLOW_LINE_RE.search(line):
            continue
        n_lines += 1
        end = ts.timestamp()
        # A period opens at the previous stats line. One longer than the
        # cadence allows is a restart (or a lost line): the counter knows
        # only the nominal tail of it, and the rest is covered by nothing.
        opened = prev if prev is not None and end - prev <= STREAMRX_PERIOD_MAX_S else None
        prev = end
        m = _STREAMRX_RE.search(line)
        if not m:
            continue
        carrying += 1
        gap = float(m.group(3))
        periods.append((end - STREAMRX_PERIOD_S if opened is None else opened, end, gap))
        if gap > worst:
            worst, worst_at = gap, ts
        if gap >= stall_s:
            stalled += 1
            late += int(m.group(2))
            first_at = first_at or ts
            last_at = ts
            hour = ts.replace(minute=0, second=0, microsecond=0)
            hours[hour] = hours.get(hour, 0) + 1
    if n_lines == 0:
        return None
    return StreamRx(
        n_lines,
        carrying,
        stalled,
        first_at,
        last_at,
        worst,
        worst_at,
        late,
        tuple(sorted(hours.items())),
        tuple(periods),
    )


def read_stream_rx(
    unit: str = STREAMFLOW_UNIT, hours: int = STREAMFLOW_WINDOW_H
) -> StreamRx | None | str:
    text = _journal_hourly(
        [
            "-u",
            unit,
            "--utc",
            r"--grep=\((last flush [0-9]+ rows|flushed [0-9]+ this round)\)",
            "-o",
            "short-iso",
        ],
        hours,
    )
    if text is None:
        return "unreadable"
    return parse_stream_rx(text)


def stream_rx_line(rx: StreamRx | None | str, hours: int = STREAMFLOW_WINDOW_H) -> str:
    """Render the reading. Lines from before the daemon carried the clause
    hold no reading and are never counted as clean periods."""
    if rx == "unreadable":
        return f"{hours}h: journal unreadable"
    if rx is None:
        return f"{hours}h: no stats lines (unit down the whole window, or the journal rotated)"
    assert isinstance(rx, StreamRx)
    if rx.carrying == 0:
        return (
            f"{hours}h: whole-path silences UNMEASURED -- none of {rx.lines} stats line(s) "
            "carries rx_gap (daemon on pre-#226 code)"
        )
    cover = "" if rx.carrying == rx.lines else f" of {rx.lines} stats lines"
    bar = f"{STREAMRX_STALL_S:.0f} s"
    wat = "?" if rx.worst_at is None else f"{rx.worst_at:%m-%d %H:%MZ}"
    worst = f"longest {rx.worst_s:.1f} s (in the period ending {wat})"
    if rx.stalled == 0:
        return (
            f"{hours}h: no frame-less stretch of {bar} or more on all connections in "
            f"{rx.carrying} period(s){cover} | {worst}"
        )
    assert rx.first_at is not None and rx.last_at is not None
    busiest = max(rx.by_hour, key=lambda h: h[1])
    cause = (
        "0 late loop wakes in those periods (the path, not the loop)"
        if rx.late_wakes_in_stalled == 0
        else f"{rx.late_wakes_in_stalled} late loop wake(s) in those periods -- read loop_lag "
        "there before blaming the path"
    )
    return (
        f"{hours}h: STALLS: {rx.stalled} of {rx.carrying} period(s){cover} held a frame-less "
        f"stretch of {bar} or more on all connections ({rx.stalled / rx.carrying:.0%}), "
        f"{rx.first_at:%m-%d %H:%MZ}..{rx.last_at:%m-%d %H:%MZ}, busiest hour "
        f"{busiest[0]:%m-%d %H}Z with {busiest[1]} | {worst} | {cause}"
    )


def read_stream_hold(
    unit: str = STREAMFLOW_UNIT, hours: int = STREAMFLOW_WINDOW_H
) -> StreamHold | None | str:
    text = _journal_hourly(
        [
            "-u",
            unit,
            "--utc",
            r"--grep=\((last flush [0-9]+ rows|flushed [0-9]+ this round)\)|long flush: held",
            "-o",
            "short-iso",
        ],
        hours,
    )
    if text is None:
        return "unreadable"
    return parse_stream_hold(text)


def stream_hold_line(
    hold: StreamHold | None | str,
    hours: int = STREAMFLOW_WINDOW_H,
    runs: list[BatchRunWindow] | str | None = None,
    bursts: list[SweepBurst] | str | None = None,
) -> str:
    """Render the reading. An unmeasured window says so and never prints a
    zero: lines written before the daemon carried the clause hold no reading,
    and a period in which no flush opened the file has no per-flush figure.
    `runs` (`read_batch_run_windows`) adds which long flushes overlap a batch
    run of ours; None leaves the clause out."""
    if hold == "unreadable":
        return f"{hours}h: journal unreadable"
    if hold is None:
        return f"{hours}h: no stats lines (unit down the whole window, or the journal rotated)"
    assert isinstance(hold, StreamHold)
    if hold.carrying == 0:
        return (
            f"{hours}h: own hold on hyxstream.duckdb UNMEASURED -- none of {hold.lines} stats "
            "line(s) carries flush_hold (daemon on pre-#211 code)"
        )
    span_s = hold.carrying * STREAMFLOW_PERIOD_S
    cover = (
        ""
        if hold.carrying == hold.lines
        else f" ({hold.carrying} of {hold.lines} stats lines carry it)"
    )
    if hold.flushes == 0:
        head = f"{hours}h: own hold on hyxstream.duckdb: no flush opened the file{cover}"
    else:
        head = (
            f"{hours}h: own hold on hyxstream.duckdb: {hold.held_s / hold.flushes:.2f} s/flush "
            f"over {hold.flushes:,} flushes = {hold.held_s / span_s:.1%} duty across "
            f"{hold.carrying} stats line(s){cover}"
        )
    at = "?" if hold.worst_at is None else f"{hold.worst_at:%m-%d %H:%MZ}"
    worst = f"worst flush {hold.worst_s:.1f} s (in the period ending {at})"
    if hold.long_n:
        lat = "?" if hold.long_worst_at is None else f"{hold.long_worst_at:%m-%d %H:%M:%SZ}"
        longs = (
            f"LONG: {hold.long_n} flush(es) held a whole {STREAMHOLD_LONG_S:.0f} s period or "
            f"more, longest {hold.long_worst_s:.1f} s at {lat}"
            f"{long_flush_overlap_clause(hold.long_at, runs, bursts)}"
        )
    else:
        longs = f"no flush held a whole {STREAMHOLD_LONG_S:.0f} s period"
    return f"{head} | {worst} | {longs}{_stream_hold_steps(hold)}"


def _stream_hold_steps(hold: StreamHold) -> str:
    """` | by step ...`: seconds per flush for each part of the hold, over
    the lines that carry the split, and what the parts leave unexplained.
    Empty when no line carries it or none of those flushes opened the file."""
    if hold.steps_s is None or hold.steps_flushes == 0:
        return ""
    n = hold.steps_flushes
    parts = ", ".join(
        f"{name} {s / n:.2f}" for name, s in zip(STREAMHOLD_STEPS, hold.steps_s, strict=True)
    )
    # Clamped: the daemon rounds the total to 0.1 s and the parts to 0.01 s,
    # so the difference can land a hair under zero and print `-0.00`.
    rest = max(0.0, (hold.steps_held_s - sum(hold.steps_s)) / n)
    return f" | by step, s/flush over {n:,} flushes: {parts}, other {rest:.2f}"


def _k(n: int) -> str:
    return f"{n / 1000:.0f}k" if n >= 10_000 else f"{n:,}"


def _split(r: FlowRound) -> str:
    return (
        f"books {_k(r.by_key['kalshi_books_events'])}, ticker {_k(r.by_key['kalshi_ticker'])}, "
        f"trades {_k(r.by_key['kalshi_trades'])}, poly {_k(r.by_key['poly_events'])}"
    )


def _naive_utc(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(tzinfo=None) if t.tzinfo is not None else t


def closure_note(start: datetime, end: datetime) -> tuple[str, bool]:
    """Where [start, end] sits against Kalshi's published Thursday closure:
    (clause, wholly_inside). The venue shuts 03:00-05:00 US Eastern every
    Thursday and the stream reads it as dead air; the 11-05 and 11-12 08:15Z
    passes each re-derived that from three transports before the digest said
    it (mistakes #182). Judged against the window QA EXCUSES (the closure
    plus `qa.KALSHI_MAINT_PAD_H` each side), printed with the closure's own
    hours; a span only partly inside says how much is outside, because that
    part is ours to explain. No overlap -> ("", False)."""
    a, b = _naive_utc(start), _naive_utc(end)
    pad = timedelta(hours=KALSHI_MAINT_PAD_H)
    for w0, w1 in kalshi_closure_windows(a, b):
        c0, c1 = w0 + pad, w1 - pad
        if b <= w0 or a >= w1:
            continue
        name = f"Kalshi's Thursday closure {c0:%H:%M}-{c1:%H:%M}Z"
        outside = max(0.0, (w0 - a).total_seconds()) + max(0.0, (b - w1).total_seconds())
        if outside <= 0:
            return f" -- inside {name} (venue shut, QA excuses {w0:%H}-{w1:%H}Z)", True
        return (
            f" -- overlaps {name} but {_mins(outside)} of it is outside "
            f"the {w0:%H}-{w1:%H}Z QA excuses",
            False,
        )
    return "", False


def _ts_utc(t: datetime) -> float:
    return (t if t.tzinfo is not None else t.replace(tzinfo=UTC)).timestamp()


def _offline_s(net: list[tuple[float, float]] | None, start: datetime, end: datetime) -> float:
    """Seconds of [start, end] the uplink had no path, per HOSTNET's spans."""
    a, b = _ts_utc(start), _ts_utc(end)
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in net or [])


def stream_flow_line(
    flow: StreamFlow | None | str,
    hours: int = STREAMFLOW_WINDOW_H,
    net: list[tuple[float, float]] | None = None,
) -> str:
    """Render the reading. `net` is HOSTNET's no-path spans (`net_dead_spans`):
    a dead episode, LOW round or dead tick that overlaps one says so, because
    the ops rule "read HOSTNET before chasing a DEAD-AIR row" was a sentence
    until 2026-11-20 and the 16:56:31Z dead tick printed with no cause one
    line under the roam that made it (mistakes #221). `None` = not cross-read,
    and nothing is claimed either way. Shapes: the window's rounds and medians, then the
    dead episodes (span bounds, GAP lines), the LOW rounds (share of the
    median with the channel split), and the dead last-tick INSTANTS; `no
    round under ...` / `no dead tick` when clean; `no stats lines` when the
    window is empty; `journal unreadable`."""
    if flow == "unreadable":
        return f"{hours}h: journal unreadable"
    if flow is None:
        return (
            f"{hours}h: fewer than two stats lines "
            "(unit down the whole window, or the journal rotated)"
        )
    assert isinstance(flow, StreamFlow)
    widest = "?" if flow.sample_gap_max_s is None else f"{flow.sample_gap_max_s:.0f}"
    head = (
        f"{hours}h: {flow.rounds} rounds, median {flow.median_received:,} events received/round, "
        f"median last tick {flow.median_tick:,} rows (stats every {STREAMFLOW_PERIOD_S:.0f} s nominal, "
        f"widest {widest} s)"
    )
    dead_pct = f"{STREAMFLOW_DEAD_FRAC:.0%}"
    low_pct = f"{STREAMFLOW_LOW_FRAC:.0%}"
    parts: list[str] = []
    if flow.dead:
        eps = []
        excused = []
        for ep in flow.dead:
            shares = ", ".join(
                f"{r.received / max(flow.median_received, 1):.0%}" for r in ep.rounds
            )
            # The first dead round BEGAN one period before the line closing it.
            note, inside = closure_note(ep.first - timedelta(seconds=ep.period_s), ep.last)
            excused.append(inside)
            off = _offline_s(net, ep.first - timedelta(seconds=ep.period_s), ep.last)
            if off > 0:
                note += f" -- uplink had no path for {_mins(off)} of it (HOSTNET)"
            eps.append(
                f"{ep.first:%m-%d %H:%M}Z..{ep.last:%H:%M}Z {len(ep.rounds)} round(s) ({shares}): "
                f"dead air {_mins(ep.dead_lower_s)}..{_mins(ep.dead_upper_s)}, GAP lines {ep.gaps}"
                f"{note}"
            )
        total = sum(len(ep.rounds) for ep in flow.dead)
        # The alarm word is kept for dead air nobody scheduled.
        word = "VENUE-CLOSED" if all(excused) else "DEAD-AIR"
        parts.append(
            f"{word} {total} round(s) under {dead_pct} in {len(flow.dead)} episode(s): "
            + "; ".join(eps)
        )
    else:
        parts.append(f"no round under {dead_pct}")
    period = timedelta(seconds=STREAMFLOW_PERIOD_S)
    tick = timedelta(seconds=STREAMFLOW_TICK_PAD_S)
    if flow.low:
        lows = "; ".join(
            f"{r.at:%m-%d %H:%M}Z {r.received / max(r.local, 1):.0%} of its neighbours "
            f"({r.received / max(flow.median_received, 1):.0%} of the day; {_split(r)}; "
            f"GAP lines {r.gaps_in_period} in round, {r.gaps_after} next"
            + (
                f"; uplink had no path for {_mins(off)} of the round (HOSTNET))"
                if (off := _offline_s(net, r.at - period, r.at)) > 0
                else ")"
            )
            for r in flow.low
        )
        parts.append(f"LOW {len(flow.low)} round(s) under {low_pct} of their neighbours: {lows}")
    else:
        parts.append(f"no round under {low_pct} of its neighbours")
    if flow.dead_ticks:
        ticks = ", ".join(f"{r.at:%H:%M:%S}Z {r.last_tick} rows" for r in flow.dead_ticks)
        closed = sum(1 for r in flow.dead_ticks if closure_note(r.at, r.at)[1])
        parts.append(
            f"last tick dead (under {dead_pct} of the tick median) at "
            f"{len(flow.dead_ticks)} instant(s): {ticks}"
            + (f" ({closed} inside Kalshi's Thursday closure window)" if closed else "")
            + (
                f" ({offn} within {STREAMFLOW_TICK_PAD_S:.0f} s of a HOSTNET no-path span)"
                if (
                    offn := sum(
                        1 for r in flow.dead_ticks if _offline_s(net, r.at - tick, r.at + tick) > 0
                    )
                )
                else ""
            )
        )
    else:
        parts.append("no dead last tick")
    parts.append(_starved_clause(flow))
    return f"{head} | " + " | ".join(parts)


def _starved_clause(flow: StreamFlow) -> str:
    """One channel under a quarter of its own median while the total held --
    the reading a sum cannot give (mistakes #228). Names the span, the worst
    round and whether the newest round is still under."""
    pct = f"{STREAMFLOW_STARVED_FRAC:.0%}"
    if not flow.starved:
        return (
            f"no channel under {pct} of its own median for {STREAMFLOW_STARVED_MIN_ROUNDS} "
            "round(s) while the total held"
        )
    out = []
    for st in flow.starved:
        worst = min(st.rounds, key=lambda r: r.by_key[st.key])
        now_share = st.newest.by_key[st.key] / max(st.median, 1)
        still = (
            f"STILL at {now_share:.0%} in the newest round ({st.newest.at:%H:%M}Z)"
            if now_share < STREAMFLOW_STARVED_FRAC
            else f"back to {now_share:.0%} in the newest round ({st.newest.at:%H:%M}Z)"
        )
        out.append(
            f"{st.key} in {len(st.rounds)} round(s) {st.rounds[0].at:%m-%d %H:%M}Z.."
            f"{st.rounds[-1].at:%H:%M}Z (median {st.median:,}/round, worst "
            f"{worst.by_key[st.key]:,} at {worst.at:%H:%M}Z), {still}"
        )
    return (
        f"CHANNEL STARVED under {pct} of its own median while the total held: "
        + "; ".join(out)
        + " -- the bar is this window's own median, which a long starvation lowers: "
        "the connection's timeouts are the STREAMPING row"
    )


# --- STREAMPING: which connection is dying of `keepalive ping timeout` --------
# STREAMFLOW's starved clause reads a channel against the window's OWN median,
# and a starvation that outlasts half the window becomes the median: measured
# 2026-11-22 02:15Z, nine hours into the ticker's, the clause printed `back to
# 105% in the newest round` (median 229,435 -> 175,977 a round) while that
# connection timed out in 24-29 distinct minutes of every half hour and a
# fresh probe connection lagged 24 s behind the venue inside 32 s (mistakes
# #230). The timeouts are the direct reading and five passes counted them by
# hand. This row counts them per connection by DISTINCT MINUTE: a roam or an
# outage is every connection once in one minute (26 lines, mistakes #221), a
# starved connection is one line in nearly every minute -- so minutes in which
# `STREAMPING_WHOLE_PATH_CONNS` or more connections timed out together are
# counted apart and charged to no connection.

#: Distinct connections timing out in one clock minute at or over this is the
#: whole path, not a connection (a roam drops all ~26; on 11-21 the starved
#: path took at most the ticker and one or two books shards in a minute).
STREAMPING_WHOLE_PATH_CONNS = 10
#: The newest stretch a connection is judged on, and the distinct minutes of
#: it a connection must time out in to be named starved NOW (11-21: 42-58 of
#: 60 for the ticker, 0-6 for every books shard but one).
STREAMPING_RECENT_MIN = 60
STREAMPING_STARVED_MIN = 15
_STREAMPING_RE = re.compile(r"\] \d\d:\d\d:\d\d ([\w-]+): \w+: .*keepalive ping timeout")


@dataclass(frozen=True)
class ConnPing:
    label: str
    #: Its timeout lines in the window, whole-path minutes included.
    lines: int
    #: Distinct minutes it timed out in, whole-path minutes left out, with the
    #: first and last of them.
    own_minutes: int
    first_at: datetime | None
    last_at: datetime | None
    #: Of those, the ones inside the newest `STREAMPING_RECENT_MIN` minutes.
    recent_minutes: int


@dataclass(frozen=True)
class StreamPing:
    lines: int
    whole_path_minutes: int
    #: Every connection with a timeout line, most own minutes first.
    conns: tuple[ConnPing, ...]
    #: The whole-path minutes themselves (each minute's start, epoch seconds),
    #: oldest first: what HOSTNET pairs a lost DHCP lease against.
    whole_minutes: tuple[float, ...] = ()


def parse_stream_ping(
    lines: list[str] | str,
    now: datetime,
    whole_path_conns: int = STREAMPING_WHOLE_PATH_CONNS,
    recent_min: int = STREAMPING_RECENT_MIN,
) -> StreamPing:
    """Pure: the unit's `-o short-iso` lines -> timeouts per connection by
    distinct minute. An empty window is a reading (zero), not an absence."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    by_label: dict[str, list[datetime]] = {}
    for line in lines:
        ts = _short_iso_ts(line)
        m = _STREAMPING_RE.search(line)
        if ts is None or not m:
            continue
        by_label.setdefault(m.group(1), []).append(ts.replace(second=0, microsecond=0))
    in_minute: dict[datetime, set[str]] = {}
    for label, mins in by_label.items():
        for minute in mins:
            in_minute.setdefault(minute, set()).add(label)
    whole = {minute for minute, labels in in_minute.items() if len(labels) >= whole_path_conns}
    recent_from = now - timedelta(minutes=recent_min)
    conns = []
    for label, mins in by_label.items():
        own = sorted(set(mins) - whole)
        conns.append(
            ConnPing(
                label,
                len(mins),
                len(own),
                own[0] if own else None,
                own[-1] if own else None,
                sum(1 for minute in own if minute >= recent_from),
            )
        )
    conns.sort(key=lambda c: (-c.own_minutes, c.label))
    return StreamPing(
        sum(len(v) for v in by_label.values()),
        len(whole),
        tuple(conns),
        tuple(sorted(minute.timestamp() for minute in whole)),
    )


def read_stream_ping(
    now: datetime, unit: str = STREAMFLOW_UNIT, hours: int = STREAMFLOW_WINDOW_H
) -> StreamPing | str:
    text = _journal_hourly(
        ["-u", unit, "--utc", "--grep=keepalive ping timeout", "-o", "short-iso"], hours
    )
    if text is None:
        return "unreadable"
    return parse_stream_ping(text, now)


def stream_ping_line(ping: StreamPing | str, hours: int = STREAMFLOW_WINDOW_H) -> str:
    """Render the reading: the whole-path minutes, every connection starved
    now, and the worst of the rest so a starvation that ended stays legible."""
    if ping == "unreadable":
        return f"{hours}h: journal unreadable"
    assert isinstance(ping, StreamPing)
    if ping.lines == 0:
        return f"{hours}h: no keepalive ping timeout on any connection"
    head = f"{hours}h: {ping.lines:,} keepalive ping timeout(s) on {len(ping.conns)} connection(s)"
    whole = (
        f"{ping.whole_path_minutes} minute(s) with {STREAMPING_WHOLE_PATH_CONNS} or more "
        "connections at once (the whole path: a roam or an outage), charged to no connection"
    )

    def one(c: ConnPing) -> str:
        if c.first_at is None or c.last_at is None:
            return f"{c.label} only inside whole-path minutes"
        return (
            f"{c.label} in {c.own_minutes:,} distinct minute(s) of its own "
            f"{c.first_at:%m-%d %H:%MZ}..{c.last_at:%m-%d %H:%MZ}, {c.recent_minutes} of the "
            f"last {STREAMPING_RECENT_MIN} min"
        )

    now_starved = [c for c in ping.conns if c.recent_minutes >= STREAMPING_STARVED_MIN]
    rest = [c for c in ping.conns if c not in now_starved]
    parts = [head, whole]
    if now_starved:
        parts.append("CONNECTION STARVED NOW: " + "; ".join(one(c) for c in now_starved))
    else:
        parts.append(
            f"no connection timing out in {STREAMPING_STARVED_MIN} or more of the last "
            f"{STREAMPING_RECENT_MIN} min"
        )
    if rest:
        lead = f"most of the other {len(rest)}" if now_starved else "most"
        parts.append(f"{lead}: {one(rest[0])}")
    return " | ".join(parts)


# --- STREAMLAG: how late the stream's rows were RECEIVED, hour by hour --------
# Every row above counts frames, timeouts or silences; none says the frames
# that did land were on time. On 2026-11-21 17Z..11-22 03Z they were a median
# 0.8-2.3 s late for eleven hours with every count row readable as a busy
# evening (mistakes #231), and the reading existed only as a by-hand
# `collector.rawlag` run. The 5-minute collector now ledgers each closed
# trades and ticker hour (`rawlag.record_closed`); this row reads the last
# `STREAMLAG_HOURS` closed hours of that ledger through the one renderer in
# `hyxlab.lagledger`, and adds the newest measured hour so "is it late NOW"
# is not read off a 24 h count. An hour with no ledger line prints as
# unmeasured -- the raw copy yields the disk under 6 GB free (#227).
STREAMLAG_HOURS = 24
STREAMLAG_CHANNELS = ("trades", "ticker")


def stream_lag_line(rows: dict, now: datetime) -> str:
    """The one renderer for the STREAMLAG line: pure over the ledger's rows."""
    end = now.astimezone(UTC).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=STREAMLAG_HOURS)
    parts = []
    for ch in STREAMLAG_CHANNELS:
        span = lagledger.span_lag(start, end, rows, channel=ch)
        text = lagledger.span_text(span)
        if span.measured:
            new = span.measured[-1]
            state = "LATE NOW" if new.p50_s >= span.late_p50_s else "on time"
            text += (
                f"; newest measured {new.hour:%m-%d %H}Z p50 {new.p50_s:.2f} / p99"
                f" {new.p99_s:.2f} s ({state})"
            )
        parts.append(text)
    return f"{STREAMLAG_HOURS}h: " + " | ".join(parts)


# --- SHADOWHOLD: the shadow's hold on the stream archive, and its climb ------
# Measured 2026-11-09 (status 20:15Z pass): `hyxlab-shadow`'s per-poll
# read-only hold on `hyxstream.duckdb` was 0.085 s on 10-20 and 0.43 s on
# 11-09, a steady climb that began at the 10-23 coverage expansion and never
# stopped, while the stream's `flush FAILED` lines (its 15 s flush refused by
# the shadow's 20 s poll) went 22/day -> 150/day. No digest line named either.
# The attach is a flat ~0.02 s; a count-only probe showed a ~0.27 s CONSTANT
# per poll independent of rows returned (the scan's setup over a 9.0B-row
# table then thought to grow ~100M rows/day -- see SHADOWHOLD_LIVE_DB), plus ~0.8 us per row fetched -- so the
# climb is the ARCHIVE's size, not the poll's. The shadow publishes the
# reading itself (`stream_holds={...}` on every 300 s line: `held_n`,
# `held_s_total`, cumulative); this line differences it, so a hold that
# climbs is read as the alarm it is (the #167 rule for `budget_frac`).
SHADOWHOLD_UNIT = "hyxlab-shadow.service"
SHADOWHOLD_WINDOW_H = 7 * 24
#: The recent reading is over this many hours of lines (the oldest reading
#: is the first as-many hours the window holds).
SHADOWHOLD_RECENT_H = 6
#: now / oldest at or above this is a CLIMB.
SHADOWHOLD_CLIMB_RATIO = 1.25
#: One 300 s line carrying at least this share of a span's held seconds is an
#: EVENT inside the span, not the per-attach constant the climb is about, and
#: the ratio is taken without it. A 6 h span is 72 lines (1.4% each). Measured
#: 2026-11-15 02:15Z: the line read `0.752 s/poll, x1.57 = CLIMB` where eleven
#: of twelve hours sat at 0.52-0.61; one 64.6 s hold at 11-14 22:02Z, the
#: shadow stalled under the host's global OOM (mistakes #198), was 25% of the
#: span's 257 s. A mean is one number for two populations (#94's shape).
SHADOWHOLD_EVENT_SHARE = 0.10
_SHADOWHOLD_LINE_RE = re.compile(r"python\[(\d+)\]: \[shadow\] .* stream_holds=(\{.*\})\s*$")
_FLUSH_FAILED_RE = re.compile(r"\[streamd\] \S+ flush FAILED \(.*?\bPID (\d+)\b")


#: The archive's size is read from files, never an attach: the live file's
#: `st_size` now and each rotated backup slot's (`st_size` at its mtime -- a
#: reflink reports the full size of the file it copied, which is the number
#: wanted here). Measured 2026-11-16: the 0.27 s "constant" of 11-09 follows
#: the FILE, not the "~100M rows/day" written above -- the stats line receives
#: ~650M events/day since the 10-23 expansion and the file grew 273 -> 352 GB
#: over the six slots 11-10..11-16 (x1.29) while the hold went 0.47 -> 0.63
#: s/poll (x1.34): 1.72 vs 1.79 ms per GB. So a CLIMB that matches the file is
#: the known mechanism (#169) and one that outruns it is something new.
SHADOWHOLD_LIVE_DB = "data/hyxstream.duckdb"
SHADOWHOLD_BACKUP_UNIT = "scripts/systemd/hyxlab-backup.service"
#: A size outside the slots' span is extrapolated from the two nearest points
#: for at most this long (seven daily slots reach 6.4-7.4 days back, the
#: window's first span starts 7 days back); past it the size is unread.
SHADOWHOLD_SIZE_EXTRAPOLATE_H = 24.0
#: Hold per GB now / at the window's start at or above this, on a CLIMB, is a
#: climb the archive's growth does not account for. The climb's own ratio:
#: replayed 2026-11-16 at five instants three hours apart, hold per GB read
#: x0.93, x0.94, x0.96, x1.09, x1.12 on one day (the hold swings ~10% with the
#: hour), so anything tighter would fire on the time of day.
SHADOWHOLD_BEYOND_RATIO = 1.25
#: The second source for the file's size. The slots are a rotation the disk
#: decides the depth of: on 2026-12-03 four were on disk (Mon 11-30..Thu), the
#: 7-day window's first span had no slot within reach, and the row printed
#: `archive size ... unread` on the very reading that crossed into `CLIMB`. The
#: backup prints each slot's size as it publishes it, every night, and that
#: line outlives the slot.
SHADOWHOLD_BACKUP_JOURNAL_UNIT = "hyxlab-backup.service"
#: Read this much past the hold window: the point that brackets the window's
#: first span from below is the night BEFORE it.
SHADOWHOLD_BACKUP_JOURNAL_PAD_H = 48
#: A journal point this close to a `stat` point is the same night's copy (slot
#: mtime 03:30:34Z against line time minus `total` 03:30:32Z on 12-03). It is
#: dropped, not merged: two points seconds apart whose sizes differ by the
#: line's MB rounding are a slope of GB per hour to extrapolate along.
SHADOWHOLD_SAME_COPY_H = 2.0
_BACKUP_SIZE_RE = re.compile(r"\[backup\] (\S+) -> \S+ \((\d+) MB, hold [\d.]+s, total ([\d.]+)s")


@dataclass(frozen=True)
class ArchiveGrowth:
    """The stream archive's file size at the middle of each compared span."""

    then_b: float
    now_b: float
    #: True when the slots on disk could not size both spans and the backup's
    #: journal lines did: the same number from a second source, said as such.
    journal: bool = False

    @property
    def ratio(self) -> float:
        return self.now_b / self.then_b


def archive_size_at(
    points: list[tuple[datetime, int]],
    at: datetime,
    max_extrapolate_h: float = SHADOWHOLD_SIZE_EXTRAPOLATE_H,
) -> float | None:
    """Pure: file size at `at`, linear between the two points that bracket it;
    outside them, along the nearest two for at most `max_extrapolate_h`. None
    with under two points, past that reach, or for a non-positive answer."""
    pts = sorted(points)
    if len(pts) < 2:
        return None
    if at < pts[0][0]:
        (t0, b0), (t1, b1) = pts[0], pts[1]
        reach = (t0 - at).total_seconds()
    elif at > pts[-1][0]:
        (t0, b0), (t1, b1) = pts[-2], pts[-1]
        reach = (at - t1).total_seconds()
    else:
        i = max(1, bisect.bisect_left([p[0] for p in pts], at))
        (t0, b0), (t1, b1) = pts[i - 1], pts[i]
        reach = 0.0
    span = (t1 - t0).total_seconds()
    if reach > max_extrapolate_h * 3600 or span <= 0:
        return None
    size = b0 + (b1 - b0) * (at - t0).total_seconds() / span
    return size if size > 0 else None


def archive_growth(
    points: list[tuple[datetime, int]], oldest: HoldReading | None, recent: HoldReading
) -> ArchiveGrowth | None:
    """Pure: the file's size at the midpoint of each span, or None when either
    is out of the points' reach (or there is no older span to compare)."""
    if oldest is None:
        return None
    then = archive_size_at(points, oldest.start + (oldest.end - oldest.start) / 2)
    now = archive_size_at(points, recent.start + (recent.end - recent.start) / 2)
    if then is None or now is None:
        return None
    return ArchiveGrowth(then, now)


def read_archive_sizes(
    now: datetime,
    live: str | Path | None = None,
    backup_dir: str | Path | None = None,
) -> list[tuple[datetime, int]]:
    """(instant, bytes) for the live stream archive now and for each backup
    slot at its mtime. `stat` only -- no file is opened. The slot directory is
    `HYXLAB_BACKUP_DIR`, else the one the backup unit's own file sets; an
    unreadable piece is left out and the caller prints the size as unread."""
    live_p = Path(SHADOWHOLD_LIVE_DB if live is None else live)
    root = backup_dir if backup_dir is not None else os.environ.get("HYXLAB_BACKUP_DIR")
    if not root:
        try:
            m = re.search(
                r"^Environment=HYXLAB_BACKUP_DIR=(\S+)",
                (REPO / SHADOWHOLD_BACKUP_UNIT).read_text(),
                re.M,
            )
        except OSError:
            m = None
        root = m.group(1) if m else None
    files: list[tuple[Path, datetime | None]] = [(live_p, now)]
    if root:
        files += [(p, None) for p in Path(root).glob(f"{live_p.stem}.*.duckdb")]
    points: list[tuple[datetime, int]] = []
    for path, at in files:
        try:
            st = path.stat()
        except OSError:
            continue
        points.append((at or datetime.fromtimestamp(st.st_mtime, UTC), st.st_size))
    return points


def parse_backup_sizes(
    lines: list[str] | str, db: str | Path = SHADOWHOLD_LIVE_DB
) -> list[tuple[datetime, int]]:
    """Pure: the backup unit's `[backup] <db> -> <slot> (N MB, hold .., total
    T s` lines -> (instant, bytes) for `db`. The line is printed when the run
    has finished with the file (the block scan included), so the copy's instant
    is the line's time minus `total`. A `NOT PUBLISHED` or `missing` line names
    no size and yields nothing."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    name = Path(db).name
    out: list[tuple[datetime, int]] = []
    for line in lines:
        ts = _short_iso_ts(line)
        m = _BACKUP_SIZE_RE.search(line)
        if ts is None or m is None or Path(m.group(1)).name != name:
            continue
        out.append((ts - timedelta(seconds=float(m.group(3))), int(m.group(2)) * 10**6))
    return out


def merge_size_points(
    stat_points: list[tuple[datetime, int]],
    journal_points: list[tuple[datetime, int]],
    same_copy_h: float = SHADOWHOLD_SAME_COPY_H,
) -> list[tuple[datetime, int]]:
    """Pure: every `stat` point, plus each journal point no `stat` point lies
    within `same_copy_h` of -- a slot still on disk is read from the disk."""
    keep = [
        (at, size)
        for at, size in journal_points
        if all(abs((at - s_at).total_seconds()) > same_copy_h * 3600 for s_at, _ in stat_points)
    ]
    return [*stat_points, *keep]


def read_backup_sizes(
    hours: int, db: str | Path = SHADOWHOLD_LIVE_DB
) -> list[tuple[datetime, int]]:
    """One journal read of the backup unit; empty when it failed or held no
    size line (the caller then prints the size as unread, as before)."""
    text = _journal_hourly(
        [
            "-u",
            SHADOWHOLD_BACKUP_JOURNAL_UNIT,
            "--utc",
            "--grep=\\[backup\\] .* MB, hold",
            "-o",
            "short-iso",
        ],
        hours,
    )
    return [] if text is None else parse_backup_sizes(text, db)


def sized_growth(
    stat_points: list[tuple[datetime, int]],
    oldest: HoldReading | None,
    recent: HoldReading,
    journal_points: Callable[[], list[tuple[datetime, int]]],
) -> ArchiveGrowth | None:
    """The spans sized from the disk when the slots reach both; else from the
    slots plus the backup's journal lines, flagged. `journal_points` is called
    only in the second case -- the digest pays that read only when it needs it."""
    growth = archive_growth(stat_points, oldest, recent)
    if growth is not None or oldest is None:
        return growth
    merged = archive_growth(merge_size_points(stat_points, journal_points()), oldest, recent)
    return None if merged is None else replace(merged, journal=True)


# --- ARCHBURN: how much of the disk's burn is our own archives (2026-11-22) --
# HOSTFS reads the filesystem's NET fall, which is every tenant's writes minus
# every tenant's frees, and so cannot say whose. On 2026-11-22 10:12Z a pass
# read free space going flat forty minutes after the raw-frame copy yielded
# and wrote "the raw copy WAS the burn"; it was the sibling's recompress job
# handing back 1,374 MB over the same hours against a stream archive still
# growing 0.4 GB/h, and when that job ended at 12:00Z the fall resumed at
# 0.55 GB/h with 4.5 GB left (mistakes #234). The two DuckDB files are the
# one term measurable without a sampler: a backup slot is the live file as it
# was at the slot's mtime, so `stat` of both is bytes grown over a known span.
# A LOWER bound on the burn (other tenants and the raw-frame copy come on
# top), hence an UPPER bound on the time to full.

ARCHBURN_DBS = ("data/hyxstream.duckdb", "data/hyxlab.duckdb")
ARCHBURN_MIN_SPAN_H = 1.0  # a slot younger than this is a rate from noise


@dataclass(frozen=True)
class ArchiveBurn:
    """One live archive against its newest backup slot. `grew_b` is None when
    the live file or every slot is unread, or the newest slot is too young."""

    name: str
    hours: float | None = None
    grew_b: int | None = None


def archive_burn(
    name: str,
    points: list[tuple[datetime, int]],
    now: datetime,
    min_span_h: float = ARCHBURN_MIN_SPAN_H,
) -> ArchiveBurn:
    """Pure: `read_archive_sizes`' points -> growth since the NEWEST slot."""
    live = [size for at, size in points if at == now]
    slots = [(at, size) for at, size in points if at < now]
    if not live or not slots:
        return ArchiveBurn(name)
    at, size = max(slots)
    hours = (now - at).total_seconds() / 3600
    if hours < min_span_h:
        return ArchiveBurn(name, hours)
    return ArchiveBurn(name, hours, live[0] - size)


def read_archive_burns(
    now: datetime, dbs: tuple[str, ...] = ARCHBURN_DBS, backup_dir: str | Path | None = None
) -> list[ArchiveBurn]:
    return [archive_burn(Path(db).name, read_archive_sizes(now, db, backup_dir), now) for db in dbs]


def archive_burn_line(burns: list[ArchiveBurn], free_b: int | None) -> str:
    """Each archive's growth since its newest slot, their summed rate, and how
    long that rate ALONE takes to fill what is free. An unread archive is
    named and left out of the sum, and the sum then says it is partial."""
    parts: list[str] = []
    rate_b_h = 0.0
    unread = 0
    for b in burns:
        if b.grew_b is None or b.hours is None:
            unread += 1
            why = (
                "no backup slot or live file readable"
                if b.hours is None
                else f"newest slot only {b.hours * 60:.0f} min old"
            )
            parts.append(f"{b.name} unresolved ({why})")
            continue
        per_h = b.grew_b / b.hours
        rate_b_h += per_h
        parts.append(
            f"{b.name} {b.grew_b / 1e9:+.2f} GB in {b.hours:.1f} h ({per_h / 1e9:+.2f} GB/h)"
        )
    head = "since each archive's newest backup slot: " + ", ".join(parts)
    if unread == len(burns):
        return head
    partial = f" ({unread} archive(s) left out)" if unread else ""
    tail = f"ours {rate_b_h / 1e9:.2f} GB/h = {rate_b_h * 24 / 1e9:.1f} GB/day{partial}"
    if rate_b_h <= 0:
        return f"{head} | {tail}; not growing"
    if free_b is None:
        return f"{head} | {tail}; free space unread"
    return (
        f"{head} | {tail}; alone it fills the {free_b / 1e9:.1f} GB free in "
        f"{free_b / rate_b_h:.1f} h (a lower bound on the burn: the raw-frame copy and "
        "every other tenant come on top)"
    )


# --- ARCHBURN's second half: what the stream daemon WRITES for that growth ----
# The row above is the archive's NET growth. On 2026-12-02 the stream daemon's
# own `/proc/<pid>/io` read 348 GB written in an 11.7 h run -- 29.7 GB/h --
# for an archive that grew 0.40 GB/h. Measured the same pass on a reflink copy
# of the Wed slot (DuckDB 1.5.2; `book_events` 19.6B rows / ~160k row groups):
# a write attach's close writes ~17 MB when it touched only a six-row-group
# table, 76-93 MB when it put TEN rows in `book_events` and 87-95 MB for
# 105,000 (plus 10 MB of WAL at commit). The checkpoint rewrites row-group
# metadata for every table the attach touched (and the row-group pointer list
# for the rest), so the bytes follow the tables' row-group COUNT, not the rows
# inserted: ~123 MB a production flush, every ~17 s, growing ~2 MB a flush per
# day of `book_events`. Nobody had read it in bytes since a ~25 MB figure on
# 11-18; STREAMHOLD carries the same cost in seconds. `write_bytes` is charged
# when a page is dirtied, so a staged CSV deleted before writeback is in it and
# also in `cancelled_write_bytes`: the difference is what reached the device.

STREAMWRITES_UNIT = "hyxlab-stream.service"
STREAMWRITES_MIN_SPAN_H = 1.0  # a run younger than this is its boot, not its rate


@dataclass(frozen=True)
class UnitWrites:
    """A running unit's block writes over its current run, from `/proc/<pid>/io`
    summed over its cgroup. `wrote_b` is None when the unit is not running or
    no process of it could be read; never 0 for an unread unit."""

    unit: str
    hours: float | None = None
    wrote_b: int | None = None
    cancelled_b: int = 0


def parse_proc_io(text: str) -> tuple[int, int] | None:
    """`/proc/<pid>/io` -> (write_bytes, cancelled_write_bytes); None when the
    file carries no `write_bytes` (unreadable, or not that file)."""
    vals: dict[str, int] = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        if v.strip().isdigit():
            vals[k.strip()] = int(v)
    if "write_bytes" not in vals:
        return None
    return vals["write_bytes"], vals.get("cancelled_write_bytes", 0)


def read_unit_writes(
    unit: str = STREAMWRITES_UNIT,
    root: Path = CGROUP_ROOT,
    proc: Path = Path("/proc"),
    props: dict[str, str] | None = None,
) -> UnitWrites:
    """Sum the unit's processes' write counters; the span is the unit's run."""
    props = show(unit) if props is None else props
    if props.get("ActiveState") not in BUSY:
        return UnitWrites(unit)
    since = _epoch(props.get("ActiveEnterTimestamp", "")) or _epoch(
        props.get("ExecMainStartTimestamp", "")
    )
    pids = (_read(root / props.get("ControlGroup", "").lstrip("/") / "cgroup.procs") or "").split()
    wrote = cancelled = 0
    seen = False
    for pid in pids:
        io = parse_proc_io(_read(proc / pid / "io") or "")
        if io is None:
            continue
        seen = True
        wrote += io[0]
        cancelled += io[1]
    if since is None or not seen:
        return UnitWrites(unit)
    hours = max(0.0, _time.time() - since) / 3600
    return UnitWrites(unit, hours, wrote, cancelled)


def unit_writes_clause(
    w: UnitWrites, burns: list[ArchiveBurn], min_span_h: float = STREAMWRITES_MIN_SPAN_H
) -> str:
    """What the stream daemon put on the device this run, against the growth
    of the archive it owns. Pure. The ratio is printed only when both halves
    were measured; an unread half is said, never priced as zero."""
    if w.wrote_b is None or w.hours is None:
        return f"{w.unit} device writes unread (not running, or its /proc io unreadable)"
    if w.hours < min_span_h:
        return f"{w.unit} device writes unresolved (this run is only {w.hours * 60:.0f} min old)"
    net = max(0, w.wrote_b - w.cancelled_b)
    per_h = net / w.hours
    text = (
        f"{w.unit} wrote {net / 1e9:.1f} GB to the device in the {w.hours:.1f} h of this run "
        f"({per_h / 1e9:.1f} GB/h = {per_h * 24 / 1e9:.0f} GB/day; {w.cancelled_b / 1e9:.1f} GB "
        "more was deleted before writeback)"
    )
    own = next(
        (b for b in burns if b.name == "hyxstream.duckdb" and b.grew_b is not None and b.hours),
        None,
    )
    if own is None or own.grew_b is None or not own.hours or own.grew_b <= 0:
        return text + "; its archive's growth is unread, so no ratio"
    grew_per_h = own.grew_b / own.hours
    return (
        f"{text}: x{per_h / grew_per_h:.0f} the {grew_per_h / 1e9:+.2f} GB/h its archive grew "
        "-- each flush's checkpoint rewrites the row-group metadata of every table it "
        "touched, whatever it inserted"
    )


# --- HOSTWEAR: what the box WRITES to the device the archives live on ---------
# ARCHBURN priced the stream daemon's writes against its archive's growth
# (x65) and stopped there: nothing priced them against the DEVICE. Measured
# 2026-12-04 08:50Z, 3.43 d after boot: the kernel's counters put 5.74 TB on
# `nvme0n1` (1.68 TB/day, 612 TB/year) against the 1,200 TB the drive is
# rated to take over a 5-year warranty -- x2.5 the pace that spends the rating
# in the warranty's term. The root cgroup's `io.stat` equals `/proc/diskstats`
# to the byte (38.26 = 38.26 MB/s over 90 s) and splits it by top-level
# cgroup: `user.slice` 64%, `system.slice` 0.3%, and 36% charged to NO child
# -- the kernel's own writeback, i.e. the filesystem's metadata (DUP on this
# box, so written twice) and log commits. Of `user.slice`'s 1.07 TB/day the
# stream daemon's own `/proc/<pid>/io` is 0.67. `io` is not delegated below
# `user.slice`, so that last share is a process counter set against a cgroup
# one, over different spans; the line names both. Wear TO DATE is SMART's
# (`smartctl -a` needs root): the row prices a rate, never a remaining life.

HOSTWEAR_PATH = "data"  # the directory whose filesystem's device is priced
HOSTWEAR_MIN_SPAN_H = 6.0  # a younger boot is its boot-time writes, not a rate
# Rated endurance by `/sys/class/block/<dev>/device/model`: (TB written,
# warranty years). Samsung's warranty table, read 2026-12-04: 990 EVO Plus
# 600 / 1,200 / 2,400 TB for 1 / 2 / 4 TB, five years, whichever comes first.
RATED_ENDURANCE: dict[str, tuple[int, int]] = {
    "Samsung SSD 990 EVO Plus 1TB": (600, 5),
    "Samsung SSD 990 EVO Plus 2TB": (1200, 5),
    "Samsung SSD 990 EVO Plus 4TB": (2400, 5),
}


@dataclass(frozen=True)
class DeviceWrites:
    """Bytes written to one whole block device since boot, by top-level
    cgroup. `by_child` holds every child of the cgroup root that wrote to it;
    `total_b` minus their sum was charged to no child (the kernel's own)."""

    name: str
    model: str
    days: float
    total_b: int
    by_child: dict[str, int] = field(default_factory=dict)


def block_device_of(
    path: str | Path, mountinfo: str, sys_block: Path = Path("/sys/class/block")
) -> tuple[str, str] | None:
    """(name, "MAJ:MIN") of the WHOLE disk under the filesystem holding
    `path`; None when the mount's source is not a block device this can
    resolve. `st_dev` cannot answer it: btrfs reports an anonymous device."""
    target = os.path.realpath(path)
    best: tuple[int, str] | None = None
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if not sep or len(fields) < 5 or len(rest) < 2:
            continue
        mnt = fields[4]
        inside = mnt == "/" or target == mnt or target.startswith(mnt.rstrip("/") + "/")
        # Longest mount point wins; of two mounts on one point the LATER line
        # is the one on top (an autofs trigger under the real mount).
        if inside and (best is None or len(mnt) >= best[0]):
            best = (len(mnt), rest[1])
    if best is None or not best[1].startswith("/dev/"):
        return None
    try:
        node = (sys_block / os.path.basename(best[1])).resolve(strict=True)
    except OSError:
        return None
    whole = node.parent if (node / "partition").exists() else node
    devno = (_read(whole / "dev") or "").strip()
    return (whole.name, devno) if devno else None


def parse_io_stat(text: str, devno: str) -> int | None:
    """`wbytes` of `devno`'s line in a cgroup `io.stat`; None when the cgroup
    has no line for the device (it never touched it, or `io` is not on)."""
    for line in text.splitlines():
        dev, _, rest = line.partition(" ")
        if dev != devno:
            continue
        for kv in rest.split():
            k, _, v = kv.partition("=")
            if k == "wbytes" and v.isdigit():
                return int(v)
    return None


def read_device_writes(
    path: str | Path = HOSTWEAR_PATH,
    root: Path = CGROUP_ROOT,
    proc: Path = Path("/proc"),
    sys_block: Path = Path("/sys/class/block"),
) -> DeviceWrites | None:
    """The device under `path`'s filesystem, its since-boot writes from the
    root cgroup's `io.stat` and each child's share. None when any of the
    device, the counter or the uptime is unread -- never a zero."""
    dev = block_device_of(path, _read(proc / "self" / "mountinfo") or "", sys_block)
    if dev is None:
        return None
    name, devno = dev
    total = parse_io_stat(_read(root / "io.stat") or "", devno)
    uptime = (_read(proc / "uptime") or "").split()
    if total is None or not uptime:
        return None
    try:
        days = float(uptime[0]) / 86400
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except (OSError, ValueError):
        return None
    by_child: dict[str, int] = {}
    for child in children:
        wrote = parse_io_stat(_read(child / "io.stat") or "", devno)
        if wrote:
            by_child[child.name] = wrote
    model = (_read(sys_block / name / "device" / "model") or "").strip()
    return DeviceWrites(name, model, days, total, by_child)


def device_writes_line(
    d: DeviceWrites | None,
    stream: UnitWrites | None = None,
    rated: dict[str, tuple[int, int]] | None = None,
    min_span_h: float = HOSTWEAR_MIN_SPAN_H,
) -> str:
    """Pure. The device's since-boot write rate, the rated endurance it
    spends (by model, when one is on file), who the bytes were charged to,
    and the stream daemon's rate against `user.slice`'s."""
    if d is None:
        return (
            "device writes unread (no block device under the archive's filesystem, "
            "or no io.stat at the cgroup root)"
        )
    label = f"{d.name} ({d.model})" if d.model else d.name
    if d.days * 24 < min_span_h or d.total_b <= 0:
        return (
            f"{label}: unresolved ({d.total_b / 1e12:.2f} TB written, "
            f"booted only {d.days * 24:.1f} h ago)"
        )
    per_day = d.total_b / d.days
    parts = [
        f"{label}: {d.total_b / 1e12:.2f} TB written in the {d.days:.2f} d since boot = "
        f"{per_day / 1e12:.2f} TB/day = {per_day * 365 / 1e12:.0f} TB/year"
    ]
    rating = (RATED_ENDURANCE if rated is None else rated).get(d.model)
    if rating is None:
        parts[0] += "; no rated endurance on file for this model"
    else:
        tbw, years = rating
        spend_y = tbw * 1e12 / (per_day * 365)
        pace = years / spend_y
        verdict = (
            f"OVER THE WARRANTY'S PACE x{pace:.1f}"
            if pace > 1
            else f"inside the warranty's pace (x{pace:.1f})"
        )
        parts[0] += (
            f"; rated {tbw:,} TB written over {years} y, which this rate spends in "
            f"{spend_y:.1f} y from new -- {verdict}; wear to date is SMART's "
            "(`smartctl -a`, root), a rate is all this row reads"
        )
    charged = sum(d.by_child.values())
    shares = [
        f"{name} {100 * b / d.total_b:.1f}%"
        for name, b in sorted(d.by_child.items(), key=lambda kv: -kv[1])
    ]
    shares.append(
        f"charged to no cgroup {100 * max(0, d.total_b - charged) / d.total_b:.1f}% "
        "(the kernel's own writeback: filesystem metadata and log commits)"
    )
    parts.append("by cgroup: " + ", ".join(shares))
    user_b = d.by_child.get("user.slice")
    measured = stream is not None and stream.wrote_b is not None and stream.hours is not None
    if measured and user_b and stream.hours >= STREAMWRITES_MIN_SPAN_H:
        s_day = max(0, stream.wrote_b - stream.cancelled_b) / stream.hours * 24
        u_day = user_b / d.days
        parts.append(
            f"{stream.unit} {s_day / 1e9:.0f} GB/day over its {stream.hours:.1f} h run = "
            f"{100 * s_day / u_day:.0f}% of user.slice's {u_day / 1e9:.0f} GB/day since boot "
            "(a process counter against a cgroup one, over different spans)"
        )
    return " | ".join(parts)


@dataclass(frozen=True)
class HoldReading:
    """Hold per poll and duty cycle over one span of a single shadow run."""

    start: datetime
    end: datetime
    polls: int
    held_s: float
    #: The single line pair that held longest: its seconds, polls and end.
    worst_s: float = 0.0
    worst_polls: int = 0
    worst_at: datetime | None = None

    @property
    def per_poll_s(self) -> float:
        return self.held_s / self.polls

    @property
    def event(self) -> bool:
        """One line carried enough of the span to be read apart from it."""
        return (
            self.worst_at is not None
            and self.polls > self.worst_polls
            and self.worst_s >= SHADOWHOLD_EVENT_SHARE * self.held_s
        )

    @property
    def steady_per_poll_s(self) -> float:
        """Hold per poll without the event line, or the plain mean when no
        line stands out -- the subject of the climb."""
        if not self.event:
            return self.per_poll_s
        return (self.held_s - self.worst_s) / (self.polls - self.worst_polls)

    @property
    def duty(self) -> float:
        wall = (self.end - self.start).total_seconds()
        return self.held_s / wall if wall > 0 else 0.0


@dataclass(frozen=True)
class ShadowHold:
    recent: HoldReading
    oldest: HoldReading | None
    pids: frozenset[int]
    #: The stream's `flush FAILED` lines in the collision window, split by
    #: whether the holder PID was a shadow process.
    collisions_shadow: int
    collisions_other: int
    #: The archive file's size across the same two spans; None when unread.
    archive: ArchiveGrowth | None = None

    @property
    def beyond(self) -> float | None:
        """Hold per GB now over hold per GB then: the part of the climb the
        archive's growth does not account for."""
        if self.archive is None or self.climb is None:
            return None
        return self.climb / self.archive.ratio

    @property
    def climb(self) -> float | None:
        if self.oldest is None or self.oldest.steady_per_poll_s <= 0:
            return None
        return self.recent.steady_per_poll_s / self.oldest.steady_per_poll_s


def _hold_samples(lines: list[str]) -> tuple[list[tuple[datetime, int, float]], set[int]]:
    samples: list[tuple[datetime, int, float]] = []
    pids: set[int] = set()
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        m = _SHADOWHOLD_LINE_RE.search(line)
        if not m:
            continue
        try:
            holds = json.loads(m.group(2))
        except ValueError:
            continue
        if not isinstance(holds, dict) or "held_n" not in holds:
            continue
        pids.add(int(m.group(1)))
        samples.append((ts, int(holds["held_n"]), float(holds["held_s_total"])))
    samples.sort(key=lambda s: s[0])
    return samples, pids


def _reading(samples: list[tuple[datetime, int, float]]) -> HoldReading | None:
    """Difference the cumulative counters pairwise; a counter that FALLS is a
    restart and that pair yields nothing (the next run's zero is not a hold)."""
    polls = 0
    held = 0.0
    start = end = None
    worst: tuple[float, int, datetime | None] = (0.0, 0, None)
    for (t0, n0, s0), (t1, n1, s1) in zip(samples, samples[1:], strict=False):
        if n1 < n0 or s1 < s0:
            continue
        polls += n1 - n0
        held += s1 - s0
        if s1 - s0 > worst[0]:
            worst = (s1 - s0, n1 - n0, t1)
        start = t0 if start is None else start
        end = t1
    if polls <= 0 or start is None or end is None:
        return None
    return HoldReading(start, end, polls, held, *worst)


def parse_shadow_hold(
    shadow_lines: list[str] | str,
    stream_lines: list[str] | str,
    now: datetime,
    recent_h: int = SHADOWHOLD_RECENT_H,
) -> ShadowHold | None:
    """Pure: the shadow unit's `stream_holds=` lines (the whole window) and the
    stream unit's `flush FAILED` lines (the collision window) -> the reading,
    or None when the recent span has no pair of lines to difference."""
    if isinstance(shadow_lines, str):
        shadow_lines = shadow_lines.splitlines()
    if isinstance(stream_lines, str):
        stream_lines = stream_lines.splitlines()
    samples, pids = _hold_samples(shadow_lines)
    if not samples:
        return None
    recent = _reading([s for s in samples if (now - s[0]).total_seconds() <= recent_h * 3600])
    if recent is None:
        return None
    first = samples[0][0]
    oldest_s = [s for s in samples if (s[0] - first).total_seconds() <= recent_h * 3600]
    oldest = _reading(oldest_s)
    if oldest is not None and oldest.end > recent.start:
        oldest = None  # the window is shorter than two spans: nothing to compare
    shadow_n = other_n = 0
    for line in stream_lines:
        m = _FLUSH_FAILED_RE.search(line)
        if m is None or _short_iso_ts(line) is None:
            continue
        if int(m.group(1)) in pids:
            shadow_n += 1
        else:
            other_n += 1
    return ShadowHold(recent, oldest, frozenset(pids), shadow_n, other_n)


# --- SHADOWSEED: did the shadow start with its books known ------------------
#
# Mistakes #196: for twelve days every shadow start seeded most books as
# unknown (the floor was one shard's own break), and the only line that said
# so -- `seeded books from 452312 archived events (0 top states ...` -- was
# read by nobody; the divergence report shared the premise and matched. The
# absolute reading is the YIELD, snapshots per event read: a run that starts
# whole is flat from its first hour, a run that starts blind climbs as the
# stream's shards are re-imaged (2.7% in the 11-day run's first 6 h, 8-13% after).

SHADOWSEED_WINDOW_H = 7 * 24
#: A first hour under this share of the newest hour's yield is a blind start.
#: The 11-day run's first 6 h read 0.25x its steady state; hour-to-hour noise
#: on a whole run stays above 0.5x (6.4-12.2% over the first half hour).
SHADOWSEED_BLIND_RATIO = 0.4
#: ... and a first hour under this yield outright is blind without waiting for
#: a second hour to compare: the blind first hours on record read 0.0% (14 of
#: 292,416 events, 11-14 02:30Z) and 0.7%; no whole 5-min line has read under 6%.
SHADOWSEED_MIN_YIELD = 0.02
#: Events the first-hour span needs before its yield is judged at all.
SHADOWSEED_MIN_SPAN_EVENTS = 50_000
#: A seed this large with no top state at all is blind without waiting an hour.
SHADOWSEED_MIN_EVENTS = 10_000
_SHADOWSEED_RE = re.compile(
    r"python\[(\d+)\]: \[shadow\] seeded books from (\d+) archived events"
    r"(?: since \S+ \S+)? \((\d+) top states(?:, (\d+) shard\(s\), (\d+) gap row\(s\) replayed)?"
    r"(?:; shard\(s\) \[([0-9, ]*)\] last re-imaged)?"
)
_SHADOWSTAT_RE = re.compile(
    r"python\[(\d+)\]: \[shadow\] \{'snapshots': (\d+), 'events': (\d+), 'polls': (\d+)\}"
)
#: The line every shadow process prints first. The seed line is printed only by
#: a seed that FINISHED, so it cannot say which process is the running one.
_SHADOWRUN_RE = re.compile(r"python\[(\d+)\]: \[shadow\] run (\S+) strategies=")


@dataclass(frozen=True)
class ShadowSeed:
    """The newest shadow start's seed line and the run's yield since."""

    at: datetime
    events: int
    top_states: int
    #: None on a seed line from before the per-shard floor (it named neither).
    shards: int | None
    gap_rows: int | None
    capped_shards: tuple[int, ...]
    #: (snapshots, events) over the run's first hour of stats lines and over
    #: its newest hour; None until the run has a pair of lines / a second hour.
    first_hour: tuple[int, int] | None
    last_hour: tuple[int, int] | None
    #: False when the newest shadow START printed no seed line: the seed raised
    #: or has not finished. `at` is then that start's time, the seed fields are
    #: zeros that describe nothing, and `stale_seed_at` is the newest seed line
    #: in the window -- another process's, a run that is over (mistakes #238:
    #: for 14.6 h the row described a run dead since the 11-22 crash).
    seeded: bool = True
    stale_seed_at: datetime | None = None

    @property
    def verdict(self) -> str:
        if not self.seeded:
            return "NO-SEED"
        if self.top_states == 0 and self.events >= SHADOWSEED_MIN_EVENTS:
            return "BLIND"
        if (
            self.first_hour
            and self.first_hour[1] >= SHADOWSEED_MIN_SPAN_EVENTS
            and self.first_hour[0] / self.first_hour[1] < SHADOWSEED_MIN_YIELD
        ):
            return "BLIND-START"
        if self.first_hour and self.last_hour and self.first_hour[1] and self.last_hour[1]:
            first = self.first_hour[0] / self.first_hour[1]
            last = self.last_hour[0] / self.last_hour[1]
            if last > 0 and first < SHADOWSEED_BLIND_RATIO * last:
                return "BLIND-START"
        return "CAPPED" if self.capped_shards else "ok"


def parse_shadow_seed(lines: list[str] | str) -> ShadowSeed | None:
    """The newest shadow START's seed line and the stats lines the same
    process printed after it. A start is a `[shadow] run` line; a window with
    seed lines and no run line (a journal read before 2026-11-24 grepped none)
    takes the newest seed line as the start, as it always did. None when the
    window holds neither."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    seed = None
    start: tuple[datetime, str] | None = None  # newest run line with no seed line yet
    stats: list[tuple[datetime, int, int]] = []
    for line in lines:
        ts = _short_iso_ts(line)
        if ts is None:
            continue
        m = _SHADOWRUN_RE.search(line)
        if m:
            start = (ts, m.group(1))
            stats = []
            continue
        m = _SHADOWSEED_RE.search(line)
        if m and start is not None and m.group(1) == start[1]:
            # This start's own seed: keep the lines it printed while seeding.
            seed = (ts, m)
            start = None
            continue
        if m and start is not None:
            continue  # a dead process's seed line arriving after a newer start
        if m:
            seed = (ts, m)
            stats = []
            continue
        m = _SHADOWSTAT_RE.search(line)
        pid = start[1] if start is not None else seed[1].group(1) if seed is not None else None
        if m and m.group(1) == pid:
            stats.append((ts, int(m.group(2)), int(m.group(3))))
    if seed is None and start is None:
        return None

    def _span(pairs: list[tuple[datetime, int, int]]) -> tuple[int, int] | None:
        if len(pairs) < 2:
            return None
        return pairs[-1][1] - pairs[0][1], pairs[-1][2] - pairs[0][2]

    hour = timedelta(hours=1)
    at = start[0] if start is not None else seed[0]
    first = _span([x for x in stats if x[0] <= at + hour])
    last = None
    if stats and stats[-1][0] - at >= 2 * hour:
        last = _span([x for x in stats if x[0] >= stats[-1][0] - hour])
    if start is not None:
        stale = seed[0] if seed is not None else None
        return ShadowSeed(at, 0, 0, None, None, (), first, last, False, stale)
    m = seed[1]
    capped = tuple(int(x) for x in m.group(6).split(",") if x.strip()) if m.group(6) else ()
    return ShadowSeed(
        at,
        int(m.group(2)),
        int(m.group(3)),
        int(m.group(4)) if m.group(4) else None,
        int(m.group(5)) if m.group(5) else None,
        capped,
        first,
        last,
    )


def read_shadow_seed(
    unit: str = SHADOWHOLD_UNIT, hours: int = SHADOWSEED_WINDOW_H
) -> ShadowSeed | None | str:
    text = _journal_hourly(
        ["-u", unit, "--utc", "--grep=seeded books|'snapshots'|shadow. run ", "-o", "short-iso"],
        hours,
    )
    return "unreadable" if text is None else parse_shadow_seed(text)


def shadow_seed_line(seed: ShadowSeed | None | str, hours: int = SHADOWSEED_WINDOW_H) -> str:
    """Render the seed and the yield, verdict first when it is not `ok`."""
    if seed == "unreadable":
        return f"{hours}h: journal unreadable"
    if seed is None:
        return f"{hours}h: no seed line (no shadow start in the window, or the journal rotated)"
    assert isinstance(seed, ShadowSeed)
    scope = (
        f"{seed.shards} shard(s), {seed.gap_rows} gap row(s) replayed"
        if seed.shards is not None
        else "seed line predates the per-shard floor"
    )
    head = (
        f"started {seed.at:%m-%d %H:%M}Z: {seed.events:,} seed events -> "
        f"{seed.top_states:,} top states ({scope})"
    )
    if not seed.seeded:
        stale = (
            f"the newest seed line is {seed.stale_seed_at:%m-%d %H:%M}Z, a run that is over"
            if seed.stale_seed_at is not None
            else "no seed line in the window"
        )
        head = (
            f"started {seed.at:%m-%d %H:%M}Z and printed NO seed line (the seed raised or"
            f" has not finished; grep its journal for `seed FAILED` / `poll FAILED`; {stale})"
        )
    if seed.capped_shards:
        head += f", shard(s) {list(seed.capped_shards)} past the seed lookback"

    def _pct(pair: tuple[int, int] | None) -> str:
        if pair is None:
            return "--"
        return f"{pair[0] / pair[1]:.1%} ({pair[0]:,}/{pair[1]:,})" if pair[1] else "no events"

    yields = (
        f"snapshots per event: first hour {_pct(seed.first_hour)}, newest hour "
        f"{_pct(seed.last_hour)}"
    )
    verdict = seed.verdict
    tag = "" if verdict == "ok" else f"{verdict} -- "
    return f"{tag}{head} | {yields}"


def read_shadow_hold(
    now: datetime | None = None,
    unit: str = SHADOWHOLD_UNIT,
    stream_unit: str = STREAMFLOW_UNIT,
    hours: int = SHADOWHOLD_WINDOW_H,
    collision_hours: int = STREAMFLOW_WINDOW_H,
) -> ShadowHold | None | str:
    """Two journal reads; "unreadable" when either failed."""
    shadow = _journal_hourly(
        ["-u", unit, "--utc", "--grep=stream_holds=", "-o", "short-iso"], hours
    )
    stream = _journal_hourly(
        ["-u", stream_unit, "--utc", "--grep=flush FAILED", "-o", "short-iso"], collision_hours
    )
    if shadow is None or stream is None:
        return "unreadable"
    now = now or datetime.now(UTC)
    hold = parse_shadow_hold(shadow, stream, now)
    if hold is None:
        return None
    growth = sized_growth(
        read_archive_sizes(now),
        hold.oldest,
        hold.recent,
        lambda: read_backup_sizes(hours + SHADOWHOLD_BACKUP_JOURNAL_PAD_H),
    )
    return replace(hold, archive=growth)


def shadow_hold_line(
    hold: ShadowHold | None | str,
    hours: int = SHADOWHOLD_WINDOW_H,
    collision_hours: int = STREAMFLOW_WINDOW_H,
) -> str:
    """Render: hold per poll and duty over the recent span, the same at the
    window's start with the ratio (`CLIMB` at or above the threshold), then
    the stream's flush collisions in the collision window by holder."""
    if hold == "unreadable":
        return f"{hours}h: journal unreadable"
    if hold is None:
        return (
            f"{hours}h: no pair of stream_holds lines in the last {SHADOWHOLD_RECENT_H}h "
            "(unit down, or the journal rotated)"
        )
    assert isinstance(hold, ShadowHold)
    r = hold.recent
    head = (
        f"hold on hyxstream.duckdb: {r.per_poll_s:.3f} s/poll over {r.polls:,} polls in the last "
        f"{SHADOWHOLD_RECENT_H}h ({r.duty:.1%} duty)"
    )
    if r.event and r.worst_at is not None:
        head += (
            f"; one line carried {r.worst_s:.1f} s of the {r.held_s:.1f} s "
            f"({r.worst_at:%m-%d %H:%M}Z), {r.steady_per_poll_s:.3f} s/poll without it"
        )
    if hold.oldest is None:
        trend = f"no span {SHADOWHOLD_RECENT_H}h earlier in the {hours}h window to compare"
    else:
        o = hold.oldest
        ratio = hold.climb or 0.0
        tag = "CLIMB" if ratio >= SHADOWHOLD_CLIMB_RATIO else "flat"
        days = max((r.end - o.start).total_seconds() / 86400, 1e-9)
        slope = (r.steady_per_poll_s - o.steady_per_poll_s) / days
        trend = (
            f"{o.steady_per_poll_s:.3f} s/poll at {o.start:%m-%d %H:%M}Z, x{ratio:.2f} = {tag} "
            f"({slope * 1000:+.0f} ms/poll/day)"
        )
        g = hold.archive
        beyond = hold.beyond
        if g is None or beyond is None:
            trend += "; archive size over the same spans unread"
        else:
            verdict = (
                "BEYOND THE ARCHIVE"
                if tag == "CLIMB" and beyond >= SHADOWHOLD_BEYOND_RATIO
                else "tracks the archive"
                if tag == "CLIMB"
                else "archive"
            )
            trend += (
                f"; {verdict}: file {g.then_b / 1e9:.0f} -> {g.now_b / 1e9:.0f} GB x{g.ratio:.2f}, "
                f"hold per GB x{beyond:.2f}"
            )
            if g.journal:
                trend += (
                    " (sized from the backup's journal lines: the slots on disk do not"
                    " reach both spans)"
                )
    total = hold.collisions_shadow + hold.collisions_other
    coll = (
        f"stream flush FAILED {collision_hours}h: {total} "
        f"(shadow {hold.collisions_shadow}, other {hold.collisions_other})"
    )
    return f"{head} | {trend} | {coll}"


# --- OOM attribution -------------------------------------------------------
# Measured 2026-09-07, after `result=oom-kill` on hyxlab-poly-sweep cost a
# whole pass in kernel forensics to interpret. `Result=oom-kill` names the
# VERB, never the CULPRIT: a global OOM kills by badness score, and this
# fleet's batch units carry an `OOMScoreAdjust` that makes them preferred
# victims ON PURPOSE. So the digest cannot report an oom-kill as a fault of
# the unit -- on 09-07 poly-sweep died holding 333 MiB while the process
# that actually exhausted the box held 24.0 GiB and was killed one second
# LATER. The unit was executed as a hostage, and nothing said so.
#
# `MemoryPeak` cannot answer this either (the standing rule in
# .claude/rules/ops.md): it charges the page cache the unit's own reads
# pulled in, so poly-sweep's 21.3G "peak" was ~98% file cache. The kernel
# writes the only honest number -- `anon-rss` at the moment of the kill --
# and it writes it next to every other victim of the same episode.
OOM_WINDOW_DAYS = 7  # journald retention is the real bound; this just caps the read
OOM_EPISODE_S = 120.0  # kills from one global OOM land within seconds of each other

_MEMCG_RE = re.compile(
    r"oom-kill:constraint=.*?task_memcg=(?P<memcg>\S+?),task=(?P<task>[^,]+),pid=(?P<pid>\d+)"
)
_KILLED_RE = re.compile(
    r"Out of memory: Killed process (?P<pid>\d+) \((?P<comm>[^)]*)\)"
    r".*?anon-rss:(?P<anon>\d+)kB.*?oom_score_adj:(?P<adj>-?\d+)"
)
# A cgroup that hit ITS OWN `memory.max` is killed by the same kernel code and
# logged in the same journal, under a different sentence. It is not the host
# running out, so it stays out of the global count -- but a line that says
# "0 kernel OOM kills" over a journal holding 36 of these (2026-11-12, all in
# a sibling's `testbomb` scopes) is describing its regex, not the kernel.
_CAP_KILLED_RE = re.compile(
    r"Memory cgroup out of memory: Killed process (?P<pid>\d+) \((?P<comm>[^)]*)\)"
    r".*?anon-rss:(?P<anon>\d+)kB.*?oom_score_adj:(?P<adj>-?\d+)"
)


@dataclass(frozen=True)
class OomVictim:
    """One process the kernel killed, as the kernel itself recorded it."""

    ts: float
    pid: str
    comm: str
    owner: str  # the cgroup leaf -- a unit name, or a scope for anything else
    anon_kb: int
    adj: int
    cap: bool = False  # killed at its own cgroup's memory.max, not by a host OOM


def _gib(kb: int) -> str:
    mib = kb / 1024.0
    return f"{mib / 1024.0:.1f} GiB" if mib >= 1024 else f"{mib:.0f} MiB"


def parse_kernel_oom(text: str, cap: bool = False) -> list[OomVictim]:
    """Victims from `journalctl -k -o short-iso`. Pure, so the shapes below are
    asserted against the real 2026-09-07 lines rather than against a live box.

    The kernel emits two lines per victim: an `oom-kill:` line carrying the
    cgroup, then a `Killed process` line carrying the footprint. They are
    joined on pid rather than on adjacency -- interleaved episodes are common
    and the pid is the only field that actually identifies the victim.

    `cap=True` returns the OTHER population instead: processes killed at their
    own cgroup's `memory.max`. Never both -- every caller of the default is
    asking what the HOST ran out of.
    """
    killed_re = _CAP_KILLED_RE if cap else _KILLED_RE
    owners: dict[str, str] = {}
    out: list[OomVictim] = []
    for line in text.splitlines():
        stamp, _, rest = line.partition(" ")
        if m := _MEMCG_RE.search(rest):
            leaf = m.group("memcg").rstrip("/").rsplit("/", 1)[-1]
            owners[m.group("pid")] = leaf
            continue
        if m := killed_re.search(rest):
            try:
                ts = datetime.fromisoformat(stamp).timestamp()
            except ValueError:
                continue
            pid = m.group("pid")
            out.append(
                OomVictim(
                    ts=ts,
                    pid=pid,
                    comm=m.group("comm"),
                    owner=owners.get(pid, "?"),
                    anon_kb=int(m.group("anon")),
                    adj=int(m.group("adj")),
                    cap=cap,
                )
            )
    return out


def read_kernel_oom(days: int = OOM_WINDOW_DAYS) -> list[OomVictim]:
    """The kernel's own kill record. Never raises: an absent journal, a missing
    binary or an unreadable buffer degrades to "no attribution", never to a
    digest that fails to print. (The 09-06 lesson: a new reader must not be
    able to take the checks around it down.)"""
    try:
        proc = subprocess.run(
            ["journalctl", "-k", "-o", "short-iso", "--no-pager", "--since", f"-{days}d"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_kernel_oom(proc.stdout)


def oom_attribution(victims: list[OomVictim], unit: str) -> str:
    """Was this unit the memory, or was it the sacrifice? Pure.

    Reports the unit's own anon-rss next to the biggest thing that died in the
    same episode, because that comparison is the whole decision: a unit that
    was the largest victim is a leak to fix, and a unit dwarfed by a stranger
    is a scheduling-policy cost to price.
    """
    mine = [v for v in victims if v.owner == unit]
    if not mine:
        return ""
    last = max(mine, key=lambda v: v.ts)
    peers = [v for v in victims if abs(v.ts - last.ts) <= OOM_EPISODE_S]
    worst = max(peers, key=lambda v: v.anon_kb)
    if worst.pid == last.pid:
        return f"largest victim of its own OOM episode at {_gib(last.anon_kb)} anon — this unit WAS the memory"
    return (
        f"OOM BYSTANDER: held {_gib(last.anon_kb)} anon (adj={last.adj}) when killed; "
        f"the episode's largest victim was {worst.comm} at {_gib(worst.anon_kb)} "
        f"(adj={worst.adj}, {worst.owner})"
    )


# --- HOSTMEM: the host's memory, which no per-unit line can show -----------
# Every CGMEM line above is one unit's view of ITS OWN cap. A global OOM is the
# HOST running out, and its victims are whoever the kernel ranked: measured
# 2026-11-01 12:12-13:41Z, 52 kills in nine episodes, none a hyxlab unit, while
# streamd logged 16,000 socket throttles and 66 GAP lines, the poly sweep's
# flush ran 40 min long and the collector lost a slot to a stop-post that
# hung under the pressure. Two terms explained it and neither was in the
# digest: a 20.1 GiB python nobody owned, and 21.4 GiB of Shmem -- `/tmp` is a
# tmpfs on this box, so a file left there is RAM held until someone deletes it
# (20.5 GiB of a sibling's stale test and spill files, nine days old). The
# ops rule "a shared resource's burn is the sum over every tenant" had been
# applied to the disk and never to the RAM. This line reads both terms.
HOSTMEM_WINDOW_H = 24
TMPFS_PATH = "/tmp"


@dataclass(frozen=True)
class HostMem:
    """One reading of the host's memory, every field `None` when unread."""

    total_kb: int | None
    available_kb: int | None
    shmem_kb: int | None
    tmp_is_tmpfs: bool | None
    tmp_used_b: int | None
    tmp_size_b: int | None
    psi_full_us: int | None


def parse_meminfo(text: str) -> dict[str, int]:
    """`/proc/meminfo` as kB per key. Pure."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0])
    return out


def mount_is_tmpfs(mounts_text: str, path: str = TMPFS_PATH) -> bool | None:
    """Is `path` a tmpfs mount, from `/proc/mounts`? `None` when the path has
    no mount line of its own (it is then part of its parent's filesystem,
    which is the on-disk case on a default install). Pure."""
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == path:
            return fields[2] == "tmpfs"
    return None


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text()
    except OSError:
        return None


def read_hostmem(tmp_path: str = TMPFS_PATH) -> HostMem:
    """Never raises; an unreadable term is `None`, never 0."""
    mem = parse_meminfo(_read_text("/proc/meminfo") or "")
    mounts = _read_text("/proc/mounts")
    is_tmpfs = mount_is_tmpfs(mounts, tmp_path) if mounts is not None else None
    used = size = None
    try:
        st = os.statvfs(tmp_path)
        size = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
    except OSError:
        pass
    return HostMem(
        total_kb=mem.get("MemTotal"),
        available_kb=mem.get("MemAvailable"),
        shmem_kb=mem.get("Shmem"),
        tmp_is_tmpfs=is_tmpfs,
        tmp_used_b=used,
        tmp_size_b=size,
        psi_full_us=_psi_full_total(_read_text("/proc/pressure/memory")),
    )


def read_kernel_oom_window(hours: int = HOSTMEM_WINDOW_H) -> list[OomVictim] | None:
    """The kernel's kill record over the digest window. `None` when the
    journal could not be read -- an unread journal is not a quiet one."""
    try:
        proc = subprocess.run(
            ["journalctl", "-k", "-o", "short-iso", "--no-pager", "--since", f"-{hours}h"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_kernel_oom(proc.stdout) + parse_kernel_oom(proc.stdout, cap=True)


def oom_episodes(
    victims: list[OomVictim], episode_s: float = OOM_EPISODE_S
) -> list[list[OomVictim]]:
    """Kills clustered by time: a new episode starts when the gap from the
    previous kill exceeds `episode_s`. Pure."""
    out: list[list[OomVictim]] = []
    for v in sorted(victims, key=lambda v: v.ts):
        if out and v.ts - out[-1][-1].ts <= episode_s:
            out[-1].append(v)
        else:
            out.append([v])
    return out


def _gib_b(n: int) -> str:
    return f"{n / 2**30:.1f} GiB"


def host_memory_line(
    victims: list[OomVictim] | None,
    units: set[str],
    hm: HostMem,
    window_h: int = HOSTMEM_WINDOW_H,
) -> str:
    """The one line that says what the HOST did to memory in the window. Pure.

    Kill half: count, episodes, whether any victim was one of ours, and the
    largest victim -- the thing that WAS the memory. Standing half:
    MemAvailable against MemTotal, and Shmem, which on a box whose `/tmp` is
    tmpfs is files pretending to be free disk. PSI is the cost the host's own
    tasks paid, lifetime, so a reader can difference it between digests.
    """
    caps = [v for v in victims or [] if v.cap]
    if victims is not None:
        victims = [v for v in victims if not v.cap]
    if victims is None:
        kills = f"{window_h}h: kernel journal UNREAD (no claim about OOM kills)"
    elif not victims:
        kills = f"{window_h}h: 0 kernel OOM kills"
    else:
        ours = sorted({v.owner for v in victims if v.owner in units})
        worst = max(victims, key=lambda v: v.anon_kb)
        when = datetime.fromtimestamp(worst.ts, UTC).strftime("%m-%d %H:%MZ")
        who = f"hyxlab victims: {ours}" if ours else "none a hyxlab unit"
        kills = (
            f"{window_h}h: {len(victims)} kernel OOM kill(s) in {len(oom_episodes(victims))} "
            f"episode(s), {who}; largest {worst.comm} {_gib(worst.anon_kb)} anon "
            f"(adj={worst.adj}, {worst.owner}) at {when}"
        )
    if caps:
        ours = sorted({v.owner for v in caps if v.owner in units})
        worst = max(caps, key=lambda v: v.anon_kb)
        who = f"hyxlab victims: {ours}" if ours else "none a hyxlab unit"
        kills += (
            f" (+{len(caps)} kill(s) at a cgroup's own memory.max, {who}; "
            f"largest {worst.comm} {_gib(worst.anon_kb)} anon in {worst.owner})"
        )
    if hm.available_kb is None or hm.total_kb is None:
        standing = "MemAvailable unread"
    else:
        standing = f"MemAvailable {_gib(hm.available_kb)} of {_gib(hm.total_kb)}"
    if hm.shmem_kb is not None:
        standing += f", Shmem {_gib(hm.shmem_kb)}"
        if hm.tmp_is_tmpfs and hm.tmp_used_b is not None and hm.tmp_size_b is not None:
            standing += (
                f" ({TMPFS_PATH} is tmpfs: {_gib_b(hm.tmp_used_b)} used of "
                f"{_gib_b(hm.tmp_size_b)} is RAM, not disk)"
            )
        elif hm.tmp_is_tmpfs is False:
            standing += f" ({TMPFS_PATH} on disk)"
    psi = (
        f"memory PSI full {hm.psi_full_us / 1e6:.0f}s lifetime"
        if hm.psi_full_us is not None
        else "memory PSI unread"
    )
    return f"{kills} | {standing} | {psi}"


# --- HOSTNET: the host's uplink, which every capture unit shares ----------
# Measured 2026-11-20: `r8169 ... enp7s0: Link is Down` at 01:59:35Z took the
# box off the internet until the user joined a WiFi network by hand at
# 02:11:22Z -- 11.7 min with every stream shard in `gaierror` backoff, two
# collector cycles all-error and two breadth runs exit 75. The digest printed
# the result (`DEAD-AIR ... 02:07Z`, two CLEARED breadth failures) and no
# cause, and nothing said the box had come back on a DIFFERENT path: the
# default route moved from the wired NIC to WiFi, which is a standing change
# to every receive-lag reading taken after it. Same ops rule as HOSTMEM and
# HOSTFS -- a per-unit line is one tenant's view, and the uplink has no unit.
# The episode instrument is NetworkManager's own connectivity state, which it
# logs on every transition; anything short of CONNECTED_GLOBAL is a span the
# capture units could not have used.
HOSTNET_WINDOW_H = 24
NM_UNIT = "NetworkManager"
NM_ONLINE = "CONNECTED_GLOBAL"
_NM_STATE_RE = re.compile(r"^(\S+) .*NetworkManager state is now (\S+)\s*$")
_LINK_RE = re.compile(r"^(\S+) \S+ kernel: .*?(\S+): Link is (Up|Down)\b")
# A WiFi roam, as mac80211 logs it. On 2026-11-20 the box roamed 14 times
# between the two radios of one access point (`..f5:98` <-> `..f5:9c`); 5 of
# the 7 roams ONTO `..f5:98` got no DHCP lease, and NetworkManager tore the
# connection down when its 45 s DHCP timer ran out. NM's state line -- all
# this reader had -- moves only at that teardown, so each episode printed as
# `0.2-0.3 min` while the stream's sockets were erroring 20 s BEFORE it: the
# path was dead from the roam, ~60 s, not 15 (mistakes #221). An episode that
# starts within ROAM_LEAD_S of a roam is charged from the roam.
_ROAM_RE = re.compile(r"^(\S+) \S+ kernel: (\S+): disconnect from AP (\S+) for new auth to (\S+)")
ROAM_LEAD_S = 90.0
# The WiFi leg LOSING its association (wpa_supplicant `completed ->
# disconnected`), which a roam is not: a roam goes `completed ->
# authenticating`. On the wired route the WiFi leg carries nothing (measured
# 2026-11-26: 6 kB against 18 MB in 20 s), so its losses should be free --
# and 2 of the 3 since 11-23 sat inside the only two whole-path silences the
# stream logged in those days (11-24 19:51:47Z beside an 11.1 s silence ending
# 19:51:51Z; 11-26 12:46:15Z beside 18.7 s ending 12:46:21Z, with 12
# connections timing out and DNS failing at 12:46:22Z). No link event on
# `enp7s0` either time. Both legs meet at one mesh node (`ip neigh` lists four
# wired neighbours behind `16:4a:95:2d:8f:9f`, the node the radio associates
# to as `10:5a:95:2d:8f:9e/9f`), so the reading is that node stalling, which
# NetworkManager's probe never sampled. Counted here so the next silence is
# read against it instead of re-traced; the gear is the USER's.
_ASSOC_LOSS_RE = re.compile(
    r"^(\S+) .*device \((\S+)\): supplicant interface state: completed -> disconnected\s*$"
)
ASSOC_LOSS_NEAR_S = 30.0
# "Anything short of CONNECTED_GLOBAL is a span the capture units could not
# have used" was the premise above, and on the wired route it is false:
# measured 2026-11-24..25, seven `CONNECTED_SITE` episodes of 3-51 s
# (12:31, 15:16, 17:22, 19:17, 23:18, 23:53, 00:29Z) while the stream's
# `rx_gap` -- the longest stretch with no frame on ANY of its connections --
# read 0.28-0.50 s in every period across them, with no reconnect, timeout or
# GAP line inside any. NM moves that state when its connectivity PROBE (one
# HTTP fetch of a check URL) fails; the path was carrying ~7,000 frames a
# second. Printed as outages they also reached STREAMFLOW, which excuses a
# thin round or a dead tick that falls near one. An episode the stream
# received straight through is said so and is not a no-path span. The bar is
# the daemon's own: it counts a silence at 2 s (`rx_gap`'s second term).
HOSTNET_ALIVE_GAP_S = 2.0
# The leg that loses its address, and the leg NetworkManager took the routes
# from. The episode half reads NM's global state, which never left
# CONNECTED_GLOBAL on 2026-12-02 while the stream lost every Kalshi connection
# sixteen times: the digest printed `0 offline episode(s)` and, three rows
# down, `19 minute(s) with 10 or more connections at once`. Measured that
# morning, in order:
#   * 12-01 18:01:18Z `device (enp7s0): conflict detected for IP address
#     192.168.1.64 with host DC:56:7B:84:35:87` -- and that MAC is `wlp6s0`,
#     this box's own WiFi interface. Both legs sit on one /24 with
#     `arp_ignore=0`, so each answers ARP for the other's address, and NM's
#     address-conflict probe on one leg is answered by the other. (Again at
#     the lease renewal, 22:05:14Z; three times on `wlp6s0` with the wired
#     MAC earlier that day, each costing the WiFi leg its address.)
#   * From then `enp7s0` held its address, a 1 Gb/s link and a gateway that
#     answered in 0.4 ms, and NO IPv4 route: the collector's `net=` field
#     reads `wlp6s0` at all 173 samples 12-01 18:00Z..12-02 08:20Z, single
#     samples before it.
#   * A socket keeps the address it connected from, so with the stream's
#     sockets on WiFi each `activated -> failed (reason
#     'ip-config-unavailable')` on `wlp6s0` -- its DHCP timer running out
#     after a roam -- was all of them: 16 of 16 such lines 12-01 18:02Z..12-02
#     07:59Z sat within -15..+11 s of 17-31 `keepalive ping timeout` lines,
#     and the 17 before 18:02Z, the stream then on the wired address, beside
#     none.
# NOT an instrument: NM's `policy: set '<conn>' (<iface>) as default for IPv4
# routing` line. It names NM's best DEVICE, and through that morning it named
# `enp7s0` 5-10 times an hour while `ip monitor route` showed the kernel's
# only default route staying on `wlp6s0` (metric 600 -> 20600 and back, the
# connectivity probe's penalty). A status entry dated the route "back on
# wired at 01:39:10Z" from that line; the kernel never left WiFi. The route's
# history is the collector's `net=` series (`route_run`), nothing else.
_LEASE_LOSS_RE = re.compile(
    r"^(\S+) .*device \((\S+)\): state change: activated -> failed "
    r"\(reason 'ip-config-unavailable'"
)
_CONFLICT_RE = re.compile(
    r"^(\S+) .*device \((\S+)\): conflict detected for IP address (\S+) with host "
    r"([0-9A-Fa-f:]{17})\s*$"
)
#: A lost lease is read against the stream's whole-path timeout minutes this
#: far either side of NetworkManager's line (measured offsets -15..+11 s).
LEASE_LOSS_NEAR_S = 30.0


@dataclass(frozen=True)
class NetEpisode:
    """A span NetworkManager did not call CONNECTED_GLOBAL. `start` is `None`
    when the window opened inside it (a lower bound on its length is all the
    window proves), `end` is `None` while it is still open. `state` is the
    first non-online state NM named in it. `reboot` says a boot boundary sits
    inside the span: the host was DOWN for part of it, which is a different
    finding from an uplink lost under running daemons (replayed over the
    whole journal, 6 of 12 spans were reboots, one of them the 10-05
    381-minute power-off)."""

    start: float | None
    end: float | None
    state: str
    reboot: bool = False


@dataclass(frozen=True)
class LinkEvent:
    ts: float
    iface: str
    up: bool


@dataclass(frozen=True)
class RoamEvent:
    ts: float
    iface: str
    src: str
    dst: str


def _iso_ts(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def parse_roam_events(stdout: str) -> list[RoamEvent]:
    """The kernel's `<iface>: disconnect from AP X for new auth to Y`. Pure."""
    out: list[RoamEvent] = []
    for line in stdout.splitlines():
        m = _ROAM_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append(RoamEvent(ts, m.group(2), m.group(3), m.group(4)))
    return out


def parse_assoc_losses(stdout: str) -> list[tuple[float, str]]:
    """`(epoch, iface)` per WiFi association loss in a NetworkManager journal
    read. The `p2p-dev-*` shadow device's twin line says `supplicant
    MANAGEMENT interface state` and does not match. Pure."""
    out: list[tuple[float, str]] = []
    for line in stdout.splitlines():
        m = _ASSOC_LOSS_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append((ts, m.group(2)))
    return out


def parse_lease_losses(stdout: str) -> list[tuple[float, str]]:
    """`(epoch, iface)` per connection NetworkManager FAILED for want of an IP
    configuration: its DHCP timer ran out with no lease. Pure."""
    out: list[tuple[float, str]] = []
    for line in stdout.splitlines():
        m = _LEASE_LOSS_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append((ts, m.group(2)))
    return out


def parse_addr_conflicts(stdout: str) -> list[tuple[float, str, str]]:
    """`(epoch, iface, answering MAC upper-cased)` per address conflict
    NetworkManager's probe detected. Pure."""
    out: list[tuple[float, str, str]] = []
    for line in stdout.splitlines():
        m = _CONFLICT_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append((ts, m.group(2), m.group(4).upper()))
    return out


def lease_loss_clause(hn: HostNet, whole_minutes: tuple[float, ...] | None = None) -> str:
    """Connections NetworkManager failed for want of a DHCP lease and how many
    sat beside a whole-path timeout minute on the stream (`whole_minutes`,
    STREAMPING's; `None` is unread). Empty when there were none. Pure."""
    losses = hn.lease_losses or []
    if not losses:
        return ""
    by: dict[str, int] = {}
    for _ts, iface in losses:
        by[iface] = by.get(iface, 0) + 1
    legs = ", ".join(f"{iface} x{n}" for iface, n in sorted(by.items()))
    out = f"; {len(losses)} lost DHCP lease(s) ended a connection ({legs})"
    if whole_minutes is None:
        return out + ", stream timeouts unread"
    hits = sum(
        1
        for ts, _iface in losses
        if any(
            m <= ts + LEASE_LOSS_NEAR_S and m + 60.0 >= ts - LEASE_LOSS_NEAR_S
            for m in whole_minutes
        )
    )
    out += (
        f", {hits} within {LEASE_LOSS_NEAR_S:.0f} s of a minute in which "
        f"{STREAMPING_WHOLE_PATH_CONNS} or more stream connections timed out"
    )
    if hits:
        out += " (those sockets were on the leg that lost its address)"
    return out


def conflict_clause(hn: HostNet) -> str:
    """Address conflicts NetworkManager detected, per interface, and how many
    were answered by one of this box's OWN interfaces (`own_macs`; `None` is
    unread and claims nothing about whose the MAC is). Empty when there were
    none. Pure."""
    conflicts = sorted(hn.conflicts or [])
    if not conflicts:
        return ""
    own = hn.own_macs
    by: dict[str, list[tuple[float, str]]] = {}
    for ts, iface, mac in conflicts:
        by.setdefault(iface, []).append((ts, mac))
    bits = []
    for iface, evs in sorted(by.items()):
        ts, mac = evs[-1]
        who = mac if own is None or mac not in own else f"{own[mac]}, this box's own interface"
        when = datetime.fromtimestamp(ts, UTC).strftime("%m-%d %H:%M:%SZ")
        bits.append(f"{iface} x{len(evs)}, newest {when} answered by {who}")
    out = f"; {len(conflicts)} address conflict(s) by NetworkManager's probe"
    if own is None:
        out += ", own interfaces unread"
    else:
        n_own = sum(1 for _ts, iface, mac in conflicts if own.get(mac, iface) != iface)
        out += f", {n_own} answered by this box's OWN other interface"
    return out + f" ({'; '.join(bits)})"


def route_run(
    samples: list[tuple] | None, iface: str | None
) -> tuple[float, int, str | None] | None:
    """Since when the kernel's default route has been on `iface`, from the
    collector's `net=` samples (`NetSample`: epoch first, interface second):
    `(first sample of the newest unbroken run on it, samples in the run, the
    interface of the sample before the run or None when the run opens the
    read)`. `None` when there are no samples or the newest is on another
    interface (the route moved since the last cycle: no claim). Pure."""
    if not samples or iface is None or samples[-1][1] != iface:
        return None
    n = 0
    for sample in reversed(samples):
        if sample[1] != iface:
            break
        n += 1
    before = samples[-n - 1][1] if n < len(samples) else None
    return (samples[-n][0], n, before)


def assoc_loss_clause(
    hn: HostNet, rx_periods: tuple[tuple[float, float, float], ...] | None = None
) -> str:
    """WiFi association losses in the window and how many sat beside a
    whole-path stream silence. Empty when there were none; with no `rx_gap`
    series the count stands alone and claims nothing about the path. Pure."""
    if not hn.assoc_losses:
        return ""
    n = len(hn.assoc_losses)
    out = f"; {n} wifi association loss(es) (not roams)"
    if not rx_periods:
        return out + ", stream silences unread"
    hits = []
    for ts, _iface in hn.assoc_losses:
        near = [
            p[2]
            for p in rx_periods
            if p[0] <= ts + ASSOC_LOSS_NEAR_S and p[1] >= ts - ASSOC_LOSS_NEAR_S
        ]
        if near and max(near) >= STREAMRX_STALL_S:
            hits.append((ts, max(near)))
    if not hits:
        return out + f", 0 beside a stream silence of {STREAMRX_STALL_S:.0f} s or more"
    when = ", ".join(
        f"{datetime.fromtimestamp(ts, UTC).strftime('%m-%d %H:%M:%SZ')} {gap:.1f} s"
        for ts, gap in hits
    )
    out += (
        f", {len(hits)} with every stream connection silent {STREAMRX_STALL_S:.0f} s or more "
        f"in the same period ({when})"
    )
    if hn.route_wifi is False:
        out += (
            " -- the default route is WIRED: if it was then, that is the gear both legs "
            "share stalling, not the WiFi leg"
        )
    return out


def roam_before(roams: list[RoamEvent], start: float) -> RoamEvent | None:
    """The newest roam inside ROAM_LEAD_S before an episode's start. Pure."""
    best = None
    for r in roams:
        if start - ROAM_LEAD_S <= r.ts <= start and (best is None or r.ts > best.ts):
            best = r
    return best


def episode_alive_gap(
    rx_periods: tuple[tuple[float, float, float], ...] | None, a: float, b: float
) -> float | None:
    """The stream's longest frame-less stretch across [a, b] when that PROVES
    the path carried frames throughout, else `None` (no claim). Pure.

    Proof needs every second of the span inside a measured period -- periods
    chained end to start with no hole, so a daemon that was down or on
    pre-`rx_gap` code proves nothing -- and the longest silence in them under
    both `HOSTNET_ALIVE_GAP_S` and the span's own length: a 3 s episode
    beside a 3 s silence may be the same three seconds."""
    if not rx_periods or b <= a:
        return None
    cover = sorted(p for p in rx_periods if p[1] > a and p[0] < b)
    if not cover or cover[0][0] > a or cover[-1][1] < b:
        return None
    if any(nxt[0] > cur[1] for cur, nxt in zip(cover, cover[1:], strict=False)):
        return None
    gap = max(p[2] for p in cover)
    return gap if gap < min(HOSTNET_ALIVE_GAP_S, b - a) else None


def _episode_alive(
    e: NetEpisode, hn: HostNet, rx_periods: tuple[tuple[float, float, float], ...] | None
) -> float | None:
    """`episode_alive_gap` for a CLOSED episode with a known start, read from
    the roam that led it when there is one. A reboot span and an open one are
    never called alive."""
    if e.start is None or e.end is None or e.reboot:
        return None
    roam = roam_before(hn.roams or [], e.start)
    return episode_alive_gap(rx_periods, roam.ts if roam is not None else e.start, e.end)


def rx_periods_of(rx: object) -> tuple[tuple[float, float, float], ...] | None:
    """The periods of a `read_stream_rx` reading; `None` when it is unreadable
    or empty (no cross-reading, the line as NetworkManager wrote it)."""
    return rx.periods if isinstance(rx, StreamRx) else None


def parse_nm_states(stdout: str) -> list[tuple[float, str, bool]]:
    """`(epoch, state, first_of_boot)` per NetworkManager state transition in
    a `-o short-iso` journal read. `first_of_boot` marks the first transition
    after one of journalctl's `-- Boot <id> --` separators. Any other line
    that is not a transition -- including `-- No entries --` -- is skipped.
    Pure."""
    out: list[tuple[float, str, bool]] = []
    booted = False
    for line in stdout.splitlines():
        if line.startswith("-- Boot "):
            booted = True
            continue
        m = _NM_STATE_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append((ts, m.group(2), booted))
            booted = False
    return out


def net_episodes(states: list[tuple[float, str, bool]]) -> list[NetEpisode]:
    """Offline spans from the transitions. Pure.

    The window's first transition says what came before it: a first line that
    is CONNECTED_GLOBAL with nothing before it is the END of an episode whose
    start the window does not hold -- NM logs a transition only on a change,
    so the state before a `-> GLOBAL` line was not GLOBAL."""
    out: list[NetEpisode] = []
    start: float | None = None
    state: str | None = None
    reboot = False
    for i, (ts, s, booted) in enumerate(states):
        # A boot's first transition closes nothing by itself, but it puts the
        # boundary inside whatever span is open -- or opens one that began
        # with the host down.
        reboot = reboot or booted
        if s == NM_ONLINE:
            if state is not None:
                out.append(NetEpisode(start, ts, state, reboot))
            elif i == 0:
                out.append(NetEpisode(None, ts, "state before the window unread", reboot))
            start = state = None
            reboot = False
        elif state is None:
            start, state = ts, s
    if state is not None:
        out.append(NetEpisode(start, None, state, reboot))
    return out


def parse_link_events(stdout: str) -> list[LinkEvent]:
    """The kernel's `<iface>: Link is Up|Down` lines. Pure."""
    out: list[LinkEvent] = []
    for line in stdout.splitlines():
        m = _LINK_RE.match(line)
        if not m:
            continue
        ts = _iso_ts(m.group(1))
        if ts is not None:
            out.append(LinkEvent(ts, m.group(2), m.group(3) == "Up"))
    return out


def parse_default_route(route_text: str) -> str | None:
    """The interface of the lowest-metric default route in `/proc/net/route`
    (destination and mask both zero). `None` when there is none. Pure."""
    best: tuple[int, str] | None = None
    for line in route_text.splitlines()[1:]:
        f = line.split()
        if len(f) < 8 or f[1] != "00000000" or f[7] != "00000000":
            continue
        try:
            metric = int(f[6])
        except ValueError:
            continue
        if best is None or metric < best[0]:
            best = (metric, f[0])
    return best[1] if best else None


@dataclass(frozen=True)
class HostNet:
    """One reading of the uplink; `None` is unread, never "none"."""

    states: list[tuple[float, str, bool]] | None
    links: list[LinkEvent] | None
    route_iface: str | None
    route_read: bool
    route_wifi: bool | None
    roams: list[RoamEvent] | None = None
    assoc_losses: list[tuple[float, str]] | None = None
    #: `(epoch, iface)` per connection failed for want of a DHCP lease.
    lease_losses: list[tuple[float, str]] | None = None
    #: `(epoch, iface, answering MAC)` per address conflict NM detected.
    conflicts: list[tuple[float, str, str]] | None = None
    #: This box's own interfaces by MAC (upper-cased).
    own_macs: dict[str, str] | None = None
    #: Wired interfaces with a link up that do NOT hold the default route,
    #: each with whether it holds any IPv4 route at all.
    wired_idle: tuple[tuple[str, bool], ...] | None = None


def _journal_window(args: list[str], hours: int) -> str | None:
    try:
        proc = subprocess.run(
            ["journalctl", *args, "-o", "short-iso", "--no-pager", "--since", f"-{hours}h"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def read_own_macs(sys_net: str) -> dict[str, str] | None:
    """`{MAC upper-cased: interface}` for every interface in sysfs with a
    hardware address; `None` when sysfs could not be listed. Never raises."""
    try:
        names = sorted(p.name for p in Path(sys_net).iterdir())
    except OSError:
        return None
    out = {}
    for name in names:
        mac = (_read_text(str(Path(sys_net) / name / "address")) or "").strip().upper()
        if len(mac) == 17 and mac != "00:00:00:00:00:00":
            out.setdefault(mac, name)
    return out


def wired_with_carrier(
    sys_net: str, route_iface: str | None, route_text: str | None
) -> tuple[tuple[str, bool], ...] | None:
    """Physical, non-wireless interfaces whose link is up, the default route's
    own left out, each with whether `/proc/net/route` holds ANY row for it. A
    physical interface has a `device` link in sysfs (a veth, a bridge or `lo`
    does not); `carrier` reads `1` with a link partner. `None` when sysfs or
    the route table could not be read. Never raises."""
    if route_text is None:
        return None
    try:
        names = sorted(p.name for p in Path(sys_net).iterdir())
    except OSError:
        return None
    routed = {line.split()[0] for line in route_text.splitlines()[1:] if line.split()}
    out = []
    for name in names:
        base = Path(sys_net) / name
        if name == route_iface or not (base / "device").exists() or (base / "wireless").exists():
            continue
        if (_read_text(str(base / "carrier")) or "").strip() == "1":
            out.append((name, name in routed))
    return tuple(out)


def read_hostnet(hours: int = HOSTNET_WINDOW_H, sys_net: str = "/sys/class/net") -> HostNet:
    """Never raises; an unread term is `None`."""
    nm = _journal_window(["-u", NM_UNIT], hours)
    kern = _journal_window(["-k"], hours)
    route = _read_text("/proc/net/route")
    iface = parse_default_route(route) if route is not None else None
    wifi = None
    if iface is not None:
        base = Path(sys_net) / iface
        wifi = (base / "wireless").exists() if base.exists() else None
    return HostNet(
        states=parse_nm_states(nm) if nm is not None else None,
        links=parse_link_events(kern) if kern is not None else None,
        roams=parse_roam_events(kern) if kern is not None else None,
        assoc_losses=parse_assoc_losses(nm) if nm is not None else None,
        lease_losses=parse_lease_losses(nm) if nm is not None else None,
        conflicts=parse_addr_conflicts(nm) if nm is not None else None,
        own_macs=read_own_macs(sys_net),
        wired_idle=wired_with_carrier(sys_net, iface, route),
        route_iface=iface,
        route_read=route is not None,
        route_wifi=wifi,
    )


def host_net_line(
    hn: HostNet,
    now: float,
    window_h: int = HOSTNET_WINDOW_H,
    rx_periods: tuple[tuple[float, float, float], ...] | None = None,
    whole_minutes: tuple[float, ...] | None = None,
    net_samples: list[tuple] | None = None,
) -> str:
    """What the uplink did in the window and what path the box is on. Pure.

    Episode half: NetworkManager's not-online spans, each with its length (a
    lower bound, said so, when the window opened or closed inside it) and the
    total. Link half: per interface, the downs in the window and where its
    last event left it -- a Down with no Up after it is the wired path still
    gone. Standing half: the default route's interface and whether it is
    WiFi, because a capture box that failed over reads different lag.
    `rx_periods` is the stream's `rx_gap` series: an episode it received
    straight through is NetworkManager's probe failing, not the path."""

    def z(ts: float) -> str:
        return datetime.fromtimestamp(ts, UTC).strftime("%m-%d %H:%M:%SZ")

    if hn.states is None:
        eps = f"{window_h}h: NetworkManager journal UNREAD (no claim about the uplink)"
    else:
        episodes = net_episodes(hn.states)
        if not episodes:
            eps = f"{window_h}h: 0 offline episode(s)"
        else:
            lo = now - window_h * 3600
            parts = []
            total = 0.0
            led = 0.0
            alive_n = 0
            alive_s = 0.0
            alive_worst: tuple[float, float] | None = None
            alive_last = 0.0
            for e in episodes:
                a = e.start if e.start is not None else lo
                b = e.end if e.end is not None else now
                total += max(0.0, b - a)
                span = f"{(b - a) / 60:.1f} min"
                if e.reboot:
                    span += ", across a REBOOT"
                roam = roam_before(hn.roams or [], e.start) if e.start is not None else None
                if roam is not None:
                    led += a - roam.ts
                    span += (
                        f"; no path from a roam {a - roam.ts:.0f} s earlier"
                        f" = {(b - roam.ts) / 60:.1f} min"
                    )
                alive = _episode_alive(e, hn, rx_periods)
                if alive is not None:
                    # Counted, not listed: fifteen of these a day buried the
                    # row's subject, the episode WITHOUT this reading.
                    alive_n += 1
                    alive_s += b - a
                    if alive_worst is None or alive > alive_worst[0]:
                        alive_worst = (alive, a)
                    alive_last = a
                    continue
                if e.start is None:
                    parts.append(f"..{z(b)} (>= {span}, began before the window)")
                elif e.end is None:
                    parts.append(f"{z(a)}.. STILL OFFLINE ({span} so far, {e.state})")
                else:
                    parts.append(f"{z(a)}..{z(b)} ({span}, {e.state})")
            tot = f"{total / 60:.1f} min"
            if led:
                tot += f" by NetworkManager's state, {(total + led) / 60:.1f} min from the roams"
            if alive_n and alive_worst is not None:
                tot += (
                    f" -- {alive_n} of them ({alive_s / 60:.1f} min) with the stream receiving "
                    "throughout: NetworkManager's connectivity probe, not the path (longest "
                    f"silence {alive_worst[0]:.2f} s in the one at {z(alive_worst[1])}, "
                    f"newest {z(alive_last)})"
                )
            eps = f"{window_h}h: {len(episodes)} offline episode(s), {tot}"
            if parts:
                eps += (" -- the rest: " if alive_n else ": ") + "; ".join(parts)
    if hn.links is None:
        links = "kernel journal UNREAD"
    elif not hn.links:
        links = "no link event"
    else:
        by: dict[str, list[LinkEvent]] = {}
        for ev in sorted(hn.links, key=lambda ev: ev.ts):
            by.setdefault(ev.iface, []).append(ev)
        bits = []
        for iface, evs in sorted(by.items()):
            downs = sum(1 for ev in evs if not ev.up)
            last = evs[-1]
            tail = f"up since {z(last.ts)}" if last.up else f"DOWN since {z(last.ts)}"
            bits.append(f"{iface} {downs} link-down(s), {tail}")
        links = "; ".join(bits)
    if not hn.route_read:
        route = "default route unread"
    elif hn.route_iface is None:
        route = "NO default route"
    else:
        kind = {True: "WIFI", False: "wired", None: "kind unread"}[hn.route_wifi]
        route = f"default route via {hn.route_iface} ({kind})"
        run = route_run(net_samples, hn.route_iface)
        if run is not None:
            since, n, before = run
            came = f"{before} before it" if before else "the whole read"
            route += (
                f" at each of the last {n:,} collector sample(s), since {z(since)[:-4]}Z ({came})"
            )
        if hn.route_wifi and hn.wired_idle:
            route += " while " + ", ".join(
                f"{name} has a link up and "
                + ("does not carry it" if routed else "NO IPv4 route at all")
                for name, routed in hn.wired_idle
            )
    return (
        f"{eps} | link: {links}{roam_clause(hn)}{assoc_loss_clause(hn, rx_periods)}"
        f"{lease_loss_clause(hn, whole_minutes)}{conflict_clause(hn)} | {route}"
    )


def net_dead_spans(
    hn: HostNet,
    now: float,
    window_h: int = HOSTNET_WINDOW_H,
    rx_periods: tuple[tuple[float, float, float], ...] | None = None,
) -> list[tuple[float, float]]:
    """The spans the uplink had no path, as (start, end) epoch seconds: each
    offline episode, opened at the roam that led it when there is one, at the
    window's edge when it began before it, closed at `now` while open. The
    same arithmetic `host_net_line` prints; STREAMFLOW cross-reads it. An
    episode the stream received straight through (`rx_periods`) is not one:
    it can excuse nothing. Pure."""
    out = []
    for e in net_episodes(hn.states or []):
        if _episode_alive(e, hn, rx_periods) is not None:
            continue
        a = e.start if e.start is not None else now - window_h * 3600
        roam = roam_before(hn.roams or [], e.start) if e.start is not None else None
        out.append((roam.ts if roam is not None else a, e.end if e.end is not None else now))
    return out


def _flow_net(
    hn: HostNet, now: float, rx_periods: tuple[tuple[float, float, float], ...] | None = None
) -> list[tuple[float, float]] | None:
    """`None` when NetworkManager's journal was unread: no cross-reading."""
    return None if hn.states is None else net_dead_spans(hn, now, rx_periods=rx_periods)


def roam_clause(hn: HostNet) -> str:
    """WiFi roams in the window and how many cost the path, by the BSSID
    roamed ONTO -- the loss on 11-20 was one direction only. Empty when the
    kernel journal held none (unread is already said by the link half). Pure."""
    if not hn.roams:
        return ""
    starts = [e.start for e in net_episodes(hn.states or []) if e.start is not None]
    by: dict[str, list[int]] = {}
    for r in hn.roams:
        lost = any(r is roam_before(hn.roams, s) for s in starts)
        n = by.setdefault(r.dst, [0, 0])
        n[0] += 1
        n[1] += lost
    lost_n = sum(n[1] for n in by.values())
    per = ", ".join(f"{n[1]} of {n[0]} onto {dst}" for dst, n in sorted(by.items()))
    return f"; {len(hn.roams)} wifi roam(s), {lost_n} followed by an offline episode ({per})"


# --- HOSTFS: the shared filesystem, read against the HOST's threshold -----
# `/` is one btrfs for everything on this box: the archive, the backups, the
# siblings' lakes, Steam, AND the kubelet's image store. The kubelet evicts
# pods on `ephemeral-storage` and runs image GC when that filesystem crosses
# ITS threshold -- measured 2026-11-04 07:16Z onward, 187 reclaim attempts in
# 24h at `usage=85 highThreshold=85`, argocd pods evicted and re-admitted in a
# loop and cilium tearing endpoints down, while QA's `archive disk headroom`
# read 381 GB free against a 90 GB floor: the host's binding limit was 15% of
# the device (~285 GB), three times our floor, and in no line of ours. The
# same ops rule as HOSTMEM: a shared resource's limit is the tightest tenant's.
HOSTFS_WINDOW_H = 24
HOSTFS_PATH = "data"
KUBELET_UNIT = "kubelet"
# The kubelet logs its image-GC thresholds ONLY while usage is above the high
# one, so a reader that takes the threshold from the journal window has it
# exactly when the host is already evicting and loses it the day the window
# quiets -- the 11-06 15:15Z digest read `full in 18.5 d` with the threshold
# ~8 d away (the 11-05 GC lines had just aged out of 24h). The standing
# threshold is CONFIGURATION: `imageGCHighThresholdPercent` /
# `imageGCLowThresholdPercent` in the kubelet's config file, kubelet defaults
# 85 / 80 when the keys are absent (this box's file carries neither). A
# readable config file is the claim that a kubelet is configured here; its
# absence makes no claim, and the journal's own line, when present, wins.
KUBELET_CONFIG_PATH = "/var/lib/kubelet/config.yaml"
KUBELET_GC_DEFAULT_HIGH_PCT = 85
KUBELET_GC_DEFAULT_LOW_PCT = 80
_KUBE_CFG_HIGH_RE = re.compile(r"^imageGCHighThresholdPercent:\s*(\d+)\s*$", re.M)
_KUBE_CFG_LOW_RE = re.compile(r"^imageGCLowThresholdPercent:\s*(\d+)\s*$", re.M)
_KUBE_RECLAIM_RE = re.compile(
    r'^(\S+) .*"Eviction manager: attempting to reclaim" resourceName="([^"]+)"'
)
# What an attempt LED TO (mistakes #190). "attempting to reclaim" is the
# kubelet noticing pressure, every ~10 s for as long as it lasts; the cost is
# in the lines after it. Read 2026-11-13 14:52Z, 24h: 579 attempts = 214 pods
# evicted, 353 passes where only critical pods were left ("unable to evict
# any pods from the node" -- pressure the kubelet can no longer answer), 5
# relieved by image GC alone, 7 evictions that timed out. The digest had
# printed the 579 for nine days and none of the four.
_KUBE_EVICTED_RE = re.compile(r'"Eviction manager: pod is evicted successfully" pod="([^"]+)"')
_KUBE_STUCK = '"Eviction manager: unable to evict any pods from the node"'
_KUBE_RELIEVED = '"Eviction manager: able to reduce resource pressure without evicting pods."'
_KUBE_FAILED = '"Eviction manager: pod failed to evict"'
# The eviction manager's OWN failure (mistakes #193). After the 2026-11-13
# 23:33Z reboot the control plane never came back, the kubelet had no node
# object, and every 10 s pass logged this instead of an attempt: 1,102 lines
# in 3 h with the disk 23 GB past the threshold. A manager that cannot read
# node stats logs no attempt and evicts nothing, so its silence is not relief.
_KUBE_BLIND_RE = re.compile(r'^(\S+) .*"Eviction manager: failed to get summary stats"')
_KUBE_GC_RE = re.compile(
    r"Disk usage on image filesystem is over the high threshold.*?"
    r"usage=(\d+) highThreshold=(\d+).*?lowThreshold=(\d+)"
)


@dataclass(frozen=True)
class HostFs:
    """One reading of the archive's filesystem, every field `None` when unread."""

    free_b: int | None
    size_b: int | None


@dataclass(frozen=True)
class KubeletPressure:
    """What the kubelet said about the filesystem in the window. Pure data."""

    reclaims: tuple[tuple[float, str], ...]  # (epoch, resourceName)
    gc_usage_pct: int | None  # the LATEST image-GC line's usage / thresholds
    gc_high_pct: int | None
    gc_low_pct: int | None
    cfg_high_pct: int | None = None  # the CONFIGURED thresholds; None = config unread
    cfg_low_pct: int | None = None
    evicted: tuple[str, ...] = ()  # pod of every "pod is evicted successfully"
    stuck_n: int = 0  # passes with no evictable pod left
    relieved_n: int = 0  # passes relieved without evicting a pod
    failed_n: int = 0  # evictions that failed (kill timeout)
    blind: tuple[float, ...] = ()  # epoch of every pass that could not read node stats

    @property
    def blind_tail(self) -> tuple[float, ...]:
        """The blind passes AFTER the last attempt: the manager's state at the
        window's end. An attempt proves it could see; nothing else it logs does."""
        last = self.reclaims[-1][0] if self.reclaims else float("-inf")
        return tuple(t for t in self.blind if t > last)

    @property
    def high_pct(self) -> int | None:
        """The threshold the line reads: the journal's when it logged one in
        the window, else the configured one, else none."""
        return self.gc_high_pct if self.gc_high_pct is not None else self.cfg_high_pct

    @property
    def low_pct(self) -> int | None:
        return self.gc_low_pct if self.gc_high_pct is not None else self.cfg_low_pct


def read_hostfs(path: str = HOSTFS_PATH) -> HostFs:
    """`statvfs` of the archive directory; unread on any error."""
    try:
        st = os.statvfs(path)
    except OSError:
        return HostFs(None, None)
    return HostFs(st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize)


def parse_kubelet_config(text: str) -> tuple[int, int]:
    """The configured image-GC thresholds from a kubelet config file's text;
    kubelet defaults for keys the file does not set. Pure."""
    h = _KUBE_CFG_HIGH_RE.search(text)
    lo = _KUBE_CFG_LOW_RE.search(text)
    return (
        int(h.group(1)) if h else KUBELET_GC_DEFAULT_HIGH_PCT,
        int(lo.group(1)) if lo else KUBELET_GC_DEFAULT_LOW_PCT,
    )


def read_kubelet_config(path: str = KUBELET_CONFIG_PATH) -> tuple[int, int] | None:
    """The configured thresholds, or `None` when there is no readable config
    (no kubelet here, or not ours to read): no claim about a threshold."""
    try:
        with open(path, encoding="utf-8") as fh:
            return parse_kubelet_config(fh.read())
    except OSError:
        return None


def parse_kubelet(text: str, config: tuple[int, int] | None = None) -> KubeletPressure:
    """The kubelet journal's eviction attempts and its latest image-GC
    threshold line, plus the configured thresholds when the caller read
    them. Pure. A box with no kubelet parses as quiet."""
    reclaims: list[tuple[float, str]] = []
    gc: tuple[int, int, int] | None = None
    evicted: list[str] = []
    stuck = relieved = failed = 0
    blind: list[float] = []
    for line in text.splitlines():
        b = _KUBE_BLIND_RE.match(line)
        if b:
            try:
                blind.append(datetime.fromisoformat(b.group(1)).timestamp())
            except ValueError:
                continue
            continue
        e = _KUBE_EVICTED_RE.search(line)
        if e:
            evicted.append(e.group(1))
            continue
        if _KUBE_STUCK in line:
            stuck += 1
            continue
        if _KUBE_RELIEVED in line:
            relieved += 1
            continue
        if _KUBE_FAILED in line:
            failed += 1
            continue
        m = _KUBE_RECLAIM_RE.match(line)
        if m:
            try:
                ts = datetime.fromisoformat(m.group(1)).timestamp()
            except ValueError:
                continue
            reclaims.append((ts, m.group(2)))
            continue
        g = _KUBE_GC_RE.search(line)
        if g:
            gc = (int(g.group(1)), int(g.group(2)), int(g.group(3)))
    cfg = (None, None) if config is None else config
    out = (tuple(evicted), stuck, relieved, failed, tuple(blind))
    if gc is None:
        return KubeletPressure(tuple(reclaims), None, None, None, *cfg, *out)
    return KubeletPressure(tuple(reclaims), *gc, *cfg, *out)


def kubelet_outcome_text(kube: KubeletPressure) -> str:
    """What the window's eviction attempts led to, as one clause. Pure.

    An attempt count is how long the pressure lasted in 10 s passes; these
    are what it cost: pods actually evicted (and how many distinct names --
    a StatefulSet pod comes back under the same name and is evicted again),
    passes where nothing evictable was left, passes image GC answered alone,
    and evictions that failed."""
    return (
        f" = {len(kube.evicted)} pod(s) evicted ({len(set(kube.evicted))} distinct name(s)), "
        f"{kube.stuck_n} pass(es) with no evictable pod left, "
        f"{kube.relieved_n} relieved without evicting, {kube.failed_n} failed eviction(s)"
    )


def kubelet_blind_text(kube: KubeletPressure) -> str:
    """The eviction manager's own blindness, as one clause; empty when it
    logged none. Pure. Passes after the last attempt are the state NOW and
    are said as `BLIND since`; earlier ones were followed by an attempt and
    are only counted."""
    if not kube.blind:
        return ""
    tail = kube.blind_tail
    earlier = len(kube.blind) - len(tail)
    out = ""
    if tail:
        since = datetime.fromtimestamp(tail[0], UTC).strftime("%m-%d %H:%MZ")
        last = datetime.fromtimestamp(tail[-1], UTC).strftime("%H:%MZ")
        out = (
            f"; eviction manager BLIND since {since}: {len(tail)} pass(es) could not read "
            f"node stats (last {last}) -- it can neither attempt nor evict, so no attempt "
            "after that is not relief"
        )
    if earlier:
        out += f"; {earlier} blind pass(es) earlier in the window, each followed by an attempt"
    return out


def read_kubelet_window(hours: int = HOSTFS_WINDOW_H) -> KubeletPressure | None:
    """The kubelet's journal over the window; `None` when it could not be
    read. No kubelet unit at all reads as an empty journal, i.e. quiet."""
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                KUBELET_UNIT,
                "-o",
                "short-iso",
                "--no-pager",
                "--since",
                f"-{hours}h",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_kubelet(proc.stdout, read_kubelet_config())


# The distance to the threshold is a level; what the user acts on is a TIME,
# and a time needs a rate. The kubelet crossed on 2026-11-04 at ~70 GB/day of
# shared burn while QA's daily sample said 5 days to ITS floor (mistakes
# #156); the collector prints `fs_free_b=` every 5 minutes, so the pace over
# the last day is in the journal at hour resolution already. Measured
# 2026-11-06 over 96h / 1,150 samples, three things make the raw series
# unusable as endpoints: (a) a rise is a deletion, not a negative burn
# (#160); (b) transient files CHURN free space by 1-35 GB between
# consecutive 5-min samples dozens of times a day (a sibling's DuckDB spill
# written then unlinked, image GC), so any per-sample rule is noise; and (c)
# the disk is FREED a little several times a day (kubelet image GC under its
# eviction loop, backup slots rotating, spills), 2-25 GB each -- and those
# recur, so they belong in the NET burn the horizon needs, not in a reset.
# A transient file can only LOWER a reading, so the hour's MAXIMUM is the
# sample taken with the fewest temporaries present -- the churn-free
# CEILING. The first cut (e3eb5e1, 11-06 02:40Z) took the hour's MINIMUM
# from the same premise, modelling the churn as momentary RISES; measured
# 2026-11-06 08:30Z over the same 96h, the churn is DIPS -- 15-30 GB gone and
# back inside 5-15 min in the sweep hours (05:21 569.9 -> 05:30 551.8 ->
# 05:40 564.9 GB; 07:06 562.0 -> 07:30 535.8 -> 07:35 552.8 -> 07:45 532.6 ->
# 07:55 548.4), the same hours the day before -- so the minimum IS the
# churn: hour-to-hour, minima moved with sd 10.6 GB and maxima 4.9 GB, the
# 07Z minimum sat 41 GB under its neighbours' and the maximum 2.3, and at
# short post-reset spans the minima read 132 and 103 GB/day where the
# maxima read 85 and 70 around QA's ~70 (mistakes #162). The pace is the
# fall between the median of the oldest `FS_PACE_END_K` ceilings and the
# median of the youngest (one hour whose ceiling sits low cannot carry an
# endpoint), restarted only at a ceiling that rises by more than
# `DISK_RISE_RESET_FRAC` of the previous one -- QA's own rule for a
# deletion -- and named when it does. Replayed over the 72h before shipping:
# a 1 GB reset read `unresolved` at 18 of 24 three-hourly checkpoints
# (mistakes #161); the 10% reset resolves at 20 of 24 and reads 47-99 GB/day
# around QA's daily ~70. Its blind side is a deletion UNDER 10% inside the
# span (the +30 GB step of 11-05 19Z read as "not filling" for ~12h), so the
# clause carries the largest in-span ceiling rise beside the net pace: a net
# that is small or negative next to a rise of its own size is that rise.
# The ceiling's own blind side, by construction: a file deleted and
# re-created INSIDE one hour reads as the deleted moment -- absent from the
# 96h measured (no sample above the trend between its neighbours).
# The reset's blind side is a cleanup split into steps: 2026-11-08 00:20Z,
# 01:10Z and 01:30Z a sibling deleted 59 GB of agent worktrees as +19.9,
# +21.3 and +7.4 GB, each under 10% of ~450 GB free, and the clause read
# `net burn 22 GB/day ... threshold in 8.4 d` over a day whose gross fall was
# ~73 GB/day (threshold in 2.5 d). The largest rise (+24 GB) said nothing of
# the sum. So the clause carries the SUM of in-span ceiling rises at or
# above `FS_PACE_RISE_FLOOR_B` and the GROSS burn it implies (net + freed /
# span) with the gross horizon: the net assumes the frees recur, the gross
# assumes they do not, and the reader is handed both rather than a reset
# heuristic deciding which story a one-off cleanup tells.
FS_PACE_WINDOW_H = HOSTFS_WINDOW_H
COLLECT_UNIT = "hyxlab-collect.service"
#: Hours of post-reset span under which no rate is printed. One hour's
#: ceiling can sit ~20 GB below its neighbours' (a spill present all hour);
#: over 6h that is the size of the ~60 GB/day signal, over 24h a quarter.
FS_PACE_MIN_H = 6.0
#: Ceilings at each end whose median is the endpoint.
FS_PACE_END_K = 3
#: A ceiling-to-ceiling rise under this is jitter: not named, not summed.
FS_PACE_RISE_FLOOR_B = 10**9
#: A rise is a deletion only above this, whatever share of free space it is.
#: The reset rule is relative to FREE, and free shrinks as the disk fills: at
#: 124 GB free the sibling's nightly spill lifting (115.4 -> 137.8 GB between
#: the 12:30Z and 13:15Z samples of 2026-11-16, after sitting 5.5 h under
#: every hourly ceiling) was +13.6 GB = 11% and restarted the pace, so the
#: clause read `unresolved` at ~2 d from full -- the one day a time was owed.
#: That spill is 7-43 GB at the 5-min samples (mistakes #189) and recurs
#: nightly, so it nets into the burn like every other recurring free; 50 GB
#: is above it and under every deletion that ever reset the series (59 GB in
#: steps on 11-08 did not, by design; 339 GB on 11-05 did).
FS_PACE_RESET_FLOOR_B = 50 * 10**9
_FS_FREE_RE = re.compile(r"fs_free_b=(\d+)")


@dataclass(frozen=True)
class FsPace:
    """The filesystem's filling pace from the collector's own samples. Pure data.

    `hours` is the count of post-reset hourly ceilings, `span_h` the time
    between the endpoint medians (first to last ceiling when there are too few
    for a median). `burn_b_per_day` is the NET fall per day, None when the span
    is under `FS_PACE_MIN_H` (too short to be a rate), and may be <= 0 (not
    filling). `reset_b` is the rise of the youngest hourly ceiling the pace was
    taken AFTER (a deletion), None when the window holds none. `rise_b` is the
    largest ceiling-to-ceiling rise INSIDE the span, None when none rose.
    `freed_b` is the SUM of in-span rises at or above `FS_PACE_RISE_FLOOR_B`
    (0 when none): what deletions gave back inside the span, which the net
    burn has already subtracted.
    """

    n: int
    hours: int
    span_h: float
    burn_b_per_day: float | None
    reset_b: int | None
    rise_b: int | None
    freed_b: int = 0
    #: The lowest SAMPLE in the whole window (not only after a reset), its
    #: instant, and how far it sat under its own clock hour's ceiling.
    floor_b: int | None = None
    floor_ts: float | None = None
    floor_dip_b: int = 0
    #: The largest fall of a sample under its own clock hour's ceiling in the
    #: whole window: what a transient (the sibling's nightly spill) takes on
    #: top of the level. A LOWER bound -- a spill present all hour lowers the
    #: ceiling too, and the kubelet-grade truth is sampled every 10 s, not 300.
    dip_max_b: int = 0
    #: First post-reset ceiling minus the newest, and the hours between them:
    #: a FALL, carried so the unresolved state after a cleanup can say how much
    #: of the cleanup is already gone. Never a rate (see `FS_PACE_MIN_H`).
    fall_b: int | None = None
    fall_h: float = 0.0

    @property
    def gross_b_per_day(self) -> float | None:
        """The fall per day with the in-span frees added back: the pace the
        disk fills at if nothing is deleted again. None while the net is."""
        if self.burn_b_per_day is None or self.span_h <= 0:
            return None
        return self.burn_b_per_day + self.freed_b / (self.span_h / 24.0)


def parse_fs_free_series(stdout: str) -> list[tuple[float, int]]:
    """(epoch_s, free_b) per collector cycle line carrying `fs_free_b=N`,
    oldest first. `fs_free_b=None` (statvfs failed that cycle) is skipped."""
    out = []
    for ts, rec in _journal_json(stdout):
        msg = rec.get("MESSAGE")
        m = _FS_FREE_RE.search(msg) if isinstance(msg, str) else None
        if m is not None:
            out.append((ts, int(m.group(1))))
    return sorted(out)


def read_fs_free_series(hours: int = FS_PACE_WINDOW_H) -> list[tuple[float, int]] | None:
    """The collector's free-space samples over the window; None when the
    journal could not be read (distinct from a window with no cycles)."""
    text = _journal_hourly(
        [
            "-u",
            COLLECT_UNIT,
            "--grep=fs_free_b=",
            "-o",
            "json",
            "--output-fields=MESSAGE,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    return parse_fs_free_series(text) if text is not None else None


# --- HOSTIO: the shared disk's stall, from the collector's `io_full_us=` -----
# The stream's flush hold is DuckDB's commit and checkpoint, i.e. fsync, and
# it tracks the HOST's IO pressure whoever causes it: 2026-11-25 11:10-14:16Z
# read 3.02 s/flush against 1.5-1.6 either side (commit 0.32 -> 0.70, close
# 1.07 -> 2.22) while a sibling's job spilled 8 GB and our own test suite ran,
# and the shadow's hold flagged `BEYOND THE ARCHIVE` over the same hours. Both
# were attributed by hand from `/proc/pressure/io`, which keeps no history.
# The collector now prints the kernel's lifetime `full total=` on its 5-min
# line; this row differences it by clock hour and prices the stream's own
# flush hold inside the pressured hours against the rest.
#
# The bar is a share of wall time every non-idle task was stalled on IO.
# Hand readings that day: `avg300` 0.30-0.60% on the quiet disk, 9.5% in the
# hump. 3% is 5x the quiet ceiling and a third of the one hump measured --
# a bar from two readings, to be re-set from the row's own first week.
HOSTIO_WINDOW_H = 24
HOSTIO_PRESSURED_SHARE = 0.03
#: An hour is judged only on this much measured span: one 5-min interval
#: straddling an hour's edge is not that hour's reading.
HOSTIO_MIN_HOUR_S = 900.0
HOSTIO_NAMED_HOURS = 6
_IO_FULL_RE = re.compile(r"io_full_us=(\d+)")


def parse_io_full_series(stdout: str) -> list[tuple[float, int]]:
    """(epoch_s, lifetime stall us) per collector cycle line carrying
    `io_full_us=N`, oldest first. `io_full_us=None` is skipped."""
    out = []
    for ts, rec in _journal_json(stdout):
        msg = rec.get("MESSAGE")
        m = _IO_FULL_RE.search(msg) if isinstance(msg, str) else None
        if m is not None:
            out.append((ts, int(m.group(1))))
    return sorted(out)


def read_io_full_series(hours: int = HOSTIO_WINDOW_H) -> list[tuple[float, int]] | None:
    text = _journal_hourly(
        [
            "-u",
            COLLECT_UNIT,
            "--grep=io_full_us=",
            "-o",
            "json",
            "--output-fields=MESSAGE,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    return parse_io_full_series(text) if text is not None else None


def io_stall_by_hour(samples: list[tuple[float, int]]) -> dict[int, tuple[float, float]]:
    """epoch hour -> (stalled s, measured span s). Each pair of consecutive
    samples is one interval, its stall spread evenly over the clock hours it
    crosses. A counter that went DOWN is a reboot: that interval is unmeasured
    (neither stall nor span), never a negative share. Pure."""
    out: dict[int, tuple[float, float]] = {}
    for (t0, u0), (t1, u1) in zip(samples, samples[1:], strict=False):
        if u1 < u0 or t1 <= t0:
            continue
        rate = (u1 - u0) / 1e6 / (t1 - t0)
        t = t0
        while t < t1:
            hour = int(t) // 3600
            end = min(t1, (hour + 1) * 3600.0)
            stall, span = out.get(hour, (0.0, 0.0))
            out[hour] = (stall + rate * (end - t), span + (end - t))
            t = end
    return out


def host_io_line(
    samples: list[tuple[float, int]] | None,
    hold: StreamHold | None | str = None,
    hours: int = HOSTIO_WINDOW_H,
    bar: float = HOSTIO_PRESSURED_SHARE,
) -> str:
    """Render the window. Unmeasured is said, never printed as a quiet disk:
    a collector on code from before the field prints no sample at all."""
    if samples is None:
        return f"{hours}h: journal unreadable"
    by_hour = io_stall_by_hour(samples)
    span = sum(sp for _, sp in by_hour.values())
    if span <= 0:
        return (
            f"{hours}h: host IO stall UNMEASURED -- {len(samples)} collector cycle line(s) carry "
            "io_full_us (two are one interval; the collector prints it from the promote that "
            "shipped it)"
        )
    stall = sum(st for st, _ in by_hour.values())
    judged = {h: st / sp for h, (st, sp) in by_hour.items() if sp >= HOSTIO_MIN_HOUR_S}
    head = (
        f"{hours}h: every task stalled on IO for {stall:,.0f} s of {span / 3600:.1f} h measured "
        f"({stall / span:.2%})"
    )
    if not judged:
        return f"{head} | no clock hour with {HOSTIO_MIN_HOUR_S / 60:.0f} min measured yet"

    def hh(h: int) -> str:
        return f"{datetime.fromtimestamp(h * 3600, UTC):%m-%d %HZ}"

    top = max(judged, key=lambda h: judged[h])
    busiest = f"busiest hour {hh(top)} {judged[top]:.1%}"
    hot = sorted(h for h, share in judged.items() if share >= bar)
    if not hot:
        return f"{head} | {busiest} | no hour at or over {bar:.0%} of {len(judged)} judged"
    named = ", ".join(f"{hh(h)} {judged[h]:.0%}" for h in hot[:HOSTIO_NAMED_HOURS])
    more = f" (+{len(hot) - HOSTIO_NAMED_HOURS} more)" if len(hot) > HOSTIO_NAMED_HOURS else ""
    pressured = (
        f"PRESSURED: {len(hot)} of {len(judged)} judged hour(s) at or over {bar:.0%}: {named}{more}"
    )
    return f"{head} | {busiest} | {pressured}{_io_stream_hold(hold, set(hot), set(judged))}"


def _io_stream_hold(hold: StreamHold | None | str, hot: set[int], judged: set[int]) -> str:
    """` | stream flush hold ...`: the daemon's seconds per flush inside the
    pressured hours against the other JUDGED hours -- an hour the disk was
    not measured in votes on neither side. Empty when either side is."""
    if not isinstance(hold, StreamHold):
        return ""

    def per_flush(hs: set[int]) -> float | None:
        n = sum(hold.by_hour[h][0] for h in hs if h in hold.by_hour)
        s = sum(hold.by_hour[h][1] for h in hs if h in hold.by_hour)
        return s / n if n else None

    inside, outside = per_flush(hot), per_flush(judged - hot)
    if inside is None or outside is None:
        return ""
    return (
        f" | stream flush hold {inside:.2f} s/flush in those hour(s), {outside:.2f} in the "
        f"other judged hours (x{inside / outside:.2f})"
        if outside > 0
        else ""
    )


# --- HOSTTCP: the path's loss, from the collector's `net=` ---------------------
# 2026-11-26 16:30-18:22Z: 45 keepalive timeouts on 20 stream connections of
# both venues, receive-lag p99 3-30 s with the median untouched, on the wired
# route with no link event, the loop on time, no whole-path silence (STREAMRX
# clean) and NetworkManager's four probe blips of those hours no different in
# kind from the 30 before them that cost nothing. Every row said what the loss
# was not. The collector now prints the default route's interface with its
# byte counters and the host's TCP counters on its 5-min line; this row
# differences them by clock hour into three readings:
#   - arrivals out of order, as a share of segments received: the inbound
#     side, which is the side daemons that receive for a living lose on;
#   - segments resent that were NOT SYN retries, as a share of segments sent;
#   - SYN retries, counted apart: a peer that never answers (measured that
#     day: the kubelet dialling a dead control plane, 104 of 104 resends in a
#     quiet 45 s) is a constant, and folded in it would have been the row;
# and the bytes the interface carried meanwhile (a tenant of this box
# saturating the link shows there; a neighbour on the LAN does not). The
# counters are the HOST's, every tenant's connections together.
#
# No verdict bar ON THE HOUR (the interval clause has one, see
# HOSTTCP_OOO_INTERVAL_BAR): the field shipped after the one lossy window it was built
# for, so the row has no lossy hour to be set from (quiet readings 20:17-20Z:
# 0.7% out of order, 0 data resends). It names the worst hour of each reading
# against the window's median hour; set a bar from the first episode it sees.
#
# That both shares answer to loss was rehearsed the day it shipped, in a
# private network namespace (`unshare -Urn`, `tc ... netem loss` on lo, a
# 210 MB transfer, three runs a rate): out of order / data resent read
# 0.000% / 0.000% at no loss on 3 of 3, then medians 0.12 / 0.06% at 0.1%
# loss, 1.15 / 0.37% at 0.5%, 3.56 / 1.92% at 2%, 6.76 / 4.25% at 5%. They
# are DETECTORS, not gauges: single runs at one rate differ x8, and loopback
# counts offloaded super-segments. A quiet 0.87% out of order on the real
# path is therefore this path's own floor (reordering or standing loss), and
# the reading is the hour against the median, never the share alone.
HOSTTCP_WINDOW_H = 24
_NET_RE = re.compile(r" net=([^/\s]+)/(\d+)/(\d+)/(\d+)/(\d+)/(\d+)/(\d+)/(\d+)(?!/)")

#: (epoch_s, iface, rx bytes, tx bytes, segments sent, resent, SYN retries,
#: segments received, received out of order) -- lifetime counters.
NetSample = tuple[float, str, int, int, int, int, int, int, int]


@dataclass(frozen=True)
class NetHour:
    """One clock hour's share of the intervals that crossed it."""

    sent: float = 0.0
    data_resent: float = 0.0
    syn_retries: float = 0.0
    received: float = 0.0
    out_of_order: float = 0.0
    rx_bytes: float = 0.0
    span_s: float = 0.0


def parse_net_series(stdout: str) -> list[NetSample]:
    """One sample per collector cycle line carrying `net=<iface>/...`, oldest
    first. `net=None` is skipped."""
    out: list[NetSample] = []
    for ts, rec in _journal_json(stdout):
        msg = rec.get("MESSAGE")
        m = _NET_RE.search(msg) if isinstance(msg, str) else None
        if m is not None:
            out.append((ts, m.group(1), *(int(g) for g in m.groups()[1:])))
    return sorted(out)


def read_net_series(hours: int = HOSTTCP_WINDOW_H) -> list[NetSample] | None:
    text = _journal_hourly(
        [
            "-u",
            COLLECT_UNIT,
            "--grep= net=",
            "-o",
            "json",
            "--output-fields=MESSAGE,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    return parse_net_series(text) if text is not None else None


def _net_intervals(samples: list[NetSample]) -> list[tuple[NetSample, NetSample]]:
    """The consecutive pairs that are one path's reading: same interface,
    time moving forward, no counter going down."""
    return [
        (a, b)
        for a, b in zip(samples, samples[1:], strict=False)
        if b[0] > a[0] and a[1] == b[1] and all(y >= x for x, y in zip(a[2:], b[2:], strict=True))
    ]


def net_route_clause(samples: list[NetSample]) -> str:
    """`on <iface>` for the interfaces the MEASURED intervals ran on. The
    route is said to have changed only when two interfaces each carried a
    measured interval; an interface seen in samples that close no interval
    (2026-11-26 21:45Z: ONE collector cycle landed inside a NetworkManager
    probe blip, default route on WiFi for 3-51 s, and `the route CHANGED: the
    hours are not one path` rode the whole 24 h window over hours that were
    all one path) is named with its sample count and what it cost. Pure."""
    measured = sorted({a[1] for a, _b in _net_intervals(samples)})
    stray = sorted({s[1] for s in samples} - set(measured))
    route = f"on {', '.join(measured)}"
    if len(measured) > 1:
        route += " (the route CHANGED: the hours are not one path)"
    if stray:
        n = sum(1 for s in samples if s[1] in stray)
        route += (
            f" ({n} sample(s) on {', '.join(stray)} closed no interval -- the route was "
            "elsewhere for under two collector cycles; the intervals touching them are dropped)"
        )
    return route


#: A collector interval at or over this share of segments received out of
#: order is counted and named. Measured 2026-11-26 20:45Z..11-27 02:15Z, the
#: row's first 64 intervals on the wired route: median 1.19%, p90 2.76%, and
#: the four at or over 5% (23:26Z 6.5%, 23:45Z 10.5%, 02:00Z 5.1%, 02:10Z
#: 10.4%) were each followed by a stream `keepalive ping timeout` within
#: 6 min -- 7 of the window's 11. The HOUR dilutes it: 23Z read 2.4%, x1.7
#: its median. It is a detector's bar, not a clearance: the other 4 timeouts
#: (21:09:15-27Z, four connections in 12 s) sat in an interval at 1.65%,
#: 41-53 s after the WiFi leg roamed (21:08:34Z) with the route wired -- the
#: shared-gear stall HOSTNET's roam clause carries, which reorders nothing.
HOSTTCP_OOO_INTERVAL_BAR = 0.05
#: An interval shorter than this is two samples of one cycle, not a reading.
HOSTTCP_MIN_INTERVAL_S = 120.0


def net_interval_clause(samples: list[NetSample], bar: float = HOSTTCP_OOO_INTERVAL_BAR) -> str:
    """The inbound share at the collector's own cadence: the worst interval
    against the median interval, and the ones at or over `bar`. Pure."""
    shares = {
        a[0]: (b[8] - a[8]) / (b[7] - a[7])
        for a, b in _net_intervals(samples)
        if b[0] - a[0] >= HOSTTCP_MIN_INTERVAL_S and b[7] > a[7]
    }
    if not shares:
        return "by collector interval: none measured"
    vals = sorted(shares.values())
    med = vals[len(vals) // 2]
    top = max(shares, key=lambda t: shares[t])

    def stamp(t: float) -> str:
        return f"{datetime.fromtimestamp(t, UTC):%m-%d %H:%MZ}"

    times = f"x{shares[top] / med:.1f} the median interval's {med:.3%}" if med > 0 else "median 0"
    over = sorted(t for t, v in shares.items() if v >= bar)
    head = (
        f"by collector interval (starts): worst {stamp(top)} {shares[top]:.3%} out of order "
        f"({times}); {len(over)} of {len(shares)} at or over {bar:.0%}"
    )
    if not over:
        return head
    shown = over[-4:]
    more = f"{len(over) - len(shown)} earlier, then " if len(over) > len(shown) else ""
    return (
        f"{head}: {more}{', '.join(f'{stamp(t)} {shares[t]:.1%}' for t in shown)} -- read "
        "STREAMPING's timeouts in the 6 min after each"
    )


def net_by_hour(samples: list[NetSample]) -> dict[int, NetHour]:
    """epoch hour -> that hour's counts, each interval spread evenly over the
    clock hours it crosses. An interval whose interface changed, or in which
    any counter went DOWN (a reboot, an interface re-created), is unmeasured:
    two paths are not one series. Pure."""
    out: dict[int, NetHour] = {}
    for a, b in _net_intervals(samples):
        t0, t1 = a[0], b[0]
        rx, _tx, sent, resent, syn, recv, ofo = (y - x for x, y in zip(a[2:], b[2:], strict=True))
        t = t0
        while t < t1:
            hour = int(t) // 3600
            end = min(t1, (hour + 1) * 3600.0)
            f = (end - t) / (t1 - t0)
            h = out.get(hour, NetHour())
            out[hour] = NetHour(
                h.sent + sent * f,
                h.data_resent + max(0, resent - syn) * f,
                h.syn_retries + syn * f,
                h.received + recv * f,
                h.out_of_order + ofo * f,
                h.rx_bytes + rx * f,
                h.span_s + (end - t),
            )
            t = end
    return out


def _worst_vs_median(by_hour: dict[int, float], unit: str) -> str:
    """`worst hour <when> <share> <unit> (xN the median hour's <share>)`."""
    vals = sorted(by_hour.values())
    med = vals[len(vals) // 2]
    top = max(by_hour, key=lambda h: by_hour[h])
    times = f"x{by_hour[top] / med:.1f} the median hour's {med:.3%}" if med > 0 else "median 0"
    when = f"{datetime.fromtimestamp(top * 3600, UTC):%m-%d %HZ}"
    return f"worst hour {when} {by_hour[top]:.3%} {unit} ({times})"


def host_tcp_line(samples: list[NetSample] | None, hours: int = HOSTTCP_WINDOW_H) -> str:
    """Render the window. Unmeasured is said, never printed as a clean path."""
    if samples is None:
        return f"{hours}h: journal unreadable"
    by_hour = net_by_hour(samples)
    span = sum(h.span_s for h in by_hour.values())
    sent = sum(h.sent for h in by_hour.values())
    recv = sum(h.received for h in by_hour.values())
    if span <= 0 or sent <= 0 or recv <= 0:
        return (
            f"{hours}h: host TCP loss UNMEASURED -- {len(samples)} collector cycle line(s) "
            "carry net= (two on one interface are one interval; the collector prints it from "
            "the promote that shipped it)"
        )
    ofo = sum(h.out_of_order for h in by_hour.values())
    resent = sum(h.data_resent for h in by_hour.values())
    syn = sum(h.syn_retries for h in by_hour.values())
    route = net_route_clause(samples)
    head = (
        f"{hours}h, {span / 3600:.1f} h measured {route}: {ofo:,.0f} of {recv:,.0f} TCP "
        f"segments received arrived out of order ({ofo / recv:.3%}); {resent:,.0f} of "
        f"{sent:,.0f} sent were resent ({resent / sent:.3%}), SYN retries apart "
        f"({syn:,.0f} = {syn / span * 60:.0f}/min to a peer that did not answer: not path loss)"
    )
    judged = {
        k: h
        for k, h in by_hour.items()
        if h.span_s >= HOSTIO_MIN_HOUR_S and h.sent > 0 and h.received > 0
    }
    if len(judged) < 2:
        return f"{head} | under 2 clock hours with {HOSTIO_MIN_HOUR_S / 60:.0f} min measured yet"
    rates = {k: h.rx_bytes / h.span_s / 1e6 for k, h in judged.items()}
    med_rx = sorted(rates.values())[len(rates) // 2]
    worst_in = max(judged, key=lambda k: judged[k].out_of_order / judged[k].received)
    return (
        f"{head} | inbound: "
        f"{_worst_vs_median({k: h.out_of_order / h.received for k, h in judged.items()}, 'out of order')}"
        f" at {rates[worst_in]:.2f} MB/s received against a median {med_rx:.2f} | outbound: "
        f"{_worst_vs_median({k: h.data_resent / h.sent for k, h in judged.items()}, 'resent')}"
        f" | {net_interval_clause(samples)}"
        f" | {len(judged)} hour(s) judged, no bar set on the hour: every tenant's connections "
        "together"
    )


def hourly_ceilings(samples: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """Each clock hour's MAXIMUM free reading with the instant it was taken,
    oldest first: the sample with the fewest temporaries present. Pure."""
    ceils: dict[int, tuple[float, int]] = {}
    for ts, free in samples:
        h = int(ts) // 3600
        cur = ceils.get(h)
        if cur is None or free > cur[1]:
            ceils[h] = (ts, free)
    return [ceils[h] for h in sorted(ceils)]


def sample_dips(samples: list[tuple[float, int]]) -> list[int]:
    """How far each sample sat under the level it CAME BACK to, one per
    sample in order: its clock hour's ceiling, or -- when that ceiling was
    taken after the sample -- the lower of it and the level seen before the
    sample (the previous hour's ceiling, this hour's earlier samples). Pure.

    A dip is a level that comes back, and it comes back only as far as it
    had been. A sample taken BEFORE a rise in the hour the rise landed is
    under that hour's ceiling by the whole rise and nothing came back.
    Measured 2026-11-19: 34.7 GB at 00:10Z, 139 GB from 00:20Z (the user
    freed 104 GB), and the line printed `first ENOSPC NOW at the window's
    largest dip (105 GB)` with 103 GB free (mistakes #214). That fix excused
    only a rise past the pace's reset rule -- max(10%, 50 GB) -- and on
    2026-12-05 a +9.9 GB rise at 26 GB free (00:50:40Z -> 00:55:29Z,
    unattributed) was under it: for 24 h the line read `first ENOSPC in
    0.6 d at the window's largest dip (10 GB)` over a series whose largest
    fall-and-return was 1.5 GB, ten hours early on a disk with a day left
    (mistakes #281). The reset rule answers a different question -- whether
    older samples may vote on the BURN -- and its 50 GB floor exists so a
    sibling's spill lifting is not a deletion there; a dip needs no
    threshold, only a level to return to.

    Blind side: a spill whose ONSET is outside the samples reads as no dip
    when it lifts. One that begins inside them is measured at its onset,
    where the ceiling precedes the sample. And a sample is still charged
    the burn since the previous hour's ceiling (up to two hours of it):
    the early side, kept."""
    ceils: dict[int, tuple[float, int]] = {}
    for ts, free in samples:
        h = int(ts) // 3600
        if h not in ceils or free > ceils[h][1]:
            ceils[h] = (ts, free)
    out = []
    seen: tuple[int, int] | None = None  # (hour, max of this hour's samples so far)
    for ts, free in samples:
        h = int(ts) // 3600
        run = free if seen is None or seen[0] != h else max(seen[1], free)
        seen = (h, run)
        ceil_ts, ceil = ceils[h]
        if ceil_ts > ts:
            ceil = min(ceil, max(run, ceils[h - 1][1]) if h - 1 in ceils else run)
        out.append(ceil - free)  # never negative: both levels include the sample
    return out


def _read_fs_pace(hours: int = FS_PACE_WINDOW_H) -> FsPace | None:
    series = read_fs_free_series(hours)
    return fs_pace(series) if series is not None else None


def fs_pace(
    samples: list[tuple[float, int]],
    min_h: float = FS_PACE_MIN_H,
    reset_frac: float = DISK_RISE_RESET_FRAC,
    end_k: int = FS_PACE_END_K,
    reset_floor_b: int = FS_PACE_RESET_FLOOR_B,
) -> FsPace:
    """Net pace over the hourly ceilings at or after the youngest reset (a
    ceiling higher than the previous hour's by more than `reset_frac` of it),
    between the medians of the `end_k` oldest and youngest ceilings. Pure."""
    ceils = hourly_ceilings(samples)
    fl: dict = {}
    if samples:
        floor_ts, floor_b = min(samples, key=lambda c: c[1])
        dips = sample_dips(samples)
        fl = {
            "floor_b": floor_b,
            "floor_ts": floor_ts,
            "floor_dip_b": dips[samples.index((floor_ts, floor_b))],
            "dip_max_b": max(dips),
        }
    start = 0
    reset = None
    for i in range(1, len(ceils)):
        prev, cur = ceils[i - 1][1], ceils[i][1]
        if prev > 0 and cur - prev > max(reset_frac * prev, reset_floor_b):
            start, reset = i, cur - prev
    ceils = ceils[start:]
    rises = [b[1] - a[1] for a, b in zip(ceils, ceils[1:], strict=False)]
    rise = max(rises, default=0)
    rise_b = rise if rise > 0 else None
    freed_b = sum(r for r in rises if r >= FS_PACE_RISE_FLOOR_B)
    if len(ceils) < 2:
        return FsPace(len(samples), len(ceils), 0.0, None, reset, rise_b, freed_b, **fl)
    fl["fall_b"] = ceils[0][1] - ceils[-1][1]
    fl["fall_h"] = (ceils[-1][0] - ceils[0][0]) / 3600.0
    if len(ceils) < 2 * end_k:
        span_h = (ceils[-1][0] - ceils[0][0]) / 3600.0
        return FsPace(len(samples), len(ceils), span_h, None, reset, rise_b, freed_b, **fl)
    # The endpoint is the one ceiling whose VALUE is the median, time and value
    # together: medians taken separately pair a low middle hour's neighbour's
    # value with the middle hour's instant, and the span is wrong by an hour.
    t0, f0 = sorted(ceils[:end_k], key=lambda c: c[1])[end_k // 2]
    t1, f1 = sorted(ceils[-end_k:], key=lambda c: c[1])[end_k // 2]
    span_h = (t1 - t0) / 3600.0
    if span_h < min_h:
        return FsPace(len(samples), len(ceils), span_h, None, reset, rise_b, freed_b, **fl)
    burn = (f0 - f1) / ((t1 - t0) / 86400.0)
    return FsPace(len(samples), len(ceils), span_h, burn, reset, rise_b, freed_b, **fl)


def fs_pace_text(pace: FsPace | None, fs: HostFs, over_b: int | None, window_h: int) -> str:
    """The pace clause of the HOSTFS line: the net burn with its span, the
    reset it follows and the largest ceiling rise inside it, and the days to
    the kubelet's threshold (below it) or to full (above it or with no
    threshold read). When in-span rises summed to a GB or more, the clause
    also prices the GROSS burn (net + what those rises gave back) and its
    horizon, so a cleanup split into sub-reset steps cannot read as a slower
    disk. Every state names itself."""
    if pace is None:
        return f"pace: collect journal UNREAD over {window_h}h"
    if pace.n == 0:
        return f"pace: no fs_free_b samples in {window_h}h"
    reset = f" since a +{_gb_b(pace.reset_b)} rise" if pace.reset_b is not None else ""
    rise = (
        f"; largest in-span ceiling rise +{_gb_b(pace.rise_b)}"
        if pace.rise_b is not None and pace.rise_b >= FS_PACE_RISE_FLOOR_B
        else ""
    )
    if pace.burn_b_per_day is None:
        # Too short for a rate -- but after a cleanup the question the reader
        # has is whether it HELD, and that is a fall, not a rate: on 2026-11-23
        # 29 GB of a +96 GB cleanup was gone in 5 h behind a bare `unresolved`
        # while the status page carried "one to two weeks" (mistakes #237).
        fall = ""
        if pace.reset_b and pace.fall_b is not None and pace.fall_b >= FS_PACE_RISE_FLOOR_B:
            fall = (
                f"; {_gb_b(pace.fall_b)} of that rise is already gone"
                f" ({100 * pace.fall_b / pace.reset_b:.0f}% in {pace.fall_h:.1f}h,"
                f" first ceiling after it to the newest -- a fall, not a rate)"
            )
        return (
            f"pace: unresolved ({pace.hours} hourly ceiling(s) over {pace.span_h:.1f}h{reset},"
            f" under {FS_PACE_MIN_H:g}h){fall}"
        )
    span = f"over {pace.span_h:.1f}h of hourly ceilings{reset}"
    gross = pace.gross_b_per_day
    if pace.freed_b >= FS_PACE_RISE_FLOOR_B and gross is not None and gross > 0:
        # The sum of frees and the pace without them, each with its horizon.
        rise = (
            f"; in-span ceiling rises +{_gb_b(pace.freed_b)} (largest"
            f" +{_gb_b(pace.rise_b or 0)}), gross burn {_gb_b(int(gross))}/day"
        )
        if fs.free_b is not None and over_b is not None and over_b < 0:
            rise += f" -> threshold in {-over_b / gross:.1f} d"
        elif fs.free_b is not None:
            rise += f" -> {_full_text(fs.free_b, gross, pace.dip_max_b)}"
    if pace.burn_b_per_day <= 0:
        return f"pace: not filling (net) {span}{rise}"
    burn = f"pace: net burn {_gb_b(int(pace.burn_b_per_day))}/day {span}"
    if fs.free_b is None:
        return f"{burn}{rise}"
    if over_b is not None and over_b < 0:
        return f"{burn}, threshold in {-over_b / pace.burn_b_per_day:.1f} d{rise}"
    return f"{burn}, {_full_text(fs.free_b, pace.burn_b_per_day, pace.dip_max_b)}{rise}"


def _full_text(free_b: int, burn_b_per_day: float, dip_b: int) -> str:
    """Days to full at the LEVEL, and -- when the window held a transient dip
    of a GB or more -- days until that dip reaches zero, which is when the
    first write fails. The threshold was crossed by the floor, not the level
    (mistakes #189); the last byte is too. `now` when the dip already would."""
    full = f"full in {free_b / burn_b_per_day:.1f} d"
    if dip_b < FS_PACE_RISE_FLOOR_B:
        return full
    left = free_b - dip_b
    when = f"in {left / burn_b_per_day:.1f} d" if left > 0 else "NOW"
    return f"{full}, first ENOSPC {when} at the window's largest dip ({_gb_b(dip_b)})"


def fs_floor_text(pace: FsPace | None, size_b: int, high_pct: float, window_h: int) -> str:
    """The window's lowest free-space SAMPLE against the kubelet's threshold.

    The standing reading and the pace are both about the LEVEL, and the level
    is not what evicts: on 2026-11-13 the line read `below the kubelet's
    threshold by 11 GB` beside 36 eviction attempts, because a sibling job's
    DuckDB spill (`hylshi-lake/.spill`, 7-11 GB live, 16-43 GB at the 5-min
    samples of 11-09..11-13) dips free space through the threshold for
    minutes at 05:25Z and 07:20Z+ every day (mistakes #189). The kubelet
    samples every ~10 s and the collector every 5 min, so this floor is an
    UPPER bound on the true one: a floor short of the threshold proves
    nothing, a floor past it proves the crossing."""
    if pace is None or pace.floor_b is None or pace.floor_ts is None:
        return ""
    at = datetime.fromtimestamp(pace.floor_ts, UTC).strftime("%m-%d %H:%MZ")
    past_b = int((size_b - pace.floor_b) - size_b * high_pct / 100)
    verdict = (
        f"PAST the threshold by {_gb_b(past_b)}"
        if past_b >= 0
        else f"{_gb_b(-past_b)} short of the threshold"
    )
    return (
        f"; {window_h}h floor (lowest 5-min sample) {_gb_b(pace.floor_b)} at {at},"
        f" {_gb_b(pace.floor_dip_b)} under that hour's ceiling -- {verdict}"
    )


def _gb_b(n: int) -> str:
    return f"{n / 1e9:,.0f} GB"


def host_fs_line(
    fs: HostFs,
    kube: KubeletPressure | None,
    pace: FsPace | None = None,
    window_h: int = HOSTFS_WINDOW_H,
) -> str:
    """The one line that reads the shared filesystem against the HOST's limit.

    Standing half: free of size and used%, from `statvfs` -- `df`'s numbers,
    not QA's daily sample. Kubelet half: eviction attempts in the window with
    the resource and the first/last time, and the latest image-GC line's
    usage against its high threshold, with the distance from HERE to that
    threshold in GB, signed. Pace half: the collector's measured burn with
    the days to that threshold -- the number the user acts on.
    """
    if fs.free_b is None or fs.size_b is None or fs.size_b <= 0:
        standing = f"{HOSTFS_PATH} fs unread"
        used_pct = None
    else:
        used_pct = 100.0 * (fs.size_b - fs.free_b) / fs.size_b
        standing = f"{_gb_b(fs.free_b)} free of {_gb_b(fs.size_b)} ({used_pct:.1f}% used)"
    if kube is None:
        k = f"{window_h}h: kubelet journal UNREAD (no claim about evictions)"
    elif not kube.reclaims:
        # "quiet" is a claim that it looked and found nothing to do.
        word = "kubelet quiet" if not kube.blind else "no kubelet eviction attempt"
        k = f"{window_h}h: {word} (0 eviction attempts)" + kubelet_blind_text(kube)
    else:
        names = sorted({r for _, r in kube.reclaims})
        first = datetime.fromtimestamp(kube.reclaims[0][0], UTC).strftime("%m-%d %H:%MZ")
        last = datetime.fromtimestamp(kube.reclaims[-1][0], UTC).strftime("%H:%MZ")
        k = (
            f"{window_h}h: {len(kube.reclaims)} kubelet eviction attempt(s) on "
            f"{'/'.join(names)}, {first} -> {last}"
        ) + kubelet_outcome_text(kube)
        k += kubelet_blind_text(kube)
    over_b = None
    if kube is not None and kube.high_pct is not None:
        if kube.gc_high_pct is not None:
            k += f"; image GC: usage {kube.gc_usage_pct}% vs high {kube.gc_high_pct}%"
        else:
            k += f"; image GC: high {kube.cfg_high_pct}% configured (no GC line in {window_h}h)"
        if used_pct is not None and fs.size_b is not None and fs.free_b is not None:
            over_b = int((fs.size_b - fs.free_b) - fs.size_b * kube.high_pct / 100)
            k += (
                f" -- {'ABOVE' if over_b >= 0 else 'below'} the kubelet's threshold by "
                f"{_gb_b(abs(over_b))} (frees to {kube.low_pct}%)"
            )
            k += fs_floor_text(pace, fs.size_b, kube.high_pct, window_h)
    return f"{standing} | {k} | {fs_pace_text(pace, fs, over_b, window_h)}"


# --- btrfs allocation: whether `statvfs` free is free (2026-11-15) -------------
# Every number on the HOSTFS line is `statvfs`, and on btrfs that is an
# ESTIMATE: data and metadata live in separately allocated chunks, and a write
# fails with ENOSPC when METADATA cannot grow -- its chunks full and no
# unallocated device space left for another -- while `df` still reads free
# gigabytes. Mistakes #174 rehearsed this lab's writers against a full tmpfs
# and left exactly this open ("metadata exhaustion arrives before `statvfs`
# reads zero"). Measured 2026-11-15 21:10Z, 3.1 d from full by the pace clause:
# 55.8 GB unallocated, 126.2 GB free inside data chunks (the two sum to
# statvfs's 182 GB), metadata 5.47 of 12.0 GiB (45.6%) -- at 0.33% of data,
# the 6 GiB of room covers the whole remaining disk, so the day count stands.
# The clause exists so that reading is taken every pass instead of once.
#
# `btrfs filesystem usage -b` runs unprivileged (it warns that per-device
# detail needs root, on stderr, and prints the totals). Metadata here is DUP:
# a new 1 GiB metadata chunk needs 2 GiB of raw unallocated space, and the
# global reserve is carved out of the metadata that reads as free.
BTRFS_META_CHUNK_B = 1 << 30
_BTRFS_RES = {
    "unallocated_b": re.compile(r"Device unallocated:\s+(\d+)"),
    "reserve_b": re.compile(r"Global reserve:\s+(\d+)"),
    "data": re.compile(r"^Data,\s*\w+: Size:(\d+), Used:(\d+)", re.M),
    "meta": re.compile(r"^Metadata,\s*(\w+): Size:(\d+), Used:(\d+)", re.M),
}


@dataclass(frozen=True)
class BtrfsAlloc:
    """`btrfs filesystem usage -b`, the five numbers that decide ENOSPC."""

    unallocated_b: int
    data_size_b: int
    data_used_b: int
    meta_size_b: int
    meta_used_b: int
    reserve_b: int
    #: Raw copies per metadata byte (DUP/RAID1 = 2): what a new chunk costs.
    meta_copies: int = 2

    @property
    def meta_room_b(self) -> int:
        return self.meta_size_b - self.meta_used_b - self.reserve_b

    @property
    def meta_can_grow(self) -> bool:
        return self.unallocated_b >= self.meta_copies * BTRFS_META_CHUNK_B


def parse_btrfs_usage(text: str) -> BtrfsAlloc | None:
    """The command's stdout -> the allocation; None when any number is absent
    (not btrfs, a changed format) -- never a partial reading. Pure."""
    m = {k: rx.search(text) for k, rx in _BTRFS_RES.items()}
    if not all(m.values()):
        return None
    profile = m["meta"].group(1).lower()
    return BtrfsAlloc(
        unallocated_b=int(m["unallocated_b"].group(1)),
        data_size_b=int(m["data"].group(1)),
        data_used_b=int(m["data"].group(2)),
        meta_size_b=int(m["meta"].group(2)),
        meta_used_b=int(m["meta"].group(3)),
        reserve_b=int(m["reserve_b"].group(1)),
        meta_copies=1 if profile == "single" else 2,
    )


def read_btrfs_usage(path: str = HOSTFS_PATH) -> BtrfsAlloc | None:
    """None when the tool is absent, fails or prints something else."""
    try:
        proc = subprocess.run(
            ["btrfs", "filesystem", "usage", "-b", path],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_btrfs_usage(proc.stdout)


def btrfs_text(a: BtrfsAlloc | None) -> str:
    """The HOSTFS line's allocation clause. Pure."""
    if a is None:
        return "btrfs allocation unread (statvfs free is an estimate on btrfs)"
    gib = 1 << 30
    head = (
        f"btrfs: {_gb_b(a.unallocated_b)} unallocated + "
        f"{_gb_b(a.data_size_b - a.data_used_b)} free inside data chunks; metadata "
        f"{a.meta_used_b / gib:.1f} of {a.meta_size_b / gib:.1f} GiB "
        f"({a.meta_room_b / gib:.1f} GiB of room past the reserve)"
    )
    if a.meta_room_b < BTRFS_META_CHUNK_B and not a.meta_can_grow:
        return (
            f"{head} -- METADATA TIGHT: under 1 GiB of room and no unallocated space "
            "for another chunk; writes can fail ENOSPC while statvfs still reads free"
        )
    if a.meta_room_b < BTRFS_META_CHUNK_B:
        return f"{head} -- metadata near its chunks' end, another chunk still fits"
    return f"{head} -- metadata has room, the free figure is usable"


# --- RAWFRAMES: the raw-frame writer's burn BY CHANNEL, against its own past --
# `data/raw_frames/<day>/<HH>-<channel>.jsonl.zst` is the archive's largest
# single burn (~17 GB/day in the 11-03..11-06 band, mistakes #164: the prune
# frees nothing because the sibling's lake hard-links every file) and its
# drift is invisible to every other line: QA's headroom model carries ONE
# number for it (the newest complete day), HOSTFS reads the filesystem's net.
# On 2026-11-07 13-16Z the market-wide `ticker` channel doubled (5.6-6.0 ->
# 10.6 / 11.8 GB/day) while `books` moved 10%, and the split was read by hand
# -- a `find -printf` over the day directories -- on four consecutive passes
# before anyone could say which channel it was. The read is a `stat` per file
# (~100 files a day), no DB attached, so it belongs in the digest: the newest
# COMPLETE day per channel against the median of the complete days before it
# (a median over `RAW_BASELINE_DAYS` = 7 straddles a weekend and lands on a
# weekday; the word is STEP, not DRIFT -- `DRIFT:` is the unit-file headline), and the RUNNING day's hours so far against the SAME hour files of
# the day before and of the same weekday a week before -- a step that holds
# against both is not a weekend effect.
RAW_FRAMES_DIR = "data/raw_frames"
RAW_BASELINE_DAYS = 7
#: A channel this far over its baseline median is named a STEP on the line.
RAW_DRIFT_FRAC = 0.5
_RAW_FILE_RE = re.compile(r"^(\d\d)-([a-z]+)\.jsonl\.zst$")
#: Rewritten-in-place detection and the as-written size ledger live in
#: `collector.rawsizes` (mistakes #188); re-exported for the digest's callers.
RAW_REWRITTEN_WLOG = rawsizes.REWRITTEN_WLOG
zstd_window_log = rawsizes.zstd_window_log


@dataclass(frozen=True)
class RawDay:
    """One day directory's bytes by channel and by (hour, channel). Pure data."""

    day: str  # YYYY-MM-DD
    by_channel: dict[str, int]
    by_hour: dict[tuple[str, str], int]  # (HH, channel) -> bytes
    #: (HH, channel) files rewritten in place since the writer closed them
    #: whose as-written size was never ledgered: bytes at rest, not the wire.
    rewritten: frozenset[tuple[str, str]] = frozenset()

    @property
    def total_b(self) -> int:
        return sum(self.by_channel.values())

    def hours_subset(self, hours: set[str]) -> dict[str, int]:
        """Bytes by channel over the given hour files only."""
        out: dict[str, int] = {}
        for (hh, ch), n in self.by_hour.items():
            if hh in hours:
                out[ch] = out.get(ch, 0) + n
        return out


def read_raw_day(day_dir: Path, sizes: dict[rawsizes.Key, int] | None = None) -> RawDay | None:
    """`stat` every frame file of one day directory and read its zstd window;
    None when unreadable. A file rewritten in place counts at the size the
    collector ledgered while it was as written (`sizes`); without one it
    counts at its size at rest and is named in `rewritten`."""
    sizes = sizes or {}
    by_channel: dict[str, int] = {}
    by_hour: dict[tuple[str, str], int] = {}
    rewritten: set[tuple[str, str]] = set()
    try:
        entries = list(day_dir.iterdir())
    except OSError:
        return None
    for f in entries:
        m = _RAW_FILE_RE.match(f.name)
        if m is None:
            continue
        try:
            n = f.stat().st_size
        except OSError:
            continue
        hh, ch = m.group(1), m.group(2)
        if rawsizes.is_rewritten(f):
            ledgered = sizes.get((day_dir.name, hh, ch))
            if ledgered is None:
                rewritten.add((hh, ch))
            else:
                n = ledgered
        by_channel[ch] = by_channel.get(ch, 0) + n
        by_hour[(hh, ch)] = by_hour.get((hh, ch), 0) + n
    return RawDay(day_dir.name, by_channel, by_hour, frozenset(rewritten))


def read_raw_frames(
    raw_dir: str | Path | None = None, ledger: str | Path | None = None
) -> list[RawDay] | None:
    """Every held day directory, oldest first; None when the tree is unreadable.
    The running day is included and is told apart by name -- the renderer
    owns the complete/running split. `raw_dir` defaults to `RAW_FRAMES_DIR`
    at CALL time, so the test suite's sidecar redirect reaches it."""
    root = Path(RAW_FRAMES_DIR if raw_dir is None else raw_dir)
    try:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return None
    sizes = rawsizes.load(ledger)
    days = [d for d in (read_raw_day(p, sizes) for p in dirs) if d is not None]
    return days


def _median_int(values: list[int]) -> int:
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) // 2


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f}"


def _channels_text(bytes_by_ch: dict[str, int], hide_zero: bool = True) -> str:
    parts = []
    for ch in sorted(bytes_by_ch, key=lambda c: -bytes_by_ch[c]):
        if hide_zero and bytes_by_ch[ch] < 5e7:  # under 0.05 GB prints as 0.0
            continue
        parts.append(f"{ch} {_gb(bytes_by_ch[ch])}")
    return ", ".join(parts) or "no channel over 0.05 GB"


def _pct(n: int, base: int) -> str:
    if base <= 0:
        return "n/a"
    return f"{100.0 * (n - base) / base:+.0f}%"


def raw_frames_line(
    days: list[RawDay] | None,
    now: datetime,
    baseline_days: int = RAW_BASELINE_DAYS,
    drift_frac: float = RAW_DRIFT_FRAC,
) -> str:
    """The one renderer for the RAWFRAMES line.

    Complete half: the newest complete day's total and per-channel GB, each
    channel against the median of the up-to-`baseline_days` complete days
    before it, naming a STEP on any channel more than `drift_frac` over. Running
    half: today's hour files so far (by the hours that exist, not the clock)
    against the same hour files of yesterday and of the same weekday one week
    back, per channel -- the two comparisons that tell a weekend from a step.
    Every unread state says so instead of printing a zero.

    Bytes are compared only between files AS THE WRITER LEFT THEM. A day (or
    reference hour) with a file rewritten in place (`RAW_REWRITTEN_WLOG`) is
    named and left out of the comparison: its bytes are what the sibling's
    recompressor made of the wire, and against them every new day is a STEP.
    """
    if days is None:
        return f"{RAW_FRAMES_DIR} UNREAD (no claim about the raw burn)"
    today = now.strftime("%Y-%m-%d")
    complete = [d for d in days if d.day < today]
    running = next((d for d in days if d.day == today), None)
    if not complete:
        head = f"no complete day held ({len(days)} day dir(s))"
    else:
        newest = complete[-1]
        window = complete[-1 - baseline_days : -1]
        base = [d for d in window if not d.rewritten]
        excluded = len(window) - len(base)
        head = f"{newest.day[5:]}: {_gb(newest.total_b)} GB ({_channels_text(newest.by_channel)})"
        if newest.rewritten:
            head += (
                f" -- NOT COMPARABLE: {len(newest.rewritten)} of {len(newest.by_hour)} file(s)"
                " rewritten in place by the sibling's recompressor (bytes at rest, not the wire)"
            )
        elif not window:
            head += " -- no earlier complete day to compare"
        elif not base:
            head += (
                f" -- NOT COMPARABLE: all {excluded} prior day(s) rewritten in place by the"
                " sibling's recompressor (bytes at rest, not the wire)"
            )
        else:
            medians = {
                ch: _median_int([d.by_channel.get(ch, 0) for d in base]) for ch in newest.by_channel
            }
            med_total = _median_int([d.total_b for d in base])
            drift = sorted(
                (
                    ch
                    for ch, n in newest.by_channel.items()
                    if medians[ch] > 0 and n > medians[ch] * (1 + drift_frac)
                ),
                key=lambda c: -newest.by_channel[c],
            )
            head += (
                f" vs median of {len(base)} prior day(s) {_gb(med_total)} GB"
                f" ({_channels_text(medians)})"
            )
            if drift:
                head += f" -- STEP over +{drift_frac:.0%}: " + ", ".join(
                    f"{ch} {_pct(newest.by_channel[ch], medians[ch])}" for ch in drift
                )
            else:
                head += f" -- no channel over +{drift_frac:.0%}"
            if excluded:
                head += f" ({excluded} rewritten prior day(s) left out)"
    if running is None:
        tail = f"today {today[5:]}: no hour file yet"
    else:
        # The newest hour file is still being appended to; a comparison that
        # includes it reads a partial hour against three complete ones.
        all_hours = {hh for hh, _ in running.by_hour}
        hours = all_hours - {max(all_hours)} if all_hours else set()
        closed = running.hours_subset(hours)
        closed_total = sum(closed.values())
        if not hours:
            tail = f"today {today[5:]}: no closed hour yet"
        else:
            tail = f"today through {max(hours)}Z: {_gb(closed_total)} GB ({_channels_text(closed)})"
        by_day = {d.day: d for d in days}
        for label, back in (("1 d", 1), ("7 d", 7)) if hours else ():
            ref_day = (now - timedelta(days=back)).strftime("%Y-%m-%d")
            ref = by_day.get(ref_day)
            if ref is None:
                tail += f"; same hours {label} ago: not held"
                continue
            ref_files = [k for k in ref.by_hour if k[0] in hours]
            ref_rewritten = [k for k in ref_files if k in ref.rewritten]
            if ref_rewritten:
                tail += (
                    f"; same hours {label} ago: not comparable ({len(ref_rewritten)} of"
                    f" {len(ref_files)} file(s) rewritten in place)"
                )
                continue
            sub = ref.hours_subset(hours)
            tot = sum(sub.values())
            per = ", ".join(
                f"{ch} {_pct(closed.get(ch, 0), sub.get(ch, 0))}"
                for ch in sorted(closed, key=lambda c: -closed[c])
                if sub.get(ch, 0) >= 5e7
            )
            tail += f"; same hours {label} ago {_gb(tot)} GB: total {_pct(closed_total, tot)}" + (
                f" ({per})" if per else ""
            )
    return f"{head} | {tail}"


def judge(
    unit: str,
    svc: dict[str, str],
    timer: dict[str, str] | None,
    now: float,
    oom_note: str = "",
) -> UnitHealth:
    """One unit's state, as a pure function of what the manager reported.

    Pure so the field semantics measured above are asserted against strings
    rather than against whatever this box happens to be doing at test time.
    """
    if svc.get("LoadState") != "loaded":
        return UnitHealth(
            unit, "UNLOADED", f"LoadState={svc.get('LoadState') or '?'} — not installed?"
        )

    started = _epoch(svc.get("ExecMainStartTimestamp", ""))
    exited = _epoch(svc.get("ExecMainExitTimestamp", ""))
    busy = svc.get("ActiveState") in BUSY

    if timer is None:
        # A daemon. Its liveness IS its ActiveState; there is no cadence to be late for.
        if not busy:
            return UnitHealth(
                unit,
                "DOWN",
                _with_oom(
                    f"{svc.get('ActiveState')}/{svc.get('SubState')}, result={svc.get('Result')}",
                    oom_note,
                ),
            )
        restarts = svc.get("NRestarts") or "0"
        return UnitHealth(unit, "OK", f"up since {_age(started, now)}, {restarts} restarts")

    if timer.get("LoadState") != "loaded" or timer.get("ActiveState") != "active":
        return UnitHealth(
            unit, "TIMER-OFF", f"timer {timer.get('LoadState')}/{timer.get('ActiveState')}"
        )

    if busy:
        # (1) Result here belongs to the PREVIOUS run. Quote nothing but the clock.
        return UnitHealth(unit, "RUNNING", f"started {_age(started, now)}")

    if svc.get("Result") != "success":
        return UnitHealth(
            unit,
            "FAILED",
            _with_oom(f"result={svc.get('Result')}, exit={svc.get('ExecMainStatus')}", oom_note),
        )
    # (2) ExecMainStatus is only a measurement once the unit has actually exited.
    if exited is not None and (svc.get("ExecMainStatus") or "0") != "0":
        return UnitHealth(
            unit, "FAILED", f"exit={svc.get('ExecMainStatus')} at {_age(exited, now)}"
        )

    last = _epoch(timer.get("LastTriggerUSec", ""))
    nxt = _epoch(timer.get("NextElapseUSecRealtime", ""))
    if last is None and exited is None:
        # A timer the manager has SCHEDULED and simply not reached is a new
        # unit waiting for its first slot, not a fault: `hyxlab-divergence`
        # sat in NEVER-RAN across three digests (2026-09-09..10) and
        # `hyxlab-atlas` would have sat there for a week, each read outranking
        # the ladder for a unit whose next elapse was printed right there.
        # The #47 shape -- installed but never enabled -- is TIMER-OFF above;
        # a first slot that has come and gone without a trigger stays here.
        if nxt is not None and nxt > now:
            return UnitHealth(
                unit, "FIRST-DUE", f"never triggered; first run due in {_until(nxt, now)}"
            )
        return UnitHealth(unit, "NEVER-RAN", "timer active but never triggered")

    # "Last ran" is the newer of the timer's trigger and the service's own
    # exit: a unit started by hand before its first slot has an exit and no
    # trigger, and read `last ran never` beside an OK (hyxlab-econwatch,
    # 2026-11-24 20:40Z).
    last = max((t for t in (last, exited) if t is not None), default=None)
    if nxt is None:
        # (3) says an empty next elapse is normal WHILE RUNNING. This unit is idle,
        # so the manager has an active timer it has scheduled nothing for.
        return UnitHealth(
            unit, "NO-NEXT", f"timer active, idle, no next elapse; last ran {_age(last, now)}"
        )
    if now - nxt > LATE_SLACK_S:
        return UnitHealth(
            unit, "LATE", f"due {_age(nxt, now)}, still idle; last ran {_age(last, now)}"
        )
    return UnitHealth(unit, "OK", f"last ran {_age(last, now)}")


def discover_unit_files() -> list[str]:
    """Every vendored unit file -- services AND timers.

    `discover_units` answers "what runs"; drift asks the question of every FILE
    `promote.sh` installs, which is 21 names, not 12. Globbed for the same reason:
    a list cannot fail on the day a unit is added to it.
    """
    return sorted(f.name for f in UNIT_DIR.glob("hyxlab-*") if f.is_file())


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def deployed_text(unit: str) -> str | None:
    """The unit file as of the last promotion, read from the `stable` ref.

    None when the ref or the file is not there -- a fresh clone, a tree with no
    deployment, or a unit added since. None means "no deployed baseline", and
    the judge then falls back to the repo-only comparison, which is the 09-06
    behaviour: strictly more suspicious, never less.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO), "show", f"{DEPLOY_REF}:scripts/systemd/{unit}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


# WHAT THE TWO UNREPAIRABLE VERDICTS HAVE TO SAY TO BE ACTIONABLE (2026-09-09).
# SHADOWED and DROP-IN are the states `promote.sh --units-only` cannot clear, so
# both hand the box to a person -- and for nine passes the thing they handed over
# was a PATH. "the manager loaded /etc/systemd/user/x" and "1 override: o.conf"
# name a file and stop, which makes the first move of any operator procedure
# written for them "go open it and work out whether it matters". A runbook whose
# first step is the investigation the checker just declined to do is not a
# procedure; it is the checker's missing half, written in prose.
#
# The decision each verdict has to support, and the fact it needs to support it:
#
#   SHADOWED -> is the box behaving differently RIGHT NOW, or is this only the
#   wrong file winning? `drift_report` has already read the winning fragment
#   (that read is what the DRIFT arm below runs on) and the repo's copy, so the
#   comparison costs nothing and separates "someone left a stale copy in a
#   higher-priority directory and it happens to be identical" -- ownership
#   hygiene, fix at leisure -- from "systemd is running text this repo does not
#   contain", which is an incident. Both are SHADOWED; they are not the same
#   night's work, and the old wording could not tell them apart.
#
#   DROP-IN -> which directives were overridden. The measured hijack was
#   `ExecStart=` + `ExecStart=/bin/echo hijacked`: an empty assignment RESETS the
#   directive, and for a list-valued one like ExecStart that is the difference
#   between adding a second command and replacing the unit's command outright.
#   A drop-in that sets `MemoryMax=` and one that resets `ExecStart=` are one
#   word in this report and opposite events on the box.
#
# Two things this must not do. It must not call a drop-in harmless -- it reports
# the directive names and the reset, and the judgement of whether a MemoryMax
# this repo did not write is fine stays with the operator. And an unreadable
# override must never render as "sets nothing": a conf whose contents cannot be
# read is the one that most deserves a human, and printing an empty directive
# list for it would be the "silently empty" lie the 09-06 truncation and the
# 09-08 failure-history passes each caught a different version of.


def _shadow_effect(loaded_text: str | None, vendored: str) -> str:
    """Whether the file that WON is running this repo's text anyway."""
    if loaded_text is None:
        return "could not read it — cannot say whether its text differs from the repo's"
    if loaded_text == vendored:
        return "its text is byte-identical to the repo's copy (wrong file wins, same behaviour)"
    return "and its text DIFFERS from the repo's copy — the box is running a unit this repo does not contain"


def _dropin_directives(text: str) -> list[str]:
    """The directives a drop-in sets, in file order, deduped, resets marked.

    `Key=` with an empty value is systemd's RESET for a list-valued directive,
    which is what makes an ExecStart drop-in a replacement rather than an
    addition -- so it is never collapsed with an ordinary assignment. Section
    headers, comments and continuations are not directives.
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, sep, val = line.partition("=")
        key = key.strip()
        if not sep or not key or " " in key:
            continue
        name = f"{key}(reset)" if not val.strip() else key
        if name not in out:
            out.append(name)
    return out


def _dropin_effect(path: str, text: str | None) -> str:
    """One override file, and what it changes."""
    name = Path(path).name
    if text is None:
        return f"{name} UNREADABLE — cannot say what it overrides"
    keys = _dropin_directives(text)
    if not keys:
        return f"{name} sets no directive"
    hijack = " [RESET of the unit's command]" if "ExecStart(reset)" in keys else ""
    return f"{name} sets {', '.join(keys)}{hijack}"


# WHICH UNITS ARE SUPPOSED TO BE ENABLED, AND WHY THE FILE ANSWERS IT (2026-09-11).
# Left open by mistake #47: the INERT arm needs a rule for which repo units the
# manager is supposed to have wired up, and #47 guessed "timers yes, timer-backed
# services no". That is a proxy for the real thing, and the real thing is written
# in each unit file. `enable` does exactly one thing -- it creates the symlinks a
# unit's `[Install]` section names -- so a unit WITHOUT an `[Install]` section
# cannot be enabled at all; systemd calls it `static`. Measured 2026-09-11 across
# all 23 vendored unit files: `UnitFileState` is `enabled` for exactly the 14 that
# contain `[Install]` (11 timers + the three daemons stream/shadow/simui) and
# `static` for exactly the 9 that do not (every timer-backed .service). No
# exception, so the proxy and the file agree today -- and the FILE is what stays
# right when the next daemon or the next timer-backed service arrives.
#
# One rule, two consumers: `promote.sh` enables the same discovered set, which is
# what makes INERT `REPAIRABLE` rather than an operator hand-off.
# `tests/test_promote_enables_timers.py` pins that they cannot diverge.
ENABLED_STATES = ("enabled", "enabled-runtime")


def _wants_enabling(vendored: str) -> bool:
    """Does the REPO's copy of this unit declare an `[Install]` section.

    The repo's copy, not the loaded one, on purpose: this arm asks what the unit
    is SUPPOSED to be, and a loaded file whose `[Install]` differs from the repo's
    is a text fault the DRIFT arm below already reports under its own name.
    """
    return any(ln.strip() == "[Install]" for ln in vendored.splitlines())


def judge_drift(
    unit: str,
    props: dict[str, str],
    loaded_text: str | None,
    vendored: str,
    deployed: str | None = None,
    dropin_texts: dict[str, str | None] | None = None,
) -> UnitDrift:
    """Whether the unit the MANAGER holds is the unit this repo contains.

    Pure, like `judge`: the four semantics below were measured on this box and
    are asserted against strings, not against what systemd happens to hold at
    test time.

    Arms in severity order -- most severe is "the manager is running something
    the repo does not contain at all":

    **SHADOWED.** `FragmentPath` is the file systemd actually loaded. Unit
    lookup walks a search path, so a copy in a higher-priority directory wins
    and the installed copy is never read -- while a `diff repo ~/.config/...`
    reports CLEAN, because both files it compares are correct and neither is
    the one running. Only the manager can answer which file it read.

    **STALE-IN-MEMORY.** Measured on an ACTIVE probe unit: edit the fragment on
    disk without `daemon-reload` and `systemctl show` keeps reporting the OLD
    text (`Description=probe` while the file said `EDITED BY HAND`), with
    `NeedDaemonReload=yes`. So repo == disk can be true while the manager runs
    older text -- the exact state a `promote.sh` whose `daemon-reload` failed
    would leave behind, and the one state no file comparison can see.

    CORRECTED 2026-09-07, by editing the installed copy of a real unit and
    reading the manager back. 09-06's complement said an INACTIVE unit always
    reads `no`, because systemd garbage-collects it and re-reads on demand.
    Too strong: it GCs the UNREFERENCED unit. `hyxlab-backup.service` was
    inactive/dead and still reported `NeedDaemonReload=yes` after its installed
    file was touched, because `hyxlab-backup.timer` references it (`TriggeredBy`)
    and it therefore stays loaded. Since every timer-backed service on this box
    is referenced by its timer, that is nearly all of them, and the arm is doing
    real work on units 09-06 thought it could not.

    Measured in the same pass: a hand edit to an installed file reads
    STALE-IN-MEMORY, not DRIFT, for as long as the unit stays loaded -- `show`
    reports the text the manager holds, so the fragment comparison below is
    comparing the OLD text to the repo and would say OK. The two repairable
    states are two phases of one fault, which is why the reload comes before
    the re-read in the repair and why both are in `REPAIRABLE`.

    **INERT.** A unit file can be installed, loaded, textually perfect, and
    wired to nothing: `enable` writes the symlinks the `[Install]` section names,
    and that symlink is not part of any file this repo ships. So every text arm
    above reads clean on a timer that will never fire -- measured 2026-09-10,
    `hyxlab-divergence.timer` (mistake #47). See ENABLED_STATES for which units
    the arm expects to be enabled and why the unit FILE answers that question.

    **DROP-IN.** `DropInPaths` lists `<unit>.d/*.conf` files that override
    directives without touching the fragment; an `ExecStart=` reset there
    replaces the command entirely (measured: `/bin/true` became
    `/bin/echo hijacked` with the fragment untouched). Invisible to every
    fragment-text check in the tree, and a live practice on this box --
    `hylshi-watchdog.service.d` exists. Measured interaction: a drop-in added
    without a reload reads `DropInPaths=` empty and `NeedDaemonReload=yes`, so
    the two arms cover each other's blind window.

    **DRIFT / PENDING-PROMOTE.** The loaded fragment's text differs from the
    repo's copy, and until 2026-09-08 that was one verdict covering two opposite
    facts. In the DEV tree -- the tree `promote.sh` copies FROM and the tree the
    autoloop runs the digest in -- the ordinary cause is "edited here, not
    promoted yet", where the box is exactly where the last promotion left it and
    nothing is wrong with it. The alarming cause is that something outside this
    repo wrote to the installed file. `deployed` (the `stable` ref's copy, see
    DEPLOY_REF) separates them: matching it is PENDING-PROMOTE, matching neither
    is DRIFT. Conflating the two deadlocked the promote -- the live arm in
    `tests/test_unit_drift.py` went red the moment a unit file was edited, and
    the full suite it belongs to is the gate `promote.sh` must pass to install
    that very file.
    """
    if props.get("LoadState") != "loaded":
        # `judge` already reports this unit as UNLOADED; saying it twice is noise.
        return UnitDrift(unit, "SKIP", f"LoadState={props.get('LoadState') or '?'}")

    # One arm, not two: an empty FragmentPath needs no separate branch, since
    # `Path("").parent` is `.` and already fails the directory test. It is named
    # here only so the verdict says which of the two it was.
    frag = (props.get("FragmentPath") or "").strip()
    if not frag or Path(frag).parent != INSTALL_DIR:
        return UnitDrift(
            unit,
            "SHADOWED",
            f"manager loaded {frag or '(no fragment path)'}, not {INSTALL_DIR}/{unit}"
            f" — {_shadow_effect(loaded_text, vendored)}",
        )

    if props.get("NeedDaemonReload") == "yes":
        return UnitDrift(
            unit, "STALE-IN-MEMORY", "fragment on disk changed since load; daemon-reload never ran"
        )

    # AFTER the reload arm, and that ordering is the whole subtlety. `UnitFileState`
    # is read from the manager's cached view of the unit file, so a unit that gains
    # an `[Install]` section and has not been reloaded still reports `static` --
    # which would fire this arm on a unit that is merely mid-promotion. Reporting
    # the pending reload first states the only fact that is certain there.
    #
    # BEFORE the text arms, because those are questions about what the unit would
    # do and this one is whether it can ever run. `hyxlab-divergence.timer` shipped
    # with byte-perfect text, passed every gate this repo has, and would never have
    # fired (mistake #47).
    if _wants_enabling(vendored) and props.get("UnitFileState") not in ENABLED_STATES:
        return UnitDrift(
            unit,
            "INERT",
            f"installed, loaded, and NOT enabled (UnitFileState="
            f"{props.get('UnitFileState') or '?'}); its [Install] symlinks are absent, "
            "so nothing will ever trigger it",
        )

    drops = [d for d in (props.get("DropInPaths") or "").split() if d]
    if drops:
        return UnitDrift(
            unit,
            "DROP-IN",
            f"{len(drops)} override(s) not in the repo: "
            + "; ".join(_dropin_effect(d, (dropin_texts or {}).get(d)) for d in drops),
        )

    if loaded_text is None:
        return UnitDrift(unit, "UNREADABLE", f"cannot read {frag}")
    if loaded_text != vendored:
        # "unpromoted" and "hand-edited" were one verdict until 2026-09-08, and
        # they are opposite facts: one says the box is exactly where the last
        # promote left it, the other says something outside this repo wrote to
        # it. Only the second is a fault, and only the second should be able to
        # stop a promote.
        if deployed is not None and loaded_text == deployed:
            return UnitDrift(
                unit,
                "PENDING-PROMOTE",
                f"box holds the promoted ({DEPLOY_REF}) copy; scripts/systemd/{unit} "
                "in this tree is ahead of it — promote.sh installs it",
            )
        return UnitDrift(
            unit,
            "DRIFT",
            f"{frag} matches neither scripts/systemd/{unit} nor {DEPLOY_REF}'s copy "
            "(written by something outside this repo)",
        )
    return UnitDrift(unit, "OK", frag)


def drift_report() -> list[UnitDrift]:
    out = []
    for unit in discover_unit_files():
        props = show(unit)
        frag = (props.get("FragmentPath") or "").strip()
        out.append(
            judge_drift(
                unit,
                props,
                _read(Path(frag)) if frag else None,
                _read(UNIT_DIR / unit) or "",
                deployed_text(unit),
                {d: _read(Path(d)) for d in (props.get("DropInPaths") or "").split() if d},
            )
        )
    return out


# THE FAULTS THAT LEFT NO TRACE (2026-09-08).
# The digest reads `Result`, and `Result` is ONE run's -- the last one. Every
# timer unit here reruns on a cadence (collect every 5 min, breadth every 5,
# qa daily), so a unit that fails and then succeeds is reported OK and its
# failure is gone from the digest permanently. Not a latency problem, a LOSS
# problem: the six-hour reader arrives and there is nothing left to read.
# Measured 2026-09-08 against this box's own journal -- five in-scope unit
# failures in the trailing 24h, of which the digest showed exactly ONE
# (`hyxlab-qa`, the only one still failed):
#   09-07 17:50Z  poly-sweep / breadth / collect  oom-kill   (the system-wide
#                 event whose fourth victim was Chromium -- all four cleared)
#   09-08 10:00Z  qa                              exit-code  (still failed)
#   09-08 12:47Z  breadth                         exit-code  (a Kalshi
#                 ReadTimeout; one lost cycle, recovered on the next run, and
#                 nothing anywhere would ever have named it)
# The last one is the class this section exists for: individually benign,
# invisible by construction, and the only place a rising rate could show up.
#
# Four things had to be measured before this could be reported honestly.
#
# **(1) SYSTEMD LOGS EACH FAILURE TWICE, UNDER TWO MESSAGE IDS.** Every failure
# emits `d9b373ed...` ("Failed with result 'X'") AND `be02cf68...` ("Failed to
# start <Description>"). Matching on the word "Failed", or on both ids, doubles
# every count. Only the first is read -- it is the one that carries the RESULT,
# and the result is the difference between "this unit is broken" and "the box
# ran out of memory and this unit was standing there" (the 09-07 lesson).
#
# **(2) THE ATTRIBUTION FIELD IS `USER_UNIT`, NOT `UNIT`.** The message is
# emitted BY the user manager ABOUT the unit, so `_SYSTEMD_USER_UNIT` reads
# `init.scope` and `UNIT` is unset entirely. A reader keying on either gets
# nothing, or gets everything filed under `init.scope`. Parsing the unit name
# back out of the message text would work and is not done: the structured field
# is there, and a regex over an operator-facing string is a promise about
# systemd's prose.
#
# **(3) THIS JOURNAL IS NOT THIS PROJECT'S.** The same 24h window holds
# `hylshi-cli-products.service` and an `app-org.chromium...scope` -- two of the
# seven records. The set is intersected with `discover_units()`, the repo's own
# vendored units, for the same reason `SYSTEMD_UNIT_PATH` is pinned on the
# verify command: a health report for THIS project that reports another
# project's faults is noise that trains an operator to stop reading.
#
# **(4) "0 FAILURES IN 24h" IS A CLAIM ABOUT THE JOURNAL, NOT ABOUT THE BOX.**
# journald vacuums. If retention is shorter than the window, a clean count is
# reporting an empty buffer as a quiet night -- the exact shape of lie this
# module exists to stop telling. The floor is measured (oldest retained entry,
# 09-06 14:42Z here, ~48h) and the summary states the window it ACTUALLY
# covered whenever that is less than the one asked for.
#
# This section adds NO gate and moves no headline. The unread-verdict rule
# cuts both ways: a unit already printed in ATTENTION must not be printed as a
# second alarm for the same fact, so what the line adds there is RECURRENCE --
# how often, and whether this is the first time.
UNIT_FAILURE_MESSAGE_ID = "d9b373ed55a64feb8242e02dbe79a49c"

# `exit-code` alone cannot tell a crash from a designed skip: `collector.collect`
# and `collector.breadth` exit 75 (EX_TEMPFAIL) when a LIVE reader outside the
# flock holds the archive (breadth also when the kalshi transport ladder is
# exhausted -- an unreachable venue, #170), and `scripts/autoloop.sh` exits 75 when `claude -p`
# refused the call over the account's usage limit (a USER item with a reset
# time; both 2026-10-24 runs were filed `exit-code/1` here before it did) or
# over an expired OAuth session (a USER item with a login; three runs 11-04
# 14:15Z..11-05 02:15Z were filed `exit-code/1 x3` before it did, #157) --
# all of them read `Failed with result 'exit-code'`. On
# 2026-10-07 15:31-16:09Z the digest printed four collect and two breadth
# failures that were all a sibling project's read-only attach, and the reader
# had to dig the journal to learn that. The status is in a SECOND record, the
# manager's "Main process exited" (this id), joined to the failure by
# `USER_INVOCATION_ID` -- one invocation, one exit, one failure.
UNIT_EXIT_MESSAGE_ID = "98e322203f7a4ed290d09fe03c09fe15"

# The window must be at least the reader's interval or faults fall through it
# exactly as they do now: `hyxlab-autoloop.timer` fires 02/08/14/20:15 UTC, so
# six hours is the floor. 24h is four periods of margin, matches the window qa's
# own continuity checks use, and sits inside this box's measured retention.
FAILURE_WINDOW_H = 24


@dataclass(frozen=True)
class UnitFailure:
    """One `Failed with result` record: which unit, when, and which result."""

    unit: str
    at: datetime
    result: str
    #: The process's exit status for an `exit-code` result ("75" is a skip,
    #: not a crash); None when the result is not an exit or the record of it
    #: was not read -- never guessed.
    status: str | None = None
    #: systemd's id for the run that failed, and the instant (epoch us) the
    #: manager recorded its main process exiting -- the two keys
    #: `read_failure_causes` needs to find the run's own last line. None when
    #: the record carried neither; never guessed.
    invocation: str | None = None
    exit_us: int | None = None

    @property
    def label(self) -> str:
        return f"{self.result}/{self.status}" if self.status else self.result


_RESULT_RE = re.compile(r"Failed with result '(?P<result>[^']+)'")


def parse_unit_failures(stdout: str, units: set[str]) -> list[UnitFailure]:
    """Journal JSON -> in-scope failures, oldest first. Pure, and forgiving by
    design: a record that cannot be parsed is skipped, never guessed at, and
    never raised out of a digest whose job is to print."""
    recs = []
    for line in stdout.splitlines():
        try:
            recs.append(json.loads(line))
        except ValueError:
            continue
    statuses = {
        rec.get("USER_INVOCATION_ID"): str(rec.get("EXIT_STATUS"))
        for rec in recs
        if isinstance(rec, dict)
        and rec.get("MESSAGE_ID") == UNIT_EXIT_MESSAGE_ID
        and rec.get("EXIT_CODE") == "exited"
        and rec.get("USER_INVOCATION_ID")
        and rec.get("EXIT_STATUS") is not None
    }
    exits: dict[str, int] = {}
    for rec in recs:
        if (
            isinstance(rec, dict)
            and rec.get("MESSAGE_ID") == UNIT_EXIT_MESSAGE_ID
            and rec.get("USER_INVOCATION_ID")
        ):
            try:
                exits[rec["USER_INVOCATION_ID"]] = int(rec["__REALTIME_TIMESTAMP"])
            except (KeyError, TypeError, ValueError):
                continue
    out = []
    for rec in recs:
        if not isinstance(rec, dict) or rec.get("MESSAGE_ID") != UNIT_FAILURE_MESSAGE_ID:
            continue
        unit = rec.get("USER_UNIT")
        if unit not in units:
            continue
        try:
            at = datetime.fromtimestamp(int(rec["__REALTIME_TIMESTAMP"]) / 1e6, UTC)
        except (KeyError, TypeError, ValueError):
            continue
        m = _RESULT_RE.search(str(rec.get("MESSAGE", "")))
        result = m.group("result") if m else "failed"
        status = statuses.get(rec.get("USER_INVOCATION_ID")) if result == "exit-code" else None
        inv = rec.get("USER_INVOCATION_ID") or None
        out.append(UnitFailure(unit, at, result, status, inv, exits.get(inv)))
    return sorted(out, key=lambda f: f.at)


def read_unit_failures(units: set[str], hours: int = FAILURE_WINDOW_H) -> list[UnitFailure]:
    """The manager's own failure log for the window. The `MESSAGE_ID=` match is
    given to journalctl rather than filtered in Python -- it is an indexed field,
    so the read stays proportional to the number of FAILURES and not to the size
    of the journal. Never raises (see `read_kernel_oom`)."""
    try:
        proc = subprocess.run(
            [
                "journalctl",
                *user_scope(
                    [
                        "--no-pager",
                        "--since",
                        f"-{hours}h",
                        f"MESSAGE_ID={UNIT_FAILURE_MESSAGE_ID}",
                        # Same field twice is an OR in journalctl: the exit record
                        # that carries the status (see UNIT_EXIT_MESSAGE_ID).
                        f"MESSAGE_ID={UNIT_EXIT_MESSAGE_ID}",
                        "-o",
                        "json",
                        # MESSAGE_ID is in this list even though it is also the server-side
                        # match, and that is not redundancy: `--output-fields` restricts
                        # what comes BACK, so omitting it makes every record arrive with
                        # the field the parser keys on absent, and the section silently
                        # reports a clean box. Caught here 2026-09-08 by a "0 failures"
                        # against five that had just been measured by hand.
                        "--output-fields=MESSAGE_ID,USER_UNIT,MESSAGE,__REALTIME_TIMESTAMP,USER_INVOCATION_ID,EXIT_CODE,EXIT_STATUS",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_unit_failures(proc.stdout, units)


# WHAT THE FAILED RUN SAID LAST (2026-11-15).
# `exit-code/1` names the manager's verdict and nothing about why. On 11-15 the
# line read `hyxlab-breadth.service 1x in 24h, CLEARED: exit-code/1 11-15
# 17:52Z` and the reader dug the journal to learn it was Kalshi answering one
# `/markets` request with a 500 -- the same digging the exit STATUS was added
# to end on 10-07, one level further down. The process already wrote the
# answer: a Python crash ends its traceback on the exception, QA ends on
# `[qa] N FAILURES: [...]`, a skip ends on the line naming the holder.
#
# Which record is "last" was measured on that day's two failures, because the
# invocation's log does NOT end with the main process: `ExecStopPost` runs in
# the same invocation and `cgmem.sh` (and QA's `--clear-snapshot`, itself a
# python) print after it. The manager's "Main process exited" record splits
# them -- stop-post is started after it -- so the main PID is the PID of the
# last record at or before that instant, and the cause is that PID's last
# record anywhere in the invocation (journald stamps a pipe's lines when it
# reads them, which may be after the manager's own record).
#
# Only the NEWEST `exit-code` failure per unit is read: one indexed journal
# read per failing unit, not per failure (the 10-07 OOM loop was 189). A kill
# has no last word of its own and already carries the kernel's attribution.
CAUSE_MAX_CHARS = 160


def parse_last_line(stdout: str, exit_us: int) -> str | None:
    """One invocation's journal JSON -> the main process's last line. Pure."""
    recs = []
    for line in stdout.splitlines():
        try:
            rec = json.loads(line)
            recs.append((int(rec["__REALTIME_TIMESTAMP"]), rec.get("_PID"), rec.get("MESSAGE")))
        except (ValueError, KeyError, TypeError):
            continue
    recs.sort(key=lambda r: r[0])
    before = [r for r in recs if r[0] <= exit_us]
    if not before:
        return None
    main_pid = before[-1][1]
    for _, pid, message in reversed(recs):
        # journald hands a non-UTF-8 MESSAGE back as a list of bytes; that is
        # not a line a reader can use, so it is skipped rather than rendered.
        if pid == main_pid and isinstance(message, str) and message.strip():
            text = " ".join(message.split())
            if len(text) > CAUSE_MAX_CHARS:
                text = text[: CAUSE_MAX_CHARS - 1] + "…"
            return text
    return None


def read_failure_causes(failures: list[UnitFailure]) -> dict[str, tuple[datetime, str]]:
    """unit -> (when, last line) for each unit's newest `exit-code` failure.
    A unit whose line cannot be read is absent, never guessed. Never raises."""
    newest: dict[str, UnitFailure] = {}
    for f in sorted(failures, key=lambda f: f.at):
        if f.result == "exit-code" and f.invocation and f.exit_us is not None:
            newest[f.unit] = f
    out: dict[str, tuple[datetime, str]] = {}
    for unit, f in newest.items():
        try:
            proc = subprocess.run(
                [
                    "journalctl",
                    *user_scope(
                        [
                            "--no-pager",
                            f"_SYSTEMD_INVOCATION_ID={f.invocation}",
                            "-o",
                            "json",
                            "--output-fields=MESSAGE,_PID,__REALTIME_TIMESTAMP",
                        ]
                    ),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        text = parse_last_line(proc.stdout, f.exit_us)
        if text:
            out[unit] = (f.at, text)
    return out


# ---- What the journal knows about a unit's RUNS (mistakes #195) ---------------
#
# The failure log above is one of three things the manager writes about an
# invocation, and reading it alone made the digest wrong in both directions on
# 2026-11-14, after a host crash at ~04:25Z reset the manager's memory:
#
# - `hyxlab-divergence` printed FAILED for its 01:56Z failure although it had
#   FINISHED three times since (02:30Z, 03:57Z, 04:14Z). `outlived_by_failure`
#   asked the manager and the timer for a later run; the manager had forgotten
#   and the three runs were started by hand, so the timer never knew.
# - `hyxlab-poly-sweep` printed `OK last ran 4.0h ago` for a run the crash
#   killed 7 minutes in. The timer's persisted stamp said the 04:15Z slot was
#   taken, the dead run wrote no failure record (nothing was alive to write
#   one), and the next slot was 24 h away: a day of the sweep lost under OK.
#
# Both are answered by the job records: "Starting" (this id) opens an
# invocation and "Finished"/"Started" (`JOB_RESULT=done`) or a failure record
# closes it. An invocation with no close, in a boot that is not the running
# one, did not finish and never will.
UNIT_JOB_START_MESSAGE_ID = "7d4958e842da4a758f6c1cdc7b36dcc5"
UNIT_JOB_DONE_MESSAGE_ID = "39f53479d3a045ac8e11786248231fbf"
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


@dataclass(frozen=True)
class UnitJob:
    """One invocation of a unit as the journal recorded it."""

    unit: str
    started: datetime
    #: `_BOOT_ID` of the start record ("" when the record carried none).
    boot: str
    #: When the manager closed it; None = no close record was ever written.
    ended: datetime | None = None
    #: True = `JOB_RESULT=done`, False = a failure record, None = never closed.
    ok: bool | None = None


def parse_unit_jobs(stdout: str, units: set[str]) -> list[UnitJob]:
    """Journal JSON -> one `UnitJob` per in-scope invocation, oldest first.
    Records pair on `USER_INVOCATION_ID`; a start without one cannot be paired
    and is dropped rather than reported as unfinished. Pure; never raises."""
    starts: dict[str, tuple[str, datetime, str]] = {}
    closes: dict[str, tuple[datetime, bool]] = {}
    for line in stdout.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("USER_UNIT") not in units:
            continue
        inv = rec.get("USER_INVOCATION_ID")
        if not isinstance(inv, str) or not inv:
            continue
        try:
            at = datetime.fromtimestamp(int(rec["__REALTIME_TIMESTAMP"]) / 1e6, UTC)
        except (KeyError, TypeError, ValueError):
            continue
        mid = rec.get("MESSAGE_ID")
        if mid == UNIT_JOB_START_MESSAGE_ID:
            starts[inv] = (rec["USER_UNIT"], at, str(rec.get("_BOOT_ID") or ""))
        elif mid == UNIT_JOB_DONE_MESSAGE_ID and rec.get("JOB_RESULT") == "done":
            closes.setdefault(inv, (at, True))
        elif mid == UNIT_FAILURE_MESSAGE_ID:
            closes[inv] = (at, False)  # a failure outranks any other close
    out = []
    for inv, (unit, at, boot) in starts.items():
        ended, ok = closes.get(inv, (None, None))
        out.append(UnitJob(unit, at, boot, ended, ok))
    return sorted(out, key=lambda j: j.started)


def read_unit_jobs(units: set[str], hours: int = FAILURE_WINDOW_H) -> list[UnitJob]:
    """Start/close records for the window (indexed `MESSAGE_ID` matches, so the
    read is proportional to the number of invocations). Never raises."""
    try:
        proc = subprocess.run(
            [
                "journalctl",
                *user_scope(
                    [
                        "--no-pager",
                        "--since",
                        f"-{hours}h",
                        f"MESSAGE_ID={UNIT_JOB_START_MESSAGE_ID}",
                        f"MESSAGE_ID={UNIT_JOB_DONE_MESSAGE_ID}",
                        f"MESSAGE_ID={UNIT_FAILURE_MESSAGE_ID}",
                        "-o",
                        "json",
                        "--output-fields=MESSAGE_ID,USER_UNIT,__REALTIME_TIMESTAMP,USER_INVOCATION_ID,JOB_RESULT,_BOOT_ID",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_unit_jobs(proc.stdout, units)


def read_boot_id() -> str:
    """The running boot's id in the journal's spelling (no dashes); "" when it
    cannot be read, which withholds the CUT verdict rather than guessing it."""
    try:
        return BOOT_ID_PATH.read_text().strip().replace("-", "")
    except OSError:
        return ""


def cut_by_reset(
    row: UnitHealth, svc: dict[str, str], jobs: list[UnitJob], boot_id: str
) -> UnitHealth:
    """An OK row whose LAST run never finished: the journal has its start, no
    close, and the boot it started in is over. `judge` reads OK off the timer's
    persisted stamp -- the slot was taken -- and no failure exists to
    contradict it, because the thing that killed the run killed the manager
    that would have written one. A start in the RUNNING boot is left alone
    (that is a live run, and `judge` already says RUNNING), and so is one the
    manager has since outlived with a run it remembers."""
    if row.state != "OK" or not boot_id:
        return row
    mine = [j for j in jobs if j.unit == row.unit]
    if not mine:
        return row
    last = mine[-1]
    if last.ended is not None or not last.boot or last.boot == boot_id:
        return row
    started = _epoch(svc.get("ExecMainStartTimestamp", ""))
    if started is not None and started > last.started.timestamp():
        return row
    return UnitHealth(
        row.unit,
        "CUT",
        f"last run started {last.started:%m-%d %H:%M}Z and never finished: the boot it ran "
        "in ended first (host reset or poweroff), no failure was written and nothing has "
        "run since -- the timer counts the slot as taken",
    )


# ---- full-disk write failures (mistakes #222) --------------------------------
#
# The disk item's first question on the morning after is "did a write fail,
# and for how long", and for ten passes it was answered by hand with
# `grep -c 'Errno 28'`. Two things that grep cannot say:
#
# * WHO and WHEN. The stream prints `flush FAILED (OSError: [Errno 28] ...)`,
#   DuckDB's own writers print `No space left on device` inside a
#   TransactionException or IOException (mistakes #174), and the #207 ledgers
#   print `WARNING ... unwritable`: two strings, by unit, in episodes.
# * WHETHER THE WITNESS WAS THERE. The journal lives on the same filesystem
#   (`/var/log/journal`), and journald stops growing its files once the
#   filesystem has less than `SystemKeepFree` free -- 4 GB at the defaults this
#   box runs (journald.conf(5); `systemd-analyze cat-config` prints no
#   override). A file grows in 8 MB steps, so under 4 GB free the lines that
#   would record the failures are dropped within one step: zero matching lines
#   is what a full disk writes. The disk-free witness is SILENCE: the stream
#   daemon prints a stats line every 300 s (widest spacing 318 s over 24 h,
#   2026-11-21), so a longer hole in its journal with no boot boundary is the
#   daemon dead or the journal refusing -- and the line says which the window
#   cannot tell apart, rather than printing a clean zero over it.
#
# `hyxlab-autoloop.service` is left out by name: its journal is a pass's
# PROSE, and the only two matches in 30 d of journal (11-16 21:31Z) were a
# sentence about this string.

ENOSPC_WINDOW_H = 24
ENOSPC_GREP = "Errno 28|No space left on device"
ENOSPC_PROSE_UNITS = frozenset({"hyxlab-autoloop.service"})
ENOSPC_EPISODE_GAP_S = 300.0  # failing lines further apart are two episodes
ENOSPC_WITNESS_UNIT = STREAMFLOW_UNIT
ENOSPC_WITNESS_PERIOD_S = 300.0  # the stats line's nominal cadence
ENOSPC_SILENCE_S = 2 * ENOSPC_WITNESS_PERIOD_S  # one missed line is the timer
JOURNALD_KEEP_FREE_B = 4 * 1024**3  # journald's default SystemKeepFree cap


@dataclass(frozen=True)
class EnospcWindow:
    """Full-disk failure lines in the window and the journal's own continuity.

    `fails` is (epoch, unit) per matching line, None when the journal could not
    be read; `witness` is the witness unit's line times, None when unread.
    """

    fails: tuple[tuple[float, str], ...] | None
    witness: tuple[float, ...] | None
    ends_at: float  # when the window was read: silence runs up to here
    # Where the window opens. Without it the span before the witness's FIRST
    # line is never examined: on 2026-11-23 the box had been dead for 21 of the
    # row's 24 hours and it read "journal continuous (widest silence 315 s)".
    starts_at: float | None = None


def parse_enospc(stdout: str, units: set[str] | None = None) -> tuple[tuple[float, str], ...]:
    """(epoch, unit) per line of a non-prose unit that names the errno or its
    text. `units` restricts to this repo's units when given."""
    out = []
    for ts, rec in _journal_json(stdout):
        msg, unit = rec.get("MESSAGE"), rec.get("_SYSTEMD_USER_UNIT")
        if not isinstance(msg, str) or not isinstance(unit, str):
            continue
        if unit in ENOSPC_PROSE_UNITS or (units is not None and unit not in units):
            continue
        if "Errno 28" in msg or "No space left on device" in msg:
            out.append((ts, unit))
    return tuple(sorted(out))


def parse_witness_times(stdout: str) -> tuple[float, ...]:
    return tuple(sorted(ts for ts, _ in _journal_json(stdout)))


def read_enospc(
    units: set[str] | None = None, hours: int = ENOSPC_WINDOW_H, now: float | None = None
) -> EnospcWindow:
    """Two journal reads; never raises, an unread half is `None`."""
    fails = _journal_hourly(
        [
            f"--grep={ENOSPC_GREP}",
            "-o",
            "json",
            "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    witness = _journal_hourly(
        ["-u", ENOSPC_WITNESS_UNIT, "-o", "json", "--output-fields=__REALTIME_TIMESTAMP"], hours
    )
    return EnospcWindow(
        fails=parse_enospc(fails, units) if fails is not None else None,
        witness=parse_witness_times(witness) if witness is not None else None,
        ends_at=(end := _time.time() if now is None else now),
        starts_at=end - hours * 3600.0,
    )


def enospc_episodes(
    fails: tuple[tuple[float, str], ...], gap_s: float = ENOSPC_EPISODE_GAP_S
) -> list[tuple[float, float, int]]:
    """(first, last, lines) per run of failing lines no further apart than `gap_s`."""
    eps: list[tuple[float, float, int]] = []
    for ts, _ in fails:
        if eps and ts - eps[-1][1] <= gap_s:
            eps[-1] = (eps[-1][0], ts, eps[-1][2] + 1)
        else:
            eps.append((ts, ts, 1))
    return eps


def witness_silences(
    times: tuple[float, ...],
    ends_at: float,
    floor_s: float = ENOSPC_SILENCE_S,
    starts_at: float | None = None,
) -> list[tuple[float, float]]:
    """(from, to) for every hole in the witness's lines longer than `floor_s`,
    the open one up to `ends_at` included: a journal that stopped and never
    resumed is the case this exists for. With `starts_at`, so is the one from
    the window's opening to the first line -- a silence that began before the
    window is still a silence inside it (and its `from` is then a lower bound)."""
    out = []
    if starts_at is not None and times and times[0] - starts_at > floor_s:
        out.append((starts_at, times[0]))
    for a, b in zip(times, (*times[1:], ends_at), strict=True):
        if b - a > floor_s:
            out.append((a, b))
    return out


def _z(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts, UTC):%m-%d %H:%M:%S}Z"


def _since(ts: float, starts_at: float | None) -> str:
    """A hole's opening; one that opens ON the window's edge began before it."""
    return f"the window's start {_z(ts)} or earlier" if ts == starts_at else _z(ts)


def enospc_line(win: EnospcWindow, free_b: int | None = None, hours: int = ENOSPC_WINDOW_H) -> str:
    """Render the window. Pure.

    The count and the witness are two readings and print as two clauses: a
    zero count is a clean window only beside a continuous witness.
    """
    if win.fails is None:
        head = f"{hours}h: journal unreadable"
    elif not win.fails:
        head = f"{hours}h: 0 full-disk write failure lines in any unit's journal"
    else:
        by: dict[str, int] = {}
        for _, unit in win.fails:
            by[unit] = by.get(unit, 0) + 1
        units_txt = ", ".join(f"{u} {n}" for u, n in sorted(by.items(), key=lambda kv: -kv[1]))
        eps = enospc_episodes(win.fails)
        span_min = sum(b - a for a, b, _ in eps) / 60
        worst = max(eps, key=lambda e: e[1] - e[0])
        head = (
            f"{hours}h: FULL-DISK WRITE FAILURES {len(win.fails)} line(s) ({units_txt}) in "
            f"{len(eps)} episode(s), {_z(eps[0][0])} -> {_z(eps[-1][1])}, "
            f"{span_min:.1f} min between first and last line of each (a span of failed "
            f"attempts, not a measured outage), longest {_z(worst[0])} -> {_z(worst[1])} "
            f"({(worst[1] - worst[0]) / 60:.1f} min, {worst[2]} line(s))"
        )
    if win.witness is None:
        tail = f"witness ({ENOSPC_WITNESS_UNIT} journal) unreadable"
    elif not win.witness:
        tail = (
            f"witness: NO {ENOSPC_WITNESS_UNIT} line in the window -- the count above "
            "proves nothing"
        )
    else:
        holes = witness_silences(win.witness, win.ends_at, starts_at=win.starts_at)
        if not holes:
            widest = max(
                (b - a for a, b in zip(win.witness, (*win.witness[1:], win.ends_at), strict=True)),
                default=0.0,
            )
            tail = (
                f"witness: {ENOSPC_WITNESS_UNIT} journal continuous (widest silence "
                f"{widest:.0f} s against a {ENOSPC_WITNESS_PERIOD_S:.0f} s stats line)"
            )
        else:
            a, b = max(holes, key=lambda h: h[1] - h[0])
            total = sum(y - x for x, y in holes) / 60
            tail = (
                f"witness: {ENOSPC_WITNESS_UNIT} JOURNAL SILENT {len(holes)} time(s), "
                f"{total:.1f} min, longest {_since(a, win.starts_at)} -> {_z(b)} "
                f"({(b - a) / 60:.1f} min): the "
                "daemon down, or journald unable to write (under "
                f"{_gb_b(JOURNALD_KEEP_FREE_B)} free it stops growing and recycles its own "
                "files; with nothing to recycle into, lines drop) -- failures "
                "inside a silence are uncounted"
            )
    if free_b is not None and free_b < JOURNALD_KEEP_FREE_B:
        tail += (
            f" | NOW {_gb_b(free_b)} free, under journald's {_gb_b(JOURNALD_KEEP_FREE_B)} "
            f"keep-free: {journal_under_keep_free(win)}"
        )
    return f"{head} | {tail}"


def journal_under_keep_free(win: EnospcWindow) -> str:
    """What the journal is doing below `SystemKeepFree`, read off the witness.

    Until 2026-11-23 this clause said "the journal is not recording" from the
    free figure alone -- journald.conf(5)'s "will stop using more space" taken
    as "stops writing", which #222 itself filed as NOT MEASURED. Measured on the
    first day under it: journald stops GROWING and keeps recording by recycling
    its oldest archive (11 of 37 collector samples since the 17:40Z boot were
    taken under 4 GiB, lowest 1.66 GB, all in the journal; the 11-22 10:37Z
    `Errno 28` line was written at ~2.4 GB). So the free figure cannot say
    whether lines are landing -- only a line that is owed on a cadence can.
    """
    if win.witness:
        age = win.ends_at - win.witness[-1]
        if age <= ENOSPC_SILENCE_S:
            return (
                "it has stopped growing and records by recycling its oldest files -- "
                f"STILL RECORDING (last witness line {age:.0f} s before this read)"
            )
        return (
            f"and the witness's last line is {age / 60:.1f} min old -- NOT RECORDING, "
            "or the daemon is down (the unit rows say which)"
        )
    return "and no witness line says whether it is recording"


# ---- Kalshi 429s, host-wide (mistakes #145) ----------------------------------
#
# The Kalshi public-API budget is ONE bucket per host, and two projects draw
# on it: this repo's units, and the sibling project's jobs -- its
# `hylshi-family-books` pass on the same `*:0/5` tick (stdout never reaches
# journald) and, through the same governor, about a dozen others. A 429 count read from
# this repo's journal alone is therefore this repo's SHARE of the refusals,
# not the bucket's state -- the night of 2026-10-27/28 read 18 here against
# 41 in the sibling's own trace, paired by the second. So the digest prints
# both ledgers on one line: the journal by unit, and the sibling governor's
# grant trace (one JSON line per `slot` grant and per `429`) by count. The
# trace is read as a file, never through the sibling's code; an absent trace
# is reported as absent, never as zero.

KALSHI_429_WINDOW_H = 24
SIBLING_TRACE = Path.home() / ".local/state/hylshi-research/public_api_governor.trace.jsonl"
SIBLING_TRACE_BACKUPS = 9  # the governor rotates `.1` .. `.N`; read whatever exists


def parse_kalshi_429(stdout: str) -> dict[str, int]:
    """`[kalshi] ... HTTP 429` lines per user unit from `journalctl -o json`.

    The predicate names the venue: the poly sweep also prints `status 429`,
    and that is Polymarket's bucket, not this one. Non-JSON lines (journalctl's
    `-- No entries --` goes to stdout, #99) are skipped, not counted.
    """
    counts: dict[str, int] = {}
    for line in stdout.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg, unit = rec.get("MESSAGE"), rec.get("_SYSTEMD_USER_UNIT")
        if not isinstance(msg, str) or not isinstance(unit, str):
            continue
        if "[kalshi]" in msg and "HTTP 429" in msg:
            counts[unit] = counts.get(unit, 0) + 1
    return counts


def read_kalshi_429(hours: int = KALSHI_429_WINDOW_H) -> dict[str, int] | None:
    """This repo's refusals in the window, by unit; None when the journal
    cannot be read (never an empty dict -- that would read as a clean box)."""
    try:
        proc = subprocess.run(
            [
                "journalctl",
                *user_scope(
                    [
                        "--no-pager",
                        "--since",
                        f"-{hours}h",
                        "--grep=HTTP 429",
                        "-o",
                        "json",
                        "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT",
                    ]
                ),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):  # 1 is journalctl's "no match"
        return None
    return parse_kalshi_429(proc.stdout)


def sibling_trace_paths(base: Path = SIBLING_TRACE) -> list[Path]:
    """The live trace plus its rotated backups, whichever of them exist."""
    paths = [base] + [
        base.with_name(f"{base.name}.{k}") for k in range(1, SIBLING_TRACE_BACKUPS + 1)
    ]
    return [p for p in paths if p.is_file()]


SIBLING_UNNAMED = "(no caller)"
SIBLING_TOP_CALLERS = 3  # named on the 24h row; the rest are summed beside them


def parse_sibling_callers(lines, since_ts: float) -> dict[str, tuple[int, int]]:
    """caller -> (429s, grants) at or after `since_ts` from governor trace lines.

    A `slot` record is one granted request; a `429` record is one refusal the
    sibling took. Anything else (malformed, other kinds, older) is skipped.
    The governor is shared by EVERY sibling job that calls Kalshi, and each
    record names its `caller`: on 2026-12-04 the trace held twelve of them
    and the row had called all of it `family-books` since 10-28 -- including
    the 14 hours that collector had been dead under its disk floor while a
    backfill drew 1,400 grants an hour (mistakes #274).
    """
    out: dict[str, tuple[int, int]] = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = rec.get("ts") if isinstance(rec, dict) else None
        if not isinstance(ts, (int, float)) or ts < since_ts:
            continue
        kind = rec.get("kind")
        if kind not in ("429", "slot"):
            continue
        caller = rec.get("caller")
        key = caller if isinstance(caller, str) and caller else SIBLING_UNNAMED
        n429, slots = out.get(key, (0, 0))
        out[key] = (n429 + 1, slots) if kind == "429" else (n429, slots + 1)
    return out


def sibling_totals(callers: dict[str, tuple[int, int]]) -> tuple[int, int]:
    """(429s, grants) summed over every caller."""
    return sum(v[0] for v in callers.values()), sum(v[1] for v in callers.values())


def parse_sibling_trace(lines, since_ts: float) -> tuple[int, int]:
    """(429s, grants) at or after `since_ts`, every caller together."""
    return sibling_totals(parse_sibling_callers(lines, since_ts))


def read_sibling_callers(
    since_ts: float, base: Path = SIBLING_TRACE
) -> dict[str, tuple[int, int]] | None:
    """The sibling's caller -> (429s, grants) since `since_ts`, or None when
    no trace file exists or none could be read."""
    paths = sibling_trace_paths(base)
    if not paths:
        return None
    out: dict[str, tuple[int, int]] = {}
    read_any = False
    for path in paths:
        try:
            with path.open(errors="replace") as fh:
                part = parse_sibling_callers(fh, since_ts)
        except OSError:
            continue
        read_any = True
        for caller, (a, b) in part.items():
            n429, slots = out.get(caller, (0, 0))
            out[caller] = (n429 + a, slots + b)
    return out if read_any else None


def read_sibling_429(since_ts: float, base: Path = SIBLING_TRACE) -> tuple[int, int] | None:
    """The sibling's (429s, grants) since `since_ts`, or None when no trace
    file exists or none could be read."""
    callers = read_sibling_callers(since_ts, base)
    return None if callers is None else sibling_totals(callers)


def sibling_callers_clause(
    callers: dict[str, tuple[int, int]] | None, top: int = SIBLING_TOP_CALLERS
) -> str:
    """Who the sibling's requests were: the `top` callers by grants (then by
    refusals, then by name), the rest summed. Empty when nothing was read or
    nothing was recorded -- a total of zero needs no split."""
    if not callers:
        return ""
    ranked = sorted(callers.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))
    parts = [f"{name} {slots:,} req / {n429} x 429" for name, (n429, slots) in ranked[:top]]
    rest = ranked[top:]
    if rest:
        r429, rslots = sibling_totals(dict(rest))
        parts.append(f"+{len(rest)} more caller(s) {rslots:,} req / {r429} x 429")
    return " (by caller: " + ", ".join(parts) + ")"


def kalshi_429_line(
    counts: dict[str, int] | None,
    sibling: tuple[int, int] | None,
    hours: int = KALSHI_429_WINDOW_H,
    trace_dir: Path = SIBLING_TRACE.parent,
    callers: dict[str, tuple[int, int]] | None = None,
) -> str:
    """One line, both ledgers, the host total only when both are known. The
    sibling's side is every job on its governor; `callers` says which."""
    if counts is None:
        ours = "hyxlab journal unreadable"
        mine = None
    else:
        mine = sum(counts.values())
        by_unit = ", ".join(
            f"{u} {n}" for u, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        ours = f"hyxlab {mine}" + (f" ({by_unit})" if by_unit else "")
    if sibling is None:
        theirs = f"sibling trace absent ({trace_dir})"
        host = ""
    else:
        n429, slots = sibling
        theirs = f"sibling {n429} x 429 of {slots} requests{sibling_callers_clause(callers)}"
        host = f" | host {mine + n429}" if mine is not None else ""
    return f"{hours}h: {ours} | {theirs}{host}"


# ---- the same two ledgers by the HOUR ----------------------------------------
#
# The 24h line above says how much of the bucket each tenant lost; it cannot
# say WHEN, and when is the discriminator. Measured 2026-10-28 over the first
# sweep-idle stretch under the 0.35s floor (10-27 21Z -> 10-28 04Z and 10-28
# 18Z -> 20Z): the sibling's grants were a constant 2,179-2,211 per hour across
# every idle hour while the collector's clean-cycle rate swung 100% (21-22Z,
# 19Z) to 67% (00Z, 02Z), and the sibling's OWN 429s rose with ours (0 -> 10/h
# at the same grant rate). A constant cannot carry that variance: the
# sibling's traffic on our seconds is refuted as the night residual's cause,
# the residual is exchange-side tightness in 00-05Z that both tenants pay,
# and the pre-registered `*:3/5` phase shift (status 10-28 08:35Z (5)) was
# left untaken -- its upside is bounded to those hours and its cost is a
# capture-grid change across ~10 pinned sites. That reading took an awk over
# the journal and a script over the trace; this is the same table behind one
# flag (`--kalshi429-hourly [HOURS]`), so the next drift question is a command
# rather than an afternoon. Each hour carries which sweeps logged anything in
# it, because the sweeps are the dominant daytime 429 source and an hour with
# one running is a different population from an idle one.

KALSHI_429_HOURLY_H = 30
SWEEP_UNITS = ("hyxlab-sweep.service", "hyxlab-poly-sweep.service")
_CYCLE_429_RE = re.compile(r"'kalshi_429': (\d+)")


def _hour_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H")


def _journal_json(stdout: str):
    """Yield (epoch_s, record) for each JSON line carrying a realtime stamp."""
    for line in stdout.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        try:
            ts = int(rec["__REALTIME_TIMESTAMP"]) / 1e6
        except (KeyError, TypeError, ValueError):
            continue
        yield ts, rec


def parse_collect_cycles(stdout: str) -> dict[str, tuple[int, int, int]]:
    """hour -> (cycles, failing cycles, 429s) from the collector's stats lines.

    A cycle is one `'kalshi_429': N` stats line; it is failing when N > 0. The
    per-cycle count is the collector's own ledger of retried refusals, so the
    429 column here can differ from the `[kalshi] ... HTTP 429` line count by
    the retries that never printed (none observed, but two ledgers are two).
    """
    out: dict[str, list[int]] = {}
    for ts, rec in _journal_json(stdout):
        msg = rec.get("MESSAGE")
        m = _CYCLE_429_RE.search(msg) if isinstance(msg, str) else None
        if m is None:
            continue
        n = int(m.group(1))
        row = out.setdefault(_hour_key(ts), [0, 0, 0])
        row[0] += 1
        row[1] += n > 0
        row[2] += n
    return {h: (a, b, c) for h, (a, b, c) in out.items()}


def parse_kalshi_429_hourly(stdout: str) -> dict[str, dict[str, int]]:
    """hour -> unit -> `[kalshi] ... HTTP 429` lines; the 24h predicate, binned."""
    out: dict[str, dict[str, int]] = {}
    for ts, rec in _journal_json(stdout):
        msg, unit = rec.get("MESSAGE"), rec.get("_SYSTEMD_USER_UNIT")
        if not isinstance(msg, str) or not isinstance(unit, str):
            continue
        if "[kalshi]" in msg and "HTTP 429" in msg:
            per = out.setdefault(_hour_key(ts), {})
            per[unit] = per.get(unit, 0) + 1
    return out


def parse_active_hours(stdout: str, units: tuple[str, ...] = SWEEP_UNITS) -> dict[str, set[str]]:
    """hour -> units in `units` that logged ANY line in it (the sweeps' running
    hours). `journalctl -u X` also returns systemd's own start/stop lines about
    X, stamped `_SYSTEMD_USER_UNIT=init.scope`; those are the unit's edges,
    not its output, and are dropped here rather than printed as a tenant."""
    out: dict[str, set[str]] = {}
    for ts, rec in _journal_json(stdout):
        unit = rec.get("_SYSTEMD_USER_UNIT")
        if isinstance(unit, str) and unit in units:
            out.setdefault(_hour_key(ts), set()).add(unit)
    return out


def parse_sibling_callers_hourly(lines, since_ts: float) -> dict[str, dict[str, tuple[int, int]]]:
    """hour -> caller -> (429s, grants) from governor trace lines at or after
    `since_ts`. The trace is every sibling job that calls Kalshi (mistakes
    #274): an hour's one number read `2,094 req` on 12-04 06Z with the
    sibling's collector dead and a backfill making 1,400 of them."""
    out: dict[str, dict[str, list[int]]] = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = rec.get("ts") if isinstance(rec, dict) else None
        if not isinstance(ts, (int, float)) or ts < since_ts:
            continue
        kind = rec.get("kind")
        if kind not in ("429", "slot"):
            continue
        caller = rec.get("caller")
        key = caller if isinstance(caller, str) and caller else SIBLING_UNNAMED
        row = out.setdefault(_hour_key(ts), {}).setdefault(key, [0, 0])
        row[0 if kind == "429" else 1] += 1
    return {h: {c: (a, b) for c, (a, b) in per.items()} for h, per in out.items()}


def sibling_hour_totals(
    by_hour: dict[str, dict[str, tuple[int, int]]],
) -> dict[str, tuple[int, int]]:
    """hour -> (429s, grants), every caller together."""
    return {h: sibling_totals(per) for h, per in by_hour.items()}


def parse_sibling_trace_hourly(lines, since_ts: float) -> dict[str, tuple[int, int]]:
    """hour -> (429s, grants) from governor trace lines at or after `since_ts`."""
    return sibling_hour_totals(parse_sibling_callers_hourly(lines, since_ts))


def _journal_hourly(args: list[str], hours: int) -> str | None:
    try:
        proc = subprocess.run(
            ["journalctl", "--no-pager", "--since", f"-{hours}h", *user_scope(args)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode in (0, 1) else None


def read_kalshi_429_hourly(hours: int = KALSHI_429_HOURLY_H):
    """The three journal reads for the hourly table; each None when unreadable."""
    cycles = _journal_hourly(
        [
            "-u",
            "hyxlab-collect.service",
            "--grep=kalshi_429",
            "-o",
            "json",
            "--output-fields=MESSAGE,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    ours = _journal_hourly(
        [
            "--grep=HTTP 429",
            "-o",
            "json",
            "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    active = _journal_hourly(
        [
            *[a for u in SWEEP_UNITS for a in ("-u", u)],
            "-o",
            "json",
            "--output-fields=_SYSTEMD_USER_UNIT,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    return (
        parse_collect_cycles(cycles) if cycles is not None else None,
        parse_kalshi_429_hourly(ours) if ours is not None else None,
        parse_active_hours(active) if active is not None else None,
    )


def read_sibling_callers_hourly(
    since_ts: float, base: Path = SIBLING_TRACE
) -> dict[str, dict[str, tuple[int, int]]] | None:
    """The sibling's caller -> (429s, grants) by hour since `since_ts`; None
    when no trace could be read (never an empty dict -- that would read as
    idle)."""
    paths = sibling_trace_paths(base)
    if not paths:
        return None
    out: dict[str, dict[str, tuple[int, int]]] = {}
    read_any = False
    for path in paths:
        try:
            with path.open(errors="replace") as fh:
                part = parse_sibling_callers_hourly(fh, since_ts)
        except OSError:
            continue
        read_any = True
        for h, per in part.items():
            mine = out.setdefault(h, {})
            for caller, (a, b) in per.items():
                c, d = mine.get(caller, (0, 0))
                mine[caller] = (c + a, d + b)
    return out if read_any else None


def read_sibling_429_hourly(
    since_ts: float, base: Path = SIBLING_TRACE
) -> dict[str, tuple[int, int]] | None:
    """The sibling's (429s, grants) by hour since `since_ts`; None when no
    trace could be read (never an empty dict -- that would read as idle)."""
    by_hour = read_sibling_callers_hourly(since_ts, base)
    return None if by_hour is None else sibling_hour_totals(by_hour)


#: Callers named per hour on the hourly table; the rest are summed beside them.
SIBLING_HOUR_TOP_CALLERS = 2


def sibling_hour_callers_clause(
    per: dict[str, tuple[int, int]] | None, top: int = SIBLING_HOUR_TOP_CALLERS
) -> str:
    """` (caller req/429s, ..., +N more req/429s)` for one hour: the `top`
    callers by grants (then refusals, then name), the rest summed. Empty when
    the hour has no per-caller reading."""
    if not per:
        return ""
    ranked = sorted(per.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))
    parts = [f"{name} {slots}/{n429}" for name, (n429, slots) in ranked[:top]]
    rest = ranked[top:]
    if rest:
        r429, rslots = sibling_totals(dict(rest))
        parts.append(f"+{len(rest)} more {rslots}/{r429}")
    return " (" + ", ".join(parts) + ")"


def kalshi_429_hourly_lines(
    cycles: dict[str, tuple[int, int, int]] | None,
    ours: dict[str, dict[str, int]] | None,
    active: dict[str, set[str]] | None,
    sibling: dict[str, tuple[int, int]] | None,
    now: datetime,
    hours: int = KALSHI_429_HOURLY_H,
    callers: dict[str, dict[str, tuple[int, int]]] | None = None,
) -> list[str]:
    """One line per clock hour, oldest first, both ledgers plus the sweeps.
    `callers` splits each sibling hour by the job that made the requests.

    An hour with no collector cycle prints `collect --` (the journal has
    rotated past it, or the timer was down -- the digest cannot tell which,
    and says neither). An unreadable ledger prints as unreadable on every
    line; a sibling hour with no trace rows prints `sibling --`, since the
    governor writes nothing when the sibling is idle.
    """
    start = int(now.timestamp()) // 3600 * 3600 - (hours - 1) * 3600
    lines = [
        f"KALSHI429 by the hour, last {hours}h (collect cycles / failing / "
        f"collector 429s | this repo's `[kalshi] HTTP 429` by unit | sibling grants / 429s"
        f"{' (its callers, req/429s)' if callers is not None else ''} | sweeps logging)"
    ]
    for k in range(hours):
        ts = start + k * 3600
        h = _hour_key(ts)
        label = datetime.fromtimestamp(ts, UTC).strftime("%m-%d %HZ")
        if cycles is None:
            col = "collect journal unreadable"
        elif h in cycles:
            n, fail, n429 = cycles[h]
            clean = 100.0 * (n - fail) / n
            col = f"collect {n:2d} cyc {fail:2d} fail ({clean:3.0f}% clean) {n429:3d} x 429"
        else:
            col = "collect --"
        if ours is None:
            mine = "journal unreadable"
        else:
            per = ours.get(h, {})
            sweep = sum(v for u, v in per.items() if u in SWEEP_UNITS)
            other = sum(v for u, v in per.items() if u not in SWEEP_UNITS)
            mine = f"sweeps {sweep:3d} other {other:3d}"
        if sibling is None:
            sib = "sibling trace absent"
        elif h in sibling:
            s429, slots = sibling[h]
            sib = f"sibling {slots:5d} req {s429:3d} x 429"
            sib += sibling_hour_callers_clause((callers or {}).get(h))
        else:
            sib = "sibling --"
        if active is None:
            run = "sweeps unknown"
        else:
            names = sorted(
                u.removeprefix("hyxlab-").removesuffix(".service") for u in active.get(h, ())
            )
            run = "sweeps " + (",".join(names) if names else "idle")
        lines.append(f"{label}  {col} | {mine} | {sib} | {run}")
    return lines


def kalshi_429_hourly_main(hours: int) -> int:
    now = datetime.now(UTC)
    cycles, ours, active = read_kalshi_429_hourly(hours)
    callers = read_sibling_callers_hourly(now.timestamp() - hours * 3600)
    sibling = None if callers is None else sibling_hour_totals(callers)
    for line in kalshi_429_hourly_lines(cycles, ours, active, sibling, now, hours, callers):
        print(line, flush=True)
    return 0


# ---- the same two ledgers by the SECOND --------------------------------------
#
# The hour table says the two tenants' refusals rise and fall together; the
# second says whether they are the SAME refusal event. Measured 2026-10-28
# 20Z (sweeps idle, both tenants at flat own-load): hyxlab's three `HTTP 429`
# lines fell at 20:35:02, 20:35:09 and 20:45:21, the sibling's four at
# 20:35:02, 20:35:04, 20:35:09 and 20:45:20 -- every one of ours inside 1s
# of one of theirs. Two counters that refuse in the same second are one
# bucket closing on the host, not one tenant's load pushing the other over;
# #145 found the same by hand (7 of 14 failing cycles within 10s). This is
# that pairing as a flag: each of this repo's 429s with the signed seconds
# to the nearest sibling 429, and the share inside `PAIR_WINDOW_S`.

PAIR_WINDOW_S = 2.0
#: A bucket closes for a SPAN, and inside it each tenant is refused at its own
#: request instants: the 21:05Z 10-28 episode put hyxlab's four 429s and the
#: sibling's four inside one 36s window, 1 of 4 within 2s, 4 of 4 within 7s. So
#: the share is printed at the tight window (the same second -- one request
#: refused twice over) AND at the burst window (the same closure), or a 30s
#: closure reads as half-paired (#92: a bound, never a bare span).
PAIR_BURST_S = 30.0


def parse_kalshi_429_events(stdout: str) -> list[tuple[float, str]]:
    """(epoch_s, unit) per `[kalshi] ... HTTP 429` line, oldest first."""
    out = []
    for ts, rec in _journal_json(stdout):
        msg, unit = rec.get("MESSAGE"), rec.get("_SYSTEMD_USER_UNIT")
        if (
            isinstance(msg, str)
            and isinstance(unit, str)
            and "[kalshi]" in msg
            and "HTTP 429" in msg
        ):
            out.append((ts, unit))
    return sorted(out)


def parse_sibling_429_callers(lines, since_ts: float) -> list[tuple[float, str]]:
    """(epoch seconds, caller) of the sibling's `429` records at or after
    `since_ts`, oldest first."""
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = rec.get("ts") if isinstance(rec, dict) else None
        if isinstance(ts, (int, float)) and ts >= since_ts and rec.get("kind") == "429":
            caller = rec.get("caller")
            out.append(
                (float(ts), caller if isinstance(caller, str) and caller else SIBLING_UNNAMED)
            )
    return sorted(out)


def parse_sibling_429_events(lines, since_ts: float) -> list[float]:
    """Epoch seconds of the sibling's `429` records at or after `since_ts`."""
    return [ts for ts, _ in parse_sibling_429_callers(lines, since_ts)]


def read_sibling_429_callers(
    since_ts: float, base: Path = SIBLING_TRACE
) -> list[tuple[float, str]] | None:
    paths = sibling_trace_paths(base)
    if not paths:
        return None
    out: list[tuple[float, str]] = []
    read_any = False
    for path in paths:
        try:
            with path.open(errors="replace") as fh:
                out.extend(parse_sibling_429_callers(fh, since_ts))
        except OSError:
            continue
        read_any = True
    return sorted(out) if read_any else None


def read_sibling_429_events(since_ts: float, base: Path = SIBLING_TRACE) -> list[float] | None:
    events = read_sibling_429_callers(since_ts, base)
    return None if events is None else [ts for ts, _ in events]


def nearest_delta(ts: float, others: list[float]) -> float | None:
    """Signed seconds from `ts` to the nearest of `others` (sorted); None if empty."""
    if not others:
        return None
    i = bisect.bisect_left(others, ts)
    cands = [others[j] for j in (i - 1, i) if 0 <= j < len(others)]
    return min((o - ts for o in cands), key=abs)


def kalshi_429_pair_lines(
    ours: list[tuple[float, str]] | None,
    sibling: list[float] | None,
    hours: int,
    window_s: float = PAIR_WINDOW_S,
    burst_s: float = PAIR_BURST_S,
    callers: list[tuple[float, str]] | None = None,
) -> list[str]:
    """One line per hyxlab 429 with its nearest sibling 429, then the share
    inside `window_s` (the same second) and inside `burst_s` (the same
    closure). Unreadable ledgers are named; an empty one is a fact.
    `callers` (the same 429s with the sibling job that took each) names the
    nearest one's job on every line and counts the window's by job."""
    who: dict[float, list[str]] = {}
    for at, name in callers or ():
        who.setdefault(at, []).append(name)
    head = (
        f"KALSHI429 paired by the second, last {hours}h "
        f"(window +/-{window_s:g}s, burst +/-{burst_s:g}s)"
    )
    if ours is None:
        return [head, "hyxlab journal unreadable"]
    if sibling is None:
        return [head, f"sibling trace absent; {len(ours)} hyxlab 429(s) unpaired"]
    lines = [head]
    inside = burst = 0
    for ts, unit in ours:
        d = nearest_delta(ts, sibling)
        when = datetime.fromtimestamp(ts, UTC).strftime("%m-%d %H:%M:%S")
        short = unit.removeprefix("hyxlab-").removesuffix(".service")
        if d is None:
            lines.append(f"{when}Z {short:<10} sibling: none in window")
            continue
        hit = abs(d) <= window_s
        inside += hit
        burst += abs(d) <= burst_s
        names = who.get(ts + d) if callers is not None else None
        by = f" ({'+'.join(sorted(set(names)))})" if names else ""
        lines.append(
            f"{when}Z {short:<10} nearest sibling 429 {d:+7.1f}s{by}"
            f"{'  <- same event' if hit else ''}"
        )
    n = len(ours)

    def share(k: int) -> str:
        return f"{k}/{n}" + (f" = {100.0 * k / n:.0f}%" if n else "")

    lines.append(
        f"paired inside {window_s:g}s: {share(inside)}; inside {burst_s:g}s: {share(burst)}; "
        f"sibling 429s in window: {len(sibling)}{_pair_callers_clause(callers)}"
    )
    return lines


def _pair_callers_clause(callers: list[tuple[float, str]] | None) -> str:
    """` (by caller: a 5, b 3)`, most refused first; empty without a reading."""
    if not callers:
        return ""
    count: dict[str, int] = {}
    for _, name in callers:
        count[name] = count.get(name, 0) + 1
    ranked = sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))
    return " (by caller: " + ", ".join(f"{name} {n}" for name, n in ranked) + ")"


def kalshi_429_pairs_main(hours: int) -> int:
    now = datetime.now(UTC)
    ours = _journal_hourly(
        [
            "--grep=HTTP 429",
            "-o",
            "json",
            "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT,__REALTIME_TIMESTAMP",
        ],
        hours,
    )
    events = parse_kalshi_429_events(ours) if ours is not None else None
    callers = read_sibling_429_callers(now.timestamp() - hours * 3600)
    sibling = None if callers is None else [ts for ts, _ in callers]
    for line in kalshi_429_pair_lines(events, sibling, hours, callers=callers):
        print(line, flush=True)
    return 0


def journal_floor() -> datetime | None:
    """Oldest entry journald still holds, or None if it cannot be read.

    Read by streaming and stopping after ONE line: `journalctl` emits
    oldest-first and this journal is large, so capturing it whole to look at its
    head would make the cheapest fact in the digest the most expensive. The
    first record is a lower bound on retention rather than retention itself --
    it is the oldest entry, and the true vacuum point is somewhere at or before
    it -- which is the safe direction: it can only make the reported window
    SHORTER than what was really covered.
    """
    try:
        proc = subprocess.Popen(
            [
                "journalctl",
                *user_scope(
                    [
                        "--no-pager",
                        "-o",
                        "json",
                        "--output-fields=__REALTIME_TIMESTAMP",
                    ]
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        rec = json.loads(line)
        return datetime.fromtimestamp(int(rec["__REALTIME_TIMESTAMP"]) / 1e6, UTC)
    except (KeyError, TypeError, ValueError):
        return None
    finally:
        proc.kill()
        proc.wait()


#: Shortest run of one label that the RECENT line folds into `label xN a..b`.
#: Measured 2026-10-08: streamd's 10-07 OOM loop printed 189 timestamps on one
#: line, burying the single `exit-code/1` among them. A fold keeps every count
#: and every change of label in order -- that interruption is the reading.
FOLD_RUN = 3


def _render_hits(hits: list[UnitFailure]) -> str:
    """Chronological failures, consecutive identical labels folded into a span."""
    runs: list[list[UnitFailure]] = []
    for h in sorted(hits, key=lambda f: f.at):
        if runs and runs[-1][0].label == h.label:
            runs[-1].append(h)
        else:
            runs.append([h])
    parts = []
    for run in runs:
        if len(run) < FOLD_RUN:
            parts.extend(f"{h.label} {h.at:%m-%d %H:%M}Z" for h in run)
            continue
        first, last = run[0].at, run[-1].at
        end = f"{last:%H:%M}Z" if last.date() == first.date() else f"{last:%m-%d %H:%M}Z"
        parts.append(f"{run[0].label} x{len(run)} {first:%m-%d %H:%M}Z..{end}")
    return ", ".join(parts)


def failure_history_lines(
    failures: list[UnitFailure],
    rows: list[UnitHealth],
    now: datetime,
    floor: datetime | None = None,
    hours: int = FAILURE_WINDOW_H,
    width: int = 0,
    causes: dict[str, tuple[datetime, str]] | None = None,
) -> list[str]:
    """The recent-failure section: per-unit recurrence, then one summary.

    Printed even when the count is zero. An absent section and a broken reader
    look identical, and "nothing failed since yesterday" is a fact worth having
    at cold start -- it is the one the digest could not previously state.
    """
    still_bad = {r.unit for r in rows if not r.ok}
    by_unit: dict[str, list[UnitFailure]] = {}
    for f in failures:
        by_unit.setdefault(f.unit, []).append(f)
    lines = []
    for unit in sorted(by_unit):
        hits = by_unit[unit]
        # CLEARED is the whole point of the section: it is the state in which the
        # unit rows above say nothing at all. `still failed` is not a second
        # alarm -- the count beside it is recurrence, which the row cannot carry.
        status = "still failed" if unit in still_bad else "CLEARED"
        when = _render_hits(hits)
        said = ""
        if causes and unit in causes:
            at, text = causes[unit]
            said = f" | the {at:%H:%M}Z run's last line: {text}"
        lines.append(
            f"{'RECENT':<10} {unit:<{width}}  {len(hits)}x in {hours}h, {status}: {when}{said}"
        )
    covered = hours
    if floor is not None:
        covered = min(covered, (now - floor).total_seconds() / 3600.0)
    window = (
        f"last {hours}h"
        if covered >= hours
        else f"last {covered:.1f}h ONLY — journald retains no further back"
    )
    cleared = sum(1 for f in failures if f.unit not in still_bad)
    lines.append(
        f"[health] {len(failures)} unit failure{'' if len(failures) == 1 else 's'} in the "
        f"{window}" + (f"; {cleared} on units now healthy (invisible above)" if cleared else "")
    )
    return lines


def qa_record_path(qa_svc: dict[str, str]) -> Path:
    """WHERE the timer's qa run writes its record.

    `qa.STATE` is a RELATIVE path, so the record belongs to whichever tree qa
    ran in. The timer runs from the stable worktree; a digest reading its own
    CWD reports a record production never wrote. Measured 2026-09-06 -- the two
    copies read 09-05T20:25Z (dev, a hand run) and 09-06T10:00Z (production) on
    the same morning, and the dev one is the one a naive reader would print.
    The unit's own `WorkingDirectory` is the authority; systemd prefixes it with
    `-` when the directory is optional.
    """
    wd = (qa_svc.get("WorkingDirectory") or "").lstrip("-").strip()
    return (Path(wd) if wd else REPO) / QA_STATE


def judge_qa(state: dict, qa_svc: dict[str, str], now: datetime) -> str:
    """qa's last recorded run, cross-checked against the unit that runs it.

    `_prior_run` parses the record -- imported, not reimplemented, for the
    reason it was written: one parser, so nothing can hold a second opinion
    about what it says. What the digest ADDS is the arm qa cannot have: qa
    reads its record from inside the same process that writes it, so it cannot
    notice that the manager started a run whose record never landed here. The
    unit's start time and the record's timestamp are two independent facts
    about the same run, and this is the only place both are in hand.

    **A STANDING SKIP IS NOT A PARTIAL RUN.** The first shape of this line read
    `skipped [...] — NOT a full pass` off any non-empty skip set, and
    `collect-skips` is SKIPPED on every run of a healthy box (`qa.STANDING_SKIPS`
    names it, at the one site that appends it). So the digest's QA line carried
    that phrase every night forever, on green -- and the day a REAL skip appeared
    it would still read `NOT a full pass`, differing only in the contents of a
    list, which is the alarm fatigue `qa_collect_skips` refuses to manufacture
    one layer down and `qa_prior_run` refuses one layer up. Standing names are
    still REPORTED -- unread is not the goal -- but as a parenthetical that does
    not move the verdict. Only a skip qa did NOT expect makes the run partial.

    **`prior.unread` IS A FINDING, AND IT USED TO REACH NOBODY.** qa strips its
    own `prior QA run was read` result out of `failures` before recording --
    correctly, or one unread failure re-arms the report of itself forever
    (`qa._own_findings`) -- and this line read `failures`. So the digest could
    not name that check on any run, and the run it fires on is by construction
    the run where every OTHER check is green: the operator got `FAILED
    hyxlab-qa.service` from the unit above and `clean` from this line, with no
    name anywhere between them. That is the shape the whole module exists to
    close, one layer up from where it was closed. qa now records the reason in
    its own field and this reads it; "clean" is withheld, because the run
    exited 1 and the unit line says so.
    """
    prior = _prior_run(state)
    started = _epoch(qa_svc.get("ExecMainStartTimestamp", ""))
    if prior is None:
        return "QA         no run on record"
    age_h = (now - prior.at).total_seconds() / 3600.0
    standing = [name for name in prior.skipped if name in STANDING_SKIPS]
    unexpected = [name for name in prior.skipped if name not in STANDING_SKIPS]
    verdict = "clean"
    if prior.failures:
        verdict = f"FAILURES {list(prior.failures)}"
    elif unexpected:
        verdict = f"skipped {unexpected} — NOT a full pass"
    elif prior.unread:
        verdict = "no check failed"
    if standing:
        verdict += f" (standing skip{'s' if len(standing) > 1 else ''}: {', '.join(standing)})"
    line = f"QA         last run {prior.at:%m-%d %H:%M}Z ({age_h:.1f}h ago): {verdict}"
    if prior.unread:
        # Always, not only when the rest is green: it is independent of what
        # the other sections found today, so suppressing it under a failure
        # list would hide it on exactly the busy run nobody re-reads.
        line += f"\nUNREAD     {QA_UNREAD_CHECK} — {prior.unread}"
    if started is not None and started - prior.at.timestamp() > QA_RECORD_LAG_S:
        gap_h = (started - prior.at.timestamp()) / 3600.0
        line += (
            f"\nRECORD-STALE {QA_UNIT} started {gap_h:.1f}h AFTER this record — "
            "the run wrote its record somewhere else, or died before recording"
        )
    return line


def outlived_by_failure(
    row: UnitHealth,
    svc: dict[str, str],
    timer: dict[str, str] | None,
    failures: list[UnitFailure],
    jobs: list[UnitJob] | None = None,
) -> UnitHealth:
    """An OK row the journal contradicts: the unit's LAST failure is newer than
    any run the manager still remembers.

    `judge` reads the manager's memory, and the manager forgets on restart.
    Measured 2026-10-05: the 09:01Z boot's catch-up runs of `hyxlab-sweep` and
    `hyxlab-poly-sweep` failed on DNS, the box crashed and rebooted at 09:17Z,
    and the fresh manager answered `Result=success` with NO `ExecMain*`
    timestamps -- the default for a unit that has not run this boot, which is
    #2's shape exactly. The timer's `LastTriggerUSec` survives (`Persistent=`
    keeps it on disk), so the slot read as taken and the unit as OK, and the
    failure section below called both CLEARED -- for eleven hours, on two units
    that had not succeeded that day. A failure is cleared only by a run that
    STARTED after it; the journal is read across boots, the manager is not.
    """
    if row.state != "OK":
        return row
    mine = [f for f in failures if f.unit == row.unit]
    if not mine:
        return row
    last = max(mine, key=lambda f: f.at)
    seen = [
        _epoch(svc.get("ExecMainStartTimestamp", "")),
        _epoch(svc.get("ExecMainExitTimestamp", "")),
        _epoch((timer or {}).get("LastTriggerUSec", "")),
    ]
    latest_run = max((t for t in seen if t is not None), default=None)
    if latest_run is not None and latest_run > last.at.timestamp():
        return row
    # The journal remembers what the manager forgot: a run that FINISHED after
    # the failure clears it, whoever started it (a hand start moves no timer).
    if any(j.unit == row.unit and j.ok and j.ended and j.ended > last.at for j in jobs or ()):
        return row
    return UnitHealth(
        row.unit,
        "FAILED",
        f"last run failed ({last.result}) {last.at:%m-%d %H:%M}Z per the journal; "
        "the manager remembers no run since (state reset by a restart)",
    )


def report(
    now: float | None = None,
    failures: list[UnitFailure] | None = None,
    jobs: list[UnitJob] | None = None,
    boot_id: str = "",
) -> list[UnitHealth]:
    now = now if now is not None else datetime.now(UTC).timestamp()
    seen = [
        (svc_name, show(f"{Path(svc_name).stem}.timer") if has_timer else None, show(svc_name))
        for svc_name, has_timer in discover_units()
    ]
    # The kernel journal is read at most once per digest, and only when the
    # manager already says something was oom-killed. No fault, no cost.
    victims = read_kernel_oom() if any(s.get("Result") == "oom-kill" for _, _, s in seen) else []
    return [
        cut_by_reset(
            outlived_by_failure(
                judge(
                    svc_name,
                    svc_props,
                    timer,
                    now,
                    oom_attribution(victims, svc_name)
                    if svc_props.get("Result") == "oom-kill"
                    else "",
                ),
                svc_props,
                timer,
                failures or [],
                jobs,
            ),
            svc_props,
            jobs or [],
            boot_id,
        )
        for svc_name, timer, svc_props in seen
    ]


def drift_exit_code(drift: list[UnitDrift]) -> int:
    """Clean / repairable-by-script / needs-an-operator, in that order of mercy.

    A single unrepairable state outranks any number of repairable ones: the
    useful thing to tell the caller is the WORST thing it cannot fix, because
    that is the one that needs a human.
    """
    bad = [d for d in drift if d.fault]
    if any(d.state not in REPAIRABLE for d in bad):
        return DRIFT_OPERATOR
    return DRIFT_REPAIRABLE if bad else DRIFT_CLEAN


def drift_main() -> int:
    """The drift section alone, with a status a shell script can branch on."""
    drift = drift_report()
    checked = [d for d in drift if d.state != "SKIP"]
    bad = [d for d in checked if d.fault]
    for d in bad:
        remedy = "promote.sh --units-only" if d.state in REPAIRABLE else OPERATOR_REMEDY
        print(f"{d.state:<16} {d.unit}  {d.detail}  [{remedy}]", flush=True)
    # Printed even though it is not a fault: a caller told only "clean" would
    # read that as "the box runs what I am looking at", which is the one thing
    # a pending promotion means it does not.
    for d in (d for d in checked if d.state == "PENDING-PROMOTE"):
        print(f"{d.state:<16} {d.unit}  {d.detail}  [promote.sh]", flush=True)
    code = drift_exit_code(drift)
    print(
        f"[drift] {sum(d.ok for d in checked)}/{len(checked)} loaded unit files "
        f"match the repo (exit {code})",
        flush=True,
    )
    return code


def cli(argv: list[str]) -> int:
    if argv == ["--drift-only"]:
        return drift_main()
    mains = {
        "--kalshi429-hourly": kalshi_429_hourly_main,
        "--kalshi429-pairs": kalshi_429_pairs_main,
    }
    if argv and argv[0] in mains and len(argv) <= 2:
        try:
            hours = int(argv[1]) if len(argv) == 2 else KALSHI_429_HOURLY_H
        except ValueError:
            hours = 0
        if hours >= 1:
            return mains[argv[0]](hours)
    if argv:
        print(
            "usage: python -m collector.health "
            "[--drift-only | --kalshi429-hourly [HOURS] | --kalshi429-pairs [HOURS]]",
            file=sys.stderr,
        )
        return USAGE_ERROR
    main()
    return 0


def main() -> None:
    now = datetime.now(UTC)
    print(f"[health] {now:%Y-%m-%d %H:%M}Z — persisted state only; no checks re-run", flush=True)
    units = {u for u, _ in discover_units()}
    failures = read_unit_failures(units)
    rows = report(now.timestamp(), failures, read_unit_jobs(units), read_boot_id())
    width = max((len(r.unit) for r in rows), default=0)
    for r in sorted(rows, key=lambda r: (r.ok, r.unit)):
        print(f"{r.state:<10} {r.unit:<{width}}  {r.detail}", flush=True)
    for line in failure_history_lines(
        failures, rows, now, journal_floor(), width=width, causes=read_failure_causes(failures)
    ):
        print(line, flush=True)
    killed: list[str] = []
    for c in live_cgmem(sorted(units)):
        v = judge_cgmem(c)
        print(f"{v.state:<10} {v.unit:<{width}}  {v.detail}", flush=True)
        if v.state == "OOM-KILLED":
            killed.append(v.unit)
        if c.sock_throttled:
            periods = read_sock_throttle_periods(c.unit, c.uptime_s)
            print(
                f"{'SOCKTHR':<10} {c.unit:<{width}}  {sock_throttle_line(c, periods)}",
                flush=True,
            )
    qa_svc = show(QA_UNIT)
    print(judge_qa(_load_state(qa_record_path(qa_svc)), qa_svc, now), flush=True)
    since = now.timestamp() - KALSHI_429_WINDOW_H * 3600
    sib = read_sibling_callers(since)
    sib_line = kalshi_429_line(
        read_kalshi_429(), None if sib is None else sibling_totals(sib), callers=sib
    )
    print(f"{'KALSHI429':<10} {'(host)':<{width}}  {sib_line}", flush=True)
    print(
        f"{'HOSTMEM':<10} {'(host)':<{width}}  "
        f"{host_memory_line(read_kernel_oom_window(), units, read_hostmem())}",
        flush=True,
    )
    hostnet = read_hostnet()
    stream_rx = read_stream_rx()
    rx_periods = rx_periods_of(stream_rx)
    stream_ping = read_stream_ping(now)
    whole_minutes = stream_ping.whole_minutes if isinstance(stream_ping, StreamPing) else None
    net_samples = read_net_series()
    hostnet_text = host_net_line(
        hostnet,
        now.timestamp(),
        rx_periods=rx_periods,
        whole_minutes=whole_minutes,
        net_samples=net_samples,
    )
    print(f"{'HOSTNET':<10} {'(host)':<{width}}  {hostnet_text}", flush=True)
    hostfs = read_hostfs()
    print(
        f"{'HOSTFS':<10} {'(host)':<{width}}  "
        f"{host_fs_line(hostfs, read_kubelet_window(), _read_fs_pace())}"
        f" | {btrfs_text(read_btrfs_usage())}",
        flush=True,
    )
    print(
        f"{'ENOSPC':<10} {'(host)':<{width}}  "
        f"{enospc_line(read_enospc(units, now=now.timestamp()), hostfs.free_b)}",
        flush=True,
    )
    burns = read_archive_burns(now)
    stream_writes = read_unit_writes()
    print(
        f"{'ARCHBURN':<10} {'(host)':<{width}}  "
        f"{archive_burn_line(burns, hostfs.free_b)} | "
        f"{unit_writes_clause(stream_writes, burns)}",
        flush=True,
    )
    print(
        f"{'HOSTWEAR':<10} {'(host)':<{width}}  "
        f"{device_writes_line(read_device_writes(), stream_writes)}",
        flush=True,
    )
    print(
        f"{'RAWFRAMES':<10} {'(host)':<{width}}  {raw_frames_line(read_raw_frames(), now)}",
        flush=True,
    )
    print(
        f"{'STREAMFLOW':<10} {STREAMFLOW_UNIT:<{width}}  {stream_flow_line(read_stream_flow(), net=_flow_net(hostnet, now.timestamp(), rx_periods))}",
        flush=True,
    )
    stream_hold = read_stream_hold()
    # One more journal read, and only on a day that has a long flush to place.
    has_long = isinstance(stream_hold, StreamHold) and bool(stream_hold.long_at)
    batch_runs = read_batch_run_windows() if has_long else None
    sweep_bursts = read_sweep_bursts() if has_long else None
    print(
        f"{'STREAMHOLD':<10} {STREAMFLOW_UNIT:<{width}}  {stream_hold_line(stream_hold, runs=batch_runs, bursts=sweep_bursts)}",
        flush=True,
    )
    print(
        f"{'HOSTIO':<10} {'(host)':<{width}}  {host_io_line(read_io_full_series(), stream_hold)}",
        flush=True,
    )
    print(
        f"{'HOSTTCP':<10} {'(host)':<{width}}  {host_tcp_line(net_samples)}",
        flush=True,
    )
    print(
        f"{'STREAMRX':<10} {STREAMFLOW_UNIT:<{width}}  {stream_rx_line(stream_rx)}",
        flush=True,
    )
    print(
        f"{'STREAMPING':<10} {STREAMFLOW_UNIT:<{width}}  {stream_ping_line(stream_ping)}",
        flush=True,
    )
    print(
        f"{'STREAMLAG':<10} {STREAMFLOW_UNIT:<{width}}  {stream_lag_line(lagledger.load(), now)}",
        flush=True,
    )
    print(
        f"{'SHADOWHOLD':<10} {SHADOWHOLD_UNIT:<{width}}  {shadow_hold_line(read_shadow_hold(now))}",
        flush=True,
    )
    print(
        f"{'SHADOWSEED':<10} {SHADOWHOLD_UNIT:<{width}}  {shadow_seed_line(read_shadow_seed())}",
        flush=True,
    )
    drift = drift_report()
    checked = [d for d in drift if d.state != "SKIP"]
    # `ok` is the count's subject, `fault` is the headline's: a pending promotion
    # is neither a match nor an alarm, and collapsing it into either loses the
    # only fact it carries.
    drifted = [d for d in checked if d.fault]
    pending = [d for d in checked if d.state == "PENDING-PROMOTE"]
    for d in drifted + pending:
        print(f"{d.state:<10} {d.unit:<{width}}  {d.detail}", flush=True)
    print(
        f"[health] {sum(d.ok for d in checked)}/{len(checked)} loaded unit files match the repo"
        + (f"; PENDING-PROMOTE: {[d.unit for d in pending]}" if pending else "")
        + (f"; DRIFT: {[d.unit for d in drifted]}" if drifted else ""),
        flush=True,
    )
    bad = [r.unit for r in rows if not r.ok] + killed
    print(
        f"[health] {len(rows) - len(bad)}/{len(rows)} units ok"
        + (f"; ATTENTION: {bad}" if bad else ""),
        flush=True,
    )


if __name__ == "__main__":
    raise SystemExit(cli(sys.argv[1:]))
