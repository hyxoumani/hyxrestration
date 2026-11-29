"""Daily QA checks against synthetic archives: healthy DBs pass, each
seeded defect trips its check."""

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

import collector.qa as qa
from collector.venues.kalshi_ws import parse_message
from hyxlab.store import Store
from hyxlab.streamstore import StreamStore

#: Stamped per TEST by `_fresh_now`, never at import. The module is imported at
#: collection, so an import-time stamp ages by however long the suite takes to
#: reach this file: on 2026-11-15 a suite running ~3x slow under host I/O
#: pressure got here 943 s late and every "fresh" fixture read as stale against
#: QA's own clock -- 15 failures that reddened the promote gate with nothing
#: wrong (tests/test_clock_stamp_discipline.py forbids the shape).
NOW: datetime


@pytest.fixture(autouse=True)
def _fresh_now():
    global NOW
    NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Every test gets its own section-completion record. Without this the
    suite would read and WRITE the deployment's real reports/qa/sections.json,
    which decides whether production QA alarms."""
    monkeypatch.setattr(qa, "STATE", tmp_path / "sections.json")
    qa._skipped.clear()
    qa._passes = 0
    yield
    qa._skipped.clear()


def _fresh_stream(path):
    store = StreamStore(path)
    frame = {
        "type": "trade",
        "sid": 1,
        "seq": 1,
        "msg": {
            "market_ticker": "M1",
            "yes_price_dollars": "0.4000",
            "count_fp": "5.00",
            "taker_side": "yes",
            "ts": int(NOW.timestamp()),
            "ts_ms": int(NOW.timestamp() * 1000),
        },
    }
    store.append_trades(parse_message(frame, NOW)[1])
    store.flush()
    return store


def _run(checks, tmp_path, stream=None, archive=None):
    qa._failures.clear()
    if stream is not None:
        qa.qa_stream(26.0, path=str(stream))
    if archive is not None:
        qa.qa_archive(26.0, path=str(archive))
    failed = set(qa._failures)
    qa._failures.clear()
    return failed


def test_healthy_stream_passes(tmp_path):
    _fresh_stream(tmp_path / "s.duckdb")
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert failed == set()


def test_stale_stream_trips_freshness(tmp_path):
    store = StreamStore(tmp_path / "s.duckdb")
    old = NOW - timedelta(hours=2)
    frame = {
        "type": "trade",
        "sid": 1,
        "seq": 1,
        "msg": {
            "market_ticker": "M1",
            "yes_price_dollars": "0.4000",
            "count_fp": "5.00",
            "ts_ms": int(old.timestamp() * 1000),
        },
    }
    store.append_trades(parse_message(frame, old)[1])
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "stream fresh (trades < 5 min old)" in failed


def test_seq_hole_without_gap_row_trips(tmp_path):
    store = StreamStore(tmp_path / "s.duckdb")
    for seq in (1, 2, 9):  # hole 3..8, no gap row
        frame = {
            "type": "orderbook_delta",
            "sid": 7,
            "seq": seq,
            "msg": {
                "market_ticker": "M1",
                "price_dollars": "0.4000",
                "delta_fp": "1.00",
                "side": "yes",
                "ts_ms": int(NOW.timestamp() * 1000),
            },
        }
        store.append_events(parse_message(frame, NOW)[0])
    # keep trades fresh so only the seq check should fire
    _fresh_stream(tmp_path / "unused.duckdb")
    frame_t = {
        "type": "trade",
        "sid": 1,
        "seq": 1,
        "msg": {
            "market_ticker": "M1",
            "yes_price_dollars": "0.4000",
            "count_fp": "5.00",
            "ts_ms": int(NOW.timestamp() * 1000),
        },
    }
    store.append_trades(parse_message(frame_t, NOW)[1])
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" in failed
    # same hole WITH a gap row is acceptable
    store.append_gap("kalshi", "books", NOW, NOW, "seq_gap")
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" not in failed


def _book_frame(kind, seq, price, qty, sid=1):
    if kind == "snap":
        return {
            "type": "orderbook_snapshot",
            "sid": sid,
            "seq": seq,
            "msg": {"market_ticker": "M1", "yes_dollars_fp": [[price, qty]]},
        }
    return {
        "type": "orderbook_delta",
        "sid": sid,
        "seq": seq,
        "msg": {"market_ticker": "M1", "price_dollars": price, "delta_fp": qty, "side": "yes"},
    }


def _stream_with_books(path, frames_at):
    """frames_at: list of (frame, recv_ts). Adds a fresh trade so only
    book checks can fire."""
    store = StreamStore(path)
    for frame, ts in frames_at:
        store.append_events(parse_message(frame, ts)[0])
    frame_t = {
        "type": "trade",
        "sid": 9,
        "seq": 1,
        "msg": {
            "market_ticker": "M1",
            "yes_price_dollars": "0.4000",
            "count_fp": "5.00",
            "ts_ms": int(NOW.timestamp() * 1000),
        },
    }
    store.append_trades(parse_message(frame_t, NOW)[1])
    store.flush()
    return store


def _void_frame(typ, seq, sid=1):
    return {"type": typ, "sid": sid, "seq": seq, "msg": {"market_ticker": "M1"}}


def test_unknown_frame_type_is_invisible_to_the_seq_check_but_trips_void_check(tmp_path):
    """THE load-bearing one. A Kalshi frame type this parser does not
    recognise archives no book level. Since void rows were introduced it
    also CLOSES the seq hole it used to leave — so the seq check, which
    caught exactly this before, now reads green. Assert both halves: the
    seq check must be silent (proving it is blind, not merely redundant)
    and the void check must fire naming the type."""
    frames = [
        (_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30)),
        (_void_frame("orderbook_snapshot_v2", 2), NOW - timedelta(minutes=29)),
        (_book_frame("delta", 3, "0.41", "1.00"), NOW - timedelta(minutes=28)),
    ]
    _stream_with_books(tmp_path / "s.duckdb", frames)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" not in failed
    assert "void frames are known types" in failed


def test_empty_snapshot_void_is_benign(tmp_path):
    """Discrimination control: the void producer that actually occurs in
    production (a snapshot whose ladders are empty — a market with no
    resting book) must NOT trip the check, or it is merely always-red."""
    empty_snap = {
        "type": "orderbook_snapshot",
        "sid": 1,
        "seq": 2,
        "msg": {"market_ticker": "M1", "yes_dollars_fp": []},
    }
    frames = [
        (_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30)),
        (empty_snap, NOW - timedelta(minutes=29)),
        (_book_frame("delta", 3, "0.41", "1.00"), NOW - timedelta(minutes=28)),
    ]
    _stream_with_books(tmp_path / "s.duckdb", frames)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" not in failed


def test_legacy_void_row_without_frame_type_cannot_trip_the_check(tmp_path):
    """Void rows written between 2026-07-30 08:26 and the frame-type commit
    carry '' in `side`. They are unattributable, not unknown — counting them
    as unknown would red the check for a day on rows that predate the
    field."""
    store = _stream_with_books(
        tmp_path / "s.duckdb",
        [(_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30))],
    )
    ev = parse_message(_void_frame("something_new", 2), NOW - timedelta(minutes=29))[0]
    ev[0].side = ""  # legacy shape
    store.append_events(ev)
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" not in failed


def test_poly_price_change_void_trips_the_check(tmp_path):
    """The widening that #82 needed. Until 2026-09-24 this query was scoped
    `venue = 'kalshi'`, so a polymarket delta frame that archived no level
    -- the exact 78-day fault -- could not be read even once poly wrote void
    rows. `price_change` is NOT in polymarket's benign set for that reason:
    a delta carrying nothing is a parse failure until proven otherwise."""
    from collector.venues.polymarket_ws import parse_message as poly_parse

    store = _stream_with_books(
        tmp_path / "s.duckdb",
        [(_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30))],
    )
    # a delta frame whose list key the parser does not understand
    store.append_events(
        poly_parse(
            {"event_type": "price_change", "market": "0xabc", "changes": [{"price": "0.4"}]},
            NOW - timedelta(minutes=29),
        )[0]
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" in failed


def test_poly_empty_book_void_is_benign(tmp_path):
    """Discrimination control for the venue-scoped benign set: an empty poly
    ladder is a real state (no resting orders) and must not red the check,
    or the widening above is merely always-red for polymarket."""
    from collector.venues.polymarket_ws import parse_message as poly_parse

    store = _stream_with_books(
        tmp_path / "s.duckdb",
        [(_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30))],
    )
    store.append_events(
        poly_parse(
            {"event_type": "book", "asset_id": "tok1", "bids": [], "asks": []},
            NOW - timedelta(minutes=29),
        )[0]
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" not in failed


def test_void_row_records_the_frame_type(tmp_path):
    """Field-level: the type must reach `side`, else the check above can
    only ever see ''."""
    events = parse_message(_void_frame("orderbook_snapshot_v2", 7), NOW)[0]
    assert [(e.kind, e.side, e.seq) for e in events] == [("void", "orderbook_snapshot_v2", 7)]


# --- polymarket delta replay ------------------------------------------------
#
# The void check catches a frame this parser stopped UNDERSTANDING. Nothing
# caught a frame it understands WRONGLY -- and mistakes #82's third claim was
# exactly that choice, absolute-replace vs signed-add, both of which archive
# plausible rows and pass every other check. See qa.POLY_REPLAY_MIN_AGREE.


def _poly_book(asset, bids, asks):
    return {
        "event_type": "book",
        "asset_id": asset,
        "bids": [{"price": str(p), "size": str(q)} for p, q in bids],
        "asks": [{"price": str(p), "size": str(q)} for p, q in asks],
    }


def _poly_delta(asset, changes):
    """changes: (side, price, size) with size in the WIRE's meaning."""
    return {
        "event_type": "price_change",
        "market": "0xcond",
        "price_changes": [
            {"asset_id": asset, "side": side, "price": str(p), "size": str(q)}
            for side, p, q in changes
        ],
    }


def _poly_stream(path, frames_at, gaps=()):
    from collector.venues.polymarket_ws import parse_message as poly_parse

    store = _stream_with_books(
        path, [(_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=50))]
    )
    for frame, ts in frames_at:
        store.append_events(poly_parse(frame, ts)[0])
    for venue, channel, a, b in gaps:
        store.append_gap(venue, channel, a, b, "test")
    store.flush()
    return store


