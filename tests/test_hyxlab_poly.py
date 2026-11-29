"""Polymarket archival: flatteners pinned to probed API shapes, store
round-trips, YES-normalization of trades."""

from datetime import UTC, datetime

import pytest
import requests

from collector.venues import polymarket as poly
from collector.venues.polymarket import (
    gamma_market_info,
    iter_markets_by_volume,
    poly_trade_row,
    price_rows,
    token_pair,
)
from hyxlab.store import Store

GAMMA_ROW = {
    "id": "558963",
    "question": "Will Morocco win the 2026 FIFA World Cup?",
    "conditionId": "0x37a6de1b",
    "slug": "morocco-2026-wc",
    "endDate": "2026-07-20T00:00:00Z",
    "volumeNum": "138647014.5",
    "liquidityNum": "2310299.8",
    "clobTokenIds": '["69910730841487615802", "5015436051822"]',
    "closed": False,
}

TRADE_ROW = {
    "proxyWallet": "0xbc13c7d5",
    "side": "BUY",
    "asset": "4619766065218912142666",
    "conditionId": "0xe3e3c90a",
    "size": 2000,
    "price": 0.001,
    "timestamp": 1783480483,
    "outcome": "Yes",
    "transactionHash": "0xa671a72f",
}


def test_gamma_market_info_open_market():
    info = gamma_market_info(GAMMA_ROW)
    assert info.venue == "polymarket"
    assert info.market_id == "0x37a6de1b"
    assert info.result == ""
    assert info.close_time == datetime(2026, 7, 20, tzinfo=UTC)
    assert token_pair(GAMMA_ROW) == ("69910730841487615802", "5015436051822")


def test_gamma_market_info_settled_result_from_outcome_prices():
    closed = {**GAMMA_ROW, "closed": True, "outcomePrices": '["0", "1"]'}
    assert gamma_market_info(closed).result == "no"
    closed = {**GAMMA_ROW, "closed": True, "outcomePrices": '["1", "0"]'}
    assert gamma_market_info(closed).result == "yes"


def test_a_market_the_venue_resolved_fifty_fifty_is_void_not_a_no():
    # Measured 2026-11-27: 5 of the 500 most recently closed markets (cancelled
    # esports matches). Until then `prices[0] > 0.5` filed each as a NO.
    row = {**GAMMA_ROW, "closed": True, "outcomePrices": '["0.5", "0.5"]'}
    assert gamma_market_info({**row, "umaResolutionStatus": "resolved"}).result == "void"
    assert gamma_market_info(row).result == "void"
    odd = {**GAMMA_ROW, "closed": True, "outcomePrices": '["0.7", "0.3"]'}
    assert gamma_market_info({**odd, "umaResolutionStatus": "resolved"}).result == "void"


def test_a_closed_market_not_yet_resolved_is_left_for_the_next_sweep():
    odd = {**GAMMA_ROW, "closed": True, "outcomePrices": '["0.8", "0.2"]'}
    assert gamma_market_info(odd).result == ""
    assert gamma_market_info({**odd, "umaResolutionStatus": "proposed"}).result == ""
    # ...and one side of a terminal pair alone is not a resolution.
    half = {**GAMMA_ROW, "closed": True, "outcomePrices": '["1", "0.5"]'}
    assert gamma_market_info(half).result == ""


def test_terminal_prices_settle_whatever_the_resolution_flag_says():
    for status in (None, "resolved", "proposed"):
        row = {**GAMMA_ROW, "closed": True, "umaResolutionStatus": status}
        assert gamma_market_info({**row, "outcomePrices": '["0.9995", "0.0005"]'}).result == "yes"
        assert gamma_market_info({**row, "outcomePrices": ["0", "1"]}).result == "no"


def test_an_open_market_or_a_malformed_price_list_has_no_result():
    assert gamma_market_info({**GAMMA_ROW, "outcomePrices": '["1", "0"]'}).result == ""
    for bad in ('["1"]', '["1", "0", "0"]', '["x", "0"]', None, ""):
        assert gamma_market_info({**GAMMA_ROW, "closed": True, "outcomePrices": bad}).result == ""


