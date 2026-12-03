"""The SHADOWHOLD digest line: the shadow's hold on the stream archive and
its climb, and the stream's flush collisions by holder.

Fixture lines are the real `journalctl -o short-iso --utc` shapes of
2026-11-09: the shadow's 300 s line carries cumulative `held_n` /
`held_s_total`; streamd's `flush FAILED` line names the holder's PID.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from collector import health

NOW = datetime(2026, 11, 9, 20, 15, tzinfo=UTC)


def _hold(ts: datetime, pid: int, n: int, held_s: float) -> str:
    holds = (
        f'{{"n": {n + 10}, "db": "hyxstream.duckdb", "retained_n": 123, "held_n": {n}, '
        f'"held_unknown_n": 0, "held_s_max": 5.458, "held_s_total": {held_s:.3f}}}'
    )
    return (
        f"{ts:%Y-%m-%dT%H:%M:%S}+00:00 hyz python[{pid}]: [shadow] {{'snapshots': 1, "
        f"'events': 2, 'polls': {n}}} fills=40387 rss_anon_mb=179.8 stream_holds={holds}"
    )


def _fail(ts: datetime, pid: int) -> str:
    return (
        f"{ts:%Y-%m-%dT%H:%M:%S}+00:00 hyz python[840252]: [streamd] {ts:%H:%M:%S} flush FAILED "
        '(IOException: IO Error: Could not set lock on file "/x/hyxstream.duckdb": Conflicting '
        f"lock is held in /usr/bin/python3.14 (PID {pid}) by user devs. However, you would be "
        "able to open this database in read-only mode); 124898 rows held for retry in 2s"
    )


def _run(start: datetime, hours: float, per_poll: float, pid: int, n0: int = 0) -> list[str]:
    """A shadow run: one line per 300 s, 15 polls a line, a constant hold per poll."""
    out = []
    for i in range(int(hours * 12) + 1):
        n = n0 + 15 * i
        out.append(_hold(start + timedelta(seconds=300 * i), pid, n, n * per_poll))
    return out


def test_climb_is_recent_over_oldest_and_collisions_split_by_holder() -> None:
    old = _run(NOW - timedelta(hours=168), 6, 0.275, 700)
    recent = _run(NOW - timedelta(hours=6), 6, 0.458, 798)
    fails = [_fail(NOW - timedelta(minutes=m), 798) for m in (5, 55, 300)] + [
        _fail(NOW - timedelta(hours=3), 3586240),
        "-- No entries --",
    ]
    hold = health.parse_shadow_hold(old + recent + ["-- No entries --"], fails, NOW)
    assert hold is not None
    assert hold.recent.polls == 15 * 72 and hold.recent.per_poll_s == pytest.approx(0.458)
    assert hold.recent.duty == pytest.approx(0.458 * 15 / 300)
    assert hold.oldest is not None and hold.oldest.per_poll_s == pytest.approx(0.275)
    assert hold.climb == pytest.approx(0.458 / 0.275)
    assert hold.pids == {700, 798}
    assert (hold.collisions_shadow, hold.collisions_other) == (3, 1)
    line = health.shadow_hold_line(hold)
    assert line.startswith(
        "hold on hyxstream.duckdb: 0.458 s/poll over 1,080 polls in the last 6h (2.3% duty) | "
        "0.275 s/poll at 11-02 20:15Z, x1.67 = CLIMB (+26 ms/poll/day); "
        "archive size over the same spans unread | "
        "stream flush FAILED 24h: 4 (shadow 3, other 1)"
    )


def test_a_restart_inside_the_span_yields_no_poll_and_the_rest_still_reads() -> None:
    first = _run(NOW - timedelta(hours=6), 3, 0.4, 700, n0=20_000)
    second = _run(NOW - timedelta(hours=3), 3, 0.4, 798)  # counters fall to 0
    hold = health.parse_shadow_hold(first + second, [], NOW)
    assert hold is not None
    assert hold.recent.polls == 15 * 72  # the falling pair contributes nothing
    assert hold.recent.per_poll_s == pytest.approx(0.4)
    assert hold.oldest is None  # the whole window is one recent span
    assert "no span 6h earlier" in health.shadow_hold_line(hold)


def test_flat_hold_is_not_a_climb() -> None:
    old = _run(NOW - timedelta(hours=48), 6, 0.30, 798)
    recent = _run(NOW - timedelta(hours=6), 6, 0.33, 798, n0=100_000)
    hold = health.parse_shadow_hold(old + recent, [], NOW)
    assert hold is not None and hold.climb == pytest.approx(1.1)
    assert "x1.10 = flat" in health.shadow_hold_line(hold)


def test_empty_and_unreadable_render_as_absences_not_zero() -> None:
    assert health.parse_shadow_hold(["-- No entries --"], [], NOW) is None
    stale = _run(NOW - timedelta(hours=30), 6, 0.3, 798)
    assert health.parse_shadow_hold(stale, [], NOW) is None  # nothing in the recent 6h
    assert "no pair of stream_holds lines" in health.shadow_hold_line(None)
    assert health.shadow_hold_line("unreadable") == "168h: journal unreadable"


def test_rendered_line_moves_with_every_field() -> None:
    """#95: a field read into the block and dropped at the renderer is unrecoverable."""
    base = health.ShadowHold(
        health.HoldReading(NOW - timedelta(hours=6), NOW, 1000, 400.0),
        health.HoldReading(NOW - timedelta(hours=168), NOW - timedelta(hours=162), 1000, 300.0),
        frozenset({798}),
        10,
        2,
    )
    line = health.shadow_hold_line(base)
    from dataclasses import replace

    variants = [
        replace(base, recent=replace(base.recent, polls=1100)),
        replace(base, recent=replace(base.recent, held_s=450.0)),
        replace(base, recent=replace(base.recent, start=NOW - timedelta(hours=5))),
        replace(base, oldest=replace(base.oldest, held_s=200.0)),
        replace(base, oldest=replace(base.oldest, start=NOW - timedelta(hours=160))),
        replace(base, collisions_shadow=11),
        replace(base, collisions_other=3),
        replace(base, recent=replace(base.recent, worst_s=90.0, worst_polls=5, worst_at=NOW)),
    ]
    ev = replace(base, recent=replace(base.recent, worst_s=90.0, worst_polls=5, worst_at=NOW))
    ev_line = health.shadow_hold_line(ev)
    for v in (
        replace(ev, recent=replace(ev.recent, worst_s=95.0)),
        replace(ev, recent=replace(ev.recent, worst_polls=50)),
        replace(ev, recent=replace(ev.recent, worst_at=NOW - timedelta(hours=1))),
        replace(ev, oldest=replace(ev.oldest, worst_s=90.0, worst_polls=5, worst_at=NOW)),
    ):
        assert health.shadow_hold_line(v) != ev_line
    for v in variants:
        assert health.shadow_hold_line(v) != line


