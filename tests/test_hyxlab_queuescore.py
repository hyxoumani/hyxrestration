"""queuescore end-to-end on a synthetic archive: the two fill models
disagree exactly where they should."""

import json
from datetime import datetime, timedelta

import duckdb

from collector.venues.kalshi_ws import parse_message
from hyxlab.streamstore import StreamStore
from simulator.queuescore import (
    DIRECTION_STATUSES,
    VirtualOrder,
    concentration_by_market,
    cost_block,
    cost_line,
    direction_verdict,
    event_ticker,
    fetch_gaps,
    fetch_rows,
    independence_vs_prior,
    iter_market_rows,
    over_award,
    over_award_split,
    score_market,
    score_rows,
    select_markets,
    series_composition,
    sign_test_p,
)

T0 = datetime(2026, 7, 11, 12, 0)


def _image(mid, seq, ts, yes=("0.4000", "30.00"), no=("0.5500", "50.00")):
    return parse_message(
        {
            "type": "orderbook_snapshot",
            "sid": 1,
            "seq": seq,
            "msg": {
                "market_ticker": mid,
                "yes_dollars_fp": [list(yes)],
                "no_dollars_fp": [list(no)],
            },
        },
        ts,
    )[0]


def _delta(mid, seq, ts, side, price, qty):
    return parse_message(
        {
            "type": "orderbook_delta",
            "sid": 1,
            "seq": seq,
            "msg": {
                "market_ticker": mid,
                "price_dollars": price,
                "delta_fp": qty,
                "side": side,
            },
        },
        ts,
    )[0]


def _trade(mid, seq, ts, price, qty, taker):
    return parse_message(
        {
            "type": "trade",
            "sid": 2,
            "seq": seq,
            "msg": {
                "market_ticker": mid,
                "yes_price_dollars": price,
                "count_fp": qty,
                "taker_side": taker,
                "ts_ms": int(ts.timestamp() * 1000),
            },
        },
        ts,
    )[1]


def test_queue_fill_without_crossing_and_crossing_without_queue(tmp_path):
    db = tmp_path / "s.duckdb"
    store = StreamStore(db)

    # Market A: heavy prints chew through the 30 ahead and fill us
    # pessimistically — but the ask never reaches our bid, so the
    # crossing rule awards nothing (a real fill the sim forgoes).
    store.append_events(_image("A", 10, T0))
    store.append_events(_delta("A", 11, T0 + timedelta(seconds=1), "yes", "0.1000", "1.00"))
    store.append_trades(_trade("A", 12, T0 + timedelta(seconds=60), "0.4000", "35.00", "no"))
    store.append_events(_delta("A", 13, T0 + timedelta(seconds=60), "yes", "0.4000", "-30.00"))
    store.append_events(_delta("A", 14, T0 + timedelta(seconds=90), "yes", "0.1000", "1.00"))

    # Market B: the ask walks down to our bid with NO prints at our
    # level — the crossing rule awards a fill the queue evidence
    # doesn't support (a fill the sim may be inventing).
    store.append_events(_image("B", 20, T0))
    store.append_events(_delta("B", 21, T0 + timedelta(seconds=1), "yes", "0.1000", "1.00"))
    store.append_events(_delta("B", 22, T0 + timedelta(seconds=60), "no", "0.6000", "40.00"))
    store.append_events(_delta("B", 23, T0 + timedelta(seconds=90), "yes", "0.1000", "1.00"))
    store.flush()

    conn = duckdb.connect(str(db), read_only=True)
    a = score_market(conn, "A", T0 - timedelta(minutes=1), qty=5.0)
    b = score_market(conn, "B", T0 - timedelta(minutes=1), qty=5.0)
    conn.close()

    assert len(a) == 1
    assert a[0].price == 0.40 and a[0].tracker.level_size == 30.0
    assert a[0].tracker.filled_pess == 5.0  # 35 traded through 30 ahead
    assert a[0].crossed_at is None  # ask stayed at 0.45

    assert len(b) == 1
    assert b[0].crossed_at is not None  # no-bid 0.60 -> ask 0.40 = our bid
    assert b[0].crossed_qty == 5.0
    assert b[0].tracker.filled_pess == 0.0  # no prints: no queue evidence
    assert b[0].tracker.filled_opt == 0.0


def _order_facts(orders):
    return [
        (
            o.market_id,
            o.price,
            o.placed,
            o.crossed_at,
            o.crossed_qty,
            o.tracker.filled_pess,
            o.tracker.filled_opt,
            o.tracker.level_size,
        )
        for o in orders
    ]


def test_batched_fetch_scores_identically_to_the_one_market_read(tmp_path):
    """`main` reads every selected market in one scan per table and scores
    after the release (2026-10-29: the per-market reads held streamd's
    file for N scans, 404s). The batched rows must replay exactly as the
    one-market read did -- same orders, same bracket -- with three markets
    interleaved in time so the `ORDER BY market_id` grouping is exercised,
    and a market that is in the window but has no rows still gets its
    (empty) entry rather than a KeyError in the scoring loop."""
    db = tmp_path / "s.duckdb"
    store = StreamStore(db)
    for mid, base in (("A", 10), ("B", 20), ("C", 30)):
        store.append_events(_image(mid, base, T0))
        store.append_events(
            _delta(mid, base + 1, T0 + timedelta(seconds=1), "yes", "0.1000", "1.00")
        )
    store.append_trades(_trade("A", 12, T0 + timedelta(seconds=60), "0.4000", "35.00", "no"))
    store.append_events(_delta("A", 13, T0 + timedelta(seconds=60), "yes", "0.4000", "-30.00"))
    store.append_events(_delta("B", 22, T0 + timedelta(seconds=60), "no", "0.6000", "40.00"))
    store.append_trades(_trade("C", 32, T0 + timedelta(seconds=61), "0.4000", "10.00", "no"))
    store.append_events(_delta("C", 33, T0 + timedelta(seconds=61), "yes", "0.4000", "-10.00"))
    for mid, base in (("A", 14), ("B", 23), ("C", 34)):
        store.append_events(_delta(mid, base, T0 + timedelta(seconds=90), "yes", "0.1000", "1.00"))
    store.flush()

    since = T0 - timedelta(minutes=1)
    conn = duckdb.connect(str(db), read_only=True)
    one_by_one = [score_market(conn, m, since, qty=5.0) for m in ("A", "B", "C")]
    rows = fetch_rows(conn, ["A", "B", "C", "ABSENT"], since)
    # chunk=2 forces every market's group to span a fetchmany boundary
    streamed = list(iter_market_rows(conn, ["A", "B", "C", "ABSENT"], since, chunk=2))
    gaps = fetch_gaps(conn, since)
    conn.close()

    assert set(rows) == {"A", "B", "C", "ABSENT"}
    assert rows["ABSENT"] == ([], [])
    assert [m for m, _, _ in streamed] == ["A", "B", "C", "ABSENT"]  # absent last
    assert {m: (ev, tr) for m, ev, tr in streamed} == rows
    assert all(len(ev) > 2 for _, ev, _ in streamed[:3])  # each group spans a chunk boundary
    batched = [score_rows(m, *rows[m], gaps, since, qty=5.0) for m in ("A", "B", "C")]
    assert [_order_facts(o) for o in batched] == [_order_facts(o) for o in one_by_one]
    # the fixture is not vacuous: every market placed an order and the
    # three disagree in the way the bracket exists to show
    assert [len(o) for o in batched] == [1, 1, 1]
    assert batched[0][0].tracker.filled_pess == 5.0 and batched[0][0].crossed_at is None
    assert batched[1][0].crossed_at is not None and batched[1][0].tracker.filled_pess == 0.0
    assert score_rows("ABSENT", [], [], gaps, since, qty=5.0) == []


