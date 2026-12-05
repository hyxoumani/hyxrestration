"""The poly sweep walks an open market's prints SINCE the run that last
fetched it, 20 markets to a request, instead of its whole tail (2026-12-05).

Measured 2026-12-04: the open segment fetched 4,390,886 tail prints in
~11,700 requests to insert the day's new ones -- ~3% of them. The venue has
no `since` for a market's tape, so the stop is the client's, and everything
below is about the ways a client-side stop can be wrong: a walk that did not
reach its cutoff, a market whose archive has a hole BELOW its newest print
(a tail that stopped early), a market no run fetched, and the standing
full-tail rotation that bounds whatever is left.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from collector import poly_sweep as ps
from collector.venues import polymarket as poly
from collector.venues import polymarket_tail as polytail
from hyxlab.store import Store

T = 1_796_000_000  # an epoch second; rows are stamped relative to it


def _trade(cond: str, ts: int, n: int = 0) -> dict:
    return {
        "condition_id": cond,
        "transaction_hash": f"0x{cond}{ts}{n}",
        "token_id": "tok",
        "price": 0.5,
        "size": 2.0,
        "timestamp": ts,
        "side": "BUY",
        "outcome": "Yes",
    }


def _page(trades, next_cursor=None):
    return {
        "data": trades,
        "pagination": {"has_more": next_cursor is not None, "next_cursor": next_cursor},
    }


class _Feed:
    """`/v2/trades` keyed by (the `condition` asked for, cursor)."""

    def __init__(self, pages, status=429):
        self.pages = pages
        self.status = status
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        assert url.endswith("/v2/trades"), url
        self.calls.append(dict(params))
        body = self.pages[(params["condition"], params.get("cursor"))]
        status = self.status if "data" not in body else 200

        class R:
            status_code = status

            def json(self):
                return body

        return R()


# --- the client's merged walk -------------------------------------------------


def test_the_walk_asks_for_every_market_in_one_request_at_the_page_size():
    feed = _Feed({("a,b", None): _page([_trade("a", T)])})
    polytail.trades_since(["a", "b"], T - 10, session=feed)
    assert feed.calls == [{"condition": "a,b", "limit": polytail.SINCE_PAGE}]


def test_the_walk_stops_at_the_first_page_holding_a_print_older_than_the_cutoff():
    feed = _Feed(
        {
            ("a,b", None): _page([_trade("a", T), _trade("b", T - 5)], "c1"),
            ("a,b", "c1"): _page([_trade("a", T - 10), _trade("b", T - 11)], "c2"),
            # never asked for: the page before it already crossed the cutoff
        }
    )
    rows, how, n_req = polytail.trades_since(["a", "b"], T - 10, session=feed)
    assert (how, n_req, len(rows)) == ("cutoff", 2, 4)


def test_a_print_stamped_exactly_at_the_cutoff_does_not_end_the_walk():
    """Timestamps are whole seconds: a page ending ON the cutoff may be cut
    mid-second, and the rest of that second is on the next page."""
    feed = _Feed(
        {
            ("a", None): _page([_trade("a", T - 10, 0)], "c1"),
            ("a", "c1"): _page([_trade("a", T - 10, 1), _trade("a", T - 11)], "c2"),
        }
    )
    rows, how, _ = polytail.trades_since(["a"], T - 10, session=feed)
    assert (how, len(rows)) == ("cutoff", 3)


def test_the_end_of_the_tape_is_a_complete_answer():
    feed = _Feed({("a", None): _page([_trade("a", T)])})
    assert polytail.trades_since(["a"], T - 10, session=feed)[1] == "end"
    feed = _Feed({("a", None): {"data": None, "pagination": {}}})
    assert polytail.trades_since(["a"], T - 10, session=feed) == ([], "end", 1)


def test_a_body_that_is_not_a_page_is_a_stop_and_records_no_tail_stop():
    """The per-market stop ledger stays per market: the caller falls back to
    single tails, and THOSE record a stop if they stop."""
    poly.reset_retry_counts()
    feed = _Feed(
        {("a,b", None): _page([_trade("a", T)], "c1"), ("a,b", "c1"): {"error": "rate limited"}}
    )
    rows, how, n_req = polytail.trades_since(["a", "b"], T - 10, session=feed)
    assert (how, n_req, len(rows)) == ("stopped", 2, 1)
    assert poly.take_tail_stops() == []
    assert poly.retry_counts()["tail_truncated"] == 0


def test_a_walk_that_never_reaches_its_cutoff_is_deep_not_complete():
    pages = {("a", None): _page([_trade("a", T)], "c0")}
    for i in range(5):
        pages[("a", f"c{i}")] = _page([_trade("a", T, i + 1)], f"c{i + 1}")
    rows, how, n_req = polytail.trades_since(["a"], T - 10, session=_Feed(pages), max_pages=3)
    assert (how, n_req, len(rows)) == ("deep", 3, 3)


# --- which markets may be walked ----------------------------------------------

FLOOR = datetime(2026, 12, 4, 4, 15)


def _since_cond(day: int) -> str:
    """An id whose rotation day is not `day`."""
    return next(
        c
        for c in (f"0x{i:04x}" for i in range(100))
        if ps.tail_mode(c, FLOOR, None, set(), day) == "since"
    )


def test_a_market_no_run_fetched_takes_the_full_tail():
    assert ps.tail_mode("0xa", None, None, set(), 0) == "full_new"


def test_a_tail_stop_at_or_after_the_last_fetch_owes_the_full_tail():
    """The hole a stop leaves is BELOW the newest archived print; a walk from
    the floor would sit above it for good."""
    c = _since_cond(3)
    assert ps.tail_mode(c, FLOOR, FLOOR + timedelta(hours=2), set(), 3) == "full_owed"
    assert ps.tail_mode(c, FLOOR, FLOOR, set(), 3) == "full_owed"


def test_a_stop_an_earlier_run_left_is_paid_once_a_later_run_fetched():
    c = _since_cond(3)
    assert ps.tail_mode(c, FLOOR, FLOOR - timedelta(hours=20), set(), 3) == "since"


def test_a_market_archived_as_resolved_is_not_walked_from_a_skip_rows_floor():
    c = _since_cond(3)
    assert ps.tail_mode(c, FLOOR, None, {c}, 3) == "full_resolved"


def test_every_market_takes_its_full_tail_exactly_one_day_of_the_cycle():
    for c in (f"0x{i:04x}" for i in range(50)):
        modes = [ps.tail_mode(c, FLOOR, None, set(), d) for d in range(ps.FULL_TAIL_EVERY_DAYS)]
        assert sorted(modes) == ["full_rotation"] + ["since"] * (ps.FULL_TAIL_EVERY_DAYS - 1)


def test_the_floors_are_each_markets_newest_run_inside_the_lookback(tmp_path):
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        now = datetime(2026, 12, 5, 4, 15, tzinfo=UTC)
        day = timedelta(days=1)
        naive = now.replace(tzinfo=None)
        store.insert_poly_stats(
            [
                ("m1", now - day, 1.0, 1.0),
                ("m1", now - 2 * day, 1.0, 1.0),
                ("m2", now - 3 * day, 1.0, 1.0),
                ("old", now - (ps.SINCE_LOOKBACK_DAYS + 1) * day, 1.0, 1.0),
            ]
        )
        store.insert_poly_tail_stops([("m2", naive - 2 * day, 500, 429)])
        floors, stops = ps.tail_floors(store, now)
        assert floors == {"m1": naive - day, "m2": naive - 3 * day}
        assert stops == {"m2": naive - 2 * day}
    finally:
        store.close()


def test_unreadable_floors_send_every_market_to_the_full_tail(capsys):
    class _Conn:
        def execute(self, *a, **k):
            raise duckdb.Error("no such table")

    class _Broken:
        conn = _Conn()

    class _NoArchive:
        pass

    now = datetime(2026, 12, 5, 4, 15, tzinfo=UTC)
    assert ps.tail_floors(_Broken(), now) == ({}, {})
    assert ps.tail_floors(_NoArchive(), now) == ({}, {})
    assert "tail floors unreadable, full tail for every market" in capsys.readouterr().out
    plan = ps.TailPlan(["a", "b"], {}, {}, set(), now)
    assert plan.block()["markets"]["full_new"] == 2 and plan.batches == []


# --- the plan -----------------------------------------------------------------

NOW = datetime(2026, 12, 5, 4, 15, tzinfo=UTC)
DAY = NOW.toordinal()
CUTOFF = int(FLOOR.replace(tzinfo=UTC).timestamp()) - ps.SINCE_MARGIN_S


def _conds(n: int, mode: str = "since") -> list[str]:
    out = []
    i = 0
    while len(out) < n:
        c = f"0x{i:05x}"
        if ps.tail_mode(c, FLOOR, None, set(), DAY) == mode:
            out.append(c)
        i += 1
    return out


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    tails: list[str] = []
    walks: list[tuple[list[str], int]] = []
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: tails.append(cond) or [])
    return tails, walks


def test_batches_hold_at_most_twenty_markets_that_share_a_floor(quiet):
    conds = _conds(45)
    other = FLOOR - timedelta(days=1)
    floors = dict.fromkeys(conds, FLOOR) | {conds[7]: other}
    plan = ps.TailPlan(conds, floors, {}, set(), NOW)
    sizes = sorted(len(b[1]) for b in plan.batches)
    assert sizes == [1, 4, 20, 20]
    lone = plan.batches[plan.batch_of[conds[7]]]
    assert lone == (int(other.replace(tzinfo=UTC).timestamp()) - ps.SINCE_MARGIN_S, [conds[7]])
    assert {b[0] for b in plan.batches if b is not lone} == {CUTOFF}


def test_a_batch_is_walked_once_and_its_rows_go_to_the_market_they_name(quiet, monkeypatch):
    tails, _ = quiet
    a, b, c = _conds(3)
    asked: list[tuple] = []

    def since(conds, cutoff, session=None, max_pages=0):
        asked.append((tuple(conds), cutoff, max_pages))
        return [_trade(a, T, 0), _trade(c, T, 1), _trade(a, T - 1, 2)], "cutoff", 2

    monkeypatch.setattr(ps.polytail, "trades_since", since)
    plan = ps.TailPlan([a, b, c], dict.fromkeys([a, b, c], FLOOR), {}, set(), NOW)
    got = {m: plan.tail(None, m) for m in (a, b, c)}
    assert asked == [((a, b, c), CUTOFF, ps.SINCE_MAX_PAGES)]
    assert [len(got[m]) for m in (a, b, c)] == [2, 0, 1]
    assert {r[1] for r in got[a]} == {a} and got[c][0][1] == c
    assert tails == []  # no single tail for a walked market
    blk = plan.block()
    assert (blk["batches"], blk["requests"], blk["prints"]) == (1, 2, 3)


def test_a_retried_fetch_gets_the_same_rows_again(quiet, monkeypatch):
    """`OutagePause.run` re-runs a market's fetch after deleting its rows from
    the batch; the walk's rows must still be there."""
    (a,) = _conds(1)
    monkeypatch.setattr(ps.polytail, "trades_since", lambda *x, **k: ([_trade(a, T)], "end", 1))
    plan = ps.TailPlan([a], {a: FLOOR}, {}, set(), NOW)
    assert plan.tail(None, a) == plan.tail(None, a) != []