def test_one_long_hold_is_named_and_does_not_read_as_a_climb() -> None:
    """Mistakes #198's reading: `0.752 s/poll, x1.57 = CLIMB` at 11-15 02:15Z
    was one 64.6 s hold under the host's OOM inside a flat 0.56 s span."""
    old = _run(NOW - timedelta(hours=48), 6, 0.48, 798)
    recent = []
    for i in range(73):  # one line per 300 s, 5 polls a line (the 60 s poll)
        n = 100_000 + 5 * i
        held = 48_000.0 + 5 * i * 0.56 + (64.0 if i >= 20 else 0.0)
        recent.append(_hold(NOW - timedelta(hours=6) + timedelta(seconds=300 * i), 798, n, held))
    hold = health.parse_shadow_hold(old + recent, [], NOW)
    assert hold is not None and hold.recent.event
    assert hold.recent.per_poll_s == pytest.approx((360 * 0.56 + 64.0) / 360)  # 0.738
    assert hold.recent.steady_per_poll_s == pytest.approx(0.56)
    assert hold.recent.worst_at == NOW - timedelta(hours=6) + timedelta(seconds=300 * 20)
    assert hold.climb == pytest.approx(0.56 / 0.48)
    line = health.shadow_hold_line(hold)
    assert "0.738 s/poll over 360 polls" in line
    assert (
        "; one line carried 66.8 s of the 265.6 s (11-09 15:55Z), 0.560 s/poll without it" in line
    )
    assert "x1.17 = flat" in line


def test_a_uniform_span_names_no_event() -> None:
    hold = health.parse_shadow_hold(_run(NOW - timedelta(hours=6), 6, 0.458, 798), [], NOW)
    assert hold is not None and not hold.recent.event
    assert hold.recent.steady_per_poll_s == hold.recent.per_poll_s
    assert "one line carried" not in health.shadow_hold_line(hold)


