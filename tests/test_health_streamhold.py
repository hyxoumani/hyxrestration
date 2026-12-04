"""STREAMHOLD: the digest reads what the stream daemon's own flushes hold
its archive for (mistakes #211). The fixture lines are the daemon's real
ones -- rendered by `streamd.stats_line` and `streamd.long_flush_line` and
stamped the way `journalctl -o short-iso --utc` stamps them -- so a change
to either renderer that the parser cannot read fails here, not in the
journal."""

from __future__ import annotations

from collector import health, streamd


def _stamp(clock: str, msg: str) -> str:
    return f"2026-11-18T{clock}+00:00 hyz python[350689]: [streamd] {clock} {msg}"


def _stats(clock: str, holds, monkeypatch, prefix: str = "") -> str:
    monkeypatch.setattr(streamd, "rss_anon_mb", lambda: 271.1)
    monkeypatch.setattr(streamd, "glibc_arena_heaps", lambda: (55, 55.0))
    flushed = None if prefix else 117564
    sock = None if prefix else "sock_throttled=0 (+0)"
    return _stamp(clock, streamd.stats_line(prefix, {"kalshi_trades": 2}, flushed, sock, holds))


def test_the_window_sums_the_daemons_own_lines(monkeypatch):
    lines = [
        _stats("08:49:36", (19, 21.3, 2.5), monkeypatch),
        _stats("08:54:41", (20, 18.7, 1.4), monkeypatch),
        # A shutdown line closes a partial period: not in the duty.
        _stats("08:55:00", (1, 9.0, 9.0), monkeypatch, prefix="shutdown; "),
    ]
    hold = health.parse_stream_hold(lines)
    assert (hold.lines, hold.carrying, hold.flushes) == (2, 2, 39)
    assert round(hold.held_s, 1) == 40.0 and hold.worst_s == 2.5
    assert hold.worst_at.strftime("%H:%M") == "08:49"
    assert health.stream_hold_line(hold) == (
        "24h: own hold on hyxstream.duckdb: 1.03 s/flush over 39 flushes = 6.7% duty"
        " across 2 stats line(s) | worst flush 2.5 s (in the period ending 11-18 08:49Z)"
        " | no flush held a whole 15 s period"
    )
    # Perturbation: each field of the daemon's clause moves the row.
    base = health.stream_hold_line(hold)
    for holds in ((20, 21.3, 2.5), (19, 31.3, 2.5), (19, 21.3, 3.5)):
        moved = [_stats("08:49:36", holds, monkeypatch), lines[1]]
        assert health.stream_hold_line(health.parse_stream_hold(moved)) != base


def test_a_long_flush_is_named_with_its_own_clock_time(monkeypatch):
    assert health.STREAMHOLD_LONG_S == streamd.LONG_FLUSH_HOLD_S
    assert health.STREAMFLOW_PERIOD_S == streamd.STATS_SECS
    lines = [
        _stamp("03:55:20", streamd.long_flush_line(22.0, 9000)),
        _stamp("03:56:07", streamd.long_flush_line(41.26, 133483)),
        _stats("03:59:51", (6, 250.0, 41.3), monkeypatch),
    ]
    line = health.stream_hold_line(health.parse_stream_hold(lines))
    assert "41.67 s/flush over 6 flushes = 83.3% duty across 1 stats line(s)" in line
    assert line.endswith(
        "LONG: 2 flush(es) held a whole 15 s period or more, longest 41.3 s at 11-18 03:56:07Z"
    )


def test_an_unmeasured_window_is_never_a_zero(monkeypatch):
    old = _stats("08:42:19", None, monkeypatch)  # the daemon before #211
    assert " flush_hold=" not in old
    line = health.stream_hold_line(health.parse_stream_hold([old, old]))
    assert "UNMEASURED" in line and "none of 2 stats line(s)" in line and "0.0" not in line
    # Mixed: the reading covers the carrying lines and says how many.
    mixed = health.parse_stream_hold([old, _stats("08:49:36", (19, 21.3, 2.5), monkeypatch)])
    assert "= 7.1% duty across 1 stats line(s) (1 of 2 stats lines carry it)" in (
        health.stream_hold_line(mixed)
    )
    # Carried, but no flush opened the file: no per-flush figure to print.
    idle = health.parse_stream_hold([_stats("08:49:36", (0, 0.0, 0.0), monkeypatch)])
    assert "no flush opened the file" in health.stream_hold_line(idle)
    assert health.stream_hold_line(None).startswith("24h: no stats lines")
    assert health.stream_hold_line("unreadable") == "24h: journal unreadable"
    assert health.parse_stream_hold("-- No entries --") is None


