"""The poly sweep asks price history 20 tokens to a request (`PricePlan`),
behind `PRICES_BATCH` (2026-12-05, shipped off).

A batch starts at the oldest watermark among its tokens, so everything below
is about a token getting exactly the points a request from its OWN watermark
would have returned -- and about the ways a batch can fail to say so: a
refusal, a token with no watermark to start from, a point the batch dropped.
"""

from __future__ import annotations

import time
import zlib
from datetime import UTC, datetime, timedelta

import pytest

from collector import poly_sweep as ps

NOW = datetime(2026, 12, 5, 4, 15, tzinfo=UTC)
NOW_S = int(NOW.timestamp())
DAY = NOW.toordinal()
FIRST_S = NOW_S - ps.FIRST_SEEN_DAYS * 86400
SPAN = ps.polyprices.BATCH_MAX_SPAN_S
_REAL_TIME = time.time


def _cond(i: int, *, rotation: bool = False) -> str:
    """A market id whose rotation day is (or is not) NOW's."""
    n = 0
    while True:
        c = f"0x{i:03d}{n:03d}"
        if (
            zlib.crc32(c.encode()) % ps.FULL_TAIL_EVERY_DAYS == DAY % ps.FULL_TAIL_EVERY_DAYS
        ) is rotation:
            return c
        n += 1


def _wm(hours_ago: float) -> datetime:
    return (NOW - timedelta(hours=hours_ago)).replace(tzinfo=None)


def _pts(*ts: int) -> list[dict]:
    return [{"t": t, "p": 0.5} for t in ts]


@pytest.fixture
def venue(monkeypatch):
    """Stub both endpoints: `batch` maps token -> points (`refuse` refuses
    every request, `refuse_at` the request with that index), `single` maps
    token -> points; calls are recorded. The clock stands a minute after NOW:
    a batch's span is measured to the fetch, and a fixed NOW against the real
    clock would grow a second chunk two weeks after this file was written."""
    v = {
        "batch": {},
        "single": {},
        "batch_calls": [],
        "batch_ends": [],
        "single_calls": [],
        "refuse": False,
        "refuse_at": None,
    }

    def prices_batch(tokens, start, end=None, session=None):
        v["batch_calls"].append((list(tokens), start))
        v["batch_ends"].append(end)
        if v["refuse"] or v["refuse_at"] == len(v["batch_calls"]) - 1:
            return None
        return {t: [h for h in v["batch"].get(t, []) if start <= h["t"] <= end] for t in tokens}

    def prices_history_range(token, start, session=None):
        v["single_calls"].append((token, start))
        return [h for h in v["single"].get(token, []) if h["t"] >= start]

    monkeypatch.setattr(ps.polyprices, "prices_batch", prices_batch)
    monkeypatch.setattr(ps.poly, "prices_history_range", prices_history_range)
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps.time, "time", lambda: float(NOW_S + 60))
    return v


def test_the_switch_ships_off():
    """Flipped by hand after the 12-06 done line is read and a rehearsal."""
    assert ps.PRICES_BATCH is False


def test_batches_fill_in_loop_order_and_a_markets_two_tokens_stay_together():
    markets = [(_cond(i), (f"y{i}", f"n{i}")) for i in range(25)]
    wms = {t: _wm(20) for _, pair in markets for t in pair}
    plan = ps.PricePlan(markets, wms, NOW)
    assert [len(tokens) for _, tokens in plan.batches] == [20, 20, 10]
    assert plan.batches[0][1][:4] == ["y0", "n0", "y1", "n1"]
    assert all(plan.batch_of[f"y{i}"] == plan.batch_of[f"n{i}"] for i in range(25))


def test_a_market_that_does_not_fit_opens_the_next_batch_whole():
    markets = [(_cond(i), (f"y{i}", f"n{i}")) for i in range(11)]
    wms = {t: _wm(20) for _, pair in markets for t in pair}
    wms["n0"] = _wm(24 * 30)  # too old to batch: 19 tokens, then a pair
    plan = ps.PricePlan(markets, wms, NOW)
    assert [len(tokens) for _, tokens in plan.batches] == [19, 2]
    assert plan.batches[1][1] == ["y10", "n10"]


def test_a_batch_starts_one_second_after_the_oldest_watermark_among_its_tokens():
    markets = [(_cond(0), ("y0", "n0")), (_cond(1), ("y1", "n1"))]
    wms = {"y0": _wm(20), "n0": _wm(26), "y1": _wm(21), "n1": _wm(19)}
    plan = ps.PricePlan(markets, wms, NOW)
    assert plan.batches == [(NOW_S - 26 * 3600 + 1, ["y0", "n0", "y1", "n1"])]