# --- the climb against the archive's own growth (2026-11-16) -----------------

GB = 10**9


def _base(archive: health.ArchiveGrowth | None, recent_held: float = 400.0) -> health.ShadowHold:
    return health.ShadowHold(
        health.HoldReading(NOW - timedelta(hours=6), NOW, 1000, recent_held),
        health.HoldReading(NOW - timedelta(hours=168), NOW - timedelta(hours=162), 1000, 300.0),
        frozenset({798}),
        10,
        2,
        archive,
    )


def test_archive_size_is_interpolated_and_extrapolated_only_within_reach() -> None:
    t0 = NOW - timedelta(days=6)
    pts = [(t0 + timedelta(days=1), 110 * GB), (t0, 100 * GB), (NOW, 160 * GB)]
    assert health.archive_size_at(pts, t0 + timedelta(hours=12)) == pytest.approx(105 * GB)
    assert health.archive_size_at(pts, t0) == pytest.approx(100 * GB)
    assert health.archive_size_at(pts, NOW) == pytest.approx(160 * GB)
    # before the oldest slot: along the first two points, 10 GB/day
    assert health.archive_size_at(pts, t0 - timedelta(hours=12)) == pytest.approx(95 * GB)
    assert health.archive_size_at(pts, t0 - timedelta(hours=25)) is None
    assert health.archive_size_at(pts, NOW + timedelta(hours=25)) is None
    assert health.archive_size_at(pts[:1], t0) is None
    assert health.archive_size_at([], t0) is None


def test_growth_is_priced_at_each_span_midpoint() -> None:
    hold = _base(None)
    t0 = NOW - timedelta(hours=168)
    pts = [(t0, 100 * GB), (NOW, 268 * GB)]  # 1 GB/h
    g = health.archive_growth(pts, hold.oldest, hold.recent)
    assert g is not None
    assert g.then_b == pytest.approx(103 * GB)
    assert g.now_b == pytest.approx(265 * GB)
    assert health.archive_growth(pts, None, hold.recent) is None
    assert health.archive_growth(pts[:1], hold.oldest, hold.recent) is None


def test_a_climb_the_file_matches_tracks_the_archive_and_one_it_does_not_is_beyond() -> None:
    # hold x1.33 on both; the file x1.30 in one and flat in the other
    tracks = health.shadow_hold_line(_base(health.ArchiveGrowth(270 * GB, 351 * GB)))
    assert "x1.33 = CLIMB" in tracks
    assert "; tracks the archive: file 270 -> 351 GB x1.30, hold per GB x1.03 |" in tracks
    assert "BEYOND" not in tracks
    beyond = health.shadow_hold_line(_base(health.ArchiveGrowth(270 * GB, 272 * GB)))
    assert "; BEYOND THE ARCHIVE: file 270 -> 272 GB x1.01, hold per GB x1.32 |" in beyond
    # the boundary is the constant, not a literal
    edge = 4.0 / 3.0 / health.SHADOWHOLD_BEYOND_RATIO
    assert "BEYOND" in health.shadow_hold_line(
        _base(health.ArchiveGrowth(270 * GB, 270 * GB * edge * 0.999))
    )
    assert "tracks" in health.shadow_hold_line(
        _base(health.ArchiveGrowth(270 * GB, 270 * GB * edge * 1.001))
    )


def test_an_unread_size_says_so_and_a_flat_hold_is_never_beyond() -> None:
    assert "; archive size over the same spans unread |" in health.shadow_hold_line(_base(None))
    # hold flat while the file SHRANK (a retention): per GB is up, but nothing climbed
    flat = health.shadow_hold_line(_base(health.ArchiveGrowth(400 * GB, 200 * GB), 300.0))
    assert "= flat" in flat and "BEYOND" not in flat and "tracks" not in flat
    assert "; archive: file 400 -> 200 GB x0.50, hold per GB x2.00 |" in flat


def test_archive_fields_reach_the_rendered_line() -> None:
    from dataclasses import replace

    base = _base(health.ArchiveGrowth(270 * GB, 351 * GB))
    line = health.shadow_hold_line(base)
    for v in (
        replace(base, archive=health.ArchiveGrowth(280 * GB, 351 * GB)),
        replace(base, archive=health.ArchiveGrowth(270 * GB, 361 * GB)),
        replace(base, archive=None),
    ):
        assert health.shadow_hold_line(v) != line