def _cost_fixture():
    rows = {"A": (3, 1), "B": (1, 0)}
    wait = {"held_s_total": 12.345, "held_unknown_n": 0}
    return cost_block(wait, score_s=7.25, rows=rows, rss_peak_mb=410.04, rss_hold_mb=300.04)


def test_cost_block_prices_the_window_and_the_hold():
    c = _cost_fixture()
    assert c["held_s"] == 12.345 and c["score_s"] == 7.25 and c["rss_peak_mb"] == 410.0
    assert c["markets"] == 2 and c["book_rows"] == 4 and c["trade_rows"] == 1
    assert c["book_rows_max"] == 3
    assert c["per_market"] == {
        "A": {"book_rows": 3, "trade_rows": 1},
        "B": {"book_rows": 1, "trade_rows": 0},
    }
    # an unmeasured hold is None, never 0.0 (ops rule), and the line says so
    c2 = cost_block({}, score_s=0.0, rows={}, rss_peak_mb=None)
    assert c2["held_s"] is None and c2["rss_peak_mb"] is None
    assert cost_line(c2).count("unmeasured") == 2
    # a publisher that computes inside the hold has no end-of-hold reading
    assert c["rss_hold_mb"] == 300.0 and c2["rss_hold_mb"] is None
    assert "end of the hold" in cost_line(c) and "end of the hold" not in cost_line(c2)


def test_cost_line_renders_every_scalar_field():
    """#95: assert the renderer's completeness by PERTURBATION -- bump each
    scalar field of a real block and the line must change. The per-market
    detail is the one field the line summarises rather than prints."""
    base = _cost_fixture()
    line = cost_line(base)
    for key in [k for k in base if k != "per_market"]:
        bumped = dict(base)
        v = base[key]
        bumped[key] = (v or 0) + 1 if not isinstance(v, str) else v + "x"
        assert cost_line(bumped) != line, key


def test_series_composition_groups_by_prefix_high_to_low():
    def vo(mid):
        return VirtualOrder(mid, "yes", 0.5, 5.0, T0, tracker=None)

    orders = [
        vo("KXHIGHNY-26JUL13-B84.5"),
        vo("KXHIGHNY-26JUL13-B85.5"),
        vo("KXHIGHMIA-26JUL13-B90.5"),
        vo("KXFED-26DEC-T4.50"),
        vo("KXFED-26DEC-T4.75"),
        vo("KXFED-26DEC-T5.00"),
    ]
    comp = series_composition(orders)
    # grouped by the prefix before the first '-', ordered high-to-low
    assert comp == {"KXFED": 3, "KXHIGHNY": 2, "KXHIGHMIA": 1}
    assert list(comp)[0] == "KXFED"


class _Tracker:
    """Minimal stand-in carrying only the fields concentration reads.

    `filled_opt` defaults to `filled_pess` — a tracker with no ambiguous zone,
    which is what every pre-bracket-split test assumes."""

    def __init__(self, filled_pess, filled_opt=None):
        self.filled_pess = filled_pess
        self.filled_opt = filled_pess if filled_opt is None else filled_opt


def _disagreeing(mid, kind, i):
    """A virtual order that disagrees in one direction: `cross` = the sim
    awards a fill the queue evidence doesn't support, `pess` = the reverse."""
    return VirtualOrder(
        mid,
        "yes",
        0.4,
        5.0,
        T0 + timedelta(minutes=i),
        tracker=_Tracker(0.0 if kind == "cross" else 5.0),
        crossed_at=T0 + timedelta(minutes=i) if kind == "cross" else None,
    )


def test_concentration_refuses_a_direction_carried_by_one_market():
    """A large aggregate net that comes from a single market is that market's
    idiosyncrasy, not a fill-model bias: every order in one market rides one
    book, so 30 orders there are nowhere near 30 independent draws."""
    orders = [_disagreeing("KXHIGHNY-26JUL27-B83.5", "cross", i) for i in range(30)]
    for j, mid in enumerate(("KXHIGHMIA-26JUL27-B90.5", "KXHIGHCHI-26JUL27-B88.5")):
        orders.append(_disagreeing(mid, "pess", 100 + j))

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == 28  # +30 / -1 / -1
    assert c["markets_net_over"] == 1 and c["markets_net_under"] == 2
    assert c["top_market_net_share"] == 0.9375  # 30 of 32
    # majority of decisive markets lean the OTHER way -> direction not robust
    assert c["direction_market_robust"] is False


def test_concentration_keeps_a_direction_agreed_across_markets():
    """The same aggregate net spread same-sign across markets is a real
    directional reading — the coarser unit must not swallow it."""
    orders = [
        _disagreeing(f"KXHIGHNY-26JUL27-B8{m}.5", "cross", m * 10 + i)
        for m in range(4)
        for i in range(7)
    ]
    orders.append(_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 99))

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == 27
    assert c["markets_net_over"] == 4 and c["markets_net_under"] == 1
    assert c["direction_market_robust"] is True


def test_underlying_tier_refuses_a_direction_carried_by_one_strike_ladder():
    """The market tier's own "agreed across markets" case is four strikes on
    ONE New York day — one temperature path, not four draws. The strictest
    tier must refuse it while the market tier keeps it."""
    orders = [
        _disagreeing(f"KXHIGHNY-26JUL27-B8{m}.5", "cross", m * 10 + i)
        for m in range(4)
        for i in range(7)
    ]
    orders.append(_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 99))

    c = concentration_by_market(orders)

    assert c["direction_market_robust"] is True  # 4 markets vs 1
    assert c["underlyings"] == 2  # ...which are 2 city-days
    assert c["underlyings_net_over"] == 1 and c["underlyings_net_under"] == 1
    assert c["top_underlying_net_share"] == round(28 / 29, 4)
    assert c["direction_underlying_robust"] is False


def test_underlying_tier_keeps_a_direction_agreed_across_events():
    """The same net spread over separate city-days survives — the tier
    discriminates rather than killing every reading."""
    orders = [
        _disagreeing(f"KXHIGH{city}-26JUL27-B80.5", "cross", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI"))
        for i in range(7)
    ]
    orders.append(_disagreeing("KXHIGHDEN-26JUL27-T93", "pess", 99))

    c = concentration_by_market(orders)

    assert c["underlyings"] == 4
    assert c["underlyings_net_over"] == 3 and c["underlyings_net_under"] == 1
    assert c["direction_underlying_robust"] is True


def test_sign_test_reads_a_bare_majority_of_three_underlyings_as_a_coin_flip():
    """The load-bearing case, and it is the production shape: the 07-31 weather
    run is 3 city-days splitting 1 over / 2 under, and `direction_underlying_
    robust` certifies it. Both halves are asserted on one fixture — the old
    majority tier must still say True (proving it is the thing being corrected,
    not something already strict) while the sign test reads exactly 0.50, i.e.
    no evidence at all."""
    orders = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", kind, c0 * 10 + i)
        for c0, (city, kind, n) in enumerate((("NY", "pess", 3), ("MIA", "pess", 8)))
        for i in range(n)
    ]
    orders += [_disagreeing("KXHIGHCHI-26JUL30-B85.5", "cross", 90 + i) for i in range(2)]

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == -9  # -3 NY, -8 MIA, +2 CHI
    assert c["underlyings"] == 3
    assert c["underlyings_net_over"] == 1 and c["underlyings_net_under"] == 2
    assert c["direction_underlying_robust"] is True  # bare majority: 2 of 3
    assert c["underlying_sign_p"] == 0.5  # ...which is a coin flip
    assert c["direction_underlying_significant"] is False
    # the ceiling is a property of the run's WIDTH, not of how it leaned:
    # this run observed 0.5 but could not have beaten 0.125 either way
    assert c["underlying_min_sign_p"] == 0.125