@pytest.mark.parametrize("how", ["stopped", "deep"])
def test_a_walk_short_of_its_cutoff_sends_every_member_to_its_own_tail(quiet, monkeypatch, how):
    tails, _ = quiet
    conds = _conds(3)
    monkeypatch.setattr(
        ps.polytail, "trades_since", lambda *x, **k: ([_trade(conds[0], T)], how, 1)
    )
    plan = ps.TailPlan(conds, dict.fromkeys(conds, FLOOR), {}, set(), NOW)
    assert [plan.tail(None, m) for m in conds] == [[], [], []]  # the partial rows are not used
    assert tails == conds
    blk = plan.block()
    assert (blk[f"fallback_{how}"], blk["fallback_markets"], blk["batches"]) == (1, 3, 1)


def test_a_market_outside_the_plan_takes_the_full_tail(quiet):
    tails, _ = quiet
    plan = ps.TailPlan([], {}, {}, set(), NOW)
    plan.tail(None, "closed-market")
    assert tails == ["closed-market"]


def test_the_switch_off_restores_the_full_tail_for_every_market(quiet, monkeypatch):
    tails, _ = quiet
    monkeypatch.setattr(ps, "SINCE_WALK", False)
    conds = _conds(3)
    plan = ps.TailPlan(conds, dict.fromkeys(conds, FLOOR), {}, set(), NOW)
    for m in conds:
        plan.tail(None, m)
    assert tails == conds and plan.batches == []


