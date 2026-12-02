"""Cross-venue locked-edge arithmetic, on synthetic books only.

The registration (`docs/hyxpredict/prereg_xvenue_fed_decision.md`) is
frozen before any archived price is read, so everything here is built by
hand: the point is that the scorer's numbers are provable without the
data it will one day be pointed at.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from hyxlab.fees import FeeModel, kalshi_model
from hyxlab.streamstore import BookEvent
from simulator import xvenue
from simulator.xvenue import Bucket, Gap, Point, PolyBooks

T0 = datetime(2026, 12, 3, 12, 0, 0)
K_FEE = kalshi_model("quadratic_with_maker_fees", 1.0)
P_FEE = FeeModel("poly-econ", taker_factor=0.01, maker_factor=0.0)
FREE = FeeModel("free", taker_factor=0.0, maker_factor=0.0)
B = Bucket("hold", "KX-H0", "0xcond", "tok-yes", "tok-no")


def t(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def k(ts, kind, side, price, qty, *, seq=1, sid=1, market="KX-H0") -> BookEvent:
    return BookEvent("kalshi", market, ts, None, sid, seq, kind, side, price, qty)


def p(ts, kind, side, price, qty, *, token="tok-no") -> BookEvent:
    return BookEvent("polymarket", token, ts, None, None, None, kind, side, price, qty)


# -- books ---------------------------------------------------------------


def test_poly_delta_is_an_absolute_size_and_zero_removes_the_level():
    books = PolyBooks()
    books.apply_group("tok", [p(t(0), "snap", "ask", 0.40, 50), p(t(0), "snap", "ask", 0.41, 70)])
    books.apply_group("tok", [p(t(1), "delta", "ask", 0.40, 20)])
    assert books.asks("tok") == [(0.40, 20), (0.41, 70)]  # replaced, not 50 + 20
    books.apply_group("tok", [p(t(2), "delta", "ask", 0.40, 0)])
    assert books.asks("tok") == [(0.41, 70)]


def test_poly_book_is_unknown_until_an_image_and_an_image_replaces():
    books = PolyBooks()
    books.apply_group("tok", [p(t(0), "delta", "ask", 0.40, 20)])
    assert books.asks("tok") is None
    books.apply_group("tok", [p(t(1), "snap", "ask", 0.40, 50)])
    books.apply_group("tok", [p(t(2), "snap", "ask", 0.45, 5)])
    assert books.asks("tok") == [(0.45, 5)]


def test_poly_empty_image_is_a_known_empty_book():
    books = PolyBooks()
    books.apply_group("tok", [p(t(0), "snap", "ask", 0.40, 50)])
    books.apply_group("tok", [p(t(1), "void", "book", 0.0, 0.0)])
    assert books.asks("tok") == []
    books.apply_group("tok", [p(t(2), "void", "tick_size_change", 0.0, 0.0)])
    assert books.asks("tok") == []  # any other void carries no book meaning


def test_poly_two_sizes_for_one_level_at_one_instant_make_the_book_unknown():
    books = PolyBooks()
    books.apply_group("tok", [p(t(0), "snap", "ask", 0.40, 50)])
    books.apply_group("tok", [p(t(1), "delta", "ask", 0.40, 20), p(t(1), "delta", "ask", 0.40, 30)])
    assert books.asks("tok") is None and books.ambiguous == 1
    books.apply_group("tok", [p(t(2), "snap", "ask", 0.42, 9)])
    assert books.asks("tok") == [(0.42, 9)]


def test_kalshi_asks_mirror_the_opposite_sides_bids():
    events = [k(t(0), "snap", "no", 0.55, 100), k(t(0), "snap", "no", 0.50, 40)]
    events += [k(t(0), "snap", "yes", 0.40, 10)]
    rep = xvenue.BookReplayer()
    for e in events:
        rep.apply(e)
    assert xvenue.kalshi_asks(rep, "KX-H0", "yes") == [(0.45, 100), (0.50, 40)]
    assert xvenue.kalshi_asks(rep, "KX-H0", "no") == [(0.60, 10)]
    assert xvenue.kalshi_asks(rep, "KX-OTHER", "yes") is None


# -- one lock at one instant ----------------------------------------------


def test_walk_takes_levels_in_order_and_refuses_a_thin_ladder():
    asks = [(0.40, 30), (0.42, 100)]
    assert xvenue.walk(asks, 100) == [(0.40, 30), (0.42, 70)]
    assert xvenue.walk(asks, 131) is None
    assert xvenue.walk([], 1) is None and xvenue.walk(None, 1) is None


def test_lock_edge_is_the_dollar_minus_both_legs_and_both_fees():
    # Kalshi YES 100 @ 0.45, Polymarket NO 100 @ 0.52: gross 3.0c.
    # Kalshi fee ceil(0.07 * 100 * .45 * .55 = 1.7325) = $1.74;
    # Polymarket fee 0.01 * 100 * .52 * .48 = $0.2496.
    covered, edge = xvenue.lock_state([(0.45, 100)], [(0.52, 100)], 100, K_FEE, P_FEE)
    assert covered
    assert edge == pytest.approx((100 - 45 - 1.74 - 52 - 0.2496) / 100)
    assert xvenue.lock_state([(0.45, 100)], [(0.52, 100)], 100, FREE, FREE)[1] == pytest.approx(
        0.03
    )


def test_kalshi_fee_is_rounded_up_per_level_filled():
    one = xvenue.leg_cost([(0.45, 100)], K_FEE)
    two = xvenue.leg_cost([(0.45, 50), (0.45, 50)], K_FEE)
    assert one == pytest.approx(45 + 1.74)
    assert two == pytest.approx(45 + 0.87 + 0.87)  # ceil(0.86625) twice


def test_unknown_book_is_uncovered_and_a_thin_book_is_covered_with_no_lock():
    assert xvenue.lock_state(None, [(0.5, 100)], 100, FREE, FREE) == (False, None)
    assert xvenue.lock_state([(0.4, 100)], None, 100, FREE, FREE) == (False, None)
    assert xvenue.lock_state([(0.4, 99)], [(0.5, 100)], 100, FREE, FREE) == (True, None)


# -- the timeline ----------------------------------------------------------


def _seed(ts) -> list[BookEvent]:
    """Both books known: Kalshi YES ask 0.45 x100 / NO ask 0.60 x100;
    Polymarket NO ask 0.52 x100 / YES ask 0.47 x100."""
    return [
        k(ts, "snap", "no", 0.55, 100),
        k(ts, "snap", "yes", 0.40, 100),
        p(ts, "snap", "ask", 0.52, 100, token="tok-no"),
        p(ts, "snap", "ask", 0.47, 100, token="tok-yes"),
    ]


def _timeline(events, gaps=()):
    return xvenue.timeline(events, gaps, [B], qty=100, k_fee=FREE, p_fee=FREE)


def test_timeline_evaluates_once_per_instant_after_every_row_of_it():
    out = _timeline(_seed(t(0)))
    yes_no, no_yes = (out[lock] for lock in B.locks())
    assert [(pt.ts, pt.covered) for pt in yes_no] == [(t(0), True)]
    assert yes_no[0].edge == pytest.approx(0.03)  # 1 - 0.45 - 0.52
    assert no_yes[0].edge == pytest.approx(-0.07)  # 1 - 0.60 - 0.47


def test_timeline_records_changes_only_and_only_for_the_touched_bucket():
    events = _seed(t(0))
    events.append(k(t(5), "delta", "yes", 0.30, 7, seq=2))  # deep level: no lock moves
    events.append(p(t(9), "delta", "ask", 0.52, 0, token="tok-no"))  # the NO offer is pulled
    out = _timeline(events)
    yes_no = out[B.locks()[0]]
    assert [(pt.ts, pt.covered, pt.edge) for pt in yes_no[1:]] == [(t(9), True, None)]
    assert len(out[B.locks()[1]]) == 1


def test_a_gap_wipes_its_venue_at_its_start_not_at_the_next_event():
    events = _seed(t(0)) + [p(t(600), "snap", "ask", 0.52, 100, token="tok-no")]
    events.append(p(t(600), "snap", "ask", 0.47, 100, token="tok-yes"))
    out = _timeline(events, [Gap(t(60), "polymarket")])
    yes_no = out[B.locks()[0]]
    assert [(pt.ts, pt.covered) for pt in yes_no] == [(t(0), True), (t(60), False), (t(600), True)]
    assert xvenue.covered_seconds(xvenue.clip(yes_no, t(0), t(700)), t(700)) == 160.0


def test_a_kalshi_gap_on_another_shard_leaves_the_book_known():
    events = _seed(t(0))  # the Kalshi image arrives on sid 1 = shard 0
    out = _timeline(events + [k(t(90), "delta", "yes", 0.30, 1, seq=2)], [Gap(t(60), "kalshi", 5)])
    assert [pt.covered for pt in out[B.locks()[0]]] == [True]
    out = _timeline(events + [k(t(90), "delta", "yes", 0.30, 1, seq=2)], [Gap(t(60), "kalshi", 0)])
    assert [pt.covered for pt in out[B.locks()[0]]] == [True, False]


def test_a_daemon_start_gap_wipes_both_venues_and_a_trailing_gap_is_applied():
    out = _timeline(_seed(t(0)), [Gap(t(30), "*")])
    assert [(pt.ts, pt.covered) for pt in out[B.locks()[0]]] == [(t(0), True), (t(30), False)]


def test_clip_carries_the_state_in_force_at_the_window_start():
    pts = [Point(t(0), True, 0.02), Point(t(50), True, None), Point(t(500), False, None)]
    assert xvenue.clip(pts, t(10), t(100)) == [Point(t(10), True, 0.02), Point(t(50), True, None)]
    assert xvenue.clip(pts, t(-5), t(20)) == [Point(t(-5), False, None), Point(t(0), True, 0.02)]
    assert xvenue.clip([], t(0), t(9)) == [Point(t(0), False, None)]
    # a change exactly AT the start is the starting state, not a second point
    assert xvenue.clip(pts, t(0), t(20)) == [Point(t(0), True, 0.02)]


# -- opportunities ---------------------------------------------------------

KW = {"theta": 0.01, "persist": timedelta(seconds=2), "cooldown": timedelta(seconds=60)}


def test_a_run_shorter_than_the_persistence_is_not_an_opportunity():
    pts = [Point(t(0), True, 0.02), Point(t(1.9), True, 0.0), Point(t(10), True, 0.02)]
    pts.append(Point(t(12), True, -0.01))
    opps = xvenue.opportunities("hold:x", pts, t(100), **KW)
    assert [(o.start, o.end, o.runs) for o in opps] == [(t(10), t(12), 1)]


def test_the_threshold_is_inclusive_and_the_peak_is_the_best_edge_in_the_run():
    pts = [Point(t(0), True, 0.01), Point(t(3), True, 0.04), Point(t(5), True, 0.0099)]
    (opp,) = xvenue.opportunities("hold:x", pts, t(100), **KW)
    assert (opp.start, opp.end, opp.peak, opp.bucket) == (t(0), t(5), 0.04, "hold")


def test_runs_inside_the_cooldown_merge_and_runs_outside_it_do_not():
    pts = [
        Point(t(0), True, 0.02),
        Point(t(5), True, 0.0),
        Point(t(64), True, 0.03),  # 59 s after the first run ended: same opportunity
        Point(t(70), True, 0.0),
        Point(t(130), True, 0.02),  # 60 s after: a new one
        Point(t(140), False, None),
    ]
    opps = xvenue.opportunities("hold:x", pts, t(1000), **KW)
    assert [(o.start, o.end, o.runs, o.peak) for o in opps] == [
        (t(0), t(70), 2, 0.03),
        (t(130), t(140), 1, 0.02),
    ]


def test_a_run_open_at_the_window_end_closes_there_and_uncovered_time_breaks_a_run():
    pts = [Point(t(0), True, 0.02), Point(t(1), False, None), Point(t(1.5), True, 0.02)]
    opps = xvenue.opportunities("hold:x", pts, t(10), **KW)
    assert [(o.start, o.end) for o in opps] == [(t(1.5), t(10))]
    assert xvenue.opportunities("hold:x", pts, t(3), **KW) == []  # 1.5 s left: too short
