"""The sweep asks for candles of same-window markets in ONE request (mistakes #277).

Until 2026-12-04 `sweep_series` made one candlesticks request per market:
83,385 that day, 77,559 of them on 35 crypto ladders whose hourly events list
100-300 strikes sharing one open and one close -- 576 of the run's 783 min.
Kalshi's `GET /markets/candlesticks` answers up to 100 markets for the
rate-limit charge of one (measured: `x-ratelimit-cost: 50` for 1, 10 and 100
tickers alike) with the same candle objects.

What these pin: the batch arm writes exactly what the per-market arm writes
(rows, order, marks, watermark, tape requests); a market the batch did not
answer for is FETCHED, never read as empty; a refused batch costs the sweep
nothing but the one request; and a market that made no request takes no pause.
"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
import requests

from collector import sweep as sweep_mod
from collector.venues import kalshi_batch
from collector.venues.kalshi_batch import batch_capacity
from collector.venues.kalshi_batch import get_candlesticks_batch as real_batch

FMT = "%Y-%m-%dT%H:%M:%SZ"
# A fixed hour: nothing here is read against the wall clock (the listing is
# faked), and a module must not stamp the clock at import.
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _candle(end: datetime, volume="0.00") -> dict:
    return {"end_period_ts": int(end.timestamp()), "volume_fp": volume}


def _market(ticker: str, close: datetime, life_h: int = 1) -> dict:
    return {
        "ticker": ticker,
        "open_time": (close - timedelta(hours=life_h)).strftime(FMT),
        "close_time": close.strftime(FMT),
    }


class _Store:
    def __init__(self):
        self.candles: list = []
        self.marks: list = []
        self.watermark_writes: list = []

    def watermark(self, series):
        return None

    def set_watermark(self, series, ts):
        self.watermark_writes.append(ts)

    def log_sweep(self, *a):
        pass

    def upsert_markets(self, infos):
        pass

    def insert_candles(self, rows):
        self.candles.extend(rows)
        return len(rows)

    def insert_trades(self, rows):
        pass

    def mark_trades_swept_many(self, marks):
        self.marks.extend(marks)


class _Venue:
    """Both endpoints over one table of candles, with every call recorded."""

    def __init__(self, markets: list[dict], candles: dict[str, list[dict]]):
        self.markets = markets
        self.candles = candles
        self.single: list[str] = []
        self.batches: list[tuple[list[str], int, int]] = []
        self.tapes: list[str] = []
        self.pauses: list[float] = []
        self.unanswered: set[str] = set()
        self.batch_errors: list[Exception] = []

    def get_single(self, series, ticker, *a, **k):
        self.single.append(ticker)
        return list(self.candles[ticker])

    def get_batch(self, tickers, start_ts, end_ts, period_interval=60, session=None):
        self.batches.append((list(tickers), start_ts, end_ts))
        if self.batch_errors:
            raise self.batch_errors.pop(0)
        return {t: list(self.candles[t]) for t in tickers if t not in self.unanswered}

    def get_trades(self, ticker, **k):
        self.tapes.append(ticker)
        return [], False


def _run(monkeypatch, venue: _Venue, batch: bool, **kw) -> _Store:
    store = _Store()

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield store

    monkeypatch.setattr(sweep_mod, "BATCH_CANDLES", batch)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(
        sweep_mod.kalshi, "get_markets_ascending", lambda *a, **k: (list(venue.markets), False)
    )
    monkeypatch.setattr(sweep_mod.kalshi, "get_candlesticks", venue.get_single)
    monkeypatch.setattr(kalshi_batch, "get_candlesticks_batch", venue.get_batch)
    monkeypatch.setattr(sweep_mod.kalshi, "get_trades", venue.get_trades)
    monkeypatch.setattr(
        sweep_mod.kalshi, "candle_row", lambda s, m, c, p: (m["ticker"], c["end_period_ts"])
    )
    monkeypatch.setattr(sweep_mod.kalshi, "to_market_info", lambda m: m)
    monkeypatch.setattr(sweep_mod.time, "sleep", venue.pauses.append)
    monkeypatch.setattr(sweep_mod, "_TAPES_SKIPPED", 0)
    sweep_mod.reset_candle_batch()
    sweep_mod.sweep_series("unused.duckdb", "KXT", 2, session=None, **kw)
    return store


def _ladder(n_events: int = 3, strikes: int = 4):
    """Hourly events of `strikes` markets each, plus one lone daily market,
    one strike per event traded and one whose candles stop short of the close."""
    markets, candles = [], {}
    for e in range(n_events):
        close = NOW - timedelta(hours=10 - e)
        for k in range(strikes):
            t = f"KXT-E{e}-S{k}"
            markets.append(_market(t, close))
            if k == 1:
                candles[t] = [_candle(close, "7.00")]  # traded: the tape is fetched
            elif k == 2:
                candles[t] = [_candle(close - timedelta(hours=1))]  # short of the close
            else:
                candles[t] = [_candle(close)]  # proven empty
    lone_close = NOW - timedelta(hours=5)
    markets.append(_market("KXT-DAILY", lone_close, life_h=24))
    candles["KXT-DAILY"] = [_candle(lone_close - timedelta(hours=h)) for h in (2, 1, 0)]
    return markets, candles


def test_the_batch_arm_writes_exactly_what_the_per_market_arm_writes(monkeypatch):
    markets, candles = _ladder()
    one = _Venue(markets, candles)
    a = _run(monkeypatch, one, batch=False)
    many = _Venue(markets, candles)
    b = _run(monkeypatch, many, batch=True)
    assert many.batches, "vacuous: the batch arm never asked for a batch"
    assert (b.candles, b.marks, b.watermark_writes, many.tapes) == (
        a.candles,
        a.marks,
        a.watermark_writes,
        one.tapes,
    )


def test_markets_sharing_an_open_and_a_close_share_one_request(monkeypatch):
    markets, candles = _ladder(n_events=2, strikes=4)
    venue = _Venue(markets, candles)
    _run(monkeypatch, venue, batch=True)
    closes = [int((NOW - timedelta(hours=10 - e)).timestamp()) for e in range(2)]
    assert venue.batches == [
        ([f"KXT-E0-S{k}" for k in range(4)], closes[0] - 3600, closes[0]),
        ([f"KXT-E1-S{k}" for k in range(4)], closes[1] - 3600, closes[1]),
    ]
    # the lone daily market has nothing to share a request with: the old path
    assert venue.single == ["KXT-DAILY"]


def test_a_market_the_batch_did_not_answer_for_is_fetched_not_read_as_empty(monkeypatch):
    markets, candles = _ladder(n_events=1, strikes=4)
    venue = _Venue(markets, candles)
    venue.unanswered = {"KXT-E0-S1"}  # the traded strike
    store = _run(monkeypatch, venue, batch=True)
    assert "KXT-E0-S1" in venue.single
    assert ("KXT-E0-S1", candles["KXT-E0-S1"][0]["end_period_ts"]) in store.candles
    assert venue.tapes.count("KXT-E0-S1") == 1
    assert sweep_mod.candle_batch_block() == {"requests": 1, "markets": 3, "fallback_markets": 1}


def test_an_unanswered_market_does_not_reopen_a_batch(monkeypatch):
    # Two unanswered strikes share times: without the single-only set the
    # first would open a second batch for the pair, and so on per market.
    markets, candles = _ladder(n_events=1, strikes=4)
    venue = _Venue(markets, candles)
    venue.unanswered = {"KXT-E0-S2", "KXT-E0-S3"}
    _run(monkeypatch, venue, batch=True)
    assert len(venue.batches) == 1
    assert [t for t in venue.single if t.startswith("KXT-E0")] == ["KXT-E0-S2", "KXT-E0-S3"]


def _http_error(code: int, retry_after: str | None = None) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = code
    if retry_after is not None:
        resp.headers["Retry-After"] = retry_after
    return requests.HTTPError(f"HTTP {code}", response=resp)


def test_a_refused_batch_costs_one_request_and_every_market_is_fetched_singly(monkeypatch, capsys):
    markets, candles = _ladder(n_events=1, strikes=4)
    reference = _run(monkeypatch, _Venue(markets, candles), batch=False)
    venue = _Venue(markets, candles)
    venue.batch_errors = [_http_error(400)]
    store = _run(monkeypatch, venue, batch=True)
    assert len(venue.batches) == 1, "a refused batch was retried per market"
    assert venue.single[:4] == [f"KXT-E0-S{k}" for k in range(4)]
    assert (store.candles, store.marks) == (reference.candles, reference.marks)
    assert sweep_mod.candle_batch_block() == {"requests": 0, "markets": 0, "fallback_markets": 4}
    assert "candle batch of 4 refused: HTTP 400" in capsys.readouterr().out


def test_a_rate_limited_batch_waits_and_is_asked_once_more(monkeypatch):
    markets, candles = _ladder(n_events=1, strikes=4)
    venue = _Venue(markets, candles)
    venue.batch_errors = [_http_error(429, retry_after="3")]
    _run(monkeypatch, venue, batch=True)
    assert len(venue.batches) == 2
    assert 3.0 in venue.pauses, "the venue's Retry-After was not waited out"
    assert not [t for t in venue.single if t.startswith("KXT-E0")]


def test_a_batch_rate_limited_twice_fails_the_series_like_a_single_request(monkeypatch):
    markets, candles = _ladder(n_events=1, strikes=4)
    venue = _Venue(markets, candles)
    venue.batch_errors = [_http_error(429), _http_error(429)]
    with pytest.raises(requests.HTTPError):
        _run(monkeypatch, venue, batch=True)
    assert venue.single == [], "a 429 storm was answered with a request per market"


def test_only_a_market_that_made_a_request_takes_the_pause(monkeypatch):
    # One event of 6 strikes, every tape proven empty: ONE request, one pause.
    close = NOW - timedelta(hours=6)
    markets = [_market(f"KXT-S{k}", close) for k in range(6)]
    candles = {m["ticker"]: [_candle(close)] for m in markets}
    venue = _Venue(markets, candles)
    _run(monkeypatch, venue, batch=True)
    assert venue.pauses.count(sweep_mod.CANDLES_PAUSE_S) == 1
    # ... and one more for each tape actually fetched
    candles["KXT-S4"] = [_candle(close, "2.00")]
    venue = _Venue(markets, candles)
    _run(monkeypatch, venue, batch=True)
    assert venue.tapes == ["KXT-S4"]
    assert venue.pauses.count(sweep_mod.CANDLES_PAUSE_S) == 2
    # the per-market arm is paced as it always was: once per market
    venue = _Venue(markets, candles)
    _run(monkeypatch, venue, batch=False)
    assert venue.pauses.count(sweep_mod.CANDLES_PAUSE_S) == 6


def test_a_listing_untraded_market_is_never_put_in_a_batch(monkeypatch):
    close = NOW - timedelta(hours=6)
    markets = [dict(_market(f"KXT-S{k}", close), volume_fp="0.00") for k in range(5)]
    markets[1]["volume_fp"] = markets[3]["volume_fp"] = "4.00"
    candles = {m["ticker"]: [_candle(close, "4.00")] for m in markets}
    venue = _Venue(markets, candles)
    store = _run(monkeypatch, venue, batch=True, skip_untraded=True)
    assert venue.batches == [
        (["KXT-S1", "KXT-S3"], int(close.timestamp()) - 3600, int(close.timestamp()))
    ]
    assert venue.single == []
    assert sorted(t for t, _, s in store.marks if s == "listing_untraded") == [
        "KXT-S0",
        "KXT-S2",
        "KXT-S4",
    ]


# -- the planner ---------------------------------------------------------------


def _plan(markets, i=0, skip=(), have=None, **kw):
    keys = []
    for m in markets:
        o, c = sweep_mod._ts(m.get("open_time")), sweep_mod._ts(m.get("close_time"))
        keys.append(None if o is None or c is None else (o, c))
    return sweep_mod.batch_ahead(markets, keys, i, set(skip), have, **kw)


def test_the_planner_gathers_same_window_markets_across_an_interleaved_listing():
    a, b = NOW - timedelta(hours=9), NOW - timedelta(hours=8)
    markets = [
        _market("A0", a),
        _market("B0", b),
        _market("A1", a),
        _market("B1", b),
        _market("A2", a),
    ]
    assert _plan(markets, 0) == ["A0", "A1", "A2"]
    assert _plan(markets, 1) == ["B0", "B1"]


def test_the_planner_leaves_out_skipped_and_already_fetched_markets():
    close = NOW - timedelta(hours=9)
    markets = [_market(f"S{k}", close) for k in range(5)]
    assert _plan(markets, 0, skip={"S2"}, have={"S3": []}) == ["S0", "S1", "S4"]


def test_the_planner_stops_at_the_venues_capacity_for_the_window():
    close = NOW - timedelta(hours=9)
    hourly = [_market(f"H{k}", close) for k in range(130)]
    assert len(_plan(hourly, 0)) == 100
    # 200 h of life: 10,000 // 201 periods = 49 markets a request
    long = [_market(f"L{k}", close, life_h=200) for k in range(130)]
    assert len(_plan(long, 0)) == 49


def test_the_planner_respects_the_url_bound_and_the_lookahead():
    close = NOW - timedelta(hours=9)
    markets = [_market(f"S{k:02d}", close) for k in range(20)]
    # "S00" + ",Sxx" * n <= 11 chars -> two more tickers
    assert _plan(markets, 0, max_chars=11) == ["S00", "S01", "S02"]
    assert _plan(markets, 0, lookahead=4) == ["S00", "S01", "S02", "S03", "S04"]


def test_a_market_with_no_times_or_a_window_too_long_to_share_goes_alone():
    close = NOW - timedelta(hours=9)
    no_time = [{"ticker": "X0"}, _market("X1", close)]
    assert _plan(no_time, 0) == ["X0"]
    # past 5,000 periods a request cannot carry two markets
    ancient = [_market(f"M{k}", close, life_h=5200) for k in range(3)]
    assert _plan(ancient, 0) == ["M0"]


# -- the venue's limits, as its own 400s stated them ---------------------------


@pytest.mark.parametrize(
    "hours, cap",
    [(1, 100), (98, 100), (99, 100), (150, 66), (4999, 2), (5000, 1), (20000, 0)],
)
def test_capacity_is_tickers_times_periods_of_the_requested_window(hours, cap):
    assert batch_capacity(0, hours * 3600) == cap


def test_capacity_charges_a_partial_period_as_a_whole_one():
    assert batch_capacity(0, 99 * 3600 + 1) == 10_000 // 101


# -- the request itself --------------------------------------------------------


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _wire_get(monkeypatch, payload):
    calls = []

    def fake_get(sess, url, params, **kw):
        calls.append((url, dict(params), kw))
        return _Resp(payload)

    monkeypatch.setattr(kalshi_batch.kalshi, "_get_with_429_retry", fake_get)
    return calls


def test_the_request_names_every_ticker_and_one_window(monkeypatch):
    calls = _wire_get(monkeypatch, {"markets": []})
    real_batch(["A", "B", "C"], 100, 3700, session=object())
    ((url, params, kw),) = calls
    assert url.endswith("/trade-api/v2/markets/candlesticks")
    assert params == {
        "market_tickers": "A,B,C",
        "start_ts": 100,
        "end_ts": 3700,
        "period_interval": 60,
    }
    assert "transport_budget" in kw


def test_the_answer_is_by_ticker_and_an_unasked_or_missing_market_is_not_invented(monkeypatch):
    c = {"end_period_ts": 3600, "volume_fp": "0.00"}
    payload = {
        "markets": [
            {"market_ticker": "A", "candlesticks": [c]},
            {"market_ticker": "B", "candlesticks": None},
            {"market_ticker": "ZZ", "candlesticks": [c]},
        ]
    }
    _wire_get(monkeypatch, payload)
    assert real_batch(["A", "B", "C"], 0, 3600, session=object()) == {"A": [c], "B": []}


def test_a_request_the_venue_would_refuse_is_never_sent(monkeypatch):
    calls = _wire_get(monkeypatch, {"markets": []})
    with pytest.raises(ValueError, match="capacity of 66"):
        real_batch([f"T{k}" for k in range(67)], 0, 150 * 3600, session=object())
    assert real_batch([], 0, 3600, session=object()) == {}
    assert calls == []


# -- the done line -------------------------------------------------------------


def test_the_done_dict_carries_the_runs_batch_counts(monkeypatch):
    class _S:
        def log_sweep(self, *a):
            pass

        def counts(self):
            return {}

        def close(self):
            pass

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield _S()

    def fake_series(db, ticker, days, sess, budget, **k):
        sweep_mod._CANDLE_BATCH["requests"] += 3
        sweep_mod._CANDLE_BATCH["markets"] += 290
        sweep_mod._CANDLE_BATCH["fallback_markets"] += 1
        return 291, 0, False

    # a count left over from an earlier run in this process must not leak in
    sweep_mod._CANDLE_BATCH["requests"] = 99
    targets = [{"ticker": t, "category": "Test"} for t in ("KXA", "KXB")]
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", lambda sess: [])
    monkeypatch.setattr(sweep_mod, "refresh_series", lambda store, sess, series=None: targets)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "sweep_series", fake_series)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])
    assert totals["candle_batches"] == {"requests": 6, "markets": 580, "fallback_markets": 2}