def test_poly_trade_yes_normalization():
    # BUY Yes @ 0.001 -> yes_price 0.001, aggressor toward yes
    r = poly_trade_row(TRADE_ROW)
    assert (r[0], r[1]) == ("polymarket", "0xe3e3c90a")
    assert r[4] == 0.001 and r[6] == "yes"
    # SELL No @ 0.97 -> yes_price 0.03, SELLing No = pressure toward yes
    r = poly_trade_row({**TRADE_ROW, "side": "SELL", "outcome": "No", "price": 0.97})
    assert r[4] == 0.03 and r[6] == "yes"
    # BUY No @ 0.97 -> yes_price 0.03, aggressor toward no
    r = poly_trade_row({**TRADE_ROW, "side": "BUY", "outcome": "No", "price": 0.97})
    assert r[4] == 0.03 and r[6] == "no"


def test_poly_trade_rows_dedup_in_store(tmp_path):
    store = Store(tmp_path / "t.duckdb")
    row = poly_trade_row(TRADE_ROW)
    assert store.insert_trades([row]) == 1
    assert store.insert_trades([row]) == 0
    store.close()


def test_price_rows_roundtrip_and_watermark(tmp_path):
    hist = [{"t": 1783480000, "p": 0.42}, {"t": 1783483600, "p": 0.43}]
    rows = price_rows("tok1", "0xcond", "yes", hist)
    store = Store(tmp_path / "t.duckdb")
    assert store.insert_poly_prices(rows) == 2
    assert store.insert_poly_prices(rows) == 0  # (token, ts) dedup
    wm = store.poly_price_watermarks()
    assert wm["tok1"] == datetime.fromtimestamp(1783483600, tz=UTC).replace(tzinfo=None)
    store.close()


class _KeysetSession:
    """Canned Gamma /markets/keyset responses (shapes probed 2026-07-08:
    offset paging rejects offset > 2000; keyset chains via after_cursor)."""

    def __init__(self, pages, error_first=False):
        self.pages = pages  # cursor-or-None -> response dict
        self.calls = []
        self._error_next = error_first

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params)))

        class R:
            def __init__(self, body):
                self._body = body

            def json(self):
                return self._body

        assert url.endswith("/markets/keyset")
        if self._error_next:
            self._error_next = False
            return R({"type": "validation error", "error": "boom"})
        return R(self.pages[params.get("after_cursor")])


def _mkt(mid, vol):
    return {"id": mid, "volumeNum": vol}


def test_iter_markets_keyset_follows_cursor_and_stops_at_threshold(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _KeysetSession(
        {
            None: {"markets": [_mkt("1", 500.0), _mkt("2", 200.0)], "next_cursor": "C1"},
            "C1": {"markets": [_mkt("3", 150.0), _mkt("4", 50.0)], "next_cursor": "C2"},
        }
    )
    out = iter_markets_by_volume(100.0, session=sess)
    assert [m["id"] for m in out] == ["1", "2", "3"]  # 50 < threshold dropped
    assert len(sess.calls) == 2  # below-threshold tail ends the walk
    assert sess.calls[0][1]["volume_num_min"] == "100.0"  # server-side filter too
    assert sess.calls[1][1]["after_cursor"] == "C1"


def test_iter_markets_keyset_retries_error_page_once(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _KeysetSession(
        {None: {"markets": [_mkt("1", 500.0)], "next_cursor": None}},
        error_first=True,
    )
    out = iter_markets_by_volume(100.0, session=sess)
    assert [m["id"] for m in out] == ["1"]


def test_iter_markets_keyset_null_markets_page_ends_walk(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _KeysetSession({None: {"markets": None, "next_cursor": "C1"}})
    assert iter_markets_by_volume(100.0, session=sess) == []


def test_iter_markets_keyset_persistent_error_logs_incomplete(monkeypatch, capsys):
    """The Gamma-offset regression class: a walk that stops early must
    say so in the same run, not wait for the QA tripwire a day later."""
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class _AlwaysError(_KeysetSession):
        def get(self, url, params=None, timeout=None):
            self.calls.append((url, dict(params)))

            class R:
                status_code = 200

                def json(self):
                    return {"type": "validation error"}

            return R()

    sess = _AlwaysError({})
    out = iter_markets_by_volume(100.0, session=sess)
    assert out == []
    # 4-attempt ladder (~65s). The long ladder existed for a fault
    # window the 2026-08-22 probes falsified; the tail fault it was
    # chasing is persistent, so waiting longer buys nothing and the
    # chain restart is the real recovery. Page 0 has nothing collected
    # below which to restart, so this walk is genuinely INCOMPLETE.
    assert len(sess.calls) == 4
    logged = capsys.readouterr().out
    assert "INCOMPLETE" in logged
    # Each failed attempt logs status + clock so the window's length
    # gets measured from the journal.
    assert "attempt 1 failed" in logged
    assert "cursor None" in logged


def test_iter_markets_keyset_non_json_body_retries_then_incomplete(monkeypatch, capsys):
    """A Gamma 5xx with an HTML body must hit the same retry/INCOMPLETE
    path, not raise out of the walk."""
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class _NonJson(_KeysetSession):
        def get(self, url, params=None, timeout=None):
            self.calls.append((url, dict(params)))

            class R:
                status_code = 502

                def json(self):
                    raise ValueError("no JSON")

            return R()

    sess = _NonJson({})
    out = iter_markets_by_volume(100.0, session=sess)
    assert out == []
    assert len(sess.calls) == 4  # shortened ladder; see the restart tests below
    assert "INCOMPLETE" in capsys.readouterr().out


class _TailFaultSession(_KeysetSession):
    """Gamma's tail fault: the last page of a chain 500s instead of
    carrying `next_cursor: null`. A fresh chain ceilinged below the
    last collected row serves that remainder (probed 2026-08-22)."""

    def __init__(self):
        super().__init__({})
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params)))
        ceiling = params.get("volume_num_max")

        class R:
            status_code = 500

            def __init__(self, body=None):
                self._body = body

            def json(self):
                if self._body is None:
                    raise ValueError("no JSON")
                return self._body

        if ceiling is None:
            if not params.get("after_cursor"):
                return R({"markets": [_mkt("1", 500.0), _mkt("2", 300.0)], "next_cursor": "C1"})
            return R()  # tail of the first chain: persistent 500
        # Restarted chain: the ceiling row comes back as a duplicate.
        return R({"markets": [_mkt("2", 300.0), _mkt("3", 200.0)], "next_cursor": None})