def test_the_reader_tells_a_failed_journal_from_an_empty_one(monkeypatch):
    monkeypatch.setattr(health, "_journal_hourly", lambda args, hours: None)
    assert health.read_stream_hold() == "unreadable"
    seen = {}

    def fake(args, hours):
        seen["grep"] = next(a for a in args if a.startswith("--grep="))
        return ""

    monkeypatch.setattr(health, "_journal_hourly", fake)
    assert health.read_stream_hold() is None
    assert "long flush: held" in seen["grep"] and "last flush" in seen["grep"]


# -- the hold by step (2026-11-19) -------------------------------------------


def _stats_steps(clock: str, holds, steps, monkeypatch) -> str:
    monkeypatch.setattr(streamd, "rss_anon_mb", lambda: 271.1)
    monkeypatch.setattr(streamd, "glibc_arena_heaps", lambda: (55, 55.0))
    line = streamd.stats_line(
        "", {"kalshi_trades": 2}, 117564, "sock_throttled=0 (+0)", holds, steps
    )
    return _stamp(clock, line)


def test_the_row_splits_the_hold_by_step_over_the_lines_that_carry_the_split(monkeypatch):
    old = _stats("08:44:30", (20, 36.0, 2.5), monkeypatch)  # before the split existed
    new = [
        _stats_steps("08:49:36", (18, 24.0, 1.5), (0.0, 9.0, 1.8, 10.8), monkeypatch),
        _stats_steps("08:54:41", (18, 24.6, 1.6), (0.36, 9.0, 1.8, 10.8), monkeypatch),
    ]
    hold = health.parse_stream_hold([old, *new])
    # The total still reads every line: the split did not hide the old one.
    assert (hold.carrying, hold.flushes, round(hold.held_s, 1)) == (3, 56, 84.6)
    line = health.stream_hold_line(hold)
    # 36 flushes and 48.6 s are the two NEW lines alone; the parts sum to
    # 43.56 s, so 0.14 s a flush is left as `other`.
    assert line.endswith(
        " | by step, s/flush over 36 flushes: staging in the hold 0.01, load 0.50,"
        " commit 0.10, close 0.60, other 0.14"
    )
    # Perturbation: every part of the daemon's clause moves the row.
    for i in range(4):
        steps = [0.0, 9.0, 1.8, 10.8]
        steps[i] += 3.6
        moved = [old, _stats_steps("08:49:36", (18, 24.0, 1.5), tuple(steps), monkeypatch), new[1]]
        assert health.stream_hold_line(health.parse_stream_hold(moved)) != line
    # The parts can out-sum a total rounded to 0.1 s: never a negative `other`.
    over = [_stats_steps("08:49:36", (18, 24.0, 1.5), (0.0, 9.0, 4.2, 10.84), monkeypatch)]
    assert health.stream_hold_line(health.parse_stream_hold(over)).endswith("other 0.00")
    # No line carries it: no clause, and never a zero per step.
    assert "by step" not in health.stream_hold_line(health.parse_stream_hold([old]))


# --- which long flushes overlap a batch run of ours (mistakes #270) -----------


def _consumed(clock: str, unit: str, wall: str) -> str:
    """systemd's own line, as the user manager journals it when a run's cgroup
    is released (copied from the 2026-12-03 10:11:05Z QA run)."""
    return (
        f"2026-11-18T{clock}+00:00 hyz systemd[758]: {unit}: Consumed 2h 1min 32.613s"
        f" CPU time over {wall} wall clock time, 12G memory peak."
    )