def test_a_rotation_day_market_is_walked_and_tailed_and_the_two_are_compared(monkeypatch, capsys):
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    (r,) = _conds(1, "full_rotation")
    (s,) = _conds(1)
    walk_at = CUTOFF + 86_400.0
    monkeypatch.setattr(ps.time, "time", lambda: walk_at)
    settled = int(walk_at) - ps.AUDIT_SETTLE_S
    in_both = _trade(r, CUTOFF + 50, 0)
    walk_only = _trade(r, CUTOFF + 60, 1)  # past the tail's 3,000, say
    tail_only = _trade(r, CUTOFF + 70, 2)  # inside the window: the walk MISSED it
    too_new = _trade(r, settled + 5, 3)  # landed after the walk: not a miss
    too_old = _trade(r, CUTOFF - 5, 4)  # below the window: not the walk's to return
    monkeypatch.setattr(
        ps.polytail, "trades_since", lambda *x, **k: ([in_both, walk_only], "cutoff", 1)
    )
    monkeypatch.setattr(
        ps.poly,
        "trades_tail",
        lambda cond, session=None: [in_both, tail_only, too_new, too_old] if cond == r else [],
    )
    plan = ps.TailPlan([r, s], dict.fromkeys([r, s], FLOOR), {}, set(), NOW)
    rows = plan.tail(None, r)
    ids = [x[2] for x in rows]
    assert len(ids) == len(set(ids)) == 5  # the tail's four and the walk's extra, none twice
    blk = plan.block()
    assert (blk["audit_markets"], blk["audit_prints"], blk["audit_missed"]) == (1, 2, 1)
    assert blk["markets"] == {
        "since": 1,
        "full_rotation": 1,
        "full_new": 0,
        "full_owed": 0,
        "full_resolved": 0,
        "closed_walked": 0,
    }
    assert blk["walk_extra"] == 1  # what the tail's cap would have dropped
    assert "since-walk AUDIT" in capsys.readouterr().out