def test_three_underlyings_cannot_reach_significance_however_they_lean():
    """The power ceiling, and it is a property of the bracket's configuration:
    at 3 leaning underlyings the best attainable p is 2^-3 = 0.125, so even a
    unanimous run is not significant. `min_sign_p` must say so, otherwise a
    future pass reads an underpowered run as a failed test of the fill model
    rather than as a test that was never able to run."""
    orders = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "pess", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI"))
        for i in range(4)
    ]

    c = concentration_by_market(orders)

    assert c["underlyings_net_under"] == 3 and c["underlyings_net_over"] == 0
    assert c["direction_underlying_robust"] is True  # unanimous
    assert c["underlying_sign_p"] == 0.125  # ...and still not significant
    assert c["underlying_min_sign_p"] == 0.125  # the ceiling: p == best possible
    assert c["direction_underlying_significant"] is False


def test_sign_test_certifies_a_wide_unanimous_run():
    """The discrimination control: the tier must not be merely always-false.
    Six city-days all leaning the same way is 2^-6 = 0.015625 and clears 0.05,
    so the bracket CAN produce a significant direction — it just needs a top-N
    wide enough to reach six underlyings."""
    orders = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "cross", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI", "DEN", "AUS", "PHIL"))
        for i in range(3)
    ]

    c = concentration_by_market(orders)

    assert c["underlyings"] == 6 and c["underlyings_net_over"] == 6
    assert c["underlying_sign_p"] == 0.015625
    assert c["underlying_min_sign_p"] == 0.015625
    assert c["direction_underlying_significant"] is True


def test_market_tier_carries_the_sign_test_too():
    """The market tier is the same bare-majority test one level down, so it
    gets the same treatment — 4 markets over / 1 under is p=0.1875, not a
    verdict, even though `direction_market_robust` certifies it."""
    orders = [
        _disagreeing(f"KXHIGHNY-26JUL27-B8{m}.5", "cross", m * 10 + i)
        for m in range(4)
        for i in range(7)
    ]
    orders.append(_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 99))

    c = concentration_by_market(orders)

    assert c["direction_market_robust"] is True
    assert c["market_sign_p"] == sign_test_p(4, 5) == 0.1875
    assert c["direction_market_significant"] is False


def test_sign_test_of_an_undirected_run_is_one():
    """No aggregate direction means nothing to test — p must be 1.0, not the
    p of whichever side happens to have more units."""
    orders = [_disagreeing("KXHIGHNY-26JUL27-B83.5", "cross", i) for i in range(3)]
    orders += [_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 50 + i) for i in range(3)]

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == 0
    assert c["underlying_sign_p"] == 1.0
    assert c["direction_underlying_significant"] is False


def test_event_ticker_keeps_negative_strike_suffixes_out_of_the_key():
    """`KXCPI-26JUL-T-0.1` is one CPI print: the strike itself carries a '-',
    so the event key must be split from the left, never rsplit."""
    assert event_ticker("KXCPI-26JUL-T-0.1") == "KXCPI-26JUL"
    assert event_ticker("KXCPI-26JUL-T0.1") == "KXCPI-26JUL"
    assert event_ticker("KXHIGHNY-26JUL28-B79.5") == "KXHIGHNY-26JUL28"


def test_concentration_calls_a_cancelling_split_undirected():
    """Near-zero aggregate net built from large opposing per-market nets is
    the bracket's normal state — no direction to be robust about."""
    orders = [_disagreeing("KXHIGHNY-26JUL27-B83.5", "cross", i) for i in range(7)]
    orders += [_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 20 + i) for i in range(7)]

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == 0
    assert c["abs_net_by_market"] == 14  # aggregate hides 14 of disagreement
    assert c["direction_market_robust"] is False


def _tape_market(store, mid, seq0):
    """A market with a print + a book delta so it qualifies for a bracket."""
    store.append_events(_image(mid, seq0, T0))
    store.append_events(_delta(mid, seq0 + 1, T0 + timedelta(seconds=1), "yes", "0.1000", "1.00"))
    store.append_trades(_trade(mid, seq0 + 2, T0 + timedelta(seconds=30), "0.4000", "5.00", "no"))


def test_select_markets_series_filter_restricts_to_category(tmp_path):
    db = tmp_path / "s.duckdb"
    store = StreamStore(db)
    # two weather markets (more prints) and one financial market
    _tape_market(store, "KXHIGHNY-26JUL13-B84.5", 10)
    store.append_trades(
        _trade("KXHIGHNY-26JUL13-B84.5", 13, T0 + timedelta(seconds=40), "0.4000", "5.00", "no")
    )
    _tape_market(store, "KXHIGHMIA-26JUL13-B90.5", 20)
    _tape_market(store, "KXFED-26DEC-T4.50", 30)
    store.flush()

    conn = duckdb.connect(str(db), read_only=True)
    since = T0 - timedelta(minutes=1)
    # default: weather markets dominate by print count
    top = select_markets(conn, since, top_n=8)
    assert top[0] == "KXHIGHNY-26JUL13-B84.5"
    assert "KXFED-26DEC-T4.50" in top
    # --series restricts to the requested category only
    fed = select_markets(conn, since, top_n=8, series=["KXFED"])
    conn.close()
    assert fed == ["KXFED-26DEC-T4.50"]


def _order(mid, placed, price=0.4):
    """A VirtualOrder carrying only the fields the independence key reads."""
    return VirtualOrder(mid, "yes", price, 5.0, placed, tracker=None)


def _write_report(out_dir, name, composition, orders, nets=None):
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / name).write_text(
        json.dumps(
            {
                "market_composition": composition,
                "concentration": {
                    "per_underlying": [
                        {"event_ticker": e, "net": n} for e, n in (nets or {}).items()
                    ]
                },
                "orders_detail": [
                    {"market_id": m, "placed": str(p), "price": pr} for m, p, pr in orders
                ],
            }
        )
    )


def _conc(nets=None):
    """The concentration block independence_vs_prior reads: per-underlying nets."""
    return {"per_underlying": [{"event_ticker": e, "net": n} for e, n in (nets or {}).items()]}


def test_independence_flags_overlapping_rerun_as_mostly_not_new(tmp_path):
    """A trailing-window re-run that re-scores the prior run's orders is not
    an independent reading — new_share must expose the overlap."""
    out = tmp_path / "maker_bracket"
    shared = [("KXCPI-26JUL", T0 + timedelta(minutes=i), 0.4) for i in range(9)]
    _write_report(out, "20260726T000000.json", {"KXCPI": 9}, shared)

    orders = [_order(m, p, pr) for m, p, pr in shared]
    orders.append(_order("KXCPI-26JUL", T0 + timedelta(minutes=99)))
    res = independence_vs_prior(out, orders, {"KXCPI": 10}, _conc())

    assert res["prior_report"] == "20260726T000000.json"
    assert res["orders_new"] == 1
    assert res["orders_shared"] == 9
    assert res["new_share"] == 0.1