#: The 2026-12-03 morning, re-dated onto the fixture day: QA 10:00-10:11Z, the
#: backup, a day-long sweep, the 5-minute collector and a stream restart.
_RUNS = [
    _consumed("03:36:40", "hyxlab-backup.service", "6min 31.004s"),
    _consumed("10:11:05", "hyxlab-qa.service", "11min 5.326s"),
    _consumed("21:58:00", "hyxlab-sweep.service", "15h 48min 2.110s"),
    _consumed("10:40:00", "hyxlab-stream.service", "20min 1.000s"),
    *[_consumed(f"10:{m:02d}:41", "hyxlab-collect.service", "41.512s") for m in range(4, 44, 5)],
    "-- No entries --",
]


def _longs(monkeypatch, *flushes: tuple[str, float]) -> health.StreamHold:
    lines = [_stamp(clock, streamd.long_flush_line(held, 150000)) for clock, held in flushes]
    lines.append(_stats("23:59:00", (14, 89.7, 22.6), monkeypatch))
    return health.parse_stream_hold(lines)


def test_batch_run_windows_are_the_short_runs_of_units_that_run_rarely():
    runs = health.parse_batch_run_windows(_RUNS)
    assert [(r.unit, f"{r.start:%H:%M:%S}", f"{r.end:%H:%M:%S}") for r in runs] == [
        ("hyxlab-backup.service", "03:30:08", "03:36:40"),
        ("hyxlab-qa.service", "09:59:59", "10:11:05"),
    ], "a day-long sweep, a 5-minute writer and the stream itself explain nothing"
    # The count that separates a cadence from a batch unit is a boundary, both sides.
    six = [_consumed(f"0{h}:00:10", "hyxlab-x.service", "2min") for h in range(6)]
    assert len(health.parse_batch_run_windows(six)) == 6
    seven = [*six, _consumed("06:00:10", "hyxlab-x.service", "2min")]
    assert health.parse_batch_run_windows(seven) == []
    hour = health.parse_batch_run_windows([_consumed("05:00:00", "hyxlab-y.service", "1h")])
    assert len(hour) == 1
    over = health.parse_batch_run_windows([_consumed("05:00:00", "hyxlab-y.service", "1h 1s")])
    assert over == []
    # Another project's unit is read too, and is told apart by its name.
    other = health.parse_batch_run_windows([_consumed("05:00:00", "hylshi-lake.service", "9min")])
    assert [(r.unit, r.ours) for r in other] == [("hylshi-lake.service", False)]
    assert all(r.ours for r in runs)
    # A transient unit's escaped name is one token, not a truncated one.
    odd = health.parse_batch_run_windows(
        [
            _consumed("05:00:00", "run-p12-i34.service", "9min"),
            _consumed("06:00:00", "a@b.service", "1s"),
        ]
    )
    assert [r.unit for r in odd] == ["run-p12-i34.service", "a@b.service"]
    # A transient SCOPE is a run as well (the sibling's work sessions), never ours.
    scope = health.parse_batch_run_windows(
        [_consumed("17:30:00", "hylshi-slot-b460a1393312.scope", "17min 30s")]
    )
    assert [(r.unit, r.ours, f"{r.start:%H:%M}") for r in scope] == [
        ("hylshi-slot-b460a1393312.scope", False, "17:12")
    ]
    assert health.parse_batch_run_windows([_consumed("17:30:00", "x.mount", "17min")]) == []
    # A transient unit carries an id in its name, so the cadence count is taken
    # over the FAMILY: seven session scopes (474 in one real day) or seven
    # `run-p<pid>-i<id>` units are a cadence though each name ran once.
    assert health._run_family("hylshi-slot-b460a1393312.scope") == "hylshi-slot-#.scope"
    assert health._run_family("run-p1229460-i9571261.service") == "run-p#-i#.service"
    assert health._run_family("hyxlab-qa.service") == "hyxlab-qa.service"
    slots = [
        _consumed(f"1{i}:30:00", f"hylshi-slot-{i}460a139331{i}.scope", "17min") for i in range(7)
    ]
    assert len(health.parse_batch_run_windows(slots[:6])) == 6
    assert health.parse_batch_run_windows(slots) == []
    jobs = [_consumed(f"1{i}:30:00", f"run-p12{i}-i34{i}.service", "7min") for i in range(7)]
    assert health.parse_batch_run_windows(jobs) == []
    assert len(health.parse_batch_run_windows([*jobs[:3], *slots[:3]])) == 6, "two families"