def test_a_token_with_an_old_watermark_is_not_batched():
    markets = [(_cond(0), ("old", "old2")), (_cond(1), ("edge", "ok"))]
    wms = {
        "old": _wm(24 * 13 + 1),
        "old2": _wm(24 * 40),
        "edge": (NOW - timedelta(seconds=ps.PRICE_BATCH_MAX_AGE_S)).replace(tzinfo=None),
        "ok": _wm(20),
    }
    plan = ps.PricePlan(markets, wms, NOW)
    assert plan.batches == [(NOW_S - ps.PRICE_BATCH_MAX_AGE_S + 1, ["edge", "ok"])]
    assert "old" not in plan.batch_of and "old2" not in plan.batch_of
    assert plan.block()["first_tokens"] == 0


def test_first_seen_tokens_are_batched_apart_from_watermarked_ones():
    """A first-seen batch costs a request per 14-day chunk, so a token with
    a watermark must never ride in one -- and the two kinds interleave in
    loop order without closing each other's batch."""
    markets = [
        (_cond(0), ("y0", "n0")),  # watermarked
        (_cond(1), ("y1", "n1")),  # first seen
        (_cond(2), ("y2", "n2")),  # one of each
        (_cond(3), ("y3", "n3")),  # first seen
    ]
    wms = {"y0": _wm(20), "n0": _wm(21), "y2": _wm(22)}
    plan = ps.PricePlan(markets, wms, NOW)
    assert plan.batches == [
        (NOW_S - 22 * 3600 + 1, ["y0", "n0", "y2"]),
        (FIRST_S, ["y1", "n1", "n2", "y3", "n3"]),
    ]
    blk = plan.block()
    assert (blk["planned_tokens"], blk["first_tokens"]) == (8, 5)


def test_a_token_two_markets_name_is_planned_once():
    """Planned again it would sit in its batch twice and count against the
    twenty a request may name."""
    markets = [(_cond(0), ("shared", "n0")), (_cond(1), ("shared", "n1"))]
    assert ps.PricePlan(markets, {}, NOW).batches == [(FIRST_S, ["shared", "n0", "n1"])]
    wms = {"shared": _wm(20), "n0": _wm(20), "n1": _wm(20)}
    plan = ps.PricePlan(markets, wms, NOW)
    assert [tokens for _, tokens in plan.batches] == [["shared", "n0", "n1"]]


def test_first_seen_batches_hold_twenty_tokens_and_keep_a_market_whole():
    markets = [(_cond(i), (f"y{i}", f"n{i}")) for i in range(11)]
    markets.insert(5, (_cond(99), ("solo", "wm")))
    plan = ps.PricePlan(markets, {"wm": _wm(20)}, NOW)
    first = [tokens for start, tokens in plan.batches if start == FIRST_S]
    assert [len(t) for t in first] == [19, 4]
    assert all(plan.batch_of[f"y{i}"] == plan.batch_of[f"n{i}"] for i in range(11))


def test_a_first_seen_batch_starts_where_the_market_fetch_starts_its_tokens(venue, monkeypatch):
    """`_fetch_market` hands a token with no watermark a start of its own;
    the batch must begin at or before it, or the oldest points are cut."""
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(
        ps.poly, "price_rows", lambda token, cond, outcome, hist: [(token, h["t"]) for h in hist]
    )
    c0 = _cond(0)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {}, NOW)
    venue["batch"] = {"y0": _pts(FIRST_S, NOW_S - 5), "n0": _pts(FIRST_S + 1)}
    batch = _batch()
    ps._fetch_market(None, {}, c0, ("y0", "n0"), {}, NOW, batch, _Tails(), plan)
    assert batch["prices"] == [("y0", FIRST_S), ("y0", NOW_S - 5), ("n0", FIRST_S + 1)]
    assert venue["single_calls"] == []