def test_sizes_are_stat_of_the_live_file_now_and_each_slot_at_its_mtime(tmp_path) -> None:
    import os

    live = tmp_path / "hyxstream.duckdb"
    live.write_bytes(b"x" * 500)
    slots = tmp_path / "slots"
    slots.mkdir()
    for day, size, age_d in (("Mon", 400, 1), ("Sun", 300, 2)):
        p = slots / f"hyxstream.{day}.duckdb"
        p.write_bytes(b"x" * size)
        ts = (NOW - timedelta(days=age_d)).timestamp()
        os.utime(p, (ts, ts))
    (slots / "hyxlab.Mon.duckdb").write_bytes(b"x" * 999)  # another archive's slot
    (slots / "hyxstream.Mon.duckdb.tmp").mkdir()  # a spill directory, not a slot
    pts = sorted(health.read_archive_sizes(NOW, live, slots))
    assert pts == [
        (NOW - timedelta(days=2), 300),
        (NOW - timedelta(days=1), 400),
        (NOW, 500),
    ]
    # a missing live file leaves the slots; a missing directory leaves nothing
    assert len(health.read_archive_sizes(NOW, tmp_path / "absent.duckdb", slots)) == 0
    assert health.read_archive_sizes(NOW, live, tmp_path / "nowhere") == [(NOW, 500)]


def test_the_slot_directory_falls_back_to_the_backup_units_own_setting(monkeypatch) -> None:
    """The digest is run by hand and by the autoloop, neither with the
    variable set; the unit file is the one place the directory is written."""
    import re

    text = (health.REPO / health.SHADOWHOLD_BACKUP_UNIT).read_text()
    assert re.search(r"^Environment=HYXLAB_BACKUP_DIR=\S+", text, re.M)
    monkeypatch.delenv("HYXLAB_BACKUP_DIR", raising=False)
    seen: list[str] = []
    real_glob = health.Path.glob

    def glob(self, pattern):
        seen.append(str(self))
        return real_glob(self, pattern)

    monkeypatch.setattr(health.Path, "glob", glob)
    health.read_archive_sizes(NOW, "data/absent-for-test.duckdb")
    want = re.search(r"^Environment=HYXLAB_BACKUP_DIR=(\S+)", text, re.M).group(1)
    assert seen == [want]


# --- the backup's journal lines as the second source for the file's size ----
#
# Real lines of 2026-11-26..12-03 (both shapes: the block-scan clause dates
# from 12-01), and the slots that were on disk on 12-03: Mon..Thu only.

BACKUP_LINES = [
    "2026-11-25T03:30:07+00:00 hyz python[2484467]: [backup] data/hyxstream.duckdb -> "
    "/home/devs/hyx-backups/hyxstream.Wed.duckdb (444662 MB, hold 1.9s, total 4.2s, "
    "same-device rename)",
    "2026-11-26T03:30:06+00:00 hyz python[868063]: [backup] data/hyxstream.duckdb -> "
    "/home/devs/hyx-backups/hyxstream.Thu.duckdb (457244 MB, hold 1.5s, total 4.1s, "
    "same-device rename)",
    "2026-11-27T03:30:08+00:00 hyz python[1108774]: [backup] data/hyxstream.duckdb -> "
    "/home/devs/hyx-backups/hyxstream.Fri.duckdb (466829 MB, hold 1.6s, total 6.0s, "
    "same-device rename)",
    "2026-12-03T03:30:32+00:00 hyz python[2599342]: [backup] data/hyxlab.duckdb -> "
    "/home/devs/hyx-backups/hyxlab.Thu.duckdb (43891 MB, hold 0.4s, total 31.4s, "
    "same-device rename; every block checksum verified in 30.8s)",
    "2026-12-03T03:37:02+00:00 hyz python[2599342]: [backup] attach_wait: on hyxstream.duckdb "
    "1 attaches, 0 contended, worst attach 0.1s of 0.1s elapsed",
    "2026-12-03T03:37:02+00:00 hyz python[2599342]: [backup] data/hyxstream.duckdb -> "
    "/home/devs/hyx-backups/hyxstream.Thu.duckdb (520487 MB, hold 2.7s, total 390.2s, "
    "same-device rename; every block checksum verified in 387.5s)",
    "2026-12-03T03:37:02+00:00 hyz python[2599342]: [backup] data/hyxstream.duckdb: NOT "
    "PUBLISHED -- 3 block(s) of the staged copy fail their checksum",
    "-- No entries --",
]
D3 = datetime(2026, 12, 3, 20, 15, tzinfo=UTC)
SLOTS_1203 = [
    (datetime(2026, 11, 30, 3, 30, 3, tzinfo=UTC), 498_915_880_960),
    (datetime(2026, 12, 1, 3, 30, 36, tzinfo=UTC), 503_042_813_952),
    (datetime(2026, 12, 2, 3, 30, 37, tzinfo=UTC), 509_230_198_784),
    (datetime(2026, 12, 3, 3, 30, 34, tzinfo=UTC), 520_487_448_576),
    (D3, 527_900_000_000),
]