def test_long_flushes_are_placed_against_our_own_batch_runs(monkeypatch):
    """12-03 as it happened: two long flushes inside QA's eleven minutes and one
    at 10:34Z that sits inside the day-long sweep, a collector cycle and
    nothing short -- the one a pass should chase."""
    hold = _longs(monkeypatch, ("10:08:46", 22.6), ("10:10:45", 16.7), ("10:34:11", 16.0))
    assert [f"{ts:%H:%M:%S} {held}" for ts, held in hold.long_at] == [
        "10:08:46 22.6",
        "10:10:45 16.7",
        "10:34:11 16.0",
    ]
    runs = health.parse_batch_run_windows(_RUNS)
    line = health.stream_hold_line(hold, runs=runs)
    assert line.endswith(
        "LONG: 3 flush(es) held a whole 15 s period or more, longest 22.6 s at 11-18 10:08:46Z;"
        " 2 of them overlap a batch run of ours (hyxlab-qa.service 11-18 10:00Z-10:11Z x2: a"
        " measured daily cost of that run, mistakes #270); 1 overlap(s) none --"
        " chase those"
    ), line
    # Without the runs the row is what it always was; unreadable is said, never "none".
    assert health.stream_hold_line(hold).endswith("longest 22.6 s at 11-18 10:08:46Z")
    unread = health.stream_hold_line(hold, runs="unreadable")
    assert unread.endswith("; overlap with our own batch runs UNREAD (journal unreadable)")
    assert "overlap" not in health.stream_hold_line(_longs(monkeypatch), runs=runs)


def test_overlap_is_two_intervals_and_the_narrowest_run_is_the_address(monkeypatch):
    runs = health.parse_batch_run_windows(_RUNS)
    # A hold is [printed time - held, printed time]: one that ENDS as QA starts
    # touches nothing, one that ends a second in overlaps, and one that STARTS
    # as QA's cgroup is released touches nothing either.
    before = _longs(monkeypatch, ("09:59:59", 20.0))
    assert health.stream_hold_line(before, runs=runs).endswith(
        "; none of them overlaps a batch run of ours (up to 60 min)"
    )
    edge = _longs(monkeypatch, ("10:00:01", 20.0))
    assert "1 of them overlap a batch run of ours (hyxlab-qa.service 11-18 10:00Z-10:11Z:" in (
        health.stream_hold_line(edge, runs=runs)
    )
    assert health.stream_hold_line(edge, runs=runs).endswith("; none left to chase")
    after = _longs(monkeypatch, ("10:11:25", 20.0))
    assert "none of them overlaps" in health.stream_hold_line(after, runs=runs)
    # The hold reaches BACK from the printed time: a flush printed ten seconds
    # after QA's end began ten seconds before it.
    straddle = _longs(monkeypatch, ("10:11:15", 20.0))
    assert "1 of them overlap a batch run of ours (hyxlab-qa.service" in (
        health.stream_hold_line(straddle, runs=runs)
    )
    # Exactly touching is not overlapping, at either end (a run on a whole second).
    whole = health.parse_batch_run_windows([_consumed("12:10:00", "hyxlab-z.service", "10min")])
    assert f"{whole[0].start:%H:%M:%S.%f}" == "12:00:00.000000"
    for clock in ("12:00:00", "12:10:20"):
        touching = health.stream_hold_line(_longs(monkeypatch, (clock, 20.0)), runs=whole)
        assert "none of them overlaps" in touching, clock
    # Two runs contain the flush: the shorter one is named.
    nested = health.parse_batch_run_windows(
        [*_RUNS, _consumed("10:30:00", "hyxlab-divergence.service", "40min 0.500s")]
    )
    both = health.stream_hold_line(_longs(monkeypatch, ("10:08:46", 22.6)), runs=nested)
    assert "hyxlab-qa.service" in both and "hyxlab-divergence.service" not in both
    only = health.stream_hold_line(_longs(monkeypatch, ("10:20:00", 16.0)), runs=nested)
    assert "(hyxlab-divergence.service 11-18 09:50Z-10:30Z:" in only