def test_independence_compares_within_series_and_handles_first_run(tmp_path):
    """Weather and econ sequences must not be compared to each other, and a
    run with no comparable prior reports reports null rather than 100% new."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out,
        "20260726T000000.json",
        {"KXHIGHNY": 2},
        [("KXHIGHNY-26JUL26", T0, 0.4), ("KXHIGHNY-26JUL26", T0 + timedelta(minutes=1), 0.4)],
    )

    econ = [_order("KXCPI-26JUL", T0)]
    # only a weather report exists, so the econ run has no comparable prior
    assert independence_vs_prior(out, econ, {"KXCPI": 1}, _conc()) == {
        "prior_report": None,
        "orders_new": None,
        "orders_shared": None,
        "new_share": None,
        "priors_compared": 0,
        "orders_new_vs_all": None,
        "new_share_vs_all": None,
        "units": {
            "tier": "underlying",
            "here": 0,
            "shared_with_prior": None,
            "new_vs_prior": None,
            "new_share_vs_prior": None,
            "new_vs_all": None,
            "new_share_vs_all": None,
            "repeat_sign": None,
        },
    }
    # a weather run does match the weather report, and is fully new
    weather = [_order("KXHIGHNY-26JUL27", T0 + timedelta(hours=5))]
    res = independence_vs_prior(out, weather, {"KXHIGHNY": 1}, _conc())
    assert res["prior_report"] == "20260726T000000.json"
    assert res["orders_new"] == 1 and res["orders_shared"] == 0
    assert res["new_share"] == 1.0


def test_a_mixed_weather_run_is_not_an_econ_runs_prior_but_its_orders_are_not_new(tmp_path):
    """2026-10-07: a default run whose top-N held one econ series became the
    econ bracket's `prior_report`. The immediate prior is same-FAMILY; the
    `*_vs_all` union is not, because an order the weather run already scored
    is not new evidence when the econ run scores it again."""
    out = tmp_path / "maker_bracket"
    cpi = [("KXCPIYOY-26SEP-T3.0", T0 + timedelta(minutes=i), 0.4) for i in range(4)]
    _write_report(out, "20260916T000000.json", {"KXCPIYOY": 1}, [("KXCPIYOY-26AUG", T0, 0.4)])
    weather = [("KXHIGHNY-26OCT01", T0 + timedelta(minutes=i), 0.4) for i in range(6)]
    _write_report(out, "20261007T000000.json", {"KXHIGHNY": 6, "KXCPIYOY": 4}, weather + cpi)

    orders = [_order(m, p, pr) for m, p, pr in cpi]
    res = independence_vs_prior(out, orders, {"KXCPIYOY": 4}, _conc())

    assert res["prior_report"] == "20260916T000000.json"
    assert res["orders_new_vs_all"] == 0


def test_independence_vs_all_catches_top_n_churn(tmp_path):
    """The scored market set is only the top-N by print count, and it churns.
    A strike absent from the immediate prior run but scored by an OLDER one is
    not new evidence — new_share cannot see that, new_share_vs_all must."""
    out = tmp_path / "maker_bracket"
    churned = [("KXCPI-26JUL-T-0.1", T0 + timedelta(minutes=i), 0.4) for i in range(8)]
    # oldest run scored the churned strike; the immediate prior dropped it
    _write_report(out, "20260724T000000.json", {"KXCPI": 8}, churned)
    _write_report(out, "20260725T000000.json", {"KXCPI": 2}, [("KXCPI-26JUL-T0.0", T0, 0.4)])

    # this run re-scores the churned strike plus 2 genuinely new orders
    orders = [_order(m, p, pr) for m, p, pr in churned]
    orders += [
        _order("KXCPI-26JUL-T0.5", T0 + timedelta(hours=9) + timedelta(minutes=i)) for i in range(2)
    ]
    res = independence_vs_prior(out, orders, {"KXCPI": 10}, _conc())

    assert res["prior_report"] == "20260725T000000.json"
    assert res["priors_compared"] == 2
    # against the immediate prior alone, the churned strike looks fresh: 10/10
    assert res["orders_new"] == 10 and res["new_share"] == 1.0
    # against every comparable prior, only the 2 truly-new orders survive
    assert res["orders_new_vs_all"] == 2 and res["new_share_vs_all"] == 0.2


def test_independence_vs_all_still_certifies_a_genuinely_new_run(tmp_path):
    """Control: the tier must discriminate, not merely read lower than
    new_share. A run sharing nothing with any prior stays 1.0 on both."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out, "20260728T000000.json", {"KXHIGHNY": 2}, [("KXHIGHNY-26JUL28-B80.5", T0, 0.4)]
    )
    _write_report(
        out,
        "20260729T000000.json",
        {"KXHIGHNY": 2},
        [("KXHIGHNY-26JUL29-B80.5", T0 + timedelta(hours=24), 0.4)],
    )

    fresh = [_order("KXHIGHNY-26JUL30-B80.5", T0 + timedelta(hours=48))]
    res = independence_vs_prior(out, fresh, {"KXHIGHNY": 1}, _conc())

    assert res["priors_compared"] == 2
    assert res["new_share"] == 1.0 and res["new_share_vs_all"] == 1.0