def test_iter_markets_keyset_restarts_chain_below_last_row(monkeypatch, capsys):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _TailFaultSession()
    out = iter_markets_by_volume(100.0, session=sess)

    # The tail is recovered and the boundary row is not double-counted.
    assert [m["id"] for m in out] == ["1", "2", "3"]
    logged = capsys.readouterr().out
    assert "chain restart 1 below volume 300" in logged
    assert "INCOMPLETE" not in logged
    # The restarted chain drops the cursor and ceilings on the last row.
    restarted = [c for _u, c in sess.calls if "volume_num_max" in c]
    assert restarted and all("after_cursor" not in c for c in restarted)
    assert restarted[0]["volume_num_max"] == "300.0"


def test_iter_markets_keyset_restart_requires_strict_progress(monkeypatch, capsys):
    """A restart that cannot lower the ceiling must give up, not spin."""
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class _NeverPastTheCeiling(_TailFaultSession):
        def get(self, url, params=None, timeout=None):
            resp = super().get(url, params, timeout)
            if params.get("volume_num_max"):
                # Serves only the boundary row, so the ceiling never moves.
                class R:
                    status_code = 500

                    def json(self):
                        raise ValueError("no JSON")

                return R()
            return resp

    sess = _NeverPastTheCeiling()
    out = iter_markets_by_volume(100.0, session=sess)
    assert [m["id"] for m in out] == ["1", "2"]
    logged = capsys.readouterr().out
    assert "INCOMPLETE" in logged
    assert "restarts 1" in logged


def test_iter_markets_keyset_page_budget_exhausted_logs_truncated(monkeypatch, capsys):
    """`max_pages` is a truncation GUARD, not a budget. Exhausting it with
    a live cursor means the caller silently got less than it asked for --
    the Gamma-offset regression class -- so it must be loud by default."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _KeysetSession(
        {
            None: {"markets": [_mkt("1", 500.0)], "next_cursor": "C1"},
            "C1": {"markets": [_mkt("2", 400.0)], "next_cursor": "C2"},
        }
    )
    out = iter_markets_by_volume(100.0, session=sess, max_pages=1)
    assert [m["id"] for m in out] == ["1"]
    assert "TRUNCATED at 1 markets" in capsys.readouterr().out


def test_iter_markets_keyset_want_top_n_silences_only_the_intended_truncation(monkeypatch, capsys):
    """streamd asks for the top page by volume on purpose, so its nightly
    TRUNCATED line is noise that trains the reader to ignore a real one.
    `want_top_n` declares that intent -- and must silence ONLY that line,
    never the INCOMPLETE path, which is a different failure."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    sess = _KeysetSession(
        {
            None: {"markets": [_mkt("1", 500.0)], "next_cursor": "C1"},
            "C1": {"markets": [_mkt("2", 400.0)], "next_cursor": "C2"},
        }
    )
    out = iter_markets_by_volume(100.0, session=sess, max_pages=1, want_top_n=True)
    assert [m["id"] for m in out] == ["1"]
    assert "TRUNCATED" not in capsys.readouterr().out