#: The sibling's daily reconcile as the journal carries it (12-03: ended
#: 10:14:33Z after 21min 39.953s), re-dated, plus its 5-minute collector and
#: a one-second transient unit -- a cadence and a blip, neither an address.
_OTHER_RUNS = [
    _consumed("10:14:33", "hylshi-archive-reconcile.service", "21min 39.953s"),
    *[_consumed(f"{h:02d}:00:01", "hylshi-family-books.service", "133ms") for h in range(7)],
    _consumed("10:34:05", "run-p1229460-i9571261.service", "731ms"),
    _consumed("10:34:12", "hyxlab-xvwatch.service", "9.2s"),
]


def test_a_run_that_is_not_ours_is_named_beside_the_run_of_ours_it_shares_a_flush_with(
    monkeypatch,
):
    """12-03 with the journal's other half read (mistakes #275): both QA-window
    flushes also sit under the sibling's reconcile, which until 2026-12-04 the
    reader could not see -- it matched `hyxlab-` alone and the row called the
    pair's cost QA's. A flush under the reconcile ALONE is placed, not left
    to chase; a run shorter than the hold is no address, ours or not."""
    runs = health.parse_batch_run_windows([*_RUNS, *_OTHER_RUNS])
    assert [r.unit for r in runs if not r.ours] == [
        "hylshi-archive-reconcile.service",
        "run-p1229460-i9571261.service",
    ], "the 5-minute collector is a cadence in any project"
    hold = _longs(
        monkeypatch, ("09:58:00", 15.5), ("10:08:46", 22.6), ("10:10:45", 16.7), ("10:34:11", 16.0)
    )
    line = health.stream_hold_line(hold, runs=runs)
    assert line.endswith(
        "; 2 of them overlap a batch run of ours (hyxlab-qa.service 11-18 10:00Z-10:11Z x2: a"
        " measured daily cost of that run, mistakes #270); 3 of them overlap a batch run that"
        " is not a hyxlab unit (hylshi-archive-reconcile.service 11-18 09:53Z-10:15Z x3), 2 of"
        " those under a run of ours as well -- there the cost is the pair's (mistakes #275);"
        " 1 overlap(s) none -- chase those"
    ), line
    # The 10:34Z flush overlaps a 0.7 s transient unit and a 9 s unit of ours:
    # both shorter than its 16.0 s hold, so it stays the one to chase.
    just = health.parse_batch_run_windows([_consumed("10:34:12", "hyxlab-xvwatch.service", "16s")])
    assert "1 of them overlap a batch run of ours (hyxlab-xvwatch.service" in (
        health.stream_hold_line(_longs(monkeypatch, ("10:34:11", 16.0)), runs=just)
    ), "a run exactly as long as the hold is an address"
    # Only a run that is not ours: said without a clause about ours' cost.
    only = health.stream_hold_line(_longs(monkeypatch, ("09:58:00", 15.5)), runs=runs)
    assert only.endswith(
        "; none of them overlaps a batch run of ours; 1 of them overlap a batch run that is"
        " not a hyxlab unit (hylshi-archive-reconcile.service 11-18 09:53Z-10:15Z); none left"
        " to chase"
    ), only
    # Two runs that are not ours contain the flush: the shorter is the address.
    nested = health.parse_batch_run_windows(
        [*_OTHER_RUNS, _consumed("10:30:00", "hylshi-lake.service", "50min")]
    )
    both = health.stream_hold_line(_longs(monkeypatch, ("10:08:46", 22.6)), runs=nested)
    assert "hylshi-archive-reconcile.service" in both and "hylshi-lake.service" not in both