def _spans_1203() -> tuple[health.HoldReading, health.HoldReading]:
    oldest = health.HoldReading(D3 - timedelta(hours=168), D3 - timedelta(hours=162), 345, 285.0)
    recent = health.HoldReading(D3 - timedelta(hours=6), D3, 345, 343.0)
    return oldest, recent


def test_backup_lines_give_the_named_archives_size_at_the_copys_instant() -> None:
    pts = health.parse_backup_sizes(BACKUP_LINES)
    assert pts == [
        (datetime(2026, 11, 25, 3, 30, 2, 800000, tzinfo=UTC), 444_662 * 10**6),
        (datetime(2026, 11, 26, 3, 30, 1, 900000, tzinfo=UTC), 457_244 * 10**6),
        (datetime(2026, 11, 27, 3, 30, 2, tzinfo=UTC), 466_829 * 10**6),
        # printed 03:37:02Z after a 390.2 s run: the copy is 03:30:31.8Z
        (datetime(2026, 12, 3, 3, 30, 31, 800000, tzinfo=UTC), 520_487 * 10**6),
    ]
    # another archive is asked for by name, as a path or bare
    assert health.parse_backup_sizes(BACKUP_LINES, "data/hyxlab.duckdb") == [
        (datetime(2026, 12, 3, 3, 30, 0, 600000, tzinfo=UTC), 43_891 * 10**6)
    ]
    assert health.parse_backup_sizes("\n".join(BACKUP_LINES), "hyxshadow.duckdb") == []


def test_a_journal_point_beside_a_slot_on_disk_is_dropped_and_the_rest_are_kept() -> None:
    journal = health.parse_backup_sizes(BACKUP_LINES)
    merged = health.merge_size_points(SLOTS_1203, journal)
    assert merged[: len(SLOTS_1203)] == SLOTS_1203
    assert [at.day for at, _ in merged[len(SLOTS_1203) :]] == [25, 26, 27]
    # the window is the constant: a point just past it is a different copy
    slot = [(D3, 100)]
    near = D3 - timedelta(hours=health.SHADOWHOLD_SAME_COPY_H, seconds=-1)
    far = D3 - timedelta(hours=health.SHADOWHOLD_SAME_COPY_H, seconds=1)
    assert health.merge_size_points(slot, [(near, 1), (far, 2)]) == [*slot, (far, 2)]


def test_four_slots_cannot_size_the_windows_start_and_the_journal_lines_can() -> None:
    oldest, recent = _spans_1203()
    assert health.archive_growth(SLOTS_1203, oldest, recent) is None  # 12-03's `unread`
    calls: list[int] = []

    def journal() -> list[tuple[datetime, int]]:
        calls.append(1)
        return health.parse_backup_sizes(BACKUP_LINES)

    g = health.sized_growth(SLOTS_1203, oldest, recent, journal)
    assert g is not None and g.journal and calls == [1]
    # 11-26 23:15Z sits between the 11-26 and 11-27 lines: 457.2 + 9.6 * 19.75 / 24
    assert g.then_b / GB == pytest.approx(465.13, abs=0.01)
    assert g.ratio == pytest.approx(1.13, abs=0.01)
    line = health.shadow_hold_line(health.ShadowHold(recent, oldest, frozenset({1}), 0, 0, g))
    assert "x1.20 = flat" in line
    assert (
        "; archive: file 465 -> 527 GB x1.13, hold per GB x1.06 (sized from the backup's "
        "journal lines: the slots on disk do not reach both spans) |"
    ) in line