def test_independence_vs_all_unions_only_comparable_priors(tmp_path):
    """The union must stay series-scoped: pulling an unrelated category's
    orders into it would let weather runs suppress econ novelty."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out, "20260726T000000.json", {"KXHIGHNY": 1}, [("KXCPI-26JUL-T0.0", T0, 0.4)]
    )  # weather run, econ-shaped order
    _write_report(
        out,
        "20260727T000000.json",
        {"KXCPI": 1},
        [("KXCPI-26JUL-T0.5", T0 + timedelta(hours=1), 0.4)],
    )

    econ = [_order("KXCPI-26JUL-T0.0", T0)]
    res = independence_vs_prior(out, econ, {"KXCPI": 1}, _conc())

    # only the one econ prior is comparable, and it does not carry this order
    assert res["priors_compared"] == 1
    assert res["new_share"] == 1.0 and res["new_share_vs_all"] == 1.0


def _bracketed(mid, kind, i):
    """A virtual order in one of the three over/under states the bracket has.

    `unsupported` = crossed, no queue model fills it (invented under either
    bound); `inside` = crossed, the floor misses it but the ceiling fills it
    (ambiguous — the bracket's whole point); `forgone` = not crossed but even
    the floor fills it (a real fill the sim declines, under either bound).
    """
    fills = {"unsupported": (0.0, 0.0), "inside": (0.0, 5.0), "forgone": (5.0, 5.0)}
    pess, opt = fills[kind]
    return VirtualOrder(
        mid,
        "yes",
        0.4,
        5.0,
        T0 + timedelta(minutes=i),
        tracker=_Tracker(pess, opt),
        crossed_at=T0 + timedelta(minutes=i) if kind != "forgone" else None,
    )


def test_an_ambiguous_in_bracket_fill_is_not_an_invented_one():
    """LOAD-BEARING. Identical orders, identical outcomes, identical day
    balance — only the END OF THE BRACKET charged for an over-award differs,
    and the direction verdict REVERSES.

    Five city-days, each with 3 orders the pessimistic floor misses but the
    optimistic ceiling fills, plus 2 the sim declines while even the floor
    fills them. Charged against the floor every underlying nets +1 and the run
    reads a significant OVER; charged against the ceiling those 3 are ambiguous
    rather than invented, every underlying nets -2, and the run reads a
    significant UNDER. A bound-blind implementation returns the same dict twice
    and fails on the contrast, not on a missing key.
    """
    orders = []
    for u, city in enumerate(("NY", "MIA", "CHI", "AUS", "DEN")):
        mid = f"KXHIGH{city}-26JUL27-B80.5"
        orders += [_bracketed(mid, "inside", u * 100 + i) for i in range(3)]
        orders += [_bracketed(mid, "forgone", u * 100 + 50 + j) for j in range(2)]

    loose = concentration_by_market(orders)
    strict = concentration_by_market(orders, bound="opt")

    assert loose["net_disagreement"] == +5  # 5 x (+3 - 2)
    assert loose["underlyings_net_over"] == 5 and loose["underlyings_net_under"] == 0
    assert loose["underlying_sign_p"] == 0.03125
    assert loose["direction_underlying_significant"] is True

    assert strict["net_disagreement"] == -10  # 5 x (0 - 2)
    assert strict["underlyings_net_over"] == 0 and strict["underlyings_net_under"] == 5
    assert strict["underlying_sign_p"] == 0.03125
    assert strict["direction_underlying_significant"] is True

    # ...and they point in OPPOSITE directions off the same orders.
    assert loose["net_disagreement"] > 0 > strict["net_disagreement"]


def test_an_order_no_queue_model_fills_is_an_over_award_under_both_bounds():
    """The discrimination control for the test above: tighten the bound and a
    genuinely invented fill must NOT disappear. Otherwise a strict tier that
    simply reads fewer over-awards everywhere would pass the contrast test."""
    orders = [_bracketed("KXHIGHNY-26JUL27-B80.5", "unsupported", i) for i in range(4)]

    assert concentration_by_market(orders)["net_disagreement"] == 4
    assert concentration_by_market(orders, bound="opt")["net_disagreement"] == 4


def test_the_forgone_side_is_identical_under_both_bounds():
    """An order the sim declines while even the pessimistic floor fills it is a
    real forgone fill under either reading — only the OVER side splits."""
    orders = [_bracketed("KXHIGHMIA-26JUL27-B90.5", "forgone", i) for i in range(6)]

    assert concentration_by_market(orders)["net_disagreement"] == -6
    assert concentration_by_market(orders, bound="opt")["net_disagreement"] == -6


def test_over_award_is_one_sided_so_strict_can_never_exceed_loose():
    """`filled_pess <= filled_opt` holds by construction, so the strict
    over-award set is a SUBSET of the loose one for every order. That is what
    makes a floor-only direction test biased toward over rather than merely
    noisy — the asymmetry is structural, so assert it as such."""
    orders = [
        _bracketed("KXHIGHNY-26JUL27-B80.5", kind, i)
        for i, kind in enumerate(("unsupported", "inside", "forgone") * 4)
    ]

    loose = {id(o) for o in orders if over_award(o, "pess")}
    strict = {id(o) for o in orders if over_award(o, "opt")}

    assert strict < loose  # proper subset: the ambiguous orders are the gap
    assert len(loose - strict) == 4  # exactly the four `inside` orders


def test_default_bound_reproduces_the_archived_field_semantics():
    """Reports written before the split must stay comparable: the unparameterised
    call is the floor reading, byte-for-byte."""
    orders = [
        _bracketed("KXHIGHCHI-26JUL27-B75.5", kind, i)
        for i, kind in enumerate(("unsupported", "inside", "forgone", "inside"))
    ]

    assert concentration_by_market(orders) == concentration_by_market(orders, bound="pess")
    assert concentration_by_market(orders) != concentration_by_market(orders, bound="opt")


def test_the_three_way_split_partitions_the_loose_over_award_exactly():
    """crossing_but_not_pess = crossing_but_not_opt + inside_bracket, with no
    order counted twice and none dropped — the arithmetic the report's new
    fields rest on."""
    orders = [
        _bracketed("KXHIGHAUS-26JUL27-B99.5", kind, i)
        for i, kind in enumerate(("unsupported", "inside", "inside", "forgone", "unsupported"))
    ]

    s = over_award_split(orders)

    # the shipped partition, not a re-derivation of it at the call site
    assert s["crossing_but_not_pess"] == s["crossing_but_not_opt"] + s["inside_bracket"]
    assert (s["crossing_but_not_opt"], s["inside_bracket"]) == (2, 2)
    assert s["pess_but_not_crossing"] == 1


def test_a_forgone_fill_is_never_counted_as_inside_the_bracket():
    """A declined-but-floor-filled order has `filled_opt > 0` too, so a split
    that reads `inside_bracket` off every order rather than off the crossed
    ones counts the forgone side twice — on BOTH sides of the disagreement.
    The partition identity is what catches it."""
    orders = [_bracketed("KXHIGHDEN-26JUL27-B95.5", "forgone", i) for i in range(5)]

    s = over_award_split(orders)

    assert s["pess_but_not_crossing"] == 5
    assert s["inside_bracket"] == 0
    assert s["crossing_but_not_pess"] == s["crossing_but_not_opt"] + s["inside_bracket"] == 0


def test_underpowered_and_tested_null_are_not_the_same_status():
    """The finding of the 2026-08-25 pass, and the reason `significant` alone
    could not carry it. Two runs, both `direction_underlying_significant ==
    False`, meaning opposite things: the first is 3 city-days where the best
    attainable p is 0.125, so no data could have produced a verdict (NO
    evidence either way); the second is 6 city-days splitting 4/2, a test that
    genuinely ran with the power to reject and did not (evidence AGAINST a
    fill-model direction). Asserted on one fixture pair so a regression that
    re-collapses them fails here rather than in a report six passes later."""
    blind = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "pess", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI"))
        for i in range(4)
    ]
    tested = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", kind, c0 * 10 + i)
        for c0, (city, kind) in enumerate(
            (
                ("NY", "cross"),
                ("MIA", "cross"),
                ("CHI", "cross"),
                ("DEN", "cross"),
                ("AUS", "pess"),
                ("PHIL", "pess"),
            )
        )
        for i in range(3)
    ]

    b = concentration_by_market(blind)
    t = concentration_by_market(tested)

    assert b["direction_underlying_significant"] is False
    assert t["direction_underlying_significant"] is False  # the collapsed bit
    assert b["underlying_min_sign_p"] == 0.125 and b["underlying_sign_p"] == 0.125
    assert t["underlying_min_sign_p"] == 0.015625 and t["underlying_sign_p"] == 0.34375
    assert b["direction_underlying_status"] == "underpowered"
    assert t["direction_underlying_status"] == "not_significant"


def test_status_names_the_direction_when_the_sign_test_clears():
    """The discrimination control: a status that can only ever say `nothing
    here` is not a verdict. Six city-days unanimous over is p=0.015625, and the
    status must carry the SIGN, since `significant_over` and
    `significant_under` are opposite findings about the crossing rule."""
    over = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "cross", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI", "DEN", "AUS", "PHIL"))
        for i in range(3)
    ]
    under = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "pess", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI", "DEN", "AUS", "PHIL"))
        for i in range(3)
    ]

    assert concentration_by_market(over)["direction_underlying_status"] == "significant_over"
    assert concentration_by_market(under)["direction_underlying_status"] == "significant_under"


def test_a_cancelling_split_has_no_direction_rather_than_a_failed_test():
    """A zero aggregate is a third thing again: there is no sign to test, so
    calling it `not_significant` would report a test that never ran. Same
    fixture as `test_concentration_calls_a_cancelling_split_undirected`."""
    orders = [_disagreeing("KXHIGHNY-26JUL27-B83.5", "cross", i) for i in range(7)]
    orders += [_disagreeing("KXHIGHMIA-26JUL27-B90.5", "pess", 20 + i) for i in range(7)]

    c = concentration_by_market(orders)

    assert c["net_disagreement"] == 0
    assert c["direction_market_status"] == "no_direction"
    assert c["direction_underlying_status"] == "no_direction"


def test_direction_verdict_counts_partition_the_four_readings():
    """The arithmetic is the guard, exactly as with the atlas `quoted_verdict`:
    the counts sum to the number of readings, so a status can neither be
    dropped nor double-counted, and `powered` cannot silently include a
    reading that carried no evidence."""
    orders = [
        _disagreeing(f"KXHIGH{city}-26JUL30-B80.5", "pess", c0 * 10 + i)
        for c0, city in enumerate(("NY", "MIA", "CHI"))
        for i in range(4)
    ]
    conc = concentration_by_market(orders)
    strict = concentration_by_market(orders, bound="opt")

    v = direction_verdict(conc, strict)

    assert set(v["counts"]) == set(DIRECTION_STATUSES)
    assert sum(v["counts"].values()) == v["readings_total"] == len(v["readings"]) == 4
    assert v["counts"]["underpowered"] == 4  # 3 underlyings, 3 markets, both bounds
    assert v["powered"] == 0 and v["significant"] == 0


def test_direction_verdict_separates_a_powered_reading_from_a_blind_one():
    """The mixed case, which is the one the report actually hits: the market
    tier can reach significance at a width where the underlying tier still
    cannot, because strike ladders collapse into city-days. `powered` must
    count only the readings that could have rejected."""
    orders = [
        _disagreeing(f"KXHIGHNY-26JUL30-B{80 + c0}.5", "cross", c0 * 10 + i)
        for c0 in range(6)
        for i in range(3)
    ]

    v = direction_verdict(
        concentration_by_market(orders), concentration_by_market(orders, bound="opt")
    )

    assert v["readings"]["market_pess"] == "significant_over"
    assert v["readings"]["underlying_pess"] == "underpowered"  # 6 strikes, 1 city-day
    assert v["powered"] == 2 and v["significant"] == 2
    assert sum(v["counts"].values()) == 4


def test_status_never_contradicts_the_preserved_boolean():
    """`significant` is frozen for cross-report comparability, so the new
    status must be a refinement of it and not a second opinion — every
    `significant_*` implies the boolean, and no other status may."""
    fixtures = [
        [_disagreeing("KXHIGHNY-26JUL27-B83.5", "cross", i) for i in range(7)],
        [
            _disagreeing(f"KXHIGH{c}-26JUL30-B80.5", "pess", j * 10 + i)
            for j, c in enumerate(("NY", "MIA", "CHI"))
            for i in range(4)
        ],
        [
            _disagreeing(f"KXHIGH{c}-26JUL30-B80.5", "cross", j * 10 + i)
            for j, c in enumerate(("NY", "MIA", "CHI", "DEN", "AUS", "PHIL"))
            for i in range(3)
        ],
    ]
    for orders in fixtures:
        for bound in ("pess", "opt"):
            c = concentration_by_market(orders, bound=bound)
            for tier in ("market", "underlying"):
                status = c[f"direction_{tier}_status"]
                assert status in DIRECTION_STATUSES
                assert (status.startswith("significant_")) is c[f"direction_{tier}_significant"]


def test_order_novelty_of_one_can_hide_a_fully_repeated_unit_set(tmp_path):
    """THE LOAD-BEARING CASE, and it is not hypothetical.

    The 08-29 and 09-12 width-24 econ runs were deliberately spaced 336h apart
    so that `new_share_vs_all` would reach 1.0, and it did: 0 of 4,384 orders
    shared. But the verdict those runs are read for is a sign test over
    UNDERLYINGS, and 5 of the 7 were the same monthly prints, leaning the same
    way both times. Perfect order novelty is compatible with zero unit novelty,
    so the order-tier fields cannot certify a replication on their own."""
    out = tmp_path / "maker_bracket"
    nets = {"KXCPI-26AUG": -18, "KXCPIYOY-26AUG": -11, "KXFED-26SEP": 8}
    _write_report(
        out,
        "20260829T082019.json",
        {"KXCPI": 3},
        [("KXCPI-26AUG-T0.3", T0, 0.4)],
        nets=nets,
    )

    # every order is new -- a disjoint window, exactly as the spacing intended
    orders = [_order("KXCPI-26AUG-T0.3", T0 + timedelta(hours=336))]
    res = independence_vs_prior(
        out,
        orders,
        {"KXCPI": 3},
        _conc({"KXCPI-26AUG": -22, "KXCPIYOY-26AUG": -75, "KXFED-26SEP": 10}),
    )

    assert res["new_share_vs_all"] == 1.0  # the order tier says fully independent
    u = res["units"]
    assert u["here"] == 3
    assert u["shared_with_prior"] == 3
    assert u["new_vs_prior"] == 0 and u["new_share_vs_prior"] == 0.0
    assert u["new_vs_all"] == 0
    # and all three repeated units kept their sign: the "replication" is three
    # events agreeing with themselves on fresh quotes
    assert u["repeat_sign"] == {
        "shared_leaning": 3,
        "same_sign": 3,
        "opposite_sign": 0,
        "repeated": ["KXCPI-26AUG", "KXCPIYOY-26AUG", "KXFED-26SEP"],
    }


def test_a_unit_that_flipped_sign_is_not_counted_as_agreeing(tmp_path):
    """`same_sign` is the quantity that decides whether a repeated verdict is
    a second look; a repeated underlying that reversed is evidence AGAINST the
    prior reading and must never be folded in with the ones that agreed."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out,
        "20260829T082019.json",
        {"KXCPI": 2},
        [("KXCPI-26AUG-T0.3", T0, 0.4)],
        nets={"KXCPI-26AUG": -18, "KXFED-26SEP": 8},
    )
    res = independence_vs_prior(
        out,
        [_order("KXCPI-26AUG-T0.3", T0 + timedelta(hours=336))],
        {"KXCPI": 2},
        _conc({"KXCPI-26AUG": -22, "KXFED-26SEP": -3}),
    )
    assert res["units"]["repeat_sign"]["shared_leaning"] == 2
    assert res["units"]["repeat_sign"]["same_sign"] == 1
    assert res["units"]["repeat_sign"]["opposite_sign"] == 1