def test_want_top_n_does_not_silence_incomplete(monkeypatch, capsys):
    """`want_top_n` declares "I asked for one page", which says nothing
    about Gamma failing. A walk that dies on a persistent error must
    still report INCOMPLETE even for the top-N caller -- otherwise the
    intent flag would disarm the alarm it was carefully scoped around."""
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class _AlwaysError(_KeysetSession):
        def get(self, url, params=None, timeout=None):
            self.calls.append((url, dict(params)))

            class R:
                status_code = 500

                def json(self):
                    return {"type": "validation error"}

            return R()

    sess = _AlwaysError({})
    assert iter_markets_by_volume(0.0, session=sess, max_pages=1, want_top_n=True) == []
    assert "INCOMPLETE" in capsys.readouterr().out


# --- Retry / fault ledger (#81) -----------------------------------------
#
# Three loops, three concurrency units, one ladder. The counters exist so
# the population behind each class is readable from the run itself; see the
# block above `KEYSET_BACKOFF_S` for the measurements that motivated them.


class _TailSession:
    """data-api `/v2/trades` pages keyed by cursor (None = the first page);
    a value that is not a page (an error object) ends the tail early."""

    def __init__(self, pages, status=429):
        self.pages = pages  # cursor -> page body, or a dict to end the tail early
        self.status = status
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        assert url.endswith("/v2/trades"), url
        self.calls.append(dict(params))
        body = self.pages[params.get("cursor")]
        status = self.status if "data" not in body else 200

        class R:
            status_code = status

            def json(self):
                return body

        return R()


def _page(trades, next_cursor=None):
    return {
        "data": trades,
        "pagination": {
            "limit": 500,
            "offset": 0,
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        },
    }


def _trade(i, **over):
    row = {"price": 0.5, "size": 1.0, "timestamp": 1783480483, "condition_id": "0xabc"}
    row.update(over)
    return row


def test_tail_truncation_is_counted_and_split_by_emptiness():
    poly.reset_retry_counts()
    # Stops at the first page: nothing captured at all, the strictly worse case.
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "rate limited"}}))
    assert poly.retry_counts()["tail_truncated"] == 1
    assert poly.retry_counts()["tail_truncated_empty"] == 1
    # Stops on the second page: a partial tail, archived as if complete.
    poly.trades_tail(
        "0xbeef",
        session=_TailSession(
            {None: _page([_trade(i) for i in range(500)], "c1"), "c1": {"error": "boom"}}
        ),
    )
    assert poly.retry_counts()["tail_truncated"] == 2
    assert poly.retry_counts()["tail_truncated_empty"] == 1


def test_tail_truncation_stays_outside_total():
    """A fault nobody retried spent no allowance. Folding ~80 per run into
    `total` would report the sweep's faults as its recoveries."""
    poly.reset_retry_counts()
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "rate limited"}}))
    counts = poly.retry_counts()
    assert counts["tail_truncated"] == 1
    assert counts["total"] == 0


def test_clean_tail_counts_nothing():
    poly.reset_retry_counts()
    poly.trades_tail("0xfeed", session=_TailSession({None: _page([_trade(0)])}))
    assert poly.retry_counts()["tail_truncated"] == 0


# --- Data API v2 (v1 retired 2026-11-03: HTTP 410 on every request) -----


def test_tail_speaks_the_v2_contract():
    """`market`/`offset` are 400s on v2 and the path moved; the sweep ran a
    whole day of 410s with `errors: 0` before anyone looked."""
    sess = _TailSession({None: _page([_trade(0)])})
    poly.trades_tail("0xabc", session=sess)
    (call,) = sess.calls
    assert call["condition"] == "0xabc"
    assert "market" not in call and "offset" not in call
    assert call["limit"] == poly.TAIL_PAGE
    assert poly.TAIL_PATH == "/v2/trades"