def test_slots_that_reach_both_spans_never_open_the_journal() -> None:
    oldest, recent = _spans_1203()
    full = [(D3 - timedelta(days=7, hours=17), 455 * GB), *SLOTS_1203]

    def journal() -> list[tuple[datetime, int]]:
        raise AssertionError("the journal was read with the slots in reach")

    g = health.sized_growth(full, oldest, recent, journal)
    assert g is not None and not g.journal
    line = health.shadow_hold_line(health.ShadowHold(recent, oldest, frozenset({1}), 0, 0, g))
    assert "journal lines" not in line
    # no older span to compare: nothing to size, and nothing read for it
    assert health.sized_growth(SLOTS_1203, None, recent, journal) is None


def test_a_journal_that_does_not_reach_either_stays_unread() -> None:
    oldest, recent = _spans_1203()
    assert health.sized_growth(SLOTS_1203, oldest, recent, lambda: []) is None
    late = health.parse_backup_sizes(BACKUP_LINES[5:])  # only the night a slot already covers
    assert health.sized_growth(SLOTS_1203, oldest, recent, lambda: late) is None


def test_the_digest_reads_the_backup_units_journal_past_the_window(monkeypatch) -> None:
    """End to end through `read_shadow_hold`: the third journal read is the
    backup unit's, reaches the night before the window's first span, and an
    unreadable one leaves the size unread rather than failing the row."""
    shadow = _run(D3 - timedelta(hours=168), 6, 0.80, 700) + _run(
        D3 - timedelta(hours=6), 6, 1.00, 798
    )
    seen: list[tuple[str, int]] = []
    backup_text: list[str | None] = ["\n".join(BACKUP_LINES)]

    def fake(args: list[str], hours: int) -> str | None:
        seen.append((args[1], hours))
        if args[1] == health.SHADOWHOLD_UNIT:
            return "\n".join(shadow)
        if args[1] == health.SHADOWHOLD_BACKUP_JOURNAL_UNIT:
            return backup_text[0]
        return ""

    monkeypatch.setattr(health, "_journal_hourly", fake)
    monkeypatch.setattr(health, "read_archive_sizes", lambda now: SLOTS_1203)
    hold = health.read_shadow_hold(D3)
    assert isinstance(hold, health.ShadowHold)
    assert hold.archive is not None and hold.archive.journal
    assert seen[-1] == (
        health.SHADOWHOLD_BACKUP_JOURNAL_UNIT,
        health.SHADOWHOLD_WINDOW_H + health.SHADOWHOLD_BACKUP_JOURNAL_PAD_H,
    )
    assert "x1.25 = CLIMB" in health.shadow_hold_line(hold)
    assert "; tracks the archive: file 465 -> 527 GB x1.13" in health.shadow_hold_line(hold)
    backup_text[0] = None
    hold = health.read_shadow_hold(D3)
    assert isinstance(hold, health.ShadowHold) and hold.archive is None
    assert "archive size over the same spans unread" in health.shadow_hold_line(hold)


def test_the_backup_still_prints_the_line_the_digest_parses() -> None:
    """The fixture is a copy of the journal; this pins the producer's format
    string to the parser, so a reworded backup line fails here and not as a
    silent `unread`."""
    import re

    src = (health.REPO / "collector" / "backup.py").read_text()
    fmt = re.search(r'f"\[backup\] \{db\} -> \{res\.path\} \(\{mb:\.0f\} MB,"\s+f"([^"]+)"', src)
    assert fmt is not None, "collector.backup no longer prints `[backup] <db> -> <slot> (N MB,`"
    rendered = "[backup] data/hyxstream.duckdb -> /b/hyxstream.Thu.duckdb (520487 MB," + (
        fmt.group(1).replace("{res.hold_s:.1f}", "2.7").replace("{res.total_s:.1f}", "390.2")
    ).replace("{leg}", "same-device rename")
    line = f"2026-12-03T03:37:02+00:00 hyz python[1]: {rendered}"
    assert health.parse_backup_sizes([line]) == [
        (datetime(2026, 12, 3, 3, 30, 31, 800000, tzinfo=UTC), 520_487 * 10**6)
    ]