def test_a_unit_with_no_lean_in_either_run_has_no_sign_to_repeat(tmp_path):
    """net 0 is not a direction. Counting a tied underlying as agreeing would
    let a run of dead strikes manufacture agreement out of nothing."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out,
        "20260829T082019.json",
        {"KXCPI": 3},
        [("KXCPI-26AUG-T0.3", T0, 0.4)],
        nets={"KXCPI-26AUG": -18, "KXFED-26DEC": 0, "KXU3-26AUG": -4},
    )
    res = independence_vs_prior(
        out,
        [_order("KXCPI-26AUG-T0.3", T0 + timedelta(hours=336))],
        {"KXCPI": 3},
        _conc({"KXCPI-26AUG": -22, "KXFED-26DEC": -1, "KXU3-26AUG": 0}),
    )
    rs = res["units"]["repeat_sign"]
    # KXFED-26DEC is tied in the prior, KXU3-26AUG is tied here: neither leans
    # in BOTH, so only KXCPI-26AUG has a sign that can repeat
    assert rs["shared_leaning"] == 1 and rs["repeated"] == ["KXCPI-26AUG"]
    assert rs["same_sign"] == 1


def test_rolled_over_events_do_register_as_new_units(tmp_path):
    """The control. If the unit tier could not distinguish fresh events from
    repeated ones it would be a constant, not a measurement -- weather brackets
    roll their city-days daily and must read as genuinely new."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out,
        "20260829T082019.json",
        {"KXHIGHNY": 2},
        [("KXHIGHNY-26AUG28-T80", T0, 0.4)],
        nets={"KXHIGHNY-26AUG28": -5, "KXHIGHNY-26AUG29": 3},
    )
    res = independence_vs_prior(
        out,
        [_order("KXHIGHNY-26AUG30-T80", T0 + timedelta(hours=48))],
        {"KXHIGHNY": 2},
        _conc({"KXHIGHNY-26AUG30": -5, "KXHIGHNY-26AUG31": 3}),
    )
    u = res["units"]
    assert u["shared_with_prior"] == 0
    assert u["new_vs_prior"] == 2 and u["new_share_vs_prior"] == 1.0
    assert u["new_vs_all"] == 2
    assert u["repeat_sign"]["shared_leaning"] == 0 and u["repeat_sign"]["same_sign"] == 0