def test_tail_follows_next_cursor_until_has_more_is_false():
    sess = _TailSession(
        {
            None: _page([_trade(i) for i in range(500)], "c1"),
            "c1": _page([_trade(i) for i in range(500)], "c2"),
            "c2": _page([_trade(0)]),
        }
    )
    out = poly.trades_tail("0xabc", session=sess)
    assert len(out) == 1001
    assert [c.get("cursor") for c in sess.calls] == [None, "c1", "c2"]


def test_tail_null_data_is_the_end_of_the_tape_not_a_stop():
    """A documented miss is `data: null` under 200 -- an empty tail, never a
    recorded stop (a stop row would send QA's absorber looking for prints
    that never existed)."""
    poly.reset_retry_counts()
    out = poly.trades_tail("0xabc", session=_TailSession({None: {"data": None, "pagination": {}}}))
    assert out == []
    assert poly.retry_counts()["tail_truncated"] == 0
    assert poly.take_tail_stops() == []


def test_tail_stop_records_the_status_it_saw():
    poly.reset_retry_counts()
    poly.take_tail_stops()
    poly.trades_tail(
        "0xabc", session=_TailSession({None: {"error": "Data API v1 has been retired"}}, status=410)
    )
    ((market, _at, prints, status),) = poly.take_tail_stops()
    assert (market, prints, status) == ("0xabc", 0, 410)


def test_tail_cap_bounds_the_pages_fetched():
    """v2 pages past v1's 3,000-print server cap, so the cap is ours now."""
    pages = {None: _page([_trade(i) for i in range(500)], "c1")}
    for k in range(1, 10):
        pages[f"c{k}"] = _page([_trade(i) for i in range(500)], f"c{k + 1}")
    sess = _TailSession(pages)
    out = poly.trades_tail("0xabc", session=sess, max_offset=3000)
    assert len(out) == 3000
    assert len(sess.calls) == 6


def test_trade_row_reads_v2_snake_case_and_keeps_the_v1_trade_id():
    """The archive holds 135M rows keyed under v1's rendering; the same print
    re-fetched tomorrow under v2 must dedupe against it, not land twice."""
    v1 = {
        "transactionHash": "0xtx",
        "asset": "1910830010387565971650098373488592514702818137344973088263643820608151819241",
        "conditionId": "0xcond",
        "side": "BUY",
        "outcome": "No",
        "price": 0.83,
        "size": 1000,
        "timestamp": 1793696437,
    }
    v2 = {
        "transaction_hash": "0xtx",
        "token_id": v1["asset"],
        "condition_id": "0xcond",
        "side": "BUY",
        "outcome": "No",
        "price": 0.83,
        "size": 1000.0,
        "timestamp": 1793696437,
    }
    assert poly_trade_row(v2) == poly_trade_row(v1)
    row = poly_trade_row(v2)
    assert row[1] == "0xcond"
    assert row[2] == "0xtx:191083001038:0.83:1000"
    assert row[4] == pytest.approx(0.17)  # NO fill mirrored to YES terms
    assert row[6] == "no"