def test_a_first_seen_batch_is_one_request_per_fourteen_day_chunk(venue):
    """62 days are five windows -- the ones `prices_history_range` walks for
    one token -- each asked once for all twenty, and a token's list is the
    chunks' lists in order, a boundary point repeated as the single path
    repeats it."""
    c0, c1 = _cond(0), _cond(1)
    plan = ps.PricePlan([(c0, ("y0", "n0")), (c1, ("y1", "n1"))], {}, NOW)
    edge = FIRST_S + SPAN
    venue["batch"] = {
        "y0": _pts(FIRST_S, edge - 1, edge, FIRST_S + 3 * SPAN + 7, NOW_S),
        "n0": _pts(FIRST_S + 4 * SPAN + 1),
    }
    got = plan.history(None, "y0", c0, FIRST_S)
    assert [h["t"] for h in got] == [FIRST_S, edge - 1, edge, edge, FIRST_S + 3 * SPAN + 7, NOW_S]
    assert plan.history(None, "n0", c0, FIRST_S) == _pts(FIRST_S + 4 * SPAN + 1)
    assert plan.history(None, "y1", c1, FIRST_S) == []
    end = NOW_S + 60
    assert [start for _, start in venue["batch_calls"]] == [FIRST_S + k * SPAN for k in range(5)]
    assert venue["batch_ends"] == [FIRST_S + (k + 1) * SPAN for k in range(4)] + [end]
    assert all(tokens == ["y0", "n0", "y1", "n1"] for tokens, _ in venue["batch_calls"])
    blk = plan.block()
    assert (blk["batches"], blk["requests"], blk["batched_tokens"]) == (1, 5, 3)
    assert blk["points"] == 7 and venue["single_calls"] == []


def test_a_watermarked_batch_is_still_one_request(venue):
    c0 = _cond(0)
    wms = {"y0": (NOW - timedelta(seconds=ps.PRICE_BATCH_MAX_AGE_S)).replace(tzinfo=None)}
    plan = ps.PricePlan([(c0, ("y0", "n0"))], wms | {"n0": _wm(20)}, NOW)
    plan.history(None, "y0", c0, NOW_S - ps.PRICE_BATCH_MAX_AGE_S + 1)
    assert len(venue["batch_calls"]) == 1 and plan.block()["requests"] == 1
    assert venue["batch_ends"] == [NOW_S + 60]


def test_a_refused_chunk_refuses_the_whole_first_seen_batch(venue):
    """Three chunks answered and the fourth refused is not three chunks of
    history: every token goes to the single path, whole, and the fifth
    chunk is not asked."""
    c0 = _cond(0)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {}, NOW)
    venue["refuse_at"] = 3
    venue["batch"] = {"y0": _pts(FIRST_S + 5)}
    venue["single"] = {"y0": _pts(FIRST_S + 5, NOW_S - 9), "n0": _pts(NOW_S - 8)}
    assert plan.history(None, "y0", c0, FIRST_S) == _pts(FIRST_S + 5, NOW_S - 9)
    assert plan.history(None, "n0", c0, FIRST_S) == _pts(NOW_S - 8)
    assert len(venue["batch_calls"]) == 4
    blk = plan.block()
    assert (blk["batches"], blk["requests"]) == (1, 4)
    assert (blk["fallback_batches"], blk["fallback_tokens"], blk["single_tokens"]) == (1, 2, 2)
    assert blk["batched_tokens"] == 0 and blk["points"] == 0


def test_a_first_seen_token_is_audited_on_its_markets_rotation_day(venue):
    c0 = _cond(0, rotation=True)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {}, NOW)
    old = FIRST_S + 2 * SPAN + 11
    venue["batch"] = {"y0": _pts(old)}
    venue["single"] = {"y0": _pts(FIRST_S + 3, old), "n0": []}
    got = plan.history(None, "y0", c0, FIRST_S)
    assert [h["t"] for h in got] == [FIRST_S + 3, old]
    blk = plan.block()
    assert (blk["audit_tokens"], blk["audit_points"], blk["audit_missed"]) == (1, 2, 1)


def test_one_request_serves_every_token_of_the_batch_each_from_its_own_start(venue):
    c0, c1 = _cond(0), _cond(1)
    wms = {"y0": _wm(20), "n0": _wm(26), "y1": _wm(21), "n1": _wm(19)}
    plan = ps.PricePlan([(c0, ("y0", "n0")), (c1, ("y1", "n1"))], wms, NOW)
    own = NOW_S - 20 * 3600 + 1
    venue["batch"] = {"y0": _pts(own - 3600, own - 1, own, own + 3600), "n0": _pts(own)}
    assert plan.history(None, "y0", c0, own) == _pts(own, own + 3600)
    assert plan.history(None, "n0", c0, NOW_S - 26 * 3600 + 1) == _pts(own)
    assert plan.history(None, "y1", c1, NOW_S - 21 * 3600 + 1) == []
    assert len(venue["batch_calls"]) == 1 and venue["single_calls"] == []
    blk = plan.block()
    assert (blk["batches"], blk["requests"], blk["batched_tokens"], blk["points"]) == (1, 1, 3, 3)
    assert blk["planned_tokens"] == 4 and blk["single_tokens"] == 0