def test_unit_novelty_vs_all_unions_every_comparable_prior(tmp_path):
    """Same top-N churn defect as the order tier, one granularity up: an event
    that drops out of one run's top-N and returns in the next reads as a fresh
    unit against the immediate prior while an older run already sampled it."""
    out = tmp_path / "maker_bracket"
    _write_report(
        out,
        "20260801T000000.json",
        {"KXCPI": 1},
        [("KXCPI-26AUG-T0.3", T0, 0.4)],
        nets={"KXU3-26AUG": -7},
    )
    _write_report(
        out,
        "20260815T000000.json",
        {"KXCPI": 1},
        [("KXCPI-26AUG-T0.4", T0, 0.4)],
        nets={"KXCPI-26AUG": -18},
    )
    res = independence_vs_prior(
        out,
        [_order("KXCPI-26AUG-T0.5", T0 + timedelta(hours=336))],
        {"KXCPI": 1},
        _conc({"KXCPI-26AUG": -22, "KXU3-26AUG": -4}),
    )
    u = res["units"]
    # KXU3-26AUG is absent from the IMMEDIATE prior, so it reads new there...
    assert u["new_vs_prior"] == 1
    # ...but the 08-01 run already sampled it, so it is not new evidence at all
    assert u["new_vs_all"] == 0


def test_main_publishes_the_hold_it_takes_on_the_stream_archive(tmp_path, monkeypatch):
    """The bracket scores every market through a cursor on the file
    `collector.streamd` owns, so its hold is the whole scoring loop. Until
    2026-10-07 it published no attach block: a report holding a daemon's
    archive with nowhere to say for how long (mistakes #91, #102). The
    block must come from the RELEASE -- built inside the `with`, it would
    read `held_unknown_n 1` against the very attach it describes."""
    import sys

    from simulator import queuescore

    db = tmp_path / "hyxstream.duckdb"
    store = StreamStore(db)
    store.append_events(_image("A", 10, T0))
    store.append_trades(_trade("A", 12, T0 + timedelta(seconds=60), "0.4000", "35.00", "no"))
    store.append_events(_delta("A", 13, T0 + timedelta(seconds=60), "yes", "0.4000", "-30.00"))
    store.flush()
    out = tmp_path / "maker_bracket"
    argv = ["queuescore", "--hours", "1", "--stream-db", str(db), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    # One late hour in the receive-lag ledger: the window's LAST clock hour.
    from hyxlab import lagledger

    since = T0 + timedelta(seconds=59)
    lag = tmp_path / "lag.jsonl"
    lag.write_text(
        json.dumps(
            {
                "day": f"{since:%Y-%m-%d}",
                "hh": f"{since:%H}",
                "ch": "trades",
                "sampled": 9,
                "p50": 1.5,
                "p99": 9.0,
            }
        )
        + "\n"
    )
    monkeypatch.setattr(lagledger, "LEDGER", str(lag))
    queuescore.main()

    (report,) = [json.loads(p.read_text()) for p in out.glob("*.json")]
    # the report says itself how late its window's rows were received (#232)
    assert report["recv_lag"]["hours_late"] == 1 and report["recv_lag"]["worst_p50_s"] == 1.5
    assert report["recv_lag"]["hours_owed"] >= report["recv_lag"]["hours_measured"] == 1
    # the copied-out rows lived under the run's private scratch and are gone
    assert not list(tmp_path.rglob("queuescore-rows"))
    wait = report["attach_wait"]
    assert wait["db"] == "hyxstream.duckdb"
    assert wait["n"] == 1
    assert wait["held_n"] == 1 and wait["held_unknown_n"] == 0
    assert isinstance(wait["held_s_max"], float) and wait["held_s_max"] >= 0.0


def test_select_markets_ignores_deltas_outside_the_window(tmp_path):
    """A market whose only L2 deltas pre-date `since` cannot be scored
    (score_market reads deltas inside the window only), so it must not be
    SELECTED either -- and the EXISTS that selects it must carry the window
    bound, or it scans the whole archive (2026-10-15: the unbounded form
    spilled past 16 GiB and killed the weather width-24 bracket)."""
    db = tmp_path / "s.duckdb"
    store = StreamStore(db)
    _tape_market(store, "KXHIGHNY-26JUL13-B84.5", 10)
    # prints inside the window, but the only delta is an hour before it
    stale = "KXHIGHCHI-26JUL13-B70.5"
    store.append_events(_delta(stale, 50, T0 - timedelta(hours=1), "yes", "0.1000", "1.00"))
    for i in range(3):
        store.append_trades(
            _trade(stale, 60 + i, T0 + timedelta(seconds=10 + i), "0.4000", "5.00", "no")
        )
    store.flush()

    conn = duckdb.connect(str(db), read_only=True)
    top = select_markets(conn, T0 - timedelta(minutes=1), top_n=8)
    conn.close()
    assert top == ["KXHIGHNY-26JUL13-B84.5"]


class _Recording:
    """A connection that remembers every statement it was handed."""

    def __init__(self, conn):
        self.conn, self.sql = conn, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self.conn.execute(sql, params or [])


def test_select_markets_never_joins_the_tape_to_the_book(tmp_path, monkeypatch):
    """12-03's window held 222.6M prints over 19.6M distinct markets and the
    one-statement EXISTS died at the archive pool. The selection ranks the
    tape, then probes the book for the ranked candidates only -- and when a
    page of candidates carries too few deltas it reads the next, larger
    page rather than returning short."""
    from simulator import queuescore

    db = tmp_path / "s.duckdb"
    store = StreamStore(db)
    # Five markets with tape and book: 6, 5, 4, 3, 2 prints, in rank order.
    booked = [f"KXHIGHNY-26JUL13-B8{i}.5" for i in range(5)]
    seq = 10
    for rank, mid in enumerate(booked):
        _tape_market(store, mid, seq)
        for j in range(5 - rank):
            store.append_trades(
                _trade(mid, seq + 3 + j, T0 + timedelta(seconds=40 + j), "0.4000", "5.00", "no")
            )
        seq += 20
    # Three with MORE prints than any of them and no book at all, and one
    # tied with the last booked market on prints: the id breaks the tie.
    for k in range(3):
        for j in range(9):
            store.append_trades(
                _trade(f"KXMVE-PARLAY{k}", seq + j, T0 + timedelta(seconds=j), "0.4", "5.00", "no")
            )
        seq += 20
    # A book IMAGE is not a delta: the best-printed market stays unselectable.
    store.append_events(_image("KXMVE-PARLAY0", seq, T0))
    seq += 20
    tied = "KXHIGHAUS-26JUL13-B70.5"
    _tape_market(store, tied, seq)
    store.append_trades(_trade(tied, seq + 5, T0 + timedelta(seconds=50), "0.4", "5.00", "no"))
    store.flush()

    monkeypatch.setattr(queuescore, "SELECT_CANDIDATES_PER_MARKET", 1)
    conn = _Recording(duckdb.connect(str(db), read_only=True))
    since = T0 - timedelta(minutes=1)
    top = select_markets(conn, since, top_n=2)
    assert top == booked[:2]
    # Page 1 was the two best-printed markets, both bookless: a second round ran.
    assert len(conn.sql) == 4, conn.sql
    assert not [q for q in conn.sql if "stream_trades" in q and "book_events" in q]
    for q in conn.sql:
        assert "venue='kalshi'" in q and "recv_ts > ?" in q, q
    # Asked for more than exist: every booked market, in rank order, tie on the id.
    assert select_markets(conn, since, top_n=50) == [*booked[:4], tied, booked[4]]
    assert select_markets(conn, since, top_n=5, series=["KXMVE"]) == []
    conn.conn.close()


def test_the_window_aggregate_stays_unbounded():
    """The one read in `main` that must NOT carry the #124 bound.

    `since` is `max(recv_ts)` over `book_events`, and bare, DuckDB folds
    it from the table's statistics: measured 2026-10-16 over 1,233,940,516
    rows, 0.085s with an EXPLAIN ANALYZE total of 0.0000s. The same
    aggregate under `WHERE venue='kalshi'` loses the fold and scans the
    column -- 2.96s, 35x more, every second of it a hold on the file
    `collector.streamd` owns. "Bound every read" is the rule for a
    correlated scan; for a statistics-folded aggregate it is the regression.
    """
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "simulator/queuescore.py").read_text()
    body = src.split("def main(", 1)[1]
    aggs = re.findall(r'"SELECT max\(recv_ts\)[^"]*"', body)
    assert aggs == [
        '"SELECT max(recv_ts) - INTERVAL 1 HOUR * CAST(? AS INTEGER) FROM book_events"'
    ], (
        "the window aggregate is folded from statistics only while it is bare;"
        f" a WHERE there is a 1.2e9-row column scan under the daemon's lock: {aggs}"
    )