def test_keyset_retries_counted_and_worst_page_fraction_recorded(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    poly.reset_retry_counts()
    sess = _KeysetSession(
        {None: {"markets": [_mkt("1", 500.0)], "next_cursor": None}},
        error_first=True,
    )
    iter_markets_by_volume(100.0, session=sess)
    counts = poly.retry_counts()
    assert counts["keyset_page"] == 1
    assert counts["total"] == 1  # this one IS a spent allowance
    # One retry of an allowance of three.
    assert poly.keyset_budget_frac() == pytest.approx(1 / 3)


def test_keyset_budget_frac_is_the_worst_page_not_the_mean(monkeypatch):
    """A mean over pages falls as the walk deepens, reporting the walks with
    the most chances to exhaust as the safest."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    poly.reset_retry_counts()
    sess = _TailFaultSession()
    iter_markets_by_volume(100.0, session=sess)
    # The faulting page burned its whole allowance; the clean pages around
    # it must not dilute the reading.
    assert poly.keyset_budget_frac() == pytest.approx(1.0)
    assert poly.retry_counts()["keyset_page"] == 3


def test_chain_restart_counted_outside_total(monkeypatch):
    """A restart's unit is the WALK; a page retry's is the PAGE. Summing
    them is arithmetic over two denominators that share nothing."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    poly.reset_retry_counts()
    iter_markets_by_volume(100.0, session=_TailFaultSession())
    counts = poly.retry_counts()
    assert counts["keyset_restart"] == 1
    assert counts["total"] == counts["keyset_page"]


def test_reset_clears_every_class(monkeypatch):
    """Module-level counters span every run in the process otherwise -- the
    bug #80 found in kalshi's ledger."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    poly.reset_retry_counts()
    iter_markets_by_volume(100.0, session=_TailFaultSession())
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "x"}}))
    assert any(v for v in poly.retry_counts().values())
    poly.reset_retry_counts()
    assert set(poly.retry_counts().values()) == {0}
    assert poly.keyset_budget_frac() == 0.0


def test_sweep_resets_the_ledger_and_publishes_it(monkeypatch, tmp_path):
    """A sweep's `done:` line must read this run, not every run since boot."""
    from collector import poly_sweep

    poly.reset_retry_counts()
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "stale"}}))
    assert poly.retry_counts()["tail_truncated"] == 1  # leaked in from "before"

    monkeypatch.setattr(poly, "iter_markets_by_volume", lambda *a, **k: [])
    monkeypatch.setattr(poly_sweep, "LOCK_FILE", str(tmp_path / "writer.lock"))
    totals = poly_sweep.sweep(str(tmp_path / "t.duckdb"), 10000.0)
    assert totals["http_retries"]["tail_truncated"] == 0
    assert totals["http_retries"]["total"] == 0
    assert totals["keyset_budget_frac"] == 0.0
    assert totals["error_classes"] == {}


# --- tail stops as ROWS, not just a tally (2026-09-24) -------------------
#
# The count could never re-check the absorber it was added to make
# re-checkable: "the next sweep re-fetches the tail" is a claim about DEPTH
# per market, and a count discards both the market and the depth. Verifying
# it took a 1,358-line journal scrape. These rows make it SQL.


def test_tail_stop_is_recorded_with_its_market_depth_and_status():
    poly.reset_retry_counts()
    poly.trades_tail(
        "0x" + "a" * 62,
        session=_TailSession(
            {None: _page([{"t": 1}] * 500, "c1"), "c1": {"error": "rate limited"}}, status=429
        ),
    )
    stops = poly.take_tail_stops()
    assert len(stops) == 1
    market_id, stopped_at, prints, status = stops[0]
    # The FULL condition id, not the 16-char prefix the log line carries:
    # the archive join is on market_id and a prefix does not join.
    assert market_id == "0x" + "a" * 62
    assert (prints, status) == (500, 429)
    assert stopped_at.tzinfo is not None


def test_taking_the_stops_drains_them_so_two_flushes_cannot_double_insert():
    poly.reset_retry_counts()
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "x"}}))
    assert len(poly.take_tail_stops()) == 1
    assert poly.take_tail_stops() == []
    # Draining the rows must not disturb the run-level count: the `done:`
    # line reports the run, and the run had one stop however often it flushed.
    assert poly.retry_counts()["tail_truncated"] == 1


def test_reset_clears_the_stop_rows_too():
    poly.reset_retry_counts()
    poly.trades_tail("0xdead", session=_TailSession({None: {"error": "x"}}))
    poly.reset_retry_counts()
    assert poly.take_tail_stops() == []


def test_a_held_batch_keeps_its_stops_for_the_retry(monkeypatch, tmp_path):
    """A flush that fails holds the batch and retries it. A stop drained
    inside the failing burst would be the one row the retry no longer has --
    a short tail archived with no record that it was short."""
    from collector import poly_sweep

    monkeypatch.setattr(poly_sweep, "LOCK_FILE", str(tmp_path / "writer.lock"))
    batch = {
        "infos": [],
        "stats": [],
        "prices": [],
        "trades": [],
        "tail_stops": [("0xdead", datetime(2026, 9, 24, tzinfo=UTC), 500, 429)],
        "n_prices": 0,
        "n_trades": 0,
        "n_tail_stops": 0,
    }
    boom = {"n": 0}
    real = Store.insert_poly_tail_stops

    def flaky(self, rows):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("writer lost the race")
        return real(self, rows)

    monkeypatch.setattr(Store, "insert_poly_tail_stops", flaky)
    db = str(tmp_path / "t.duckdb")
    with pytest.raises(RuntimeError):
        poly_sweep._flush(db, batch)
    assert batch["tail_stops"], "the held batch dropped the stop it must retry"
    poly_sweep._flush(db, batch)
    assert batch["n_tail_stops"] == 1
    store = Store(db)
    assert store.conn.execute("SELECT count(*) FROM poly_tail_stops").fetchone()[0] == 1
    store.close()