def test_poly_delta_replay_matches_next_snapshot(tmp_path):
    """Control. Absolute-replace: the deltas restate level sizes and the
    closing snapshot agrees, so the check must be silent -- otherwise it is
    merely always-red and proves nothing below."""
    t = [NOW - timedelta(minutes=m) for m in (40, 39, 38, 30)]
    _poly_stream(
        tmp_path / "s.duckdb",
        [
            (_poly_book("tok1", [(0.40, 10)], [(0.60, 20)]), t[0]),
            (_poly_delta("tok1", [("BUY", 0.40, 7)]), t[1]),
            (_poly_delta("tok1", [("SELL", 0.60, 0)]), t[2]),
            (_poly_book("tok1", [(0.40, 7)], []), t[3]),
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "poly deltas replay to the next snapshot" not in failed


def test_signed_add_parse_is_invisible_to_void_but_trips_the_replay_check(tmp_path):
    """THE load-bearing one. Read `size` as a signed CHANGE instead of the
    absolute size -- the reading mistakes #82 had to discriminate against --
    and every row still archives: a level, a side, a price, a plausible
    quantity. The void check cannot see it (nothing was unparsed) and the seq
    check cannot see it (polymarket has no seq). Only the venue's own next
    snapshot can, and it must."""
    t = [NOW - timedelta(minutes=m) for m in (40, 39, 30)]
    _poly_stream(
        tmp_path / "s.duckdb",
        [
            (_poly_book("tok1", [(0.40, 10)], [(0.60, 20)]), t[0]),
            # signed-add would archive 10 + 7 = 17 here; the wire means 7
            (_poly_delta("tok1", [("BUY", 0.40, 17)]), t[1]),
            (_poly_book("tok1", [(0.40, 7)], [(0.60, 20)]), t[2]),
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" not in failed
    assert "book seq contiguous or gap-marked" not in failed
    assert "poly deltas replay to the next snapshot" in failed


def test_poly_replay_skips_gap_spanning_intervals(tmp_path):
    """Discrimination control. Across a reconnect the deltas that would close
    the book were never received, so the interval mismatches by construction.
    Counting it would red the check on every reconnect -- 21 in four days --
    which is the alarm fatigue that makes a check unread."""
    t = [NOW - timedelta(minutes=m) for m in (40, 39, 30)]
    _poly_stream(
        tmp_path / "s.duckdb",
        [
            (_poly_book("tok1", [(0.40, 10)], []), t[0]),
            (_poly_delta("tok1", [("BUY", 0.40, 9)]), t[1]),
            (_poly_book("tok1", [(0.40, 3)], []), t[2]),
        ],
        gaps=[("polymarket", "market", t[1], t[1] + timedelta(seconds=5))],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "poly deltas replay to the next snapshot" not in failed


def test_poly_replay_ignores_delta_free_intervals(tmp_path):
    """Vacuity guard, sized so it KILLS the mutant. A snapshot pair with no
    delta between them asserts only that a snapshot equals itself. Counting
    those levels does not merely pad the ratio -- it drowns the evidence: 200
    idle levels beside one wrong delta interval read 0.995, over the floor,
    so a dead or misparsed delta feed holds the check green exactly the way
    78 days of #82 did. The only interval carrying a delta must decide."""
    t = [NOW - timedelta(minutes=m) for m in (40, 39, 38, 30)]
    idle = [(0.01 * i, 10) for i in range(1, 101)]
    _poly_stream(
        tmp_path / "s.duckdb",
        [
            (_poly_book("tok1", idle, idle), t[0]),
            (_poly_book("tok1", idle, idle), t[1]),
            (_poly_book("tok2", [(0.50, 10)], []), t[1]),
            (_poly_delta("tok2", [("BUY", 0.50, 4)]), t[2]),
            (_poly_book("tok2", [(0.50, 9)], []), t[3]),
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "poly deltas replay to the next snapshot" in failed


def test_poly_deltas_with_no_replayable_interval_is_not_a_pass(tmp_path):
    """A stream that stopped re-seeding has no oracle at all. Reporting that
    green is the vacuous pass the check exists to refuse."""
    t = [NOW - timedelta(minutes=m) for m in (40, 39)]
    _poly_stream(
        tmp_path / "s.duckdb",
        [
            (_poly_book("tok1", [(0.40, 10)], []), t[0]),
            (_poly_delta("tok1", [("BUY", 0.40, 7)]), t[1]),
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "poly deltas replay to the next snapshot" in failed


def test_reconnect_seq_restart_is_not_a_hole(tmp_path):
    """seq is connection-scoped and restarts at 1 on reconnect, while Kalshi
    reuses sid=1 for each new connection. Grouping by sid alone welds the
    runs into one min..max range: a window-truncated run at seq 50..52
    followed by a fresh run at 1..3 reads as 47 phantom holes. Both runs are
    internally contiguous, so the check must stay silent."""
    frames = [
        (_book_frame("delta", s, "0.40", "1.00"), NOW - timedelta(minutes=m))
        for s, m in ((50, 40), (51, 39), (52, 38), (1, 20), (2, 19), (3, 18))
    ]
    _stream_with_books(tmp_path / "s.duckdb", frames)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" not in failed


def test_hole_not_excused_by_non_overlapping_gap_row(tmp_path):
    """A gap row excuses only the run it overlaps. The old check passed on
    ANY gap row in the window, which made it vacuous in production (392 gap
    rows in a 26h window would excuse every hole in it)."""
    frames = [
        (_book_frame("delta", s, "0.40", "1.00"), NOW - timedelta(minutes=m))
        for s, m in ((1, 20), (2, 19), (9, 18))
    ]
    store = _stream_with_books(tmp_path / "s.duckdb", frames)
    stale = NOW - timedelta(hours=10)
    store.append_gap("kalshi", "books", stale, stale, "unrelated")
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" in failed


def test_hole_excused_by_overlapping_gap_row(tmp_path):
    """The mirror of the above: the tier must not kill everything — a gap
    row spanning the run's own interval still excuses its hole."""
    frames = [
        (_book_frame("delta", s, "0.40", "1.00"), NOW - timedelta(minutes=m))
        for s, m in ((1, 20), (2, 19), (9, 18))
    ]
    store = _stream_with_books(tmp_path / "s.duckdb", frames)
    store.append_gap(
        "kalshi", "books", NOW - timedelta(minutes=19), NOW - timedelta(minutes=18), "seq_gap"
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" not in failed


def test_hole_not_excused_by_run_terminating_gap_row(tmp_path):
    """Excusal is scoped to the HOLE, not to the run that contains it. Every
    completed run ends in a logged reconnect whose gap row touches the run's
    endpoint — under run-scoped excusal that pardoned every hole in the run
    however far away (measured 2026-07-29: 22 holes at 17:55 pardoned by a
    21:29 reconnect), leaving only the still-open run able to fail."""
    frames = [
        (_book_frame("delta", s, "0.40", "1.00"), NOW - timedelta(minutes=m))
        for s, m in ((1, 200), (2, 199), (9, 198), (10, 30))
    ]
    store = _stream_with_books(tmp_path / "s.duckdb", frames)
    # the run's terminating reconnect, ~3h after the hole at minute 198
    store.append_gap(
        "kalshi", "books", NOW - timedelta(minutes=30), NOW - timedelta(minutes=29), "reconnect"
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" in failed


def test_hole_not_excused_by_another_channels_gap_row(tmp_path):
    """A polymarket or kalshi-trades reconnect says nothing about the kalshi
    books connection these runs belong to. Production carried 3 such foreign
    gap rows out of 13 in the 2026-07-30 window."""
    frames = [
        (_book_frame("delta", s, "0.40", "1.00"), NOW - timedelta(minutes=m))
        for s, m in ((1, 20), (2, 19), (9, 18))
    ]
    store = _stream_with_books(tmp_path / "s.duckdb", frames)
    store.append_gap(
        "polymarket",
        "market",
        NOW - timedelta(minutes=19),
        NOW - timedelta(minutes=18),
        "reconnect",
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "book seq contiguous or gap-marked" in failed


def test_negative_levels_seq_reset_across_epochs_passes(tmp_path):
    """Kalshi seq resets per re-subscription, so an early snapshot can
    carry the highest seq. Reconstruction must key on the time-latest
    snapshot, not max(seq) — the old check false-positived here."""
    t = [NOW - timedelta(minutes=m) for m in (40, 30, 20, 10)]
    _stream_with_books(
        tmp_path / "s.duckdb",
        [
            (_book_frame("snap", 306, "0.4000", "20.00"), t[0]),  # epoch A, high seq
            (_book_frame("delta", 500, "0.4000", "-20.00"), t[1]),  # empties level
            (_book_frame("snap", 280, "0.4000", "30.00"), t[2]),  # re-sub, low seq
            (_book_frame("delta", 400, "0.4000", "-30.00"), t[3]),  # empties level
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "reconstructed book levels non-negative" not in failed


def test_negative_levels_genuine_overdraw_trips(tmp_path):
    t = [NOW - timedelta(minutes=m) for m in (20, 10)]
    _stream_with_books(
        tmp_path / "s.duckdb",
        [
            (_book_frame("snap", 1, "0.4000", "10.00"), t[0]),
            (_book_frame("delta", 2, "0.4000", "-15.00"), t[1]),  # -5 net
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "reconstructed book levels non-negative" in failed


def test_negative_levels_float_roundoff_below_the_fixed_point_is_not_overdraw(tmp_path):
    """Kalshi qty is two-decimal fixed point stored as DOUBLE; thousands of
    deltas on one level leave +/-1e-9 of round-off (2026-10-24: 7 such levels
    failed the check). Below the venue's own precision it is arithmetic, not
    an overdraw; -0.01 is the smallest real one and still trips."""
    t = [NOW - timedelta(minutes=m) for m in (20, 10)]
    _stream_with_books(
        tmp_path / "s.duckdb",
        [
            (_book_frame("snap", 1, "0.4000", "10.00"), t[0]),
            (_book_frame("delta", 2, "0.4000", "-10.000000001"), t[1]),  # -1e-9 net
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "reconstructed book levels non-negative" not in failed

    _stream_with_books(
        tmp_path / "t.duckdb",
        [
            (_book_frame("snap", 1, "0.4000", "10.00"), t[0]),
            (_book_frame("delta", 2, "0.4000", "-10.01"), t[1]),  # -0.01 net
        ],
    )
    failed = _run(None, tmp_path, stream=tmp_path / "t.duckdb")
    assert "reconstructed book levels non-negative" in failed


def test_negative_levels_forgiven_when_gap_intersects(tmp_path):
    """Deltas applied across a marked coverage gap can legitimately
    overdraw — the book is unknown until the next snapshot re-seeds."""
    t = [NOW - timedelta(minutes=m) for m in (20, 10)]
    store = _stream_with_books(
        tmp_path / "s.duckdb",
        [
            (_book_frame("snap", 1, "0.4000", "10.00"), t[0]),
            (_book_frame("delta", 2, "0.4000", "-15.00"), t[1]),
        ],
    )
    store.append_gap("kalshi", "books", t[0] + timedelta(minutes=2), t[1], "flush_failure")
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "reconstructed book levels non-negative" not in failed


def test_unapplied_migration_is_reported(tmp_path):
    """promote.sh ships code but never migrates, and nothing asserts the
    version at open — so a pending migration must be visible in QA rather
    than silently changing what every read means."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.set_schema_version(0)
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "archive schema at current version" in failed


def test_migrated_archive_passes_the_schema_check(tmp_path):
    db = tmp_path / "a.duckdb"
    Store(db).close()  # fresh DBs are born current
    failed = _run(None, tmp_path, archive=db)
    assert "archive schema at current version" not in failed


def _poly_runs(store, markets_per_run):
    """markets_per_run: {hours_ago: distinct market count}. One sweep RUN
    per entry — every row in a run shares the run's start instant, which is
    how the archive stores it and how the tripwire regroups it. Seeded in
    poly_prices too, since the check is gated on poly having ever swept."""
    store.insert_poly_prices([("t0", "pm0", "yes", NOW - timedelta(hours=1), 0.5)])
    for hours_ago, count in markets_per_run.items():
        ts = NOW - timedelta(hours=hours_ago)
        store.insert_poly_stats([(f"pm{i}", ts, 0.0, 0.0) for i in range(count)])


def test_poly_universe_shrink_trips(tmp_path):
    """Regression class: 2026-07-08 Gamma offset cap halved the swept
    universe and no check noticed. A sharp drop vs the prior runs' peak
    must trip."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 700, 48: 720, 24: 100})  # last run collapsed
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" in failed


def test_poly_universe_steady_passes(tmp_path):
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 700, 48: 720, 24: 710})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" not in failed


def test_poly_universe_quarter_drop_trips(tmp_path):
    """The old poly_prices-based check floored at 0.5 and could only see a
    halving. On the enumeration signal a 26% loss is far outside the
    observed 3.4% run-to-run spread and must trip."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 1000, 48: 1000, 24: 740})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" in failed


def _cut(hours_ago_start, wall_h):
    """An aborted poly sweep run as the journal reader hands it over."""
    start = (NOW - timedelta(hours=hours_ago_start)).replace(tzinfo=UTC)
    return qa.BatchRun(qa.POLY_SWEEP_TIMER, start + timedelta(hours=wall_h), wall_h, ok=False)


def test_cut_sweep_is_not_read_as_a_collapse(tmp_path, capsys):
    """mistakes #255: the 11-28 run was TERMed by a poweroff 1h50m in with
    2,400 of 19,359 markets flushed, and QA printed `last completed sweep ...
    enumerated 2400`. A group stamped inside an aborted run is left out and
    named; the verdict is on the newest run that finished."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 700, 48: 720, 24: 90})
    store.close()
    qa._failures.clear()
    qa.qa_archive(26.0, path=str(db), poly_cut=[_cut(24.02, 1.84)])
    failed, out = set(qa._failures), capsys.readouterr().out
    qa._failures.clear()
    assert "poly swept universe not shrinking" not in failed
    assert "1 cut run(s) left out" in out and "90 markets, unit aborted 1.84h in" in out
    assert "enumerated 720 markets vs prior-10d peak 700" in out


def test_a_cut_run_excuses_only_its_own_group(tmp_path):
    """The abort is matched by instant: a COMPLETED run that collapsed still
    trips with an unrelated abort in the window, and a cut group never serves
    as the peak a healthy run is measured against."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 700, 48: 720, 24: 90})
    store.close()
    qa._failures.clear()
    qa.qa_archive(26.0, path=str(db), poly_cut=[_cut(48.02, 1.84)])
    failed = set(qa._failures)
    qa._failures.clear()
    assert "poly swept universe not shrinking" in failed


def test_poly_cut_runs_keeps_only_the_aborted(monkeypatch):
    """The journal half: one finished run and one failed one in the poly
    sweep's own journal, and only that unit's journal is read."""
    asked = []

    def journal(unit, since, until):
        asked.append(unit)
        return (
            "2026-11-27T04:15:00+00:00 h systemd[1]: Starting hyxlab polymarket daily archival sweep...\n"
            "2026-11-27T12:00:00+00:00 h systemd[1]: hyxlab-poly-sweep.service: Consumed 50min CPU time"
            " over 7h 45min wall clock time, 6G memory peak.\n"
            "2026-11-28T04:15:00+00:00 h systemd[1]: Starting hyxlab polymarket daily archival sweep...\n"
            "2026-11-28T06:05:32+00:00 h systemd[1]: hyxlab-poly-sweep.service: Failed with result 'signal'.\n"
            "2026-11-28T06:05:32+00:00 h systemd[1]: hyxlab-poly-sweep.service: Consumed 8min 32.949s CPU time"
            " over 1h 50min 32.120s wall clock time, 6G memory peak.\n"
        )

    monkeypatch.setattr(qa, "_journal", journal)
    cut = qa.poly_cut_runs(now=datetime(2026, 11, 29, 10, 0, tzinfo=UTC))
    assert asked == ["hyxlab-poly-sweep.service"]
    assert [(r.end.strftime("%m-%d %H:%M"), round(r.wall_h, 2)) for r in cut] == [
        ("11-28 06:05", 1.84)
    ]
    # systemd's wall is 0.1 s short of the journal's own start line: the slack's reason
    assert abs(cut[0].start - datetime(2026, 11, 28, 4, 15, tzinfo=UTC)) < timedelta(seconds=1)


def test_in_flight_sweep_is_not_read_as_a_collapse(tmp_path):
    """The walk takes up to ~15h, so at QA time the newest run is still
    enumerating. Reading its partial count as 'yesterday' is a false red —
    the failure mode that made the day-bucketed version unusable."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {48: 700, 24: 710, 6: 90})  # 6h ago = mid-walk
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" not in failed


def test_single_sweep_run_does_not_trip(tmp_path):
    """Nothing to compare against on a fresh archive."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {24: 700})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" not in failed


def _aged_poly_state(tmp_path, hours):
    """Pretend the tripwire last actually MEASURED something `hours` ago, so
    the escalation clock is testable without waiting a day and a half."""
    (tmp_path / "sections.json").write_text(
        json.dumps(
            {
                qa._POLY_UNIVERSE_SECTION: {
                    "first_seen": (NOW - timedelta(hours=hours)).replace(tzinfo=None).isoformat(),
                    "last_ok": (NOW - timedelta(hours=hours)).replace(tzinfo=None).isoformat(),
                }
            }
        )
    )


def test_inert_stats_writer_is_not_silent(tmp_path, capsys):
    """EXP-1381, the defect this branch exists for: the guard reads a
    WINDOWED slice, so the stats half of the walk going inert empties `runs`
    and the tripwire simply stopped being printed — while `poly prices fresh`
    stayed green off the CLOB half of the same sweep."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_poly_prices([("t0", "pm0", "yes", NOW - timedelta(hours=1), 0.5)])
    store.close()
    _aged_poly_state(tmp_path, qa.SKIP_MAX_AGE_H + 1)
    failed = _run(None, tmp_path, archive=db)
    assert "poly prices fresh (< 30h old)" not in failed  # the sweep looks alive
    assert "poly swept universe not shrinking" in failed
    assert "TRIPWIRE INERT" in capsys.readouterr().out


def test_collapse_below_the_ratio_floor_is_not_silent(tmp_path, capsys):
    """The sharper half: the floor exists to make a RATIO meaningful, so a
    universe that collapsed under it and stayed there ten days would consume
    the very check written to catch a collapse."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 400, 48: 410, 24: 30})
    store.close()
    _aged_poly_state(tmp_path, qa.SKIP_MAX_AGE_H + 1)
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" in failed
    assert f"under the {qa.POLY_UNIVERSE_MIN_PRIOR}" in capsys.readouterr().out


def test_unevaluable_tripwire_is_a_bounded_skip_before_it_is_a_failure(tmp_path, capsys):
    """A fresh archive that has swept prices but settled no run yet is
    genuinely undecidable on sight — the qa_signals_fetch shape. It must SKIP
    and start a clock, not red on the first day of its own life."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_poly_prices([("t0", "pm0", "yes", NOW - timedelta(hours=1), 0.5)])
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "poly swept universe not shrinking" not in failed
    out = capsys.readouterr().out
    assert "SKIP  poly swept universe not shrinking" in out
    assert "escalates to FAIL" in out
    assert qa._POLY_UNIVERSE_SECTION in qa._skipped


def test_a_stopped_sweep_is_reported_once_not_twice(tmp_path, capsys):
    """Prices stale means the sweep itself is down, which `poly prices fresh`
    already reds. The tripwire has nothing to add and must not add a second
    red line for one cause — the `candles`/`ok_sweeps` nesting rule."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_poly_prices([("t0", "pm0", "yes", NOW - timedelta(hours=40), 0.5)])
    store.close()
    _aged_poly_state(tmp_path, qa.SKIP_MAX_AGE_H * 10)
    failed = _run(None, tmp_path, archive=db)
    assert "poly prices fresh (< 30h old)" in failed
    assert "poly swept universe not shrinking" not in failed
    assert "looks stopped too" in capsys.readouterr().out


def test_a_measuring_tripwire_records_its_own_completion(tmp_path):
    """The escalation clock must measure "last MEASURED", not "last seen" —
    conflating them is how a check that never evaluates borrows a date it
    never earned (the _last_ok rule)."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _poly_runs(store, {72: 700, 48: 720, 24: 710})
    store.close()
    _run(None, tmp_path, archive=db)
    assert qa._last_ok(qa._POLY_UNIVERSE_SECTION) is not None


def test_archive_locked_by_live_writer_is_not_a_failure(tmp_path, monkeypatch):
    """The poly sweep holds the write lock for hours; QA colliding with
    it must skip, not alarm — alarm fatigue buries real failures."""
    import subprocess
    import sys
    import time as _time

    monkeypatch.setattr(qa.time, "sleep", lambda s: None)  # fast retries

    db = tmp_path / "a.duckdb"
    Store(db).close()  # create the file
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import duckdb,sys,time; c=duckdb.connect({str(db)!r}); print('locked',flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "locked"
        _time.sleep(0.2)
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        failed = set(qa._failures)
        qa._failures.clear()
        assert "main archive reachable" not in failed
    finally:
        holder.kill()
        holder.wait()


def _lock(db):
    """Hold the DB's write lock in a live subprocess, as the collector does."""
    import subprocess
    import sys

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            # bind the connection: an unbound one is GC'd and releases the lock
            f"import duckdb,time; c=duckdb.connect({str(db)!r}); print('locked',flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "locked"
    return holder


def test_locked_section_reads_skip_not_pass_and_summary_is_not_all_pass(
    tmp_path, monkeypatch, capsys
):
    """THE load-bearing one. A lock-held section printed `PASS  main archive
    reachable — skipped:` and main() then printed `all checks pass` with exit
    0 — so 8 of 16 checks never ran and every journal line read green (10 of
    14 runs, Jul 20 – Aug 02 2026). Assert the NUMBERS: exactly one line for
    the skipped section's reachability, it is SKIP not PASS, none of the
    archive checks ran, and the summary names the skip."""
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    db = tmp_path / "a.duckdb"
    Store(db).close()
    holder = _lock(db)
    try:
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        out = capsys.readouterr().out
    finally:
        holder.kill()
        holder.wait()

    assert "SKIP  main archive reachable" in out
    assert "PASS  main archive reachable" not in out
    # not a failure — a lock is not a data defect
    assert "main archive reachable" not in set(qa._failures)
    # and none of the archive's own checks ran
    for name in ("collector fresh", "kalshi mirror invariant", "trade tape covers"):
        assert name not in out
    assert qa._skipped == ["archive"]


def test_stale_skip_escalates_to_a_failure(tmp_path, monkeypatch):
    """A skip is tolerable once, not indefinitely. Past SKIP_MAX_AGE_H
    without the section ever completing, the silent-rot watch is genuinely
    off and that IS a failure."""
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    db = tmp_path / "a.duckdb"
    Store(db).close()
    now = datetime.now(UTC).replace(tzinfo=None)
    stale = (now - timedelta(hours=40)).isoformat()
    qa.STATE.parent.mkdir(parents=True, exist_ok=True)
    qa.STATE.write_text(json.dumps({"archive": {"last_ok": stale, "first_seen": stale}}))

    holder = _lock(db)
    try:
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        failed = set(qa._failures)
    finally:
        holder.kill()
        holder.wait()
    assert "archive checks completed within 36h" in failed


def test_recent_completion_keeps_a_skip_quiet(tmp_path, monkeypatch):
    """Discrimination control for the above: a section that completed hours
    ago must stay silent, or the escalation is merely always-red and the
    alarm fatigue this whole path exists to avoid comes straight back."""
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    db = tmp_path / "a.duckdb"
    Store(db).close()
    now = datetime.now(UTC).replace(tzinfo=None)
    fresh = (now - timedelta(hours=5)).isoformat()
    qa.STATE.parent.mkdir(parents=True, exist_ok=True)
    qa.STATE.write_text(json.dumps({"archive": {"last_ok": fresh, "first_seen": fresh}}))

    holder = _lock(db)
    try:
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        failed = set(qa._failures)
    finally:
        holder.kill()
        holder.wait()
    assert failed == set()


def test_first_skip_starts_the_clock_so_a_never_run_section_can_go_stale(tmp_path, monkeypatch):
    """A section locked from the very first QA run has no completion to
    measure staleness against. Failing immediately would false-alarm every
    fresh deployment; recording nothing would leave it green forever. The
    first SKIP records `first_seen`, so the clock starts either way."""
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    db = tmp_path / "a.duckdb"
    Store(db).close()
    holder = _lock(db)
    try:
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        assert set(qa._failures) == set()  # fresh deployment must not alarm
        state = json.loads(qa.STATE.read_text())
        assert "first_seen" in state["archive"] and "last_ok" not in state["archive"]

        # rewind the clock past the tolerance: the same never-completed
        # section must now fail
        old = (datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=40)).isoformat()
        qa.STATE.write_text(json.dumps({"archive": {"first_seen": old}}))
        qa._failures.clear()
        qa.qa_archive(26.0, path=str(db))
        assert "archive checks completed within 36h" in set(qa._failures)
    finally:
        holder.kill()
        holder.wait()


def test_completed_section_records_its_completion(tmp_path):
    """The staleness bound is only as good as the record feeding it."""
    db = tmp_path / "a.duckdb"
    Store(db).close()
    qa._failures.clear()
    qa.qa_archive(26.0, path=str(db))
    qa._failures.clear()
    assert "last_ok" in json.loads(qa.STATE.read_text())["archive"]


def test_retry_budget_outlasts_the_collector_lock_cycle(monkeypatch, tmp_path):
    """The race, in isolation. `hyxlab-collect` (*:0/5) and `hyxlab-qa`
    (07:00:00 UTC) start in the same second and the collector holds the write
    lock ~11s; the old 5-attempt x 2s budget gave up ~1s early. Simulate a
    holder that releases after 8 attempts — more than the old budget allowed
    — and require the connect to succeed."""
    import duckdb as _duckdb

    calls = {"n": 0}
    sentinel = object()

    def fake_connect(path, read_only=False):
        calls["n"] += 1
        if calls["n"] <= 8:
            raise _duckdb.Error("Conflicting lock is held in /usr/bin/python3.14 (PID 1)")
        return sentinel

    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    monkeypatch.setattr(qa.duckdb, "connect", fake_connect)
    # Absolute, though this test never opens a real database: `duck_connect`
    # runs `private_spill` BEFORE the connection is used, so a relative name
    # would create `x.duckdb.tmp/pid-<pid>` (+ owner lock) in the repo root
    # even with `duckdb.connect` patched out. See the conftest guard.
    db = str(tmp_path / "x.duckdb")
    assert qa._connect_ro(db) is sentinel
    # and the old budget provably would NOT have gotten there
    calls["n"] = 0
    assert qa._connect_ro(db, wait_s=10.0) is None


def test_healthy_archive_passes_and_unswept_tape_trips(tmp_path):
    from hyxlab.models import MarketInfo, Snapshot

    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_snapshots(
        [
            Snapshot(
                venue="kalshi",
                market_id="M1",
                ts=NOW,
                yes_bid=0.44,
                yes_ask=0.46,
                no_bid=0.54,
                no_ask=0.56,
                yes_bid_size=1,
                yes_ask_size=1,
                no_bid_size=1,
                no_ask_size=1,
            )
        ]
    )
    store.log_sweep("KXTEST", NOW, NOW, 1, 1, "ok")
    # settled + traded market 10 days old, inside retention, no tape sweep
    close = NOW - timedelta(days=10)
    store.upsert_markets(
        [MarketInfo(venue="kalshi", market_id="M1", result="yes", close_time=close)]
    )
    store.insert_candles(
        [("kalshi", "M1", close, 3600, None, None, None, 0.5, 0.49, 0.51, None, None, 10.0, 5.0)]
    )
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" in failed
    assert "collector fresh (snapshots < 20 min old)" not in failed
    # marking it swept clears the coverage failure
    store = Store(db)
    store.mark_trades_swept("M1", 3, "ok")
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" not in failed


def _tape_archive(db):
    """One settled+traded kalshi market, M1, unswept and inside retention."""
    from hyxlab.models import MarketInfo, Snapshot

    store = Store(db)
    store.insert_snapshots(
        [
            Snapshot(
                venue="kalshi",
                market_id="M1",
                ts=NOW,
                yes_bid=0.44,
                yes_ask=0.46,
                no_bid=0.54,
                no_ask=0.56,
                yes_bid_size=1,
                yes_ask_size=1,
                no_bid_size=1,
                no_ask_size=1,
            )
        ]
    )
    store.log_sweep("KXTEST", NOW, NOW, 1, 1, "ok")
    close = NOW - timedelta(days=10)
    store.upsert_markets(
        [MarketInfo(venue="kalshi", market_id="M1", result="yes", close_time=close)]
    )
    store.insert_candles(
        [("kalshi", "M1", close, 3600, None, None, None, 0.5, 0.49, 0.51, None, None, 10.0, 5.0)]
    )
    return store


def test_tape_draining_tail_is_watch_not_fail(tmp_path, capsys):
    """EXP-962: a fresh unswept market while sweeps are actively landing is a
    draining backfill, not rot — WATCH, non-failing."""
    db = tmp_path / "a.duckdb"
    store = _tape_archive(db)
    store.mark_trades_swept("OTHER", 5, "ok")  # sweeper landed rows just now
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" not in failed
    out = capsys.readouterr().out
    assert "WATCH trade tape covers retention window" in out
    assert "draining tail, not rot" in out


def test_tape_stuck_market_fails_despite_active_sweeper(tmp_path):
    """A market unswept past the drain grace while sweeps keep landing is
    stuck, not draining — the drain story expired."""
    db = tmp_path / "a.duckdb"
    store = _tape_archive(db)
    store.mark_trades_swept("OTHER", 5, "ok")
    store.close()
    first_seen = (NOW - timedelta(hours=qa.TAPE_DRAIN_GRACE_H + 10)).isoformat()
    qa.STATE.parent.mkdir(parents=True, exist_ok=True)
    qa.STATE.write_text(json.dumps({"tape-coverage": {"first_seen": {"M1": first_seen}}}))
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" in failed


def test_tape_dead_sweeper_fails_even_inside_grace(tmp_path, capsys):
    """If nothing has landed in trades_swept for > TAPE_SWEEP_STALL_H, there
    is no evidence anything is draining — FAIL even on a young tail."""
    db = tmp_path / "a.duckdb"
    store = _tape_archive(db)
    stale = (NOW - timedelta(hours=qa.TAPE_SWEEP_STALL_H + 5)).replace(tzinfo=None)
    store.conn.execute("INSERT INTO trades_swept VALUES (?,?,?,?)", ["OTHER", stale, 5, "ok"])
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" in failed
    assert "not draining anything" in capsys.readouterr().out


def test_tape_first_seen_ledger_prunes_covered_markets(tmp_path):
    """Once a market is swept its first-seen entry must go, or a later
    re-appearance would inherit a stale clock and skip its grace."""
    db = tmp_path / "a.duckdb"
    store = _tape_archive(db)
    store.mark_trades_swept("OTHER", 5, "ok")
    store.close()
    _run(None, tmp_path, archive=db)
    assert "M1" in json.loads(qa.STATE.read_text())["tape-coverage"]["first_seen"]
    store = Store(db)
    store.mark_trades_swept("M1", 3, "ok")
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "trade tape covers retention window" not in failed
    assert json.loads(qa.STATE.read_text())["tape-coverage"]["first_seen"] == {}


def test_stale_gdelt_news_trips_freshness(tmp_path):
    from hyxlab.models import NewsItem

    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_news(
        [
            NewsItem(
                source="gdelt",
                url_hash="old1",
                published_at=None,
                knowable_at=NOW - timedelta(hours=40),
                topics="inflation",
            )
        ]
    )
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "gdelt news fresh (< 30h)" in failed


# --- clock offset vs transport latency (2026-08-23) -------------------
# `recv_ts - src_ts` mixes a box-clock offset with transport latency. The
# retired check `trade latency p99 sane` bounded the sum, so a drifting
# clock pinned it red while a real stream stall would have been invisible
# underneath the offset. These drive the two replacement checks apart.

_LAT_DISP = "trade latency dispersion sane"
_LAT_OFF = "box clock offset within tolerance"


def _trades_with_offsets(path, offsets):
    """Seed one trade per entry in `offsets` (seconds of recv_ts - src_ts)."""
    store = StreamStore(path)
    for i, off in enumerate(offsets):
        src = NOW - timedelta(seconds=off)
        frame = {
            "type": "trade",
            "sid": 1,
            "seq": i + 1,
            "msg": {
                "market_ticker": "M1",
                "yes_price_dollars": "0.4000",
                "count_fp": "5.00",
                "taker_side": "yes",
                "ts_ms": int(src.timestamp() * 1000),
            },
        }
        store.append_trades(parse_message(frame, NOW)[1])
    store.flush()
    return store


def test_large_constant_offset_trips_only_the_offset_check(tmp_path):
    """The 10-04 production condition: a uniform +29.9s offset. The stream is
    fine, so dispersion stays quiet. But the box was 0.1s or less from
    kalshi rejecting every reconnect (it 401'd at +41.3s on 10-05), so the
    offset check must fire. Until 2026-10-06 this test pinned that it did
    NOT."""
    _trades_with_offsets(tmp_path / "s.duckdb", [29.9] * 50)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert _LAT_DISP not in failed
    assert _LAT_OFF in failed


def test_ntp_synced_offset_passes_and_ceiling_is_under_the_auth_bracket(tmp_path):
    """The post-NTP reading (median 0.02s) passes. The ceiling, plus the 11.4s
    boot step measured on 10-05, must stay under 29.9s, the largest offset
    seen to authenticate."""
    from collector.qa import CLOCK_OFFSET_CEIL_S

    assert CLOCK_OFFSET_CEIL_S + 11.4 < 29.9
    _trades_with_offsets(tmp_path / "s.duckdb", [0.02] * 50)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert _LAT_OFF not in failed


def test_runaway_clock_offset_trips_only_the_offset_check(tmp_path):
    _trades_with_offsets(tmp_path / "s.duckdb", [90.0] * 50)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert _LAT_OFF in failed
    assert _LAT_DISP not in failed  # a constant offset has zero dispersion


def test_slow_box_clock_trips_the_offset_check(tmp_path):
    """The lookahead-critical direction: a clock behind the venue stamps
    post-close snapshots as pre-close."""
    _trades_with_offsets(tmp_path / "s.duckdb", [-10.0] * 50)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert _LAT_OFF in failed


def test_latency_tail_trips_dispersion_under_a_healthy_offset(tmp_path):
    """A real stream stall: the offset stays fine, the tail blows out. This
    is exactly what the retired check could not see once the offset had
    eaten its headroom."""
    _trades_with_offsets(tmp_path / "s.duckdb", [1.0] * 90 + [40.0] * 10)
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert _LAT_DISP in failed
    assert _LAT_OFF not in failed


# --- retrospective collection continuity (2026-08-24) -----------------
# `collector fresh (snapshots < 20 min old)` is instantaneous, so the
# 2026-08-20 4h19m box outage — which healed 8h before the next daily QA
# run — was structurally invisible to it. These drive the replacement.

_CONT = "collection continuous over last 24h"


def _cycles(db, ages_min):
    """Seed one collector cycle per entry, `ages_min` minutes before NOW."""
    from hyxlab.models import Snapshot

    store = Store(db)
    store.insert_snapshots(
        [
            Snapshot(
                venue="kalshi",
                market_id="M1",
                ts=NOW - timedelta(minutes=a),
                yes_bid=0.44,
                yes_ask=0.46,
                no_bid=0.54,
                no_ask=0.56,
                yes_bid_size=1,
                yes_ask_size=1,
                no_bid_size=1,
                no_ask_size=1,
            )
            for a in ages_min
        ]
    )
    store.close()


def test_steady_five_minute_cadence_passes_continuity(tmp_path):
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    assert _CONT not in _run(None, tmp_path, archive=db)


def test_healed_outage_trips_continuity(tmp_path):
    """The 08-20 shape: a multi-hour hole that is CLOSED by QA time, so the
    freshness check reads green and only a retrospective check can see it."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24)] + [5 * i for i in range(60, 100)])
    failed = _run(None, tmp_path, archive=db)
    assert _CONT in failed
    assert "collector fresh (snapshots < 20 min old)" not in failed


def test_single_skipped_cycle_stays_inside_budget(tmp_path):
    """p99.9 of 21 days is one dropped cycle. Alarming on it would make the
    check unreadable, which is how the retired latency check died."""
    db = tmp_path / "a.duckdb"
    ages = [5 * i for i in range(0, 24 * 12) if i != 40]
    _cycles(db, ages)
    assert _CONT not in _run(None, tmp_path, archive=db)


def test_outage_straddling_the_window_edge_is_not_lost(tmp_path):
    """An outage whose predecessor cycle sits OUTSIDE the 24h window. Without
    the pre-window anchor the first in-window cycle has no lag and the hole
    reads as if the day simply started late."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 12 * 20)] + [60 * 26])
    assert _CONT in _run(None, tmp_path, archive=db)


def test_one_cycle_is_unmeasured_not_healthy(tmp_path, capsys):
    db = tmp_path / "a.duckdb"
    _cycles(db, [0])
    failed = _run(None, tmp_path, archive=db)
    assert _CONT not in failed  # a single cycle cannot exhibit a gap
    assert f"WATCH {_CONT}" in capsys.readouterr().out


# --- mistakes #92, the second instrument: the continuity check's number is a
# SPAN between sampled cycles, and the sampling period is the collector's own
# cadence. A healthy writer's widest gap is one cadence, so the line must not
# invite the reader to difference it as downtime.


def _cont_line(capsys):
    for ln in capsys.readouterr().out.splitlines():
        if _CONT in ln:
            return ln
    raise AssertionError(f"{_CONT} never printed")


def test_healthy_cadence_claims_no_downtime(tmp_path, capsys):
    """A writer that never missed a beat reports a 5.0 min gap. That is the
    timer, not an outage, and the line must say so instead of printing a
    number a reader can subtract."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    assert _CONT not in _run(None, tmp_path, archive=db)
    line = _cont_line(capsys)
    assert "largest gap 5.0 min span" in line
    assert "unresolved below the 5-min cadence" in line
    assert "downtime >=" not in line


def test_single_skipped_cycle_is_also_unresolved(tmp_path, capsys):
    """G = 2c. One cycle missing bounds downtime only by (0, 10 min] — the
    lower bound is genuinely 0.0, and 0.0 must not be PRINTED as a
    measurement (mistakes #91: absent is unknown, never zero)."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12) if i != 40])
    assert _CONT not in _run(None, tmp_path, archive=db)
    line = _cont_line(capsys)
    assert "largest gap 10.0 min span" in line
    assert "unresolved below the 5-min cadence" in line
    assert "downtime >= 0" not in line


def test_real_outage_publishes_a_lower_bound_one_cadence_under_the_span(tmp_path, capsys):
    """The 08-20 shape. A 185 min span proves 175 min of downtime and no
    more: the outage may have begun a cadence after the last good cycle and
    ended a cadence before the next."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24)] + [5 * i for i in range(60, 100)])
    assert _CONT in _run(None, tmp_path, archive=db)
    line = _cont_line(capsys)
    assert "largest gap 185.0 min span" in line
    assert "downtime >= 175.0 min" in line
    assert "unresolved" not in line


def test_verdict_is_on_the_span_not_the_bound(tmp_path):
    """A gap whose SPAN is over budget but whose proven downtime is under it
    still fails. The budget was cut against spans and the span is the
    conservative side — the bound is for the reader, never the verdict."""
    over = qa.COLLECTION_GAP_BUDGET_S + 60.0
    assert qa._downtime_phrase(over, qa.CYCLE_CADENCE_S).startswith("downtime >= ")
    lower = over - 2 * qa.CYCLE_CADENCE_S
    assert lower < qa.COLLECTION_GAP_BUDGET_S  # the bound alone would pass
    db = tmp_path / "a.duckdb"
    _cycles(db, [0, over / 60.0])
    assert _CONT in _run(None, tmp_path, archive=db)


def test_cadence_is_injected_not_read_from_the_module(tmp_path, capsys):
    """The fifth writer of this archive must NAME its cadence: the bound and
    the phrase scale with the argument, not with a module constant."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12) if i != 40])
    conn = qa._connect_ro(str(db))
    now = datetime.now(UTC).replace(tzinfo=None)
    qa._failures.clear()
    qa._check_continuity(conn, _CONT, "snapshots", "ts", now, "collector", 60.0)
    qa._failures.clear()
    line = _cont_line(capsys)
    # Same 10.0 min span; a 1-min writer that went 10 min quiet WAS down.
    assert "largest gap 10.0 min span" in line
    assert "downtime >= 8.0 min" in line
    assert "at a 1-min cadence" in line


# --- EXP-1360: econ-vintage ingest, split into pull-liveness and per-series
# coverage. The retired `econ vintages fresh (< 8 days)` added a signal to a
# nuisance term and pooled seven cadences into one max, and on 2026-08-24 it
# printed "age -0.6d" and PASSED while four of seven series sat past its own
# 8-day budget.


def _vintages(store, per_series):
    """per_series: {series_id: [vintage_date, ...]}. Stamped exactly the way
    `alfred.pessimistic_knowable_at` does, so the tests exercise the real
    nuisance term and not a convenient one."""
    from collector.venues.alfred import pessimistic_knowable_at

    rows = []
    for sid, vds in per_series.items():
        for i, vd in enumerate(vds):
            rows.append(
                (sid, NOW.date() - timedelta(days=400 + i), float(i), pessimistic_knowable_at(vd))
            )
    store.conn.executemany("INSERT INTO econ_vintages VALUES (?, ?, ?, ?)", rows)


def test_pessimistic_stamp_cannot_make_a_stale_pull_read_fresh(tmp_path):
    """The stamp is vintage_date 23:59 ET, i.e. up to ~28h in the FUTURE, so
    `now - max(knowable_at)` is (staleness - pessimism) and goes negative on a
    perfectly current archive. Measuring the vintage DATE cancels it exactly:
    a pull that stopped 10 days ago must read 10 days, not 9."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _vintages(store, {"DFEDTARU": [NOW.date() - timedelta(days=10)]})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "econ pull live (any series, last vintage date)" in failed


def test_todays_vintage_passes_without_a_negative_age(tmp_path):
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _vintages(store, {"DFEDTARU": [NOW.date()]})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "econ pull live (any series, last vintage date)" not in failed


def test_pull_liveness_is_blind_to_a_dropped_series_by_construction(tmp_path):
    """Not a defect in `econ pull live` — its stated scope. The daily pair
    keeps the pooled max current while the monthly series are long dead, and
    that is exactly why per-series coverage cannot live in the archive."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _vintages(
        store,
        {
            "DFEDTARU": [NOW.date()],
            "UNRATE": [NOW.date() - timedelta(days=200)],
        },
    )
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "econ pull live (any series, last vintage date)" not in failed


def _econ_pull_live(db, fetch_log):
    """`qa_econ_pull_live` alone, against a real archive and a real sidecar."""
    qa._failures.clear()
    store = Store(db)
    try:
        qa.qa_econ_pull_live(store.conn, NOW.replace(tzinfo=None), fetch_log=fetch_log)
    finally:
        store.close()
    failed = set(qa._failures)
    qa._failures.clear()
    return failed


NAME_PULL = "econ pull live (any series, last vintage date)"


def test_a_working_fetch_with_nothing_in_the_archive_is_a_failure(tmp_path, capsys):
    """EXP-1382. `signals.main` calls record_fetch BEFORE the locked DuckDB
    write, so a fetch that succeeds and a write that never lands leaves ok
    series in the sidecar and an empty econ_vintages — and diff_vintages
    cannot explain it away, because on an empty table every fetched
    observation is new. Until this branch existed the section simply returned
    None: no line, no clock, and the pull could be dead from the day it was
    installed with nothing in the output to miss."""
    path = _fetch_log(tmp_path, [(0, dict.fromkeys(SERIES3, True))])
    assert NAME_PULL in _econ_pull_live(tmp_path / "a.duckdb", path)
    assert "INGEST NEVER LANDED" in capsys.readouterr().out


def test_a_deployment_that_never_enabled_the_pull_stays_quiet(tmp_path, capsys):
    """The other half of the same empty table, and the reason the exit is
    silent rather than red: no sidecar run at all means nobody ever turned the
    econ pull on. Failing that would red every archive that does not want the
    feed — the alarm fatigue the whole file is written against."""
    absent = str(tmp_path / "nope.jsonl")
    assert NAME_PULL not in _econ_pull_live(tmp_path / "a.duckdb", absent)
    assert NAME_PULL not in capsys.readouterr().out


def test_a_pull_that_stopped_is_not_reported_twice(tmp_path):
    """A sidecar whose newest run predates the cadence budget means the pull
    is not running now, which `qa_signals_fetch` already reports as UNVERIFIED
    against this very archive. Two red lines for one cause is noise."""
    path = _fetch_log(tmp_path, [(qa.ECON_PULL_GAP_BUDGET_D + 3, dict.fromkeys(SERIES3, True))])
    assert NAME_PULL not in _econ_pull_live(tmp_path / "a.duckdb", path)


def test_a_pull_whose_fetches_all_failed_lands_nothing_legitimately(tmp_path):
    """No successful fetch, so there was never anything to insert — the empty
    table is explained. The dropped series is qa_signals_fetch's question, and
    it asks it on the same file."""
    path = _fetch_log(tmp_path, [(0, dict.fromkeys(SERIES3, False))])
    assert NAME_PULL not in _econ_pull_live(tmp_path / "a.duckdb", path)


def test_a_populated_archive_still_measures_the_cadence(tmp_path):
    """Non-vacuity: the new branch is reachable only on an empty table, and a
    live archive must go on being judged on its newest vintage DATE — with a
    fresh sidecar sitting right there, which must not shortcut anything."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _vintages(store, {"DFEDTARU": [NOW.date() - timedelta(days=10)]})
    store.close()
    path = _fetch_log(tmp_path, [(0, dict.fromkeys(SERIES3, True))])
    assert NAME_PULL in _econ_pull_live(db, path)


def _fetch_log(tmp_path, runs):
    """runs: [(days_ago, {series: ok_bool})]"""
    p = tmp_path / "signals_fetch.jsonl"
    with p.open("w") as fh:
        for days_ago, outcomes in runs:
            at = NOW - timedelta(days=days_ago)
            fh.write(
                json.dumps(
                    {
                        "at": at.isoformat(),
                        "vintage_date": at.date().isoformat(),
                        "series": {
                            s: {
                                "ok": ok,
                                "rows": 5 if ok else 0,
                                "error": None if ok else "HTTPError",
                            }
                            for s, ok in outcomes.items()
                        },
                    }
                )
                + "\n"
            )
    return str(p)


def _run_fetch(pull_age_d, path, series):
    qa._failures.clear()
    qa.qa_signals_fetch(pull_age_d, path=path, series=series)
    failed = set(qa._failures)
    qa._failures.clear()
    return failed


NAME_FETCH = "econ series all fetched, not just the fast ones"
SERIES3 = ["DFEDTARU", "ICSA", "UNRATE"]


def test_dropped_monthly_series_trips_even_though_the_archive_looks_healthy(tmp_path):
    """The whole point. UNRATE has not been fetched successfully for a week
    while the daily series arrive every day — invisible to every archive-side
    rule, because econ_vintages only gains a row when a value CHANGES and a
    monthly series looks identical dead or alive for a month."""
    path = _fetch_log(
        tmp_path,
        [(d, {"DFEDTARU": True, "ICSA": True, "UNRATE": d > 6}) for d in range(7, -1, -1)],
    )
    assert NAME_FETCH in _run_fetch(0, path, SERIES3)


def test_all_series_fetched_passes(tmp_path):
    path = _fetch_log(tmp_path, [(d, dict.fromkeys(SERIES3, True)) for d in range(7, -1, -1)])
    assert NAME_FETCH not in _run_fetch(0, path, SERIES3)


def test_a_series_never_seen_in_the_record_is_stale_not_absent(tmp_path):
    """A series missing from every run is the ALFRED-dropped-the-id case;
    treating "no row" as "nothing to check" is how it would hide."""
    path = _fetch_log(tmp_path, [(0, {"DFEDTARU": True, "ICSA": True})])
    assert NAME_FETCH in _run_fetch(0, path, SERIES3)


def test_recent_success_survives_a_later_failed_attempt(tmp_path):
    """A single failed fetch inside the budget is a transient, not a drop —
    the check measures time since last SUCCESS, not the newest outcome."""
    path = _fetch_log(
        tmp_path,
        [(1, dict.fromkeys(SERIES3, True)), (0, {**dict.fromkeys(SERIES3, True), "UNRATE": False})],
    )
    assert NAME_FETCH not in _run_fetch(0, path, SERIES3)


def test_absent_sidecar_with_a_live_pull_is_a_bounded_skip_then_a_failure(tmp_path):
    """An alarm whose producer is dead is worse than no alarm (EXP-943) — but
    a never-written sidecar cannot be told from a just-shipped one on sight,
    so the escalation is on a clock rather than immediate."""
    absent = str(tmp_path / "nope.jsonl")
    assert NAME_FETCH not in _run_fetch(0, absent, SERIES3)  # first sighting: SKIP
    assert qa._skipped == ["signals-fetch"]
    qa._skipped.clear()
    # ... and once a pull cycle has provably had time to run, it is a failure
    state = json.loads(qa.STATE.read_text())
    state["signals-fetch"]["first_seen"] = (
        NOW.replace(tzinfo=None) - timedelta(hours=qa.SKIP_MAX_AGE_H + 1)
    ).isoformat()
    qa.STATE.write_text(json.dumps(state))
    assert NAME_FETCH in _run_fetch(0, absent, SERIES3)


def test_absent_sidecar_with_a_dead_pull_is_unverified_not_a_failure(tmp_path):
    """Neither witness saw anything, so nothing was measured. The pull's own
    outage is already reported by `econ pull live`; re-reporting it here
    would be two alarms for one fact."""
    absent = str(tmp_path / "nope.jsonl")
    assert NAME_FETCH not in _run_fetch(99, absent, SERIES3)
    assert qa._skipped == ["signals-fetch"]


def test_a_sidecar_that_produced_and_went_quiet_needs_no_grace(tmp_path):
    """Distinct from the absent case: this producer demonstrably ran once, so
    'it may not have shipped yet' is not available as an explanation."""
    path = _fetch_log(tmp_path, [(30, dict.fromkeys(SERIES3, True))])
    assert NAME_FETCH in _run_fetch(0, path, SERIES3)


def test_malformed_rows_are_counted_not_swallowed(tmp_path):
    path = _fetch_log(tmp_path, [(0, dict.fromkeys(SERIES3, True))])
    with open(path, "a") as fh:
        fh.write("{not json\n")
    assert NAME_FETCH not in _run_fetch(0, path, SERIES3)


def test_reported_age_is_the_true_day_gap_not_the_stamp_offset(tmp_path, capsys):
    """Pins the nuisance removal itself rather than a threshold margin: a pull
    that last landed 3 days ago must REPORT 3 days. Reading `knowable_at`
    directly reports ~1.8 — the ~28h pessimism margin subtracted from the
    staleness — which is the arithmetic that let the retired check print a
    negative age on a healthy archive and would let a 5-day outage read
    inside a 4-day budget."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    vd = NOW.date() - timedelta(days=3)
    _vintages(store, {"DFEDTARU": [vd]})
    store.close()
    _run(None, tmp_path, archive=db)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "econ pull live" in ln)
    assert f"newest vintage date {vd:%Y-%m-%d}, 3d ago" in line


# --- breadth coverage (2026-09-04) ------------------------------------
# EXP-928 breadth has written this archive every 5 min since 2026-08-03 —
# 8.26M rows, the only exchange-wide quote history — and NO check has ever
# read it. These drive the coverage.

_BFRESH = "breadth fresh (snapshots < 20 min old)"
_BCONT = "breadth continuous over last 24h"


def _breadth_cycles(db, ages_min):
    """Seed one breadth cycle per entry, `ages_min` minutes before NOW. Two
    markets per cycle, because a cycle is a rank list, not a row."""
    from collector.breadth import breadth_row
    from hyxlab.models import Snapshot

    store = Store(db)
    store.insert_breadth_snapshots(
        [
            breadth_row(
                Snapshot(
                    venue="kalshi",
                    market_id=mid,
                    ts=NOW - timedelta(minutes=a),
                    yes_bid=0.44,
                    yes_ask=0.46,
                    no_bid=0.54,
                    no_ask=0.56,
                    yes_bid_size=1,
                    yes_ask_size=1,
                    no_bid_size=1,
                    no_ask_size=1,
                ),
                1000.0,
                rank,
            )
            for a in ages_min
            for rank, mid in enumerate(("B1", "B2"), start=1)
        ]
    )
    store.close()


def test_never_enabled_breadth_is_not_a_defect(tmp_path, capsys):
    """Breadth is DEFAULT DISABLED and installing its timer is the enabling
    act. An archive that never ran it must not be told it is broken — and
    must not be told it is fine either, so neither check may appear."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert _BFRESH not in failed and _BCONT not in failed
    assert _BFRESH not in out and _BCONT not in out


def test_steady_breadth_cadence_passes(tmp_path):
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _BFRESH not in failed and _BCONT not in failed


def test_dead_breadth_trips_freshness(tmp_path):
    """The timer stops. The collector keeps running, so every other check
    reads green and only breadth's own freshness can say so."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [90 + 5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _BFRESH in failed
    assert "collector fresh (snapshots < 20 min old)" not in failed


def test_healed_breadth_outage_trips_continuity_only(tmp_path):
    """The 08-20 shape applied to breadth: a multi-hour hole CLOSED by QA
    time. Freshness reads green; the retrospective check is the only witness."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24)] + [5 * i for i in range(60, 100)])
    failed = _run(None, tmp_path, archive=db)
    assert _BCONT in failed
    assert _BFRESH not in failed


def test_single_skipped_breadth_cycle_stays_inside_budget(tmp_path):
    """Breadth's measured p99 is 314.7s and its benign worst gap 20.0 min.
    Alarming on one dropped cycle would make the check unreadable."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12) if i != 40])
    failed = _run(None, tmp_path, archive=db)
    assert _BCONT not in failed and _BFRESH not in failed


def test_breadth_outage_straddling_the_window_edge_is_not_lost(tmp_path):
    """The shared anchor, exercised through breadth: the hole's PREDECESSOR
    cycle must sit outside the 24h window (26h back), or the gap is wholly
    in-window and an unanchored query finds it anyway — which is what this
    test did until 2026-09-04, asserting nothing about the anchor."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 12 * 20)] + [60 * 26])
    assert _BCONT in _run(None, tmp_path, archive=db)


# --- nws forecast coverage (2026-09-04) --------------------------------
# The SECOND unwatched live writer, and the one the derived coverage test
# (tests/test_qa_table_coverage.py) found rather than a human: 580,270 rows
# written in the same 5-min cycle as `snapshots`, never named in qa.py.

_NFRESH = "nws forecasts fresh (< 20 min old)"
_NCONT = "nws forecasts continuous over last 24h"


def _nws_cycles(db, ages_min):
    """Seed one NWS pull per entry, `ages_min` minutes before NOW. Several
    stations per pull, each with its own `fetched_at` milliseconds apart —
    which is what the archive really holds (measured: the raw p50 gap between
    distinct `fetched_at` values is 0.03s, the within-cycle station walk)."""
    from datetime import date

    from hyxlab.models import Forecast

    store = Store(db)
    store.insert_forecasts(
        [
            Forecast(
                station=st,
                fetched_at=NOW - timedelta(minutes=a) + timedelta(milliseconds=100 * i),
                target_date=date(2026, 9, 5),
                high_f=70 + i,
            )
            for a in ages_min
            for i, st in enumerate(("NYC", "CHI", "MIA"))
        ]
    )
    store.close()


def test_never_pulled_nws_is_not_a_defect(tmp_path, capsys):
    """The station list is watchlist-driven. A deployment with no
    `nws_stations` must be told neither that it is broken nor that it is
    fine — a green line about a pull that does not exist is the same lie."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert _NFRESH not in failed and _NCONT not in failed
    assert _NFRESH not in out and _NCONT not in out


def test_steady_nws_cadence_passes(tmp_path):
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _NFRESH not in failed and _NCONT not in failed


def test_dead_nws_pull_trips_freshness_while_the_collector_reads_green(tmp_path):
    """THE FAILURE THIS EXISTS FOR. The NWS pull sits inside the collect
    cycle under a per-station try/except, so an NWS outage or a station
    rename drops forecasts while snapshots keep flowing. Every other archive
    check passes; only the pull's own freshness can say so."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [90 + 5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _NFRESH in failed
    assert "collector fresh (snapshots < 20 min old)" not in failed


def test_healed_nws_outage_trips_continuity_only(tmp_path):
    """The 08-20 shape applied to the pull: a multi-hour hole CLOSED before
    QA looked. Freshness reads green; the retrospective check is the only
    witness, and the forecasts in the hole are unrecoverable."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [5 * i for i in range(0, 24)] + [5 * i for i in range(60, 100)])
    failed = _run(None, tmp_path, archive=db)
    assert _NCONT in failed
    assert _NFRESH not in failed


def test_within_cycle_station_walk_is_not_a_gap(tmp_path):
    """`fetched_at` is stamped per STATION, not per cycle, so the table holds
    sub-second gaps by construction. The check must read the cycle cadence
    through them — measured p99 over 32 days is 300.0s once bucketed."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _NCONT not in failed


def test_single_skipped_nws_pull_stays_inside_budget(tmp_path):
    """Measured benign worst gap is 25.0 min against a 60 min budget.
    Alarming on one dropped pull would make the check unreadable."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [5 * i for i in range(0, 24 * 12) if i != 40])
    failed = _run(None, tmp_path, archive=db)
    assert _NCONT not in failed and _NFRESH not in failed


def test_nws_outage_straddling_the_window_edge_is_not_lost(tmp_path):
    """The shared anchor, exercised through a THIRD writer and a non-`ts`
    column: the hole's predecessor pull sits outside the 24h window (26h
    back), so an unanchored query gives the first in-window pull no lag and
    the hole reads as if the day simply started late."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _nws_cycles(db, [5 * i for i in range(0, 12 * 20)] + [60 * 26])
    assert _NCONT in _run(None, tmp_path, archive=db)


# --- candle ingest (2026-09-04) -----------------------------------------
# The only live-written archive table with NO ingest stamp: end_ts is the
# candle's period end and the sweep walks settled history, so max(end_ts)
# moves backwards on a healthy run. Found by the derived staleness coverage
# (tests/test_qa_staleness_coverage.py), which asks per table whether anyone
# would notice it stopping — `candles` was the only one with no answer.

_CANDLES = "candle ingest landing (36h)"


def _sweeps(db, entries):
    """Seed sweep_log rows: (hours_ago, n_candles, status).

    Inserted directly, not via `log_sweep`, which stamps `swept_at` with
    now() — the window is exactly what these tests need to place rows in.
    """
    store = Store(db)
    for h, n, status in entries:
        t = (NOW - timedelta(hours=h)).replace(tzinfo=None)
        store.conn.execute(
            "INSERT INTO sweep_log VALUES ('KXTEST', ?, ?, ?, 1, ?, ?, '')", [t, t, t, n, status]
        )
    store.close()


def test_landing_candles_pass(tmp_path):
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _sweeps(db, [(h, 5000, "ok") for h in (2, 14, 26)])
    failed = _run(None, tmp_path, archive=db)
    assert _CANDLES not in failed and "sweep ran in last 36h" not in failed


def test_sweeps_landing_zero_candles_trip_while_the_sweep_reads_green(tmp_path):
    """THE FAILURE THIS EXISTS FOR. sweep.py logs status='ok' on the MARKET
    count, so a candlestick endpoint returning an empty list under HTTP 200
    keeps filling sweep_log with ok entries while the archive stops gaining
    candles. 'sweep ran in last 36h' passes; only this can say so."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _sweeps(db, [(h, 0, "ok") for h in (2, 14, 26)])
    failed = _run(None, tmp_path, archive=db)
    assert _CANDLES in failed
    assert "sweep ran in last 36h" not in failed


def test_candle_ingest_that_stopped_36h_ago_trips(tmp_path):
    """The window is what makes it a check: candles landed, but outside it."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _sweeps(db, [(40, 500_000, "ok"), (2, 0, "ok")])
    assert _CANDLES in _run(None, tmp_path, archive=db)


def test_no_sweep_in_window_reports_the_sweep_once_not_twice(tmp_path, capsys):
    """Nested under ok_sweeps on purpose: with no sweep there is no candle to
    expect, and the cause is already named. Two red lines for one cause is
    noise — assert against stdout, not just the failure list."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _sweeps(db, [(40, 500_000, "ok")])
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert "sweep ran in last 36h" in failed
    assert _CANDLES not in failed and _CANDLES not in out


def test_a_truncated_sweeps_candles_still_count(tmp_path):
    """status='truncated' means the market budget was reached, not that the
    candles it did fetch are absent — the question here is whether ingest is
    alive, and those rows are in the archive."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _sweeps(db, [(2, 1, "ok"), (3, 9000, "truncated")])
    assert _CANDLES not in _run(None, tmp_path, archive=db)


# --- breadth truncation (2026-09-07) ----------------------------------
# The 09-06 event: Kalshi's 24h-close universe crossed the 60k page cap, so
# every breadth cycle ranked an arbitrary head slice of the enumeration and
# coverage fell ~990 -> 3 rows/cycle for 15 hours. Cadence never faltered,
# so _BFRESH and _BCONT read green throughout. These drive the check that
# reads CONTENT rather than cadence.

_BTRUNC = "breadth universe enumerated exhaustively over last 24h"


def _breadth_cycle_records(db, ages_min, truncated=False, universe=8718, picked=1000):
    """Seed one `breadth_cycles` row per entry, `ages_min` minutes before NOW."""
    store = Store(db)
    for a in ages_min:
        store.insert_breadth_cycle(
            NOW - timedelta(minutes=a),
            universe,
            picked,
            picked,
            truncated,
            5.0,
        )
    store.close()


def test_exhaustive_breadth_enumeration_passes(tmp_path):
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycle_records(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    assert _BTRUNC not in failed


def test_a_truncated_walk_fails_while_cadence_reads_green(tmp_path):
    """THE 2026-09-06 REGRESSION, end to end. Every cycle lands exactly on
    schedule with rows in it, so freshness and continuity — the only two
    breadth checks that existed — both PASS. The tape is nonetheless a head
    slice of an unranked enumeration. Only the truncation check can say so."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycle_records(
        db, [5 * i for i in range(0, 24 * 12)], truncated=True, universe=60000, picked=3
    )
    failed = _run(None, tmp_path, archive=db)
    assert _BTRUNC in failed
    assert _BFRESH not in failed and _BCONT not in failed, (
        "the cadence checks must still read green — that is why this check exists"
    )


def test_one_truncated_cycle_is_already_a_failure(tmp_path):
    """No rate threshold: a single truncated walk makes that cycle's ranking
    unsound, and a 'mostly fine' ranking is not a thing."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycle_records(db, [5 * i for i in range(1, 24 * 12)])
    _breadth_cycle_records(db, [0], truncated=True, universe=60000, picked=3)
    failed = _run(None, tmp_path, archive=db)
    assert _BTRUNC in failed


def test_truncation_outside_the_window_is_not_todays_problem(tmp_path):
    """A healed flood must clear, or the check latches and stops being read."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycle_records(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycle_records(db, [26 * 60], truncated=True, universe=60000, picked=3)
    failed = _run(None, tmp_path, archive=db)
    assert _BTRUNC not in failed


def test_an_archive_predating_the_cycle_table_is_unmeasured_not_green(tmp_path, capsys):
    """`breadth_cycles` landed after `breadth_snapshots`. An archive with a
    breadth tape but no cycle records has not been checked, and must say so
    rather than bank a free pass (mistakes #28)."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert _BTRUNC not in failed
    assert f"WATCH {_BTRUNC}" in out
    assert f"PASS  {_BTRUNC}" not in out


def test_never_enabled_breadth_says_nothing_about_truncation(tmp_path, capsys):
    """Breadth is default-disabled; the guard on an empty tape must cover
    this check too, or installing nothing starts reporting a fault."""
    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert _BTRUNC not in failed and _BTRUNC not in out


def test_an_archive_without_the_cycle_table_does_not_abort_the_run(tmp_path, capsys):
    """QA is READ-ONLY and cannot create the table it reads, so between
    promoting this check and breadth's next 5-min cycle the table is absent.
    An unguarded query raises CatalogException and kills every OTHER check in
    the run — a new check that can take down the suite is worse than the gap
    it closes. Reproduces the real archive state measured 2026-09-07."""
    import duckdb

    db = tmp_path / "a.duckdb"
    _cycles(db, [5 * i for i in range(0, 24 * 12)])
    _breadth_cycles(db, [5 * i for i in range(0, 24 * 12)])
    con = duckdb.connect(str(db))
    con.execute("DROP TABLE breadth_cycles")
    con.close()

    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert _BTRUNC not in failed
    assert "no breadth_cycles table" in out
    assert _BFRESH not in failed and _BCONT not in failed, (
        "the rest of the archive section must still have run"
    )


def test_server_unsubscribed_ack_is_benign(tmp_path):
    """Live 2026-09-17 07:34Z: Kalshi's Thursday maintenance sent a books
    `unsubscribed` ack that streamd never asked for. It is a control frame,
    not an unparsed data frame, and dead-air gap-marks what it costs, so
    it must not red QA. `something_new` in the test above stays the
    control that the check still fires."""
    store = _stream_with_books(
        tmp_path / "s.duckdb",
        [(_book_frame("delta", 1, "0.40", "1.00"), NOW - timedelta(minutes=30))],
    )
    store.append_events(
        parse_message(_void_frame("unsubscribed", 2), NOW - timedelta(minutes=29))[0]
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "void frames are known types" not in failed


# --- capture-gap budget -----------------------------------------------------
#
# `stream_gaps` rows excuse the seq check, the book reconstruction and the
# replay windows; these are the tests for the only reader of how much they
# excuse. See qa.CAPTURE_GAP_BUDGET_MIN.

THU = datetime(2026, 9, 17)  # a Thursday, matching KALSHI_MAINT_DOW


def _gap_db(path, gaps):
    store = _fresh_stream(path)
    for venue, channel, a, b, reason in gaps:
        store.append_gap(venue, channel, a, b, reason)
    store.flush()
    return qa._connect_ro(str(path))


def test_maintenance_overlap_counts_only_the_in_window_part():
    # Wed 23:00Z -> Thu 08:00Z: 9h of gap, 2h of it inside 06-10Z.
    got = qa.maintenance_overlap_s(THU - timedelta(hours=1), THU + timedelta(hours=8))
    assert got == pytest.approx(2 * 3600)


def test_gap_opening_before_the_window_is_not_excused_wholesale():
    # THE MUTANT THIS KILLS: excusing a gap because `start.weekday()` is
    # Thursday. This one opens at 05:00Z Thursday, an hour before the window,
    # and only its last 30 minutes are maintenance.
    a, b = THU + timedelta(hours=5), THU + timedelta(hours=6.5)
    assert qa.maintenance_overlap_s(a, b) == pytest.approx(1800)


def test_a_wednesday_gap_of_the_same_clock_hours_is_never_excused():
    wed = THU - timedelta(days=1)
    assert qa.maintenance_overlap_s(wed + timedelta(hours=6), wed + timedelta(hours=10)) == 0.0


def test_the_window_follows_the_venues_eastern_clock_across_dst():
    # mistakes #182: the closure is published as 03:00-05:00 US Eastern, so
    # it is 07-09Z in summer and 08-10Z after the fall-back. A constant
    # 06-10Z excused 06-07Z of open market on 2026-11-05 and nothing after
    # the 10:00Z reopen.
    edt, est = datetime(2026, 9, 17), datetime(2026, 11, 12)  # both Thursdays
    day = timedelta(days=1)
    assert qa.kalshi_closure_windows(edt, edt + day, 0) == [
        (edt + timedelta(hours=7), edt + timedelta(hours=9))
    ]
    assert qa.kalshi_closure_windows(est, est + day, 0) == [
        (est + timedelta(hours=8), est + timedelta(hours=10))
    ]
    # The excuse is the closure plus an hour each side: 06-10Z, then 07-11Z.
    assert qa.kalshi_closure_windows(edt, edt + day) == [
        (edt + timedelta(hours=6), edt + timedelta(hours=10))
    ]
    h = lambda a, b: qa.maintenance_overlap_s(est + timedelta(hours=a), est + timedelta(hours=b))  # noqa: E731
    assert h(6, 7) == 0.0  # open market under EST: no longer excused
    assert h(10, 11) == pytest.approx(3600)  # the reopen bleed: now excused
    assert h(0, 24) == pytest.approx(4 * 3600)


def test_a_window_is_found_from_either_edge_and_only_on_thursday():
    est = datetime(2026, 11, 12)
    assert qa.kalshi_closure_windows(est + timedelta(hours=11), est + timedelta(hours=30)) == []
    assert len(qa.kalshi_closure_windows(est - timedelta(days=8), est + timedelta(days=1))) == 2
    wed = est - timedelta(days=1)
    assert qa.kalshi_closure_windows(wed, wed + timedelta(hours=23)) == []


def test_maintenance_storm_does_not_trip_the_budget(tmp_path):
    # The real 09-17 shape: dozens of short gaps across 07-09Z, 61 minutes of
    # books capture lost. Every minute is inside the window, so nothing is
    # budgeted -- but the minutes are still reported.
    storm = [
        (
            "kalshi",
            "books",
            THU + timedelta(hours=7, minutes=2 * i),
            THU + timedelta(hours=7, minutes=2 * i + 2),
            "dead_air",
        )
        for i in range(30)
    ]
    conn = _gap_db(tmp_path / "s.duckdb", storm)
    load = qa._capture_gap_minutes(conn, THU + timedelta(hours=10), 26.0)
    conn.close()
    budgeted, maint, downtime = load["books"]
    assert budgeted == 0.0
    assert maint == pytest.approx(60.0)
    assert downtime == 0.0


def test_a_long_non_maintenance_gap_is_budgeted(tmp_path):
    # The 2026-07-20 shape: a multi-hour degradation on a Monday.
    mon = THU - timedelta(days=3)
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [
            (
                "kalshi",
                "books",
                mon + timedelta(hours=4),
                mon + timedelta(hours=5, minutes=3),
                "dead_air",
            )
        ],
    )
    load = qa._capture_gap_minutes(conn, mon + timedelta(hours=6), 26.0)
    conn.close()
    assert load["books"][0] == pytest.approx(63.0)
    assert load["books"][1] == 0.0


def test_one_outage_written_as_several_rows_counts_once(tmp_path):
    # The real 2026-09-22 04:11Z shape: streamd writes dead_air, reconnect
    # and seq_reset rows over (nearly) the same span. THE MUTANT THIS KILLS:
    # summing the rows, which read 83.8 books minutes against a true 34.9.
    mon = THU - timedelta(days=3)
    t0 = mon + timedelta(hours=4, minutes=11)
    rows = [
        ("kalshi", "books", t0, t0 + timedelta(minutes=14.3), "dead_air"),
        ("kalshi", "books", t0, t0 + timedelta(minutes=14.5), "reconnect"),
        ("kalshi", "books", t0, t0 + timedelta(minutes=14.5), "seq_reset"),
        # A second, disjoint outage still adds its own length.
        ("kalshi", "books", t0 + timedelta(minutes=24), t0 + timedelta(minutes=42), "reconnect"),
        ("kalshi", "books", t0 + timedelta(minutes=24), t0 + timedelta(minutes=42), "seq_reset"),
    ]
    conn = _gap_db(tmp_path / "s.duckdb", rows)
    load = qa._capture_gap_minutes(conn, mon + timedelta(hours=6), 26.0)
    conn.close()
    assert load["books"][0] == pytest.approx(14.5 + 18.0)
    assert load["trades"] == (0.0, 0.0, 0.0)


def test_overlapping_rows_inside_maintenance_are_reported_once(tmp_path):
    # The maintenance minutes are REPORTED every run, so they must merge too.
    a, b = THU + timedelta(hours=7), THU + timedelta(hours=7, minutes=20)
    rows = [("kalshi", "books", a, b, r) for r in ("dead_air", "reconnect", "seq_reset")]
    conn = _gap_db(tmp_path / "s.duckdb", rows)
    load = qa._capture_gap_minutes(conn, THU + timedelta(hours=10), 26.0)
    conn.close()
    assert load["books"] == (0.0, pytest.approx(20.0), 0.0)


def test_capture_gap_is_clipped_to_the_window(tmp_path):
    # A 10h outage whose last 30 minutes fall inside the window contributes
    # 30 minutes, not 600. Without clipping a single old outage would keep
    # failing this rolling check long after it ended.
    now = THU - timedelta(days=2)  # Tuesday, no maintenance anywhere near
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [
            (
                "kalshi",
                "books",
                now - timedelta(hours=36),
                now - timedelta(hours=26) + timedelta(minutes=30),
                "dead_air",
            )
        ],
    )
    load = qa._capture_gap_minutes(conn, now, 26.0)
    conn.close()
    assert load["books"][0] == pytest.approx(30.0)


def test_other_venues_do_not_consume_the_kalshi_budget(tmp_path):
    # polymarket reconnects are the largest gap source in the archive (807
    # minutes over 21 days, measured 09-17) and say nothing about kalshi.
    tue = THU - timedelta(days=2)
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [("polymarket", "market", tue + timedelta(hours=1), tue + timedelta(hours=4), "reconnect")],
    )
    load = qa._capture_gap_minutes(conn, tue + timedelta(hours=5), 26.0)
    conn.close()
    assert load["books"][0] == 0.0
    assert load["trades"][0] == 0.0


# --- EXP-1387: the daemon's own death was filtered out of the population ---
#
# `_capture_gap_minutes` read `venue='kalshi' AND channel IN ('books','trades')`
# -- every one of those rows written by a LIVING daemon about one of its own
# connections. `mark_startup_gap` writes the row that says the daemon was DEAD
# under `venue='*', channel='*'`, so the check whose whole subject is the
# VOLUME of capture loss could not see the largest kind. Replayed over 83
# slots: 2026-07-21 reported books 9.5 / trades 16.1 and PASSED across a
# 17-hour outage that is really 1,029.6 / 1,036.2.


def test_daemon_downtime_consumes_the_budget_on_every_channel(tmp_path):
    # THE MUTANT THIS KILLS: dropping `OR venue = '*'` from the row read.
    # A dead daemon covers nothing, so the minutes land on BOTH channels --
    # the seq check twenty lines up has always excused on `venue = '*'` for
    # exactly this reason.
    mon = THU - timedelta(days=3)
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [("*", "*", mon + timedelta(hours=3), mon + timedelta(hours=4), "daemon_start")],
    )
    load = qa._capture_gap_minutes(conn, mon + timedelta(hours=6), 26.0)
    conn.close()
    for channel in ("books", "trades"):
        budgeted, maint, downtime = load[channel]
        assert budgeted == pytest.approx(60.0), channel
        assert maint == 0.0
        assert downtime == pytest.approx(60.0)


def test_the_17h_outage_that_used_to_read_as_a_clean_day(tmp_path):
    # The real 2026-07-20 10:24Z -> 07-21 03:23Z shape, as the 07-21 10:00Z
    # window saw it: a coverage-wide row plus the handful of channel-scoped
    # minutes that WERE counted. Before this fix the window read 9.5 minutes
    # and passed; the outage must now trip the budget.
    now = THU - timedelta(days=2)  # Tuesday, nowhere near maintenance
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [
            ("*", "*", now - timedelta(hours=24), now - timedelta(hours=7), "daemon_start"),
            (
                "kalshi",
                "books",
                now - timedelta(hours=2),
                now - timedelta(hours=2) + timedelta(minutes=9.5),
                "reconnect",
            ),
        ],
    )
    load = qa._capture_gap_minutes(conn, now, 26.0)
    conn.close()
    assert load["books"][0] == pytest.approx(17 * 60 + 9.5)
    assert load["books"][0] > qa.CAPTURE_GAP_BUDGET_MIN
    assert load["trades"][0] == pytest.approx(17 * 60)


def test_downtime_overlapping_a_channel_row_is_counted_once_and_attributed(tmp_path):
    # The 2026-08-21 shape, which is why this was invisible for so long: a
    # daemon killed and restarted in a loop ALSO emits channel-scoped rows, so
    # that outage tripped the budget while the cleanly-stopped ones did not.
    # The overlap must not double-count, and `downtime` is the intersection --
    # not the wide row's own length, which would exceed the budgeted total.
    mon = THU - timedelta(days=3)
    t0 = mon + timedelta(hours=2)
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [
            ("*", "*", t0, t0 + timedelta(minutes=40), "daemon_start"),
            (
                "kalshi",
                "books",
                t0 + timedelta(minutes=30),
                t0 + timedelta(minutes=50),
                "reconnect",
            ),
        ],
    )
    load = qa._capture_gap_minutes(conn, mon + timedelta(hours=6), 26.0)
    conn.close()
    budgeted, maint, downtime = load["books"]
    assert budgeted == pytest.approx(50.0)
    assert maint == 0.0
    assert downtime == pytest.approx(40.0)
    assert downtime <= budgeted


def test_downtime_inside_the_maintenance_window_is_excused_like_any_gap(tmp_path):
    # The wide row is not a special class of evidence -- it is measured by the
    # same rules. A restart inside Kalshi's Thursday storm costs nothing.
    conn = _gap_db(
        tmp_path / "s.duckdb",
        [("*", "*", THU + timedelta(hours=7), THU + timedelta(hours=7.5), "daemon_start")],
    )
    load = qa._capture_gap_minutes(conn, THU + timedelta(hours=10), 26.0)
    conn.close()
    assert load["books"] == (0.0, pytest.approx(30.0), 0.0)


def test_the_downtime_term_reaches_the_rendered_detail_line(tmp_path, capsys):
    # #95's rule: a term added to a block is only measured if the renderer
    # prints it. This one has a single hand-written renderer, so assert the
    # STRING, and perturb -- the same archive with the wide row removed must
    # print a different line.
    store = _fresh_stream(tmp_path / "s.duckdb")
    store.append_gap("*", "*", NOW - timedelta(hours=6), NOW, "daemon_start")
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    out = capsys.readouterr().out
    assert qa.CAPTURE_GAP_CHECK in failed
    line = next(ln for ln in out.splitlines() if qa.CAPTURE_GAP_CHECK in ln)
    assert "daemon downtime" in line
    # Six hours ending NOW overlaps Kalshi's Thursday storm on Thursday
    # mornings, and that overlap is excused (red every Thursday ~07-15Z
    # while this asserted a bare 360.0, first seen 2026-10-08).
    naive = NOW.replace(tzinfo=None)  # qa's window math is naive UTC
    expected = 360.0 - qa.maintenance_overlap_s(naive - timedelta(hours=6), naive) / 60
    assert f"{expected:.1f} daemon downtime" in line, line


# -- the books figure by shard (2026-11-22) ---------------------------------
# `books 62.1 min ... OVER books` was 45.4 min of ONE shard out of 22 and
# 7.5 min of the channel; the union could not say which.

WED = THU - timedelta(days=1)  # no venue maintenance: every minute is budgeted


def _shard_db(path, gaps):
    store = _fresh_stream(path)
    for venue, channel, a, b, shard in gaps:
        store.append_gap(venue, channel, a, b, "reconnect", shard)
    store.flush()
    return qa._connect_ro(str(path))


def _at(h, m=0):
    return WED + timedelta(hours=h, minutes=m)


def test_books_shard_split_separates_one_shard_from_the_channel(tmp_path):
    conn = _shard_db(
        tmp_path / "s.duckdb",
        [
            ("kalshi", "books", _at(10), _at(10, 10), 5),  # 10 min of its own
            ("kalshi", "books", _at(10, 5), _at(10, 8), 3),  # 3 of them shared
            ("kalshi", "books", _at(12), _at(12, 4), 5),  # 4 more, alone
            ("*", "*", _at(14), _at(14, 2), None),  # the daemon was down
        ],
    )
    now = WED + timedelta(hours=20)
    split = qa._books_shard_split(conn, now, 26.0)
    budgeted = qa._capture_gap_minutes(conn, now, 26.0)["books"][0]
    conn.close()
    alone, together, worst, worst_min, n = split
    assert alone == pytest.approx(11.0)  # 10 - 3 shared + 4
    assert together == pytest.approx(5.0)  # 3 shared + 2 of downtime
    assert (worst, n) == (5, 2)
    assert worst_min == pytest.approx(14.0)
    # The two parts are the budgeted figure, not a second opinion on it.
    assert alone + together == pytest.approx(budgeted)


def test_a_whole_channel_row_over_one_shard_is_not_that_shard_alone(tmp_path):
    # THE MUTANT THIS KILLS: weighting a whole-channel span as one shard. A
    # daemon-down row and an unsharded books row each overlap a single
    # shard's gap here; with weight 1 the first reads as "alone" wherever
    # the shard is not also out.
    conn = _shard_db(
        tmp_path / "s.duckdb",
        [
            ("kalshi", "books", _at(10), _at(10, 6), 7),
            ("*", "*", _at(10, 4), _at(10, 9), None),
            ("kalshi", "books", _at(11), _at(11, 3), None),  # pre-shard row
        ],
    )
    alone, together, worst, worst_min, n = qa._books_shard_split(
        conn, WED + timedelta(hours=20), 26.0
    )
    conn.close()
    assert alone == pytest.approx(4.0)  # 10:00-10:04 only
    assert together == pytest.approx(8.0)  # 10:04-10:09 and 11:00-11:03
    assert (worst, n) == (7, 1)
    assert worst_min == pytest.approx(6.0)


def test_books_shard_split_excuses_maintenance_and_ignores_other_channels(tmp_path):
    conn = _shard_db(
        tmp_path / "s.duckdb",
        [
            # Thursday 06:30-07:30Z: the last 30 min is Kalshi's closure.
            ("kalshi", "books", THU + timedelta(hours=6.5), THU + timedelta(hours=7.5), 2),
            ("kalshi", "trades", THU + timedelta(hours=3), THU + timedelta(hours=4), None),
            ("kalshi", "ticker", THU + timedelta(hours=3), THU + timedelta(hours=4), None),
        ],
    )
    now = THU + timedelta(hours=10)
    split = qa._books_shard_split(conn, now, 26.0)
    budgeted = qa._capture_gap_minutes(conn, now, 26.0)["books"][0]
    conn.close()
    assert split[0] == pytest.approx(budgeted)
    assert split[0] < 60.0  # some of the hour was excused
    assert split[1] == 0.0  # the trades hour is not books' "whole channel"


def test_no_shard_scoped_row_prints_no_shard_clause(tmp_path):
    conn = _shard_db(tmp_path / "s.duckdb", [("*", "*", _at(10), _at(11), None)])
    assert qa._books_shard_split(conn, WED + timedelta(hours=20), 26.0) is None
    conn.close()
    assert qa.books_shard_clause(None) == ""


def test_the_shard_split_reaches_the_rendered_detail_line(tmp_path, capsys):
    # #95: assert the STRING the check prints, and perturb it -- every field
    # of the split must move the line.
    store = _fresh_stream(tmp_path / "s.duckdb")
    naive = NOW.replace(tzinfo=None)
    store.append_gap("kalshi", "books", NOW - timedelta(minutes=50), NOW, "reconnect", 5)
    store.flush()
    _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if qa.CAPTURE_GAP_CHECK in ln)
    alone = 50.0 - qa.maintenance_overlap_s(naive - timedelta(minutes=50), naive) / 60
    want = qa.books_shard_clause((alone, 0.0, 5, alone, 1))
    assert want and want in line, line
    assert line.index("books ") < line.index(want) < line.index("trades ")
    base = (1.0, 2.0, 3, 4.0, 5)
    seen = {qa.books_shard_clause(base)}
    for i in range(len(base)):
        bumped = tuple(v + 1 if j == i else v for j, v in enumerate(base))
        seen.add(qa.books_shard_clause(bumped))
    assert len(seen) == len(base) + 1


def test_capture_gap_budget_trips_through_qa_stream(tmp_path):
    # Six hours ending now. The maintenance window is four hours wide, so
    # this exceeds the 30-minute budget on EVERY day of the week and at every
    # hour -- the assertion does not depend on when the suite runs.
    store = _fresh_stream(tmp_path / "s.duckdb")
    store.append_gap("kalshi", "books", NOW - timedelta(hours=6), NOW, "dead_air")
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert qa.CAPTURE_GAP_CHECK in failed


def test_healthy_stream_reports_the_capture_gap_check(tmp_path):
    # It must EXECUTE on a clean archive, not merely fail to fail: a check
    # that never runs is invisible to `qa_prior_run`'s healed-set logic.
    _fresh_stream(tmp_path / "s.duckdb")
    qa._ran.clear()
    _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert qa.CAPTURE_GAP_CHECK in qa._ran


def test_bad_trade_domain_trips_the_domain_check(tmp_path):
    """The FAIL arm of `trade price/qty domains`, which the whole suite drove
    green 29 times and red zero times until this test (mistakes #85, the
    verdict-reachability audit in tests/verdict_audit.py).

    Written through `append_trades` rather than by raw INSERT because that is
    the reachability question worth asking: nothing between the wire and the
    table validates the domain -- `StreamStore._insert` executes the values it
    is handed -- so a venue that starts quoting a settled market at 0.0, or a
    parser that reads a size field as zero, lands exactly this row.
    """
    from hyxlab.streamstore import StreamTrade

    store = _fresh_stream(tmp_path / "s.duckdb")
    store.append_trades(
        [StreamTrade("kalshi", "M1", NOW, NOW, price=0.0, qty=0.0, taker_side="yes", seq=2)]
    )
    store.flush()
    failed = _run(None, tmp_path, stream=tmp_path / "s.duckdb")
    assert "trade price/qty domains" in failed


def test_mirror_violation_trips_the_mirror_invariant(tmp_path):
    """The FAIL arm of `kalshi mirror invariant` — 55 greens and no reds in
    the suite before this test, same audit as above.

    Kalshi runs ONE mirrored book, so `no_ask != 1 - yes_bid` is never
    opportunity; it means the pipeline corrupted quote fields. The row goes in
    through `insert_snapshots`, which is the only path production uses and
    which checks nothing about the relationship — a swapped side or a unit
    slip in `collector/venues/kalshi.py` writes it unchallenged.
    """
    from hyxlab.models import Snapshot

    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_snapshots(
        [
            Snapshot(
                venue="kalshi",
                market_id="M1",
                ts=NOW,
                yes_bid=0.44,
                yes_ask=0.46,
                no_bid=0.54,
                no_ask=0.99,  # mirror says 0.56
                yes_bid_size=1,
                yes_ask_size=1,
                no_bid_size=1,
                no_ask_size=1,
            )
        ]
    )
    store.log_sweep("KXTEST", NOW, NOW, 1, 1, "ok")
    store.close()
    assert "kalshi mirror invariant" in _run(None, tmp_path, archive=db)


def _nws_rows(store, ages_min_by_station):
    """One forecast row per station, fetched `ages_min` minutes ago."""
    from hyxlab.models import Forecast

    store.insert_forecasts(
        [
            Forecast(
                station=st,
                fetched_at=NOW - timedelta(minutes=age),
                target_date=NOW.date(),
                high_f=70,
            )
            for st, age in ages_min_by_station.items()
        ]
    )


def test_one_stale_nws_station_trips_the_per_station_check(tmp_path, capsys):
    """Regression class (2026-10-22, mistakes #133): AUS pulled nothing for
    19 ticks behind a per-station except while the table-wide freshness and
    continuity checks read green off the other four stations."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _nws_rows(store, {"NYC": 2, "CHI": 3, "AUS": 95})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    out = capsys.readouterr().out
    assert "nws stations each fresh (< 20 min old)" in failed
    assert "nws forecasts fresh (< 20 min old)" not in failed  # the blind spot, pinned
    # `NOW` is fixed at import, so the row has aged by however long the suite
    # has run since -- 5+ min on a full run (the 9[5-9] pattern this carried
    # read `100 min` under an 8.5-min suite, 2026-11-09). Bound it by the
    # clock, not by a literal.
    aged_min = 95 + (datetime.now(UTC) - NOW).total_seconds() / 60
    m = re.search(r"STALE AUS (\d+) min", out)
    assert m, out
    assert 95 <= int(m.group(1)) <= aged_min + 1, (m.group(0), aged_min)


def test_all_nws_stations_fresh_passes_the_per_station_check(tmp_path):
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _nws_rows(store, {"NYC": 2, "CHI": 3, "AUS": 4})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "nws stations each fresh (< 20 min old)" not in failed


def test_nws_station_removed_a_day_ago_is_not_owed(tmp_path):
    """A station dropped from the watchlist ages out after 24h rather than
    failing QA forever; the owed set is the last day's pullers."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    _nws_rows(store, {"NYC": 2, "DEN": 25 * 60})
    store.close()
    failed = _run(None, tmp_path, archive=db)
    assert "nws stations each fresh (< 20 min old)" not in failed


# --- poly trade tail freshness (Data API v1 retired 2026-11-03) ----------


def _poly_archive_with_tail(tmp_path, tail_age_h: float):
    """Fresh poly prices (the sibling check stays green) plus one polymarket
    tail print `tail_age_h` old."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.insert_poly_prices([("t0", "pm0", "yes", NOW - timedelta(hours=2), 0.5)])
    store.insert_trades(
        [
            (
                "polymarket",
                "pm0",
                "tx:tok:0.5:1",
                NOW - timedelta(hours=tail_age_h),
                0.5,
                1.0,
                "yes",
                False,
            )
        ]
    )
    store.close()
    return db


def test_a_sweep_that_archived_no_trades_reds_the_tail_check(tmp_path):
    """2026-11-03: every tail stopped on HTTP 410, 0 trades archived, the done
    line said `errors: 0` and `poly prices fresh` stayed green -- prices are
    a different endpoint. One dead run reads ~25.5h here (measured 25.6h at
    the 10:03Z QA, which the first 36h budget PASSED)."""
    db = _poly_archive_with_tail(tmp_path, 25.5)
    failed = _run(None, tmp_path, archive=db)
    assert "poly trade tail fresh (< 20h old)" in failed
    assert "poly prices fresh (< 30h old)" not in failed


def test_a_tail_inside_the_daily_cadence_passes(tmp_path):
    """A clean day's newest print lags the 10:00Z QA by 1.5-6h: the open
    segment is fetched first and flushed as it goes."""
    db = _poly_archive_with_tail(tmp_path, 6.0)
    failed = _run(None, tmp_path, archive=db)
    assert "poly trade tail fresh (< 20h old)" not in failed