def test_streamed_rows_survive_a_query_on_the_same_connection(tmp_path):
    """The book scan runs on its OWN cursor, so a caller that touches the
    connection between yields (a memory sample, a progress read) does not
    replace the pending result. Measured 2026-10-30 on the live archive: a
    `duckdb_memory()` read after the first yield ended the scan at the next
    `fetchmany` -- exactly 12 x 65,536 rows of 6.9M, six of eight markets
    yielded EMPTY with 70-85k trades each, and no error anywhere."""
    from hyxlab.streamstore import StreamStore

    db = tmp_path / "hyxstream.duckdb"
    store = StreamStore(db)
    for mid, base in (("A", 10), ("B", 20), ("C", 30)):
        store.append_events(_image(mid, base, T0))
        for k in range(1, 6):
            store.append_events(
                _delta(mid, base + k, T0 + timedelta(seconds=k), "yes", "0.1000", "1.00")
            )
        store.append_trades(
            _trade(mid, base + 9, T0 + timedelta(seconds=9), "0.4000", "1.00", "no")
        )
    store.flush()

    since = T0 - timedelta(minutes=1)
    conn = duckdb.connect(str(db), read_only=True)
    try:
        whole = fetch_rows(conn, ["A", "B", "C"], since)
        streamed = []
        for m, ev, tr in iter_market_rows(conn, ["A", "B", "C"], since, chunk=4):
            streamed.append((m, ev, tr))
            conn.execute("SELECT 1").fetchall()  # the caller's own read
    finally:
        conn.close()
    assert [m for m, _, _ in streamed] == ["A", "B", "C"]
    assert {m: (ev, tr) for m, ev, tr in streamed} == whole
    assert all(len(ev) > 4 for _, ev, _ in streamed)  # every group spans a chunk boundary


def test_copied_out_rows_replay_exactly_as_the_archive_rows(tmp_path):
    """`main` sorts and replays a private COPY of the selected rows, with
    `hyxstream.duckdb` released (2026-11-13: the in-hold `ORDER BY` was
    killed at the unit's 4G cap on 3.32M rows, 142s of hold and no report).
    The copy must hand `iter_market_rows` exactly what the archive did --
    types and NULLs through parquet included -- must leave out what the
    window and the selection leave out, and the archive must be free while
    the copy is read."""
    import subprocess
    import sys

    from hyxlab.store import held_attach
    from hyxlab.streamstore import StreamStore
    from simulator.bookreplay import copy_out, scratch_rows

    db = tmp_path / "hyxstream.duckdb"
    store = StreamStore(db)
    for mid, base in (("A'x", 10), ("B", 20), ("C", 30)):
        store.append_events(_image(mid, base, T0))
        for k in range(1, 6):
            store.append_events(
                _delta(mid, base + k, T0 + timedelta(seconds=k), "yes", "0.1000", "1.00")
            )
        store.append_trades(
            _trade(mid, base + 9, T0 + timedelta(seconds=9), "0.4000", "1.00", "no")
        )
    store.flush()

    since = T0 + timedelta(seconds=2)  # cuts the image and two deltas per market
    picked = ["A'x", "B"]  # "C" is in the archive and not selected
    scratch = tmp_path / "scratch"

    # From OUTSIDE the process: a same-process attach is served from the
    # instance already open and proves nothing about the file lock.
    def writer_probe():
        code = "import duckdb,sys; duckdb.connect(sys.argv[1]).close()"
        return subprocess.run([sys.executable, "-c", code, str(db)], capture_output=True, text=True)

    with held_attach(db) as conn:
        direct = fetch_rows(conn, picked, since)
        copy_out(conn, picked, since, scratch)
        refused = writer_probe()
    with scratch_rows(scratch) as sconn:
        probe = writer_probe()
        copied = {m: (ev, tr) for m, ev, tr in iter_market_rows(sconn, picked, since, chunk=2)}
        n_c = sconn.execute("SELECT count(*) FROM book_events WHERE market_id = 'C'").fetchone()[0]
    assert refused.returncode != 0  # vacuity guard: the probe does see a hold
    assert probe.returncode == 0, probe.stderr  # a writer gets the archive during the replay
    assert copied == direct
    assert all(len(ev) == 3 and len(tr) == 1 for ev, tr in copied.values())
    assert n_c == 0


def test_cost_line_never_reads_a_post_release_replay_as_a_share_of_the_hold():
    from simulator.queuescore import cost_block, cost_line

    cost = cost_block(
        {"held_s_total": 40.0, "held_unknown_n": 0},
        score_s=3.0,
        rows={"A": (5, 1)},
        rss_peak_mb=1.0,
    )
    assert "held 40.0s of which replay 3.0s;" in cost_line(cost)
    assert "held 40.0s then replay 3.0s after the release;" in cost_line(cost, inside_hold=False)