def test_the_sweep_persists_a_stop_as_a_row(monkeypatch, tmp_path):
    from collector import poly_sweep

    market = {"conditionId": "0xbeef", "clobTokenIds": '["yes","no"]', "question": "q"}
    # Only the open walk: `sweep` enumerates open markets and then recently
    # closed ones, and one market in both walks is two visits, not one.
    monkeypatch.setattr(
        poly, "iter_markets_by_volume", lambda *a, **k: [] if k.get("closed") else [market]
    )
    monkeypatch.setattr(poly, "prices_history_range", lambda *a, **k: [])
    monkeypatch.setattr(poly, "trades_tail", lambda cond, session=None: _stop_and_return(cond))
    monkeypatch.setattr(poly_sweep, "LOCK_FILE", str(tmp_path / "writer.lock"))
    monkeypatch.setattr(poly_sweep, "REQUEST_PAUSE_S", 0.0)
    db = str(tmp_path / "t.duckdb")
    totals = poly_sweep.sweep(db, 10000.0)
    assert totals["n_tail_stops"] == 1
    store = Store(db)
    row = store.conn.execute("SELECT market_id, prints, status FROM poly_tail_stops").fetchone()
    store.close()
    assert row == ("0xbeef", 120, 408)


def _stop_and_return(cond):
    """A tail that truncated: the client records the stop, returns what it
    has, and the sweep must archive both."""
    poly._TAIL_STOPS.append((cond, datetime.now(UTC), 120, 408))
    return []


class _PricesResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body if body is not None else {"error": "pg: connection pool timeout"}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error", response=self)


class _PricesSession:
    """Answers `prices-history` with the queued statuses, then 200s."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        assert url.endswith("/prices-history")
        self.calls += 1
        status = self.statuses.pop(0) if self.statuses else 200
        return _PricesResp(status, {"history": [{"t": 1, "p": 0.5}]} if status == 200 else None)


def test_prices_history_resends_a_5xx_and_counts_it(monkeypatch):
    """The CLOB's `500 pg: connection pool timeout` clears on the next
    request (probed 2026-11-10); unretried it dropped the market's prices
    and its trade tail for the day -- 291 times in one sweep."""
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    poly.reset_retry_counts()
    sess = _PricesSession([500, 502])
    assert poly.prices_history("tok", start_ts=1, end_ts=2, session=sess) == [{"t": 1, "p": 0.5}]
    assert sess.calls == 3
    assert slept == [b for b in poly.PRICES_5XX_BACKOFF_S if b is not None]
    counts = poly.retry_counts()
    assert counts["prices_5xx"] == 2
    assert counts["prices_5xx_exhausted"] == 0
    assert counts["total"] == 2  # a spent allowance reaches the published total


def test_prices_history_exhausted_ladder_raises_and_is_counted_outside_total(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    poly.reset_retry_counts()
    sess = _PricesSession([500] * 10)
    with pytest.raises(requests.HTTPError):
        poly.prices_history("tok", start_ts=1, end_ts=2, session=sess)
    assert sess.calls == len(poly.PRICES_5XX_BACKOFF_S)
    counts = poly.retry_counts()
    assert counts["prices_5xx"] == len(poly.PRICES_5XX_BACKOFF_S) - 1
    assert counts["prices_5xx_exhausted"] == 1
    assert counts["total"] == counts["prices_5xx"]
    poly.reset_retry_counts()
    assert poly.retry_counts()["prices_5xx"] == 0
    assert poly.retry_counts()["prices_5xx_exhausted"] == 0


def test_prices_history_does_not_resend_a_4xx(monkeypatch):
    """A 400 (span over ~30d) is a property of the request: one attempt."""
    monkeypatch.setattr("time.sleep", lambda _s: pytest.fail("slept on a 4xx"))
    poly.reset_retry_counts()
    sess = _PricesSession([400])
    with pytest.raises(requests.HTTPError):
        poly.prices_history("tok", start_ts=1, end_ts=2, session=sess)
    assert sess.calls == 1
    assert poly.retry_counts()["total"] == 0