# --- the closed segment: walked AND tailed (CLOSED_WALK) ------------------------


def _closed_plan(monkeypatch, how="cutoff", flag=True):
    """One open market and one closed, same floor; the closed one's walk
    holds a print its (capped) tail does not."""
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps, "CLOSED_WALK", flag)
    (o,) = _conds(1)
    k = "0xclosed"
    asked: list[tuple] = []
    tails: list[str] = []
    in_tail, past_cap = _trade(k, CUTOFF + 50, 0), _trade(k, CUTOFF + 40, 1)

    def since(conds, cutoff, session=None, max_pages=0):
        asked.append((tuple(conds), max_pages))
        return ([in_tail, past_cap] if conds == [k] else []), how, 3

    monkeypatch.setattr(ps.polytail, "trades_since", since)
    monkeypatch.setattr(
        ps.poly,
        "trades_tail",
        lambda cond, session=None: tails.append(cond) or ([in_tail] if cond == k else []),
    )
    plan = ps.TailPlan([o], {o: FLOOR, k: FLOOR}, {}, set(), NOW, closed=[k, "0xno-floor"])
    return plan, o, k, asked, tails


def test_a_closed_market_is_walked_in_a_batch_of_its_own_and_tailed_and_joined(monkeypatch):
    plan, o, k, asked, tails = _closed_plan(monkeypatch)
    rows = plan.tail(None, k)
    assert asked == [((k,), ps.SINCE_MAX_PAGES_CLOSED)]  # not in the open market's batch
    assert tails == [k]
    assert sorted(r[2] for r in rows) == sorted({r[2] for r in rows}) and len(rows) == 2
    blk = plan.block()
    assert blk["markets"]["closed_walked"] == 1
    assert (blk["closed_batches"], blk["closed_requests"], blk["closed_prints"]) == (1, 3, 2)
    assert blk["walk_extra"] == 1
    assert (blk["batches"], blk["requests"], blk["prints"]) == (0, 0, 0)  # the open walk's own


@pytest.mark.parametrize("how", ["stopped", "deep"])
def test_a_closed_walk_cut_short_keeps_its_prints_and_is_not_audited(monkeypatch, how):
    """The rows are real prints and the tail is fetched regardless: nothing
    falls back, and a partial walk is no witness."""
    plan, o, k, asked, tails = _closed_plan(monkeypatch, how=how)
    assert len(plan.tail(None, k)) == 2
    blk = plan.block()
    assert (blk["closed_partial"], blk["walk_extra"]) == (1, 1)
    assert (blk["fallback_markets"], blk["audit_markets"]) == (0, 0)


def test_a_closed_market_with_no_floor_takes_the_tail_alone(monkeypatch):
    plan, o, k, asked, tails = _closed_plan(monkeypatch)
    assert plan.tail(None, "0xno-floor") == []
    assert asked == [] and tails == ["0xno-floor"]