def test_the_run_reader_asks_for_every_user_units_completed_runs(monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(health, "_journal_hourly", lambda args, hours: seen.append(args) or "")
    assert health.read_batch_run_windows() == []
    (args,) = seen
    assert "-u" not in args, "a unit match would bring back only ours"
    (grep,) = [a for a in args if a.startswith("--grep=")]
    assert "hyxlab" not in grep and "Consumed" in grep
    assert "service|scope" in grep, "journalctl must return the scopes the parser reads"


#: The sweeps' own lines, copied from the journal (12-03 10:09:02Z, 11-28
#: 19:05:08Z) and re-dated onto the fixture day.
_BURSTS = [
    "2026-11-18T10:09:02+00:00 hyz python[3433422]: [poly] long flush: held 94.2s after 0.0s"
    " queued (markets 0.2, stats 1.3, prices 7.6, trades 55.5, sweep_log 0.1, close 0.4) for"
    " 2565 prices + 7101 trades",
    "2026-11-18T19:05:08+00:00 hyz python[3226]: [burst] long write burst: held hyxlab.duckdb"
    " 53.5s [by statement: other 0.1, close 53.3; cpu 0.1s main thread, 0.1s process]",
    "2026-11-18T10:20:00+00:00 hyz python[3433422]: [poly] 600/19466 | 1 prices, 2 trades",
    "-- No entries --",
]


def test_long_flushes_are_also_placed_against_the_sweeps_write_bursts(monkeypatch):
    """The second interval under the first (mistakes #270): the longest
    QA-window flush of 12-03 also overlaps the poly sweep's 94 s burst on the
    other archive. Both overlaps are printed; a flush is left to chase only
    when it overlaps neither."""
    bursts = health.parse_sweep_bursts(_BURSTS)
    assert [(b.tag, f"{b.end:%H:%M:%S}", b.held_s) for b in bursts] == [
        ("poly", "10:09:02", 94.2),
        ("burst", "19:05:08", 53.5),
    ]
    runs = health.parse_batch_run_windows(_RUNS)
    hold = _longs(monkeypatch, ("10:08:46", 22.6), ("10:10:45", 16.7), ("10:34:11", 16.0))
    line = health.stream_hold_line(hold, runs=runs, bursts=bursts)
    assert line.endswith(
        "; 2 of them overlap a batch run of ours (hyxlab-qa.service 11-18 10:00Z-10:11Z x2: a"
        " measured daily cost of that run, mistakes #270); 1 of them overlap a"
        " sweep's long write burst on the same device ([poly] 94 s ending 11-18 10:09:02Z: not"
        " sufficient alone, #270); 1 overlap(s) none -- chase those"
    ), line
    # A burst is [end - held, end]: 19:04:14.5 .. 19:05:08. Touching is not overlapping.
    # (16 s holds: the daemon prints no `long flush:` line under its 15 s floor.)
    for clock, held, inside in (
        ("19:04:14", 16.0, False),
        ("19:04:15", 16.0, True),
        ("19:05:24", 16.0, False),
        ("19:05:23", 16.0, True),
    ):
        got = health.stream_hold_line(_longs(monkeypatch, (clock, held)), runs=runs, bursts=bursts)
        assert ("[burst] 54 s ending 11-18 19:05:08Z" in got) is inside, (clock, got)
        # Outside any batch run: a burst overlap is not "none", and no overlap is.
        assert got.endswith("; none left to chase" if inside else "(up to 60 min)"), got
    # A burst that starts on a whole second, touched exactly at its start.
    whole = health.parse_sweep_bursts(
        ["2026-11-18T21:01:00+00:00 hyz python[1]: [poly] long flush: held 60.0s after 0.0s queued"]
    )
    touching = _longs(monkeypatch, ("21:00:00", 16.0))
    assert "write burst" not in health.stream_hold_line(touching, runs=runs, bursts=whole)
    inside = _longs(monkeypatch, ("21:00:01", 16.0))
    assert "[poly] 60 s ending" in health.stream_hold_line(inside, runs=runs, bursts=whole)
    # One burst under two flushes is named once; an unreadable journal is said.
    two = _longs(monkeypatch, ("19:04:40", 16.0), ("19:05:05", 16.0), ("23:00:00", 16.0))
    got = health.stream_hold_line(two, runs=runs, bursts=bursts)
    assert got.count("[burst] 54 s") == 1 and "; 2 of them overlap a sweep's long write" in got
    assert got.endswith("; 1 overlap(s) none -- chase those")
    unread = health.stream_hold_line(hold, runs=runs, bursts="unreadable")
    assert (
        "; overlap with the sweeps' write bursts UNREAD (journal unreadable); 1 overlap" in unread
    )


#: The Kalshi sweep's own line of 12-03 10:34:49Z, re-dated onto the fixture day.
_LOCK_WAIT = (
    "2026-11-18T10:34:49+00:00 hyz python[2871319]: [burst] long lock wait: queued 51.1s on"
    " writer.lock; last holder hyxlab-poly-sweep.service pid=3433422 since"
    " 2026-11-18T10:33:58.420579+00:00"
)


def test_a_hold_under_the_holders_own_print_floor_is_placed_by_the_queue_behind_it(monkeypatch):
    """12-03 10:34:11Z: a 16.0 s flush under a 51 s poly flush, which is below
    the poly sweep's 60 s floor and printed nothing. The Kalshi sweep queued
    behind it did, when it won the lock: [print - queued, print] was held."""
    bursts = health.parse_sweep_bursts([*_BURSTS, _LOCK_WAIT])
    assert [(b.tag, b.behind, f"{b.end:%H:%M:%S}", b.held_s) for b in bursts][-1] == (
        "lock wait",
        "hyxlab-poly-sweep.service",
        "10:34:49",
        51.1,
    )
    runs = health.parse_batch_run_windows(_RUNS)
    hold = _longs(monkeypatch, ("10:08:46", 22.6), ("10:10:45", 16.7), ("10:34:11", 16.0))
    line = health.stream_hold_line(hold, runs=runs, bursts=bursts)
    assert line.endswith(
        "; 2 of them overlap a sweep's long write burst on the same device ([poly] 94 s ending"
        " 11-18 10:09:02Z, [lock wait behind hyxlab-poly-sweep.service] 51 s ending 11-18"
        " 10:34:49Z: not sufficient alone, #270); none left to chase"
    ), line
    # The queue is [10:33:57.9, 10:34:49]: touching either end is not overlapping.
    for clock, inside in (
        ("10:33:57", False),
        ("10:33:58", True),
        ("10:35:04", True),
        ("10:35:05", False),
    ):
        got = health.stream_hold_line(_longs(monkeypatch, (clock, 16.0)), runs=[], bursts=bursts)
        assert ("lock wait behind" in got) is inside, (clock, got)


def test_a_holders_own_line_outranks_a_queuers_line_about_the_same_hold(monkeypatch):
    """A 94 s poly flush prints its own line AND makes the other sweep queue:
    one hold, named once, by the holder. A holder record naming no unit is
    said so rather than printed as a unit."""
    queued = (
        "2026-11-18T10:09:03+00:00 hyz python[2871319]: [burst] long lock wait: queued 80.0s on"
        " writer.lock; last holder hyxlab-poly-sweep.service pid=3433422 since x"
    )
    hold = _longs(monkeypatch, ("10:08:46", 22.6))
    both = health.parse_sweep_bursts([*_BURSTS, queued])
    got = health.stream_hold_line(hold, runs=[], bursts=both)
    assert "[poly] 94 s ending 11-18 10:09:02Z:" in got and "lock wait" not in got, got
    unnamed = health.parse_sweep_bursts(
        [queued.replace("hyxlab-poly-sweep.service pid=3433422 since x", "holder unrecorded")]
    )
    got = health.stream_hold_line(hold, runs=[], bursts=unnamed)
    assert "([lock wait behind an unrecorded holder] 80 s ending 11-18 10:09:03Z:" in got, got


def test_the_burst_reader_asks_every_unit_that_queues_on_the_writer_lock(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        health, "_journal_hourly", lambda args, hours: seen.setdefault("args", args) and ""
    )
    assert health.read_sweep_bursts() == []
    units = [seen["args"][i + 1] for i, a in enumerate(seen["args"]) if a == "-u"]
    assert set(health.SWEEP_UNITS) <= set(units) and "hyxlab-breadth.service" in units
    assert "--grep=long flush: held|long write burst: held|long lock wait: queued" in seen["args"]