def test_a_token_outside_the_plan_is_asked_singly(venue):
    c0 = _cond(0)
    old = NOW_S - 30 * 86400 + 1
    plan = ps.PricePlan([(c0, ("old", "ok"))], {"ok": _wm(20), "old": _wm(24 * 30)}, NOW)
    venue["single"] = {"old": _pts(NOW_S - 100)}
    assert plan.history(None, "old", c0, old) == _pts(NOW_S - 100)
    assert venue["single_calls"] == [("old", old)] and venue["batch_calls"] == []
    assert plan.block()["single_tokens"] == 1


def test_a_refused_batch_sends_each_of_its_tokens_to_the_single_endpoint(venue):
    c0 = _cond(0)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {"y0": _wm(20), "n0": _wm(20)}, NOW)
    start = NOW_S - 20 * 3600 + 1
    venue["refuse"] = True
    venue["single"] = {"y0": _pts(start + 5), "n0": _pts(start + 6)}
    assert plan.history(None, "y0", c0, start) == _pts(start + 5)
    assert plan.history(None, "n0", c0, start) == _pts(start + 6)
    assert len(venue["batch_calls"]) == 1  # refused once, not re-asked per token
    blk = plan.block()
    assert (blk["fallback_batches"], blk["fallback_tokens"], blk["single_tokens"]) == (1, 2, 2)
    assert blk["batched_tokens"] == 0


def test_on_its_rotation_day_a_token_is_asked_both_ways_and_a_dropped_point_is_counted(
    venue, monkeypatch, capsys
):
    c0 = _cond(0, rotation=True)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {"y0": _wm(20), "n0": _wm(20)}, NOW)
    start = NOW_S - 20 * 3600 + 1
    monkeypatch.setattr(ps.time, "time", lambda: float(NOW_S))
    settled = NOW_S - ps.AUDIT_SETTLE_S
    # The batch lacks one settled point the single holds, holds one the
    # single lacks, and the single's newest point is inside the settle.
    venue["batch"] = {"y0": _pts(start, start + 7200), "n0": _pts(start)}
    venue["single"] = {"y0": _pts(start, start + 3600, settled + 1), "n0": _pts(start)}
    got = plan.history(None, "y0", c0, start)
    assert sorted(h["t"] for h in got) == [start, start + 3600, start + 7200, settled + 1]
    assert plan.history(None, "n0", c0, start) == _pts(start)
    blk = plan.block()
    assert (blk["audit_tokens"], blk["audit_points"], blk["audit_missed"]) == (2, 3, 1)
    assert blk["batch_extra"] == 1
    assert "price-batch AUDIT: token y0" in capsys.readouterr().out
    assert [t for t, _ in venue["single_calls"]] == ["y0", "n0"]


def test_off_its_rotation_day_a_batched_token_costs_no_single_request(venue):
    c0 = _cond(0, rotation=False)
    plan = ps.PricePlan([(c0, ("y0", "n0"))], {"y0": _wm(20), "n0": _wm(20)}, NOW)
    plan.history(None, "y0", c0, NOW_S - 20 * 3600 + 1)
    assert venue["single_calls"] == [] and plan.block()["audit_tokens"] == 0


def _batch():
    return {"prices": [], "trades": [], "tail_stops": []}


class _Tails:
    def tail(self, sess, cond):
        return []


def _fetch_one(monkeypatch, prices):
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(
        ps.poly, "price_rows", lambda token, cond, outcome, hist: [(token, h["t"]) for h in hist]
    )
    batch = _batch()
    c0 = _cond(0)
    wms = {"y0": _wm(20), "n0": _wm(20)}
    plan = ps.PricePlan([(c0, ("y0", "n0"))], wms, NOW) if prices else None
    ps._fetch_market(None, {}, c0, ("y0", "n0"), wms, NOW, batch, _Tails(), plan)
    return batch


def test_with_no_price_plan_each_token_is_asked_singly_as_before(venue, monkeypatch):
    start = NOW_S - 20 * 3600 + 1
    venue["single"] = {"y0": _pts(start), "n0": _pts(start + 1)}
    batch = _fetch_one(monkeypatch, prices=False)
    assert batch["prices"] == [("y0", start), ("n0", start + 1)]
    assert venue["single_calls"] == [("y0", start), ("n0", start)] and venue["batch_calls"] == []