def test_with_the_switch_off_the_closed_segment_is_as_it_was(monkeypatch):
    plan, o, k, asked, tails = _closed_plan(monkeypatch, flag=False)
    assert len(plan.tail(None, k)) == 1  # the tail's rows, nothing joined
    assert asked == [] and tails == [k]
    assert plan.closed_batches == set() and plan.block()["markets"]["closed_walked"] == 0


def test_the_switch_is_on():
    """Flipped 2026-12-05, once the open segment's first production run was
    read; the first-seen walk beside it stays off (disk)."""
    assert ps.CLOSED_WALK is True


def test_the_sweep_hands_the_plan_the_closed_markets_it_fetches_and_not_the_skipped(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    markets = [
        {"conditionId": "open", "closed": False},
        {"conditionId": "done", "closed": True},
        {"conditionId": "fresh", "closed": True},
    ]

    class _Store:
        def poly_price_watermarks(self):
            return {}

        def poly_resolved_complete(self):
            return {"done"}

        def close(self):
            pass

    seen: dict = {}
    real = ps.TailPlan

    def plan(conds, floors, stops, resolved, now, closed=()):
        seen.update(open=list(conds), closed=list(closed))
        return real(conds, floors, stops, resolved, now, closed=closed)

    def fake_flush(db, batch):
        for key in ("infos", "stats", "prices", "trades", "tail_stops", "swept"):
            batch[key] = []

    monkeypatch.setattr(ps, "TailPlan", plan)
    monkeypatch.setattr(
        ps.poly,
        "iter_markets_by_volume",
        lambda *a, **k: [m for m in markets if m["closed"] == bool(k.get("closed"))],
    )
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: ("y", "n"))
    monkeypatch.setattr(ps.poly, "gamma_market_info", lambda m: (m["conditionId"],))
    monkeypatch.setattr(ps.poly, "prices_history_range", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "price_rows", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: [])
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(ps, "_flush", fake_flush)
    monkeypatch.setattr(ps, "_open", lambda db: _Store())
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    ps.sweep("unused.duckdb", min_volume=0.0)
    assert seen == {"open": ["open"], "closed": ["fresh"]}


# --- a first-seen market at the tail's cap (FIRST_SEEN_PAGES) --------------------


def _capped(monkeypatch, pages=50, n_tail=None, how="end"):
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps, "FIRST_SEEN_PAGES", pages)
    n_tail = ps.TAIL_CAP if n_tail is None else n_tail
    tail = [_trade("0xnew", T - i, i) for i in range(n_tail)]
    deeper = [_trade("0xnew", T - 10_000 - i, 10_000 + i) for i in range(7)]
    asked: list[tuple] = []

    def since(conds, cutoff, session=None, max_pages=0):
        asked.append((tuple(conds), cutoff, max_pages))
        return [*tail[:5], *deeper, _trade("0xother", T, 1)], how, 4

    monkeypatch.setattr(ps.polytail, "trades_since", since)
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: list(tail))
    return asked


def test_a_first_seen_market_at_the_cap_is_walked_past_it_and_joined(monkeypatch):
    asked = _capped(monkeypatch)
    plan = ps.TailPlan(["0xnew"], {}, {}, set(), NOW)
    rows = plan.tail(None, "0xnew")
    assert asked == [(("0xnew",), 0, 50)]  # its own tape, no cutoff, the bound
    ids = [r[2] for r in rows]
    assert len(ids) == len(set(ids)) == ps.TAIL_CAP + 7
    assert {r[1] for r in rows} == {"0xnew"}
    blk = plan.block()
    got = [blk[k] for k in ("first_deep", "first_deep_requests", "first_deep_extra")]
    assert got == [1, 4, 7] and blk["first_deep_cut"] == 0


def test_a_first_walk_the_bound_ended_keeps_its_rows_and_is_counted(monkeypatch):
    _capped(monkeypatch, how="deep")
    plan = ps.TailPlan(["0xnew"], {}, {}, set(), NOW)
    assert len(plan.tail(None, "0xnew")) == ps.TAIL_CAP + 7
    assert plan.block()["first_deep_cut"] == 1


def test_a_tail_under_the_cap_ended_at_the_venue_and_is_not_walked(monkeypatch):
    asked = _capped(monkeypatch, n_tail=ps.TAIL_CAP - 1)
    plan = ps.TailPlan(["0xnew"], {}, {}, set(), NOW)
    assert len(plan.tail(None, "0xnew")) == ps.TAIL_CAP - 1 and asked == []


def test_the_first_walk_ships_off(monkeypatch):
    assert ps.FIRST_SEEN_PAGES == 0
    asked = _capped(monkeypatch, pages=0)
    plan = ps.TailPlan(["0xnew"], {}, {}, set(), NOW)
    assert len(plan.tail(None, "0xnew")) == ps.TAIL_CAP and asked == []


def test_a_market_with_a_floor_whose_batch_fell_back_is_not_walked_from_the_top(monkeypatch):
    """Its history is archived; the fallback is the tail, as before the walk."""
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps, "FIRST_SEEN_PAGES", 50)
    (a,) = _conds(1)
    asked: list[tuple] = []

    def since(conds, cutoff, session=None, max_pages=0):
        asked.append(tuple(conds))
        return [], "stopped", 1

    monkeypatch.setattr(ps.polytail, "trades_since", since)
    tail = [_trade(a, T - i, i) for i in range(ps.TAIL_CAP)]
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: list(tail))
    plan = ps.TailPlan([a], {a: FLOOR}, {}, set(), NOW)
    assert len(plan.tail(None, a)) == ps.TAIL_CAP
    assert asked == [(a,)] and plan.block()["first_deep"] == 0


def test_the_full_tail_switch_also_turns_the_first_walk_off(monkeypatch):
    asked = _capped(monkeypatch)
    monkeypatch.setattr(ps, "SINCE_WALK", False)
    plan = ps.TailPlan(["0xnew"], {}, {}, set(), NOW)
    assert len(plan.tail(None, "0xnew")) == ps.TAIL_CAP and asked == []


# --- end to end, against a real archive ---------------------------------------


def test_the_second_run_walks_what_the_first_fetched_and_tails_what_it_owes(monkeypatch, tmp_path):
    """Run 1 has no floors: four full tails, one of which stops early. Run 2
    walks the three it holds whole and re-tails the one that stopped."""
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps, "FULL_TAIL_EVERY_DAYS", 10**9)  # no rotation day in this test
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    db = str(tmp_path / "t.duckdb")
    conds = ["0xa", "0xb", "0xc", "0xowed"]
    markets = [{"conditionId": c, "question": c, "slug": c} for c in conds]
    monkeypatch.setattr(
        ps.poly, "iter_markets_by_volume", lambda *a, **k: [] if k.get("closed") else list(markets)
    )
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: ("y", "n"))
    monkeypatch.setattr(ps.poly, "prices_history_range", lambda *a, **k: [])
    now1 = datetime.now(UTC) - timedelta(days=1)
    t1 = int(now1.timestamp())
    tails: list[str] = []
    stops: list[tuple] = []

    def tail1(cond, session=None):
        tails.append(cond)
        if cond == "0xowed":
            stops.append((cond, datetime.now(UTC) - timedelta(hours=23), 1, 429))
        return [_trade(cond, t1 - 100)]

    monkeypatch.setattr(ps.poly, "trades_tail", tail1)
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [stops.pop()] if stops else [])

    # Run 1 is stamped a day ago: `sweep` reads the clock once for the run id
    # (its first read), and every later read is the real one.
    real_dt = ps.datetime
    first = [True]

    class _Dt:
        def __getattr__(self, name):
            return getattr(real_dt, name)

        def now(self, tz=None):
            if first[0]:
                first[0] = False
                return now1
            return real_dt.now(tz)

    monkeypatch.setattr(ps, "datetime", _Dt())
    one = ps.sweep(db, min_volume=0.0)
    assert tails == conds and one["n_trades"] == 4
    assert one["tail_since"]["markets"]["full_new"] == 4

    tails.clear()
    walked: list[tuple] = []

    def since(batch, cutoff, session=None, max_pages=0):
        walked.append((list(batch), cutoff))
        return [_trade(c, t1 + 500) for c in batch], "cutoff", 1

    monkeypatch.setattr(ps.polytail, "trades_since", since)
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: tails.append(cond) or [])
    two = ps.sweep(db, min_volume=0.0)
    assert walked == [(["0xa", "0xb", "0xc"], t1 - ps.SINCE_MARGIN_S)]
    assert tails == ["0xowed"]
    assert two["n_trades"] == 3
    blk = two["tail_since"]
    assert (blk["markets"]["since"], blk["markets"]["full_owed"]) == (3, 1)
    assert (blk["batches"], blk["requests"], blk["prints"]) == (1, 1, 3)