def test_with_a_price_plan_the_market_fetch_takes_its_points_from_the_batch(venue, monkeypatch):
    start = NOW_S - 20 * 3600 + 1
    venue["batch"] = {"y0": _pts(start), "n0": _pts(start + 1)}
    batch = _fetch_one(monkeypatch, prices=True)
    assert batch["prices"] == [("y0", start), ("n0", start + 1)]
    assert len(venue["batch_calls"]) == 1 and venue["single_calls"] == []


def _run_sweep(monkeypatch, tmp_path, venue, on: bool):
    conds = [_cond(i) for i in range(12)]
    opened = [{"conditionId": c, "pair": (f"y{i}", f"n{i}")} for i, c in enumerate(conds)]
    # The sweep reads the real clock, so its watermarks are a day old by
    # that clock, not by NOW's.
    monkeypatch.setattr(ps.time, "time", _REAL_TIME)
    recent = (datetime.now(UTC) - timedelta(hours=20)).replace(tzinfo=None)
    wms = {t: recent for m in opened[:10] for t in m["pair"]}

    class _Store:
        def poly_price_watermarks(self):
            return wms

        def close(self):
            pass

    monkeypatch.setattr(ps, "PRICES_BATCH", on)
    monkeypatch.setattr(
        ps.poly, "iter_markets_by_volume", lambda *a, **k: [] if k.get("closed") else list(opened)
    )
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: m["pair"])
    monkeypatch.setattr(ps.poly, "gamma_market_info", lambda m: (m["conditionId"],))
    monkeypatch.setattr(
        ps.poly, "price_rows", lambda token, cond, outcome, hist: [(token, h["t"]) for h in hist]
    )
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: [])
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(ps, "_flush", lambda db, batch: None)
    monkeypatch.setattr(ps, "_open", lambda db: _Store())
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    return ps.sweep("unused.duckdb", min_volume=0.0)


def test_the_sweep_with_the_switch_off_builds_no_plan_and_asks_no_batch(
    venue, monkeypatch, tmp_path, capsys
):
    totals = _run_sweep(monkeypatch, tmp_path, venue, on=False)
    assert "prices_batch" not in totals and venue["batch_calls"] == []
    assert len(venue["single_calls"]) == 24
    assert "price plan" not in capsys.readouterr().out


def test_the_sweep_hands_first_seen_tokens_the_start_the_plan_batches_them_from(
    venue, monkeypatch, tmp_path
):
    """Two of the twelve markets have no watermark: their four tokens come
    back from the first-seen batch's five chunk requests and from no single
    request, which needs the sweep's start for them to be the plan's."""
    totals = _run_sweep(monkeypatch, tmp_path, venue, on=True)
    blk = totals["prices_batch"]
    assert (blk["first_tokens"], blk["requests"]) == (4, 1 + 5)
    firsts = [start for tokens, start in venue["batch_calls"] if tokens[0] == "y10"]
    assert len(firsts) == 5 and firsts[1] - firsts[0] == SPAN
    asked_singly = {t for t, _ in venue["single_calls"]}
    rotation = {
        t
        for t in ("y10", "n10", "y11", "n11")
        if zlib.crc32(_cond(int(t[1:])).encode()) % ps.FULL_TAIL_EVERY_DAYS
        == datetime.now(UTC).toordinal() % ps.FULL_TAIL_EVERY_DAYS
    }
    assert asked_singly & {"y10", "n10", "y11", "n11"} == rotation


def test_the_sweep_with_the_switch_on_asks_two_batches_for_twelve_markets(
    venue, monkeypatch, tmp_path, capsys
):
    totals = _run_sweep(monkeypatch, tmp_path, venue, on=True)
    blk = totals["prices_batch"]
    assert (blk["planned_tokens"], blk["batches"], blk["batched_tokens"]) == (24, 2, 24)
    assert len(venue["batch_calls"]) == 1 + 5
    # Only rotation-day markets cost a single request each way.
    assert len(venue["single_calls"]) == blk["audit_tokens"]
    assert (
        "[poly] price plan: 24 token(s) in 2 batch(es) of 24 to fetch"
        f" (4 of them first seen, asked {ps.FIRST_SEEN_DAYS} d back)"
    ) in capsys.readouterr().out
