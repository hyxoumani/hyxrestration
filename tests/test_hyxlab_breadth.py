"""Exchange-wide breadth collector (EXP-928).

Covers the four things that can silently ruin an unattended tape:
schema/upsert idempotency, top-N selection ordering, pacing + 429
handling, and writer-burst behaviour (HTTP must never run under
`data/writer.lock` — a long-held lock dropped 11.4% of 5-min collect
cycles in the 14 days to 2026-08-02, which is unrecoverable loss).

No network: every HTTP call is a fixture.
"""

from __future__ import annotations

import fcntl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests

import collector.breadth as breadth
import collector.sweep as sweep
from collector.venues import kalshi
from hyxlab.store import Store

UNIT_DIR = Path(__file__).resolve().parent.parent / "scripts" / "systemd"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _mkt(ticker: str, vol24: float, yes_bid="0.34", yes_ask="0.37") -> dict:
    return {
        "ticker": ticker,
        "event_ticker": f"{ticker.split('-')[0]}-26AUG02",
        "title": ticker,
        "status": "open",
        "open_time": "2026-08-02T00:00:00Z",
        "close_time": "2026-08-03T00:00:00Z",
        "yes_bid_dollars": yes_bid,
        "yes_ask_dollars": yes_ask,
        "no_bid_dollars": "0.63",
        "no_ask_dollars": "0.66",
        "yes_bid_size_fp": "10.00",
        "yes_ask_size_fp": "7.00",
        "last_price_dollars": "0.35",
        "volume_fp": "500.00",
        "volume_24h_fp": f"{vol24:.2f}",
        "open_interest_fp": "1200.00",
    }


class _FakeResp:
    def __init__(self, body, status=200, headers=None):
        self._body = body
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"HTTP {self.status_code}")


class _PagedSession:
    """Serves `pages` in order, recording params and (optionally) whether
    the writer lock was held at each call."""

    def __init__(self, pages, lock_path=None):
        self.pages = list(pages)
        self.calls = []
        self.lock_path = lock_path
        self.held_during_http = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        if self.lock_path:
            with open(self.lock_path, "a") as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
                    self.held_during_http.append(False)
                except OSError:
                    self.held_during_http.append(True)
        return _FakeResp(self.pages[len(self.calls) - 1])


# ---------------------------------------------------------------------------
# 1. top-N selection ordering
# ---------------------------------------------------------------------------


def test_top_n_selects_by_24h_volume_descending():
    universe = [_mkt("A", 10), _mkt("B", 900), _mkt("C", 50), _mkt("D", 7000)]
    picked = breadth.top_n(universe, 3)
    assert [m["ticker"] for m, _, _ in picked] == ["D", "B", "C"]
    assert [v for _, v, _ in picked] == [7000.0, 900.0, 50.0]
    assert [r for _, _, r in picked] == [1, 2, 3]


def test_top_n_ranks_by_24h_volume_not_lifetime_volume():
    """`volume_fp` is cumulative and would rank old markets first; the
    breadth tape wants what is TRADING NOW. Both fields are present on
    every row, so a one-character slip picks the wrong universe."""
    hot = _mkt("HOT", 5000)
    hot["volume_fp"] = "1.00"
    stale = _mkt("STALE", 1)
    stale["volume_fp"] = "999999.00"
    assert [m["ticker"] for m, _, _ in breadth.top_n([stale, hot], 1)] == ["HOT"]


def test_top_n_ties_break_deterministically_on_ticker():
    """Two cycles seeing the same universe must pick the same markets —
    otherwise tape membership churns and coverage reads as flapping."""
    universe = [_mkt(t, 100) for t in ("ZZ", "AA", "MM")]
    assert [m["ticker"] for m, _, _ in breadth.top_n(universe, 2)] == ["AA", "MM"]
    assert [m["ticker"] for m, _, _ in breadth.top_n(list(reversed(universe)), 2)] == ["AA", "MM"]


def test_top_n_handles_missing_and_unparseable_volume():
    """Absent/blank volume reads as 0.0 — and therefore falls under the
    strict floor rather than sorting alongside real volume."""
    a, b = _mkt("A", 5), _mkt("B", 5)
    del a["volume_24h_fp"]
    b["volume_24h_fp"] = ""
    picked = breadth.top_n([a, b, _mkt("C", 1)], 3)
    assert [m["ticker"] for m, _, _ in picked] == ["C"]


def test_zero_volume_markets_are_never_captured():
    """MEASURED 2026-08-03: only 1,636 of 8,718 markets in the 24h close
    window have any volume, and the unwindowed universe is >200k dead
    parlay legs. Padding the tape with them records nothing and inflates
    every coverage number computed from it."""
    universe = [_mkt("DEAD1", 0), _mkt("DEAD2", 0), _mkt("LIVE", 3)]
    picked = breadth.top_n(universe, 1000)
    assert [m["ticker"] for m, _, _ in picked] == ["LIVE"]


def test_volume_floor_is_configurable_and_strict():
    universe = [_mkt("A", 100), _mkt("B", 10), _mkt("C", 1)]
    assert [m["ticker"] for m, _, _ in breadth.top_n(universe, 10, min_volume_24h=10)] == ["A"]


def test_top_n_is_not_gated_by_the_sweep_category_allowlist():
    """THE point of this collector: sports/politics/anything must be
    eligible. A future 'tidy-up' that reused sweep's allowlist would
    reinstate exactly the blind spot this exists to remove."""
    universe = [_mkt("KXNFLGAME-X", 9e6), _mkt("KXHIGHNY-B85", 10)]
    assert [m["ticker"] for m, _, _ in breadth.top_n(universe, 1)] == ["KXNFLGAME-X"]


def test_ties_at_the_cutoff_do_not_leak_extra_rows():
    universe = [_mkt(t, 100) for t in ("A", "B", "C", "D")]
    assert len(breadth.top_n(universe, 2)) == 2


def test_top_n_of_zero_or_empty_universe():
    assert breadth.top_n([_mkt("A", 1)], 0) == []
    assert breadth.top_n([], 10) == []


def test_top_n_larger_than_universe_returns_everything():
    assert len(breadth.top_n([_mkt("A", 1), _mkt("B", 2)], 1000)) == 2


# ---------------------------------------------------------------------------
# 2. schema + upsert idempotency
# ---------------------------------------------------------------------------


def _row(store, ticker):
    return store.conn.execute(
        "SELECT ts, yes_bid, no_ask, yes_bid_size, no_ask_size, volume,"
        " volume_24h, rank FROM breadth_snapshots WHERE market_id = ?",
        [ticker],
    ).fetchall()


def test_breadth_rows_round_trip_through_the_store(tmp_path):
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        ts = datetime(2026, 8, 2, 3, 5, tzinfo=UTC)
        snap = kalshi.to_snapshot(_mkt("KXA-1", 4200), ts)
        assert store.insert_breadth_snapshots([breadth.breadth_row(snap, 4200.0, 1)]) == 1
        (got,) = _row(store, "KXA-1")
        # tz-aware in must land as naive UTC, not box-local (mistakes #1/#10)
        assert got[0] == datetime(2026, 8, 2, 3, 5)
        assert (got[1], got[2]) == (0.34, 0.66)
        # NO sizes mirror the YES book when the API omits them
        assert (got[3], got[4]) == (10.0, 10.0)
        assert (got[5], got[6], got[7]) == (500.0, 4200.0, 1)
    finally:
        store.close()


def test_reinserting_the_same_cycle_is_a_no_op(tmp_path):
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        ts = datetime(2026, 8, 2, 3, 5, tzinfo=UTC)
        rows = [
            breadth.breadth_row(kalshi.to_snapshot(_mkt(t, 10), ts), 10.0, i + 1)
            for i, t in enumerate(("A", "B"))
        ]
        assert store.insert_breadth_snapshots(rows) == 2
        assert store.insert_breadth_snapshots(rows) == 0
        assert store.conn.execute("SELECT count(*) FROM breadth_snapshots").fetchone()[0] == 2
    finally:
        store.close()


def test_a_later_cycle_of_the_same_market_is_a_new_row(tmp_path):
    """Discrimination control for the test above: idempotency must key on
    (venue, market_id, ts), not collapse a market to one row — a tape
    that dedups by market captures nothing."""
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        t0 = datetime(2026, 8, 2, 3, 5, tzinfo=UTC)
        first = breadth.breadth_row(kalshi.to_snapshot(_mkt("A", 10), t0), 10.0, 1)
        second = breadth.breadth_row(
            kalshi.to_snapshot(_mkt("A", 10), t0 + timedelta(minutes=5)), 11.0, 1
        )
        assert store.insert_breadth_snapshots([first]) == 1
        assert store.insert_breadth_snapshots([second]) == 1
    finally:
        store.close()


def test_breadth_tape_does_not_pollute_the_focus_snapshots_table(tmp_path):
    """`snapshots` is what the sim/QA read as 'the series we study'. If
    breadth wrote there, every coverage number in the lab would silently
    change meaning."""
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        snap = kalshi.to_snapshot(_mkt("KXA-1", 1), datetime(2026, 8, 2, tzinfo=UTC))
        store.insert_breadth_snapshots([breadth.breadth_row(snap, 1.0, 1)])
        assert store.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 0
    finally:
        store.close()


def test_insert_breadth_snapshots_of_nothing(tmp_path):
    store = Store(str(tmp_path / "t.duckdb"))
    try:
        assert store.insert_breadth_snapshots([]) == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. pacing + 429 handling
# ---------------------------------------------------------------------------


def test_pages_are_paced_and_the_first_page_is_not_delayed(monkeypatch):
    slept = []
    monkeypatch.setattr(kalshi, "_get_with_429_retry", lambda s, u, p, **k: _FakeResp(next(pages)))
    pages = iter(
        [
            {"markets": [_mkt("A", 1)], "cursor": "c1"},
            {"markets": [_mkt("B", 1)], "cursor": "c2"},
            {"markets": [_mkt("C", 1)], "cursor": ""},
        ]
    )
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))

    out = kalshi.get_markets(status="open", max_pages=5, pause_s=0.2)

    assert len(out) == 3
    assert slept == [0.2, 0.2], "pacing must sit BETWEEN pages, not before the first"


def test_narrow_callers_are_unpaced_by_default(monkeypatch):
    """The per-series collector/sweep callers must stay byte-identical;
    a nonzero default would add ~0.2s x pages to every sweep series."""
    slept = []
    pages = iter([{"markets": [_mkt("A", 1)], "cursor": "c"}, {"markets": [], "cursor": ""}])
    monkeypatch.setattr(kalshi, "_get_with_429_retry", lambda s, u, p, **k: _FakeResp(next(pages)))
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))

    kalshi.get_markets(series_ticker="KXHIGHNY", max_pages=5)
    assert slept == []


def test_breadth_enumeration_goes_through_the_429_retry_path(monkeypatch):
    """Reuse, do not reimplement: a private page loop in breadth.py would
    lose Retry-After honouring and 429 into a hard failure (the 08-02
    sweep defect, where 4,947 markets went unarchived)."""
    seen = []
    real = kalshi._get_with_429_retry
    monkeypatch.setattr(
        kalshi, "_get_with_429_retry", lambda *a, **k: seen.append(1) or real(*a, **k)
    )
    sess = _PagedSession([{"markets": [_mkt("A", 1)], "cursor": ""}])

    breadth.fetch_universe(session=sess, pause_s=0.0)
    assert seen, "breadth bypassed kalshi._get_with_429_retry"


def test_429_is_retried_honouring_retry_after(monkeypatch):
    slept = []
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))
    responses = [
        _FakeResp({}, status=429, headers={"Retry-After": "3"}),
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return responses.pop(0)

    out = kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert [m["ticker"] for m in out] == ["A"]
    assert slept == [3.0], "Retry-After was not honoured"


def test_enumeration_is_bounded_by_a_close_time_window(monkeypatch):
    """THE cost guard. MEASURED 2026-08-03: without max_close_ts the walk
    hit 200 pages / >200,000 markets / 140s / 2x HTTP 429 with the cursor
    still live, and the resulting 'top 1,000' had a cutoff volume of 0
    because almost nothing in it had ever traded. With the 24h window:
    9 requests, 5.8s, 8,718 markets, 1,636 of them live.

    A regression that drops this param is a ~22x request-rate increase
    against a budget shared with a live trading loop.
    """
    sess = _PagedSession([{"markets": [_mkt("A", 1)], "cursor": ""}])
    now = datetime(2026, 8, 3, 2, 0, tzinfo=UTC)

    breadth.fetch_universe(session=sess, pause_s=0.0, close_window_h=24, now=now)

    (params,) = sess.calls
    assert params["status"] == "open"
    assert params["max_close_ts"] == int(datetime(2026, 8, 4, 2, 0, tzinfo=UTC).timestamp())
    assert "series_ticker" not in params, "breadth must stay exchange-wide"


def test_the_walk_is_floored_at_now_because_open_includes_already_closed(monkeypatch):
    """THE 09-06 FIX. `status=open` includes markets whose close_time has
    PASSED and which the exchange has not cleared: on 2026-09-08 that was
    260,662 of the 400,000+ markets in the 24h window, all of them
    KXMVECROSSCATEGORY parlay legs. Dropping them is what makes the walk
    terminate (139,338 markets / 140 pages) at ZERO information cost --
    measured over all 400,000, every market with any 24h volume closes in
    the future.

    The floor is `now` exactly, not a margin either side: a market one
    second past close cannot be traded again, and a market one second
    before it still can.
    """
    sess = _PagedSession([{"markets": [_mkt("A", 1)], "cursor": ""}])
    now = datetime(2026, 8, 3, 2, 0, tzinfo=UTC)

    breadth.fetch_universe(session=sess, pause_s=0.0, close_window_h=24, now=now)

    (params,) = sess.calls
    assert params["min_close_ts"] == int(now.timestamp())
    assert params["min_close_ts"] < params["max_close_ts"], "the horizon must be a window"


def test_parlay_legs_are_excluded_server_side_not_client_side():
    """THE 09-13 FIX. A second KXMVECROSSCATEGORY flood listed legs with
    FUTURE close times, so the `now` floor stopped removing them: from ~13Z
    every cycle hit the 250,000-row cap and `picked` fell from 1,000 to 3.
    A client-side ticker filter cannot fix that, because the legs would
    still be paged through. The filter has to be in the REQUEST. MEASURED
    2026-09-14: `mve_filter=exclude` -> 8,767 markets / 3.5 s / untruncated.
    Cost: 0 KXMVE rows in 14 days of healthy top-1,000 breadth_snapshots.

    Pinned as a literal on EVERY page, because Kalshi answers 200 to an
    unknown value (measured with "bogus") and just ignores the filter: a
    typo would bring the flood back silently, which is how the first one
    ran for 27 hours.
    """
    sess = _PagedSession(
        [
            {"markets": [_mkt("A", 1)], "cursor": "c1"},
            {"markets": [_mkt("B", 1)], "cursor": ""},
        ]
    )
    breadth.fetch_universe(session=sess, pause_s=0.0, now=datetime(2026, 9, 14, tzinfo=UTC))

    assert len(sess.calls) == 2
    assert all(p.get("mve_filter") == "exclude" for p in sess.calls)


def test_the_floor_moves_with_now_rather_than_being_pinned(monkeypatch):
    """Discrimination control: a constant, or a floor accidentally derived
    from the same expression as the ceiling, would pass the test above. The
    filter is only correct while it tracks the actual clock -- a pinned
    floor would let the past-close backlog grow back underneath it."""
    seen = []
    for now in (
        datetime(2026, 8, 3, 2, 0, tzinfo=UTC),
        datetime(2026, 8, 3, 9, 30, tzinfo=UTC),
    ):
        sess = _PagedSession([{"markets": [_mkt("A", 1)], "cursor": ""}])
        breadth.fetch_universe(session=sess, pause_s=0.0, close_window_h=24, now=now)
        (params,) = sess.calls
        seen.append((params["min_close_ts"], params["max_close_ts"]))

    assert seen[1][0] - seen[0][0] == 7.5 * 3600, "floor did not track now"
    assert seen[1][1] - seen[0][1] == 7.5 * 3600, "ceiling did not track now"


def test_narrowing_the_close_window_is_not_a_substitute_for_the_floor():
    """Recorded so the dead option is not retried. The parlay legs close on
    the same clock the real markets do, so the ceiling cannot separate them:
    MEASURED 2026-09-08, a 1-HOUR window still held 282,295 markets, of
    which 130 had volume. Only the floor collapses the walk. Keeping the
    default at 24h is therefore free -- it is the floor, not the ceiling,
    that pays for the enumeration.
    """
    assert breadth.CLOSE_WINDOW_H == 24


def test_close_window_default_is_24h_and_is_configurable(monkeypatch):
    assert breadth.CLOSE_WINDOW_H == 24
    sess = _PagedSession([{"markets": [], "cursor": ""}])
    now = datetime(2026, 8, 3, 2, 0, tzinfo=UTC)
    breadth.fetch_universe(session=sess, pause_s=0.0, close_window_h=6, now=now)
    assert sess.calls[0]["max_close_ts"] == int(datetime(2026, 8, 3, 8, 0, tzinfo=UTC).timestamp())


def test_max_pages_stays_a_loud_truncation_guard():
    """Sized against the MEASURED floored walk (2026-09-08: 139,338 markets
    / 140 pages), not against the unfiltered universe, which is >400,000
    and unbounded. Above the measurement so a normal cycle never truncates;
    finite so a flood that outgrows even the floor stays LOUD instead of
    costing unbounded requests every 5 minutes."""
    assert breadth.MAX_PAGES * breadth.PAGE_LIMIT >= 139_338 * 1.5
    assert breadth.MAX_PAGES * breadth.PAGE_LIMIT < 400_000


def test_breadth_pacing_default_is_the_repo_safe_constant():
    """This collector shares Kalshi's rate budget with a live trading
    loop; the pacing constant must be the measured-safe one, not a fresh
    guess. 1,000/page x 0.2s => ~5 req/s ceiling."""
    assert breadth.MARKETS_PAUSE_S is sweep.MARKETS_PAUSE_S
    assert sweep.MARKETS_PAUSE_S >= 0.2
    assert breadth.PAGE_LIMIT == 1000


# ---------------------------------------------------------------------------
# 4. writer-burst behaviour
# ---------------------------------------------------------------------------


def test_no_http_happens_while_the_writer_lock_is_held(tmp_path):
    """THE load-bearing test. The lock must be free during every request:
    holding it across HTTP is what dropped 421 of 3,706 collect cycles."""
    lock_path = str(tmp_path / "writer.lock")
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession(
        [
            {"markets": [_mkt("A", 9), _mkt("B", 5)], "cursor": "c1"},
            {"markets": [_mkt("C", 7)], "cursor": ""},
        ],
        lock_path=lock_path,
    )

    counts = breadth.collect_breadth_once(db, n=2, session=sess, lock_file=lock_path, pause_s=0.0)

    assert sess.held_during_http, "fixture made no HTTP calls"
    assert not any(sess.held_during_http), (
        "the writer lock was held across a REST call — that is the hold that starves hyxlab-collect"
    )
    assert counts["universe"] == 3 and counts["picked"] == 2


def test_a_cycle_actually_persists_what_it_selected(tmp_path):
    """Discrimination control: a collector that simply never wrote would
    pass the lock test above."""
    lock_path = str(tmp_path / "writer.lock")
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession([{"markets": [_mkt("A", 9), _mkt("B", 5), _mkt("C", 7)], "cursor": ""}])

    counts = breadth.collect_breadth_once(db, n=2, session=sess, lock_file=lock_path, pause_s=0.0)

    assert counts["inserted"] == 2
    assert counts["cutoff_volume_24h"] == 7.0
    store = Store(db)
    try:
        got = store.conn.execute(
            "SELECT market_id, rank FROM breadth_snapshots ORDER BY rank"
        ).fetchall()
        assert got == [("A", 1), ("C", 2)]
        # market metadata is upserted too, so the tape is joinable to
        # close_time/strike without a second pass
        ids = {r[0] for r in store.conn.execute("SELECT market_id FROM markets").fetchall()}
        assert ids == {"A", "C"}
    finally:
        store.close()


def test_the_lock_is_released_after_the_burst(tmp_path):
    lock_path = str(tmp_path / "writer.lock")
    sess = _PagedSession([{"markets": [_mkt("A", 1)], "cursor": ""}])
    breadth.collect_breadth_once(
        str(tmp_path / "t.duckdb"), n=1, session=sess, lock_file=lock_path, pause_s=0.0
    )
    with open(lock_path, "a") as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # must not raise
        fcntl.flock(probe, fcntl.LOCK_UN)


def test_every_row_in_a_cycle_shares_one_timestamp(tmp_path):
    """A cycle is one instant of the book. Per-row now() would make the
    tape unjoinable across markets (and every re-run would duplicate)."""
    lock_path = str(tmp_path / "writer.lock")
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession(
        [{"markets": [_mkt(t, 10 - i) for i, t in enumerate("ABCDE")], "cursor": ""}]
    )
    breadth.collect_breadth_once(db, n=5, session=sess, lock_file=lock_path, pause_s=0.0)
    store = Store(db)
    try:
        assert (
            store.conn.execute("SELECT count(DISTINCT ts) FROM breadth_snapshots").fetchone()[0]
            == 1
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. enablement (default OFF) + config
# ---------------------------------------------------------------------------


def test_disabled_by_default():
    assert breadth.enabled({}) is False
    assert breadth.enabled({"HYXLAB_BREADTH_ENABLED": "0"}) is False
    assert breadth.enabled({"HYXLAB_BREADTH_ENABLED": ""}) is False


@pytest.mark.parametrize("v", ["1", "true", "TRUE", "yes", "on"])
def test_enable_flag_accepts_the_usual_truths(v):
    assert breadth.enabled({"HYXLAB_BREADTH_ENABLED": v}) is True


def test_main_does_nothing_when_disabled(monkeypatch, capsys):
    monkeypatch.delenv(breadth.ENABLE_ENV, raising=False)
    monkeypatch.setattr("sys.argv", ["breadth", "--once", "--db", "/nonexistent/x.duckdb"])

    def boom(*a, **k):  # a disabled run must not touch the network or the DB
        raise AssertionError("collect ran while disabled")

    monkeypatch.setattr(breadth, "collect_breadth_once", boom)
    with pytest.raises(SystemExit) as exc:
        breadth.main()
    # exit 0: "off" is a normal state; nonzero would make the timer look broken
    assert exc.value.code == 0
    assert "disabled" in capsys.readouterr().out


def _run_once_failing_with(monkeypatch, exc):
    monkeypatch.setenv(breadth.ENABLE_ENV, "1")
    monkeypatch.setattr("sys.argv", ["breadth", "--once", "--db", "/nonexistent/x.duckdb"])

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(breadth, "collect_breadth_once", boom)
    return breadth.main


def test_an_unreachable_venue_is_a_skip_not_a_crash(monkeypatch, capsys):
    """2026-11-09 10:19-10:27Z: the router outage left `fetch_universe`'s walk
    with an exhausted transport ladder, and three `--once` runs died with a
    traceback and exit 1 -- filed by the digest beside a crash -- while the
    collector's per-series isolation filed the same outage as `errors=N`,
    exit 0. Exit 75 names the venue, the one line the operator needs."""
    err = requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='api.elections.kalshi.com')"
    )
    main = _run_once_failing_with(monkeypatch, err)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 75
    out = capsys.readouterr().out
    assert "skipped: venue unreachable (ConnectionError)" in out
    assert "api.elections.kalshi.com" in out
    assert "Traceback" not in out


def test_the_disk_floors_refusal_is_a_skip_not_a_crash(monkeypatch, capsys):
    """2026-12-01 15:32Z on: under the 1 GiB floor every cycle died with a
    traceback and exit 1 while the collector, refused by the same floor,
    exited 75 (mistakes #262)."""
    from hyxlab.diskfloor import DiskFloorRefused

    err = DiskFloorRefused(28, "No space left on device (refused BEFORE the write)", "x")
    main = _run_once_failing_with(monkeypatch, err)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 75
    assert "[breadth] skipped: archive disk FULL" in capsys.readouterr().out


def test_a_timeout_is_the_same_fault_class(monkeypatch, capsys):
    main = _run_once_failing_with(monkeypatch, requests.exceptions.ReadTimeout("read timed out"))
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 75
    assert "venue unreachable (ReadTimeout)" in capsys.readouterr().out


def test_a_non_transport_failure_still_raises(monkeypatch):
    """The carve-out is the transport tuple and nothing wider: a defect in
    the cycle stays loud (exit 1 + traceback), as the lock-holder branch
    already insists for a lock with no live holder."""
    main = _run_once_failing_with(monkeypatch, ValueError("bad page"))
    with pytest.raises(ValueError):
        main()


def test_the_carve_out_is_the_kalshi_clients_own_tuple():
    """One definition: the ladder re-raises these, breadth classifies them."""
    assert breadth.kalshi.TRANSPORT_ERRORS == kalshi._TRANSPORT_ERRORS
    assert requests.exceptions.ConnectionError in kalshi.TRANSPORT_ERRORS
    assert requests.exceptions.Timeout in kalshi.TRANSPORT_ERRORS


def test_env_overrides_are_read_and_bad_values_fall_back(monkeypatch):
    assert breadth._env_int(breadth.TOP_N_ENV, 1000, {}) == 1000
    assert breadth._env_int(breadth.TOP_N_ENV, 1000, {breadth.TOP_N_ENV: "250"}) == 250
    assert breadth._env_int(breadth.TOP_N_ENV, 1000, {breadth.TOP_N_ENV: "junk"}) == 1000
    assert breadth._env_int(breadth.TOP_N_ENV, 1000, {breadth.TOP_N_ENV: "-5"}) == 1000
    assert breadth.DEFAULT_TOP_N == 1000
    assert breadth.DEFAULT_INTERVAL_S == 300
    assert breadth._env_int(breadth.WINDOW_ENV, 24, {breadth.WINDOW_ENV: "6"}) == 6


# ---------------------------------------------------------------------------
# 6. the shipped unit files
# ---------------------------------------------------------------------------


def test_breadth_unit_exists_and_follows_repo_convention():
    svc = (UNIT_DIR / "hyxlab-breadth.service").read_text()
    timer = (UNIT_DIR / "hyxlab-breadth.timer").read_text()
    assert "Type=oneshot" in svc and "OOMScoreAdjust=220" in svc
    assert "hyxrestration-stable" in svc
    assert "writer.lock" not in svc, "no unit-level flock; bursts are taken in python"
    assert f"Environment={breadth.ENABLE_ENV}=1" in svc, (
        "installing the timer must be what enables it, since the code is off by default"
    )
    assert f"Environment={breadth.WINDOW_ENV}=24" in svc, (
        "the unit must pin the close window: unwindowed is a ~22x request rate"
    )
    assert "OnCalendar=*:2/5 UTC" in timer, "must be offset from hyxlab-collect's *:0/5"


# ---------------------------------------------------------------------------
# 7. truncation is in-band, not a print (2026-09-06)
# ---------------------------------------------------------------------------


def _truncated_pages(markets):
    """One page of `markets` with the cursor still live, then an empty page.
    get_markets breaks out on the empty page with the cursor set — truncation,
    without seeding all MAX_PAGES pages."""
    return [
        {"markets": markets, "cursor": "still-live"},
        {"markets": [], "cursor": "still-live"},
    ]


def test_get_markets_reports_truncation_in_band(monkeypatch):
    """The TRUNCATED print existed since day one and nothing read it, so a
    15-hour outage reported success. Callers must be able to ASK."""
    pages = iter([{"markets": [_mkt("A", 1)], "cursor": "still-live"}] * 3)
    monkeypatch.setattr(kalshi, "_get_with_429_retry", lambda s, u, p, **k: _FakeResp(next(pages)))
    out, truncated = kalshi.get_markets(status="open", max_pages=3, with_truncated=True)
    assert truncated is True and len(out) == 3


def test_get_markets_reports_a_complete_walk_as_untruncated(monkeypatch):
    """Discrimination control: a flag hardwired to True would pass above."""
    pages = iter([{"markets": [_mkt("A", 1)], "cursor": ""}])
    monkeypatch.setattr(kalshi, "_get_with_429_retry", lambda s, u, p, **k: _FakeResp(next(pages)))
    out, truncated = kalshi.get_markets(status="open", max_pages=3, with_truncated=True)
    assert truncated is False and len(out) == 1


def test_narrow_callers_keep_the_bare_list_return(monkeypatch):
    """Four per-series callers unpack this as a list; the default must not
    change shape under them."""
    pages = iter([{"markets": [_mkt("A", 1)], "cursor": ""}])
    monkeypatch.setattr(kalshi, "_get_with_429_retry", lambda s, u, p, **k: _FakeResp(next(pages)))
    out = kalshi.get_markets(series_ticker="KXHIGHNY", max_pages=3)
    assert isinstance(out, list) and out and isinstance(out[0], dict)


def test_a_truncated_cycle_still_writes_its_rows(tmp_path):
    """Quotes are unrecoverable after the fact. Refusing to write on
    truncation would turn a degraded tape into an absent one — strictly
    worse than the fault it responds to."""
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession(_truncated_pages([_mkt("A", 9), _mkt("B", 5)]))
    counts = breadth.collect_breadth_once(
        db, n=5, session=sess, lock_file=str(tmp_path / "w.lock"), pause_s=0.0
    )
    assert counts["truncated"] is True
    assert counts["inserted"] == 2
    store = Store(db)
    try:
        assert store.conn.execute("SELECT count(*) FROM breadth_snapshots").fetchone()[0] == 2
    finally:
        store.close()


def test_every_cycle_records_what_it_saw(tmp_path):
    """The discriminator between 'quiet exchange' and 'truncated walk' must
    live in the ARCHIVE. It lived in journald, and that is why the 09-06
    event ran 15 hours unnoticed by QA, which reads DuckDB."""
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession(_truncated_pages([_mkt("A", 9), _mkt("B", 5)]))
    breadth.collect_breadth_once(
        db, n=1, session=sess, lock_file=str(tmp_path / "w.lock"), pause_s=0.0
    )
    store = Store(db)
    try:
        row = store.conn.execute(
            "SELECT universe, picked, inserted, truncated, cutoff_volume_24h FROM breadth_cycles"
        ).fetchone()
        assert row == (2, 1, 1, True, 9.0)
    finally:
        store.close()


def test_a_cycle_that_picked_nothing_still_leaves_a_record(tmp_path):
    """THE 09-06 SHAPE. picked=0 writes no snapshot rows at all, so the
    snapshot tape cannot distinguish it from a cycle that never ran. The
    cycle record is the only witness that the collector was alive and
    looking at 60,000 markets."""
    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession(_truncated_pages([_mkt("A", 0), _mkt("B", 0)]))
    counts = breadth.collect_breadth_once(
        db, n=100, session=sess, lock_file=str(tmp_path / "w.lock"), pause_s=0.0
    )
    assert counts["picked"] == 0 and counts["inserted"] == 0
    store = Store(db)
    try:
        assert store.conn.execute("SELECT count(*) FROM breadth_snapshots").fetchone()[0] == 0
        assert store.conn.execute(
            "SELECT universe, picked, truncated FROM breadth_cycles"
        ).fetchone() == (2, 0, True)
    finally:
        store.close()


def test_the_cycle_record_is_written_inside_the_same_burst(tmp_path):
    """One lock acquisition, not two: a second burst per cycle doubles this
    writer's contention with hyxlab-collect for a six-column row."""
    import collector.sweep as _sweep

    bursts = []
    real = _sweep.writer_burst

    def counting(*a, **k):
        bursts.append(1)
        return real(*a, **k)

    db = str(tmp_path / "t.duckdb")
    sess = _PagedSession([{"markets": [_mkt("A", 9)], "cursor": ""}])
    import unittest.mock as _m

    with _m.patch.object(breadth, "writer_burst", counting):
        breadth.collect_breadth_once(
            db, n=1, session=sess, lock_file=str(tmp_path / "w.lock"), pause_s=0.0
        )
    assert bursts == [1]


# ---------------------------------------------------------------------------
# 8. transport-error retry (2026-09-08: two ReadTimeouts, two lost cycles)
# ---------------------------------------------------------------------------


class _FlakySession:
    """Raises the queued exceptions, then serves the queued pages."""

    def __init__(self, errors, pages):
        self.errors = list(errors)
        self.pages = list(pages)
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return _FakeResp(self.pages.pop(0))


@pytest.fixture(autouse=True)
def _zero_transport_retries():
    kalshi.reset_retry_counts()
    yield
    kalshi.reset_retry_counts()


def test_a_read_timeout_does_not_throw_away_the_pages_that_succeeded(monkeypatch):
    """THE 2026-09-08 defect. `_get_with_429_retry` branches on a status
    CODE; a ReadTimeout raises before any response exists, so that branch is
    structurally incapable of seeing it and the exception escaped to main().
    Measured twice (12:47Z, 18:47Z): one blip discarded a whole cycle whose
    other 8 pages had already been fetched, and the very next firing 5
    minutes later succeeded unaided."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    sess = _FlakySession(
        [requests.exceptions.ReadTimeout("read timed out")],
        [{"markets": [_mkt("A", 1)], "cursor": ""}],
    )

    out = kalshi.get_markets(status="open", session=sess, pause_s=0.0)

    assert [m["ticker"] for m in out] == ["A"]
    assert sess.calls == 2, "the timed-out page was not re-issued"


def test_a_connection_error_is_retried_too(monkeypatch):
    """The class is 'the packets were lost', not 'ReadTimeout'. DNS and
    refused sockets are the same recovery, and pinning the fix to the one
    exception that happened to be observed is how the next variant gets a
    second incident."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    sess = _FlakySession(
        [requests.exceptions.ConnectionError("dns")],
        [{"markets": [_mkt("A", 1)], "cursor": ""}],
    )

    assert len(kalshi.get_markets(status="open", session=sess, pause_s=0.0)) == 1


def test_an_http_error_is_not_retried_as_if_it_were_a_lost_packet():
    """DISCRIMINATION. An HTTPError RAISED by the session is an ANSWER —
    retrying it burns the budget on a request that will never succeed and
    hides the real status behind a timeout-shaped delay.

    Narrowed 2026-09-21: this used to claim "only transport errors are
    retryable", which was the over-broad half of the 09-08 fix. The gateway
    STATUSES are retryable (see the tests below); an HTTPError arriving as a
    raised exception, and every 4xx, are not."""
    sess = _FlakySession([requests.exceptions.HTTPError("400")], [])

    with pytest.raises(requests.exceptions.HTTPError):
        kalshi.get_markets(status="open", session=sess, pause_s=0.0)
    assert sess.calls == 1, "an HTTP answer was retried"


def test_a_504_does_not_throw_away_the_pages_that_succeeded(monkeypatch):
    """THE 2026-09-21 defect, and the un-retried twin of the 09-08 one. The
    09-08 fix drew its line at whether a response object exists, which is a
    fact about Python's exception plumbing: a 504 Gateway Time-out is the
    same physical event as a ReadTimeout — the origin never answered — and
    differs only in whether Kalshi's edge ran out of patience before our
    30s `timeout` did.

    Measured: 4 of 4 504s in 15 days of journal killed a whole
    `collector.breadth` cycle mid-walk with a live cursor, and 4 of 4
    recovered unaided on the next 5-minute firing."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": "c1"}),
        _FakeResp({}, status=504),
        _FakeResp({"markets": [_mkt("B", 1)], "cursor": ""}),
    ]

    class S:
        calls = 0

        def get(self, url, params=None, timeout=None):
            S.calls += 1
            return seq.pop(0)

    out = kalshi.get_markets(status="open", session=S(), max_pages=5, pause_s=0.0)

    assert [m["ticker"] for m in out] == ["A", "B"], "page 1 was discarded by the 504"
    assert S.calls == 3, "the gatewayed page was not re-issued"


def test_502_and_503_are_retried_for_the_same_reason_as_504(monkeypatch):
    """The class is "the origin did not answer", not "504". Pinning the fix
    to the one status that happened to be observed is exactly how 09-08
    bought a second incident 13 days later."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)

    for status in (502, 503):
        kalshi.reset_retry_counts()
        sess = _FlakySession([], [])
        seq = [
            _FakeResp({}, status=status),
            _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
        ]
        sess.get = lambda url, params=None, timeout=None: seq.pop(0)  # noqa: B023

        out = kalshi.get_markets(status="open", session=sess, pause_s=0.0)
        assert [m["ticker"] for m in out] == ["A"], f"HTTP {status} was not retried"
        assert kalshi.gateway_retries() == 1


def test_a_500_is_not_retried_because_the_origin_did_answer(monkeypatch):
    """THE DISCRIMINATION THAT KEEPS THIS HONEST, on this repo's own
    evidence. A 500 means the origin answered, and the one 500 we have a
    record of is PERSISTENT: Polymarket's Gamma tail fault (probed
    2026-08-22) answers the last page of a long walk with a 500 on demand,
    reproduced in four daylight probes at three different volume bands.
    Retrying that spends the walk's whole allowance on a request that
    cannot succeed, leaving a subsequent real timeout with nothing."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    calls = {"n": 0}

    class S:
        def get(self, url, params=None, timeout=None):
            calls["n"] += 1
            return _FakeResp({}, status=500)

    with pytest.raises(AssertionError, match="HTTP 500"):
        kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert calls["n"] == 1, "a 500 was retried as if the origin had not answered"
    assert kalshi.gateway_retries() == 0


def test_a_persistent_gateway_outage_still_fails_the_unit(monkeypatch):
    """Bounded, then surfaced unchanged. An exhausted budget must hand the
    504 back for `raise_for_status()` to fail on, or this retry converts a
    dead upstream into a silently empty tape — strictly worse than the lost
    cycle it replaces, and the 2026-09-06 truncation mistake again."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    calls = {"n": 0}

    class S:
        def get(self, url, params=None, timeout=None):
            calls["n"] += 1
            return _FakeResp({}, status=504)

    with pytest.raises(AssertionError, match="HTTP 504"):
        kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert calls["n"] == kalshi.TRANSPORT_TRIES + 1


def test_the_gateway_class_shares_the_transport_walk_budget(monkeypatch):
    """ONE allowance, not two, because the two classes are one event and the
    per-walk bound exists to cap total added wall-clock. A second allowance
    would double the worst case this timer was sized against."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({}, status=504),  # spends retry 1 of 2
        requests.exceptions.ReadTimeout("t"),  # spends retry 2 of 2
        _FakeResp({}, status=504),  # nothing left
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    with pytest.raises(AssertionError, match="HTTP 504"):
        kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert kalshi.retry_counts()["gateway"] == 1
    assert kalshi.retry_counts()["transport"] == 1


def test_a_persistent_outage_still_fails_the_unit(monkeypatch):
    """Bounded, then re-raised. A retry that eventually gives up quietly
    would convert a dead network into a silently empty tape, which is
    strictly worse than the lost cycle this replaces."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    sess = _FlakySession([requests.exceptions.ReadTimeout("t")] * 10, [])

    with pytest.raises(requests.exceptions.ReadTimeout):
        kalshi.get_markets(status="open", session=sess, pause_s=0.0)
    assert sess.calls == kalshi.TRANSPORT_TRIES + 1


def test_the_retry_budget_is_per_walk_not_per_page(monkeypatch):
    """THE COST GUARD, and the reason this is not a per-request `tries=`.
    breadth walks ~9 pages on a 5-minute oneshot; a per-page budget makes
    the worst case 9x and pushes a bad cycle past the next firing, and
    systemd will not run two copies of a oneshot at once, so the next cycle
    is DELAYED — stamping a late quote, the one thing this tape must not
    do. One budget covers the whole enumeration."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    # page 1 ok, page 2 burns both retries, page 3 has none left.
    calls = {"n": 0}

    class S:
        def get(self, url, params=None, timeout=None):
            calls["n"] += 1
            if calls["n"] in (2, 3, 5):
                raise requests.exceptions.ReadTimeout("t")
            if calls["n"] == 1:
                return _FakeResp({"markets": [_mkt("A", 1)], "cursor": "c1"})
            return _FakeResp({"markets": [_mkt("B", 1)], "cursor": "c2"})

    with pytest.raises(requests.exceptions.ReadTimeout):
        kalshi.get_markets(status="open", session=S(), max_pages=5, pause_s=0.0)
    assert calls["n"] == 5, "the budget refilled per page instead of per walk"


def test_the_marginal_worst_case_fits_inside_the_breadth_timer_period(monkeypatch):
    """ARITHMETIC, asserted against the unit files rather than a constant:
    the retries this adds must not, on their own, push a cycle past the
    next firing of hyxlab-breadth.timer."""
    period_s = 5 * 60  # OnCalendar=*:2/5
    assert "OnCalendar=*:2/5" in (UNIT_DIR / "hyxlab-breadth.timer").read_text()

    backoff = kalshi._TransportBudget()
    waits = []
    while (w := backoff.take()) is not None:
        waits.append(w)
    marginal = kalshi.TRANSPORT_TRIES * 30 + sum(waits)  # 30s read timeout each

    assert marginal < period_s / 2, f"retries add {marginal}s to a {period_s}s period"


def test_the_retry_is_counted_so_a_rising_rate_is_not_invisible(monkeypatch):
    """A retried timeout no longer fails the unit, so the health digest's
    failure history — the 2026-09-08 reader built for exactly this class of
    fault — can no longer see it. Buying the cycle back by making the
    network fault invisible is the truncation mistake again (a print that
    nothing consumed, 15h of 97% data loss reported as success), so the
    count rides on the cycle summary the operator already reads."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    sess = _FlakySession(
        [requests.exceptions.ReadTimeout("t")],
        [{"markets": [_mkt("A", 1)], "cursor": ""}],
    )

    kalshi.get_markets(status="open", session=sess, pause_s=0.0)
    assert kalshi.transport_retries() == 1

    kalshi.reset_retry_counts()
    assert kalshi.transport_retries() == 0


def test_the_429_ladder_is_counted_too(monkeypatch):
    """A #71-CLASS HOLE OF ITS OWN, found alongside the 504. The 429 ladder
    has existed since 2026-08-02 and incremented NOTHING, so the field
    breadth published as `http_retries` was blind to the one retry class
    that predated it: 3,796 of 3,799 archived cycles read 0, and not one of
    those zeros could ever have been a 429. A budget whose only observable
    is succeeded/raised reports full health at 99% consumption."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert kalshi.rate_limit_retries() == 2
    assert kalshi.retry_counts()["total"] == 2, "a 429 did not reach the published total"


def test_the_published_total_covers_every_retry_class():
    """DERIVED, not re-typed: the three classes are what the module spends,
    so `total` must be their sum or a new class added later reports as
    health. This is the check that fails when a fourth ladder arrives
    without a counter."""
    counts = kalshi.retry_counts()
    spent = {k: v for k, v in counts.items() if k not in ("total", "rate_limit_unretried")}

    assert set(spent) == {"transport", "gateway", "rate_limit"}
    assert counts["total"] == sum(spent.values())
    # `rate_limit_unretried` is published and deliberately OUT of `total`: a
    # 429 raised at the caller with no ladder behind it (the trade tape)
    # consumed no allowance, so summing it into a retry total would make the
    # 714 of 2026-09-07..23 read as 714 successful recoveries. It is still
    # required to be present -- the class this assertion exists to catch is a
    # fault class with no counter, not a fault class outside the sum.
    assert "rate_limit_unretried" in counts


def test_the_cycle_summary_splits_the_retry_classes_and_names_its_budget_share(
    tmp_path, monkeypatch
):
    """A pooled count rising says only "the network is worse"; the split
    says who to ask — our socket, Kalshi's edge, or our own rate. And
    `walk_budget_frac` is mistakes #71 applied to the ladder this pass
    widened: `fetch_universe` does exactly one walk, so a cycle surviving
    on 1.0 is one blip from the failure that has no artifact at all."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    db = str(tmp_path / "b.duckdb")
    seq = [
        _FakeResp({}, status=504),
        _FakeResp({"markets": [_mkt("A", 5)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    out = breadth.collect_breadth_once(db, n=10, session=S(), lock_file=str(tmp_path / "l"))

    assert out["retries"]["gateway"] == 1
    assert out["retries"]["transport"] == 0
    assert out["http_retries"] == 1, "the 504 retry never reached the operator's line"
    assert out["walk_budget_frac"] == round(1 / kalshi.TRANSPORT_TRIES, 3)


def test_the_cycle_summary_reports_this_cycles_retries_only(tmp_path, monkeypatch):
    """Per-CYCLE, not cumulative: breadth's loop mode reuses the process, so
    a counter that only ever grows would report the first bad hour forever
    and make every later cycle look equally sick."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    db = str(tmp_path / "b.duckdb")

    flaky = _FlakySession(
        [requests.exceptions.ReadTimeout("t")],
        [{"markets": [_mkt("A", 5)], "cursor": ""}],
    )
    first = breadth.collect_breadth_once(db, n=10, session=flaky, lock_file=str(tmp_path / "l"))
    assert first["http_retries"] == 1

    clean = _PagedSession([{"markets": [_mkt("A", 5)], "cursor": ""}])
    second = breadth.collect_breadth_once(db, n=10, session=clean, lock_file=str(tmp_path / "l"))
    assert second["http_retries"] == 0, "the count carried over from the previous cycle"


def test_the_429_budget_and_the_transport_budget_are_separate(monkeypatch):
    """Sharing one counter would let 429s — the case already handled
    correctly since 08-02 — leave a subsequent timeout with no retry."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        requests.exceptions.ReadTimeout("t"),
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    out = kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert [m["ticker"] for m in out] == ["A"]


def test_the_same_rate_limit_count_means_two_different_distances_from_failure(monkeypatch):
    """THE READING THAT MOTIVATED THIS, from the first 48h of production
    `retries` lines (2026-09-21..23, 421 breadth cycles): 19 cycles spent
    rate-limit retries -- 12 at 1 and 7 at 2 -- against 1 transport and 1
    gateway all window. The class that actually fires is the one whose
    ladder published only its count.

    `rate_limit: 2` is TWO states. The 429 allowance is per REQUEST and a
    walk is many pages, so two retries is either one page at 2 of 3 -- one
    429 from raising and killing the cycle -- or two pages at 1 of 3, which
    is not close to anything. The sum is identical in both. This test is the
    two cases side by side: the count cannot tell them apart and the
    fraction must."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)

    def _walk(seq):
        class S:
            def get(self, url, params=None, timeout=None):
                return seq.pop(0)

        kalshi.reset_retry_counts()
        kalshi.get_markets(status="open", session=S(), pause_s=0.0)
        return kalshi.retry_counts()["rate_limit"], kalshi.rate_limit_budget_frac()

    r429 = lambda: _FakeResp({}, status=429, headers={"Retry-After": "1"})  # noqa: E731

    # ONE page, two of its three retries spent.
    one_page_deep, deep_frac = _walk(
        [r429(), r429(), _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""})]
    )
    # TWO pages, one retry each -- same total, half the worst-case exposure.
    two_pages_shallow, shallow_frac = _walk(
        [
            r429(),
            _FakeResp({"markets": [_mkt("A", 1)], "cursor": "c"}),
            r429(),
            _FakeResp({"markets": [_mkt("B", 1)], "cursor": ""}),
        ]
    )

    assert one_page_deep == two_pages_shallow == 2, "the count cannot distinguish them"
    assert deep_frac == 2 / (kalshi.RATE_LIMIT_TRIES - 1)
    assert shallow_frac == 1 / (kalshi.RATE_LIMIT_TRIES - 1)
    assert deep_frac > shallow_frac, "the fraction did not separate what the count merged"


def test_the_rate_limit_fraction_is_the_worst_request_not_the_mean(monkeypatch):
    """A MEAN OVER PAGES FALLS AS THE WALK GETS LONGER, so it would report
    the deepest walks -- the ones with the most chances to exhaust -- as the
    safest. The failure is per request: one page spending its last retry
    raises and kills the whole cycle however comfortable the other nine
    were. The reduction has to be the max."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = (
        [
            _FakeResp({}, status=429, headers={"Retry-After": "1"}),
            _FakeResp({}, status=429, headers={"Retry-After": "1"}),
            _FakeResp({}, status=429, headers={"Retry-After": "1"}),
            _FakeResp({"markets": [_mkt("A", 1)], "cursor": "c"}),
        ]
        + [_FakeResp({"markets": [_mkt(f"P{i}", 1)], "cursor": "c"}) for i in range(7)]
        + [_FakeResp({"markets": [_mkt("Z", 1)], "cursor": ""})]
    )

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    kalshi.reset_retry_counts()
    kalshi.get_markets(status="open", session=S(), pause_s=0.0)

    # One page at the edge, eight clean ones after it. A mean would read
    # 3/(3*9) = 0.11 and call this walk healthy.
    assert kalshi.rate_limit_budget_frac() == 1.0, "the exhausted page was averaged away"
    assert kalshi.retry_counts()["rate_limit"] == 3


def test_the_rate_limit_fraction_resets_with_the_counts(monkeypatch):
    """Per-CYCLE like every other retry field: breadth's loop mode reuses the
    process, so a worst-case that only ever rises would report the first bad
    page forever."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    kalshi.reset_retry_counts()
    kalshi.get_markets(status="open", session=S(), pause_s=0.0)
    assert kalshi.rate_limit_budget_frac() > 0

    kalshi.reset_retry_counts()
    assert kalshi.rate_limit_budget_frac() == 0.0


def test_a_rate_limit_retry_leaves_a_journal_line(monkeypatch, capsys):
    """19 rate-limit retries over the first 48h of production left EXACTLY
    ZERO journal lines, while the 2 transport/gateway retries in the same
    window left one each naming what was left. That asymmetry is half of why
    this hole stayed open: the loudest ladder was the one that almost never
    fires."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    seq = [
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({"markets": [_mkt("A", 1)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    kalshi.reset_retry_counts()
    kalshi.get_markets(status="open", session=S(), pause_s=0.0)

    line = capsys.readouterr().out
    assert "rate-limit retry" in line
    assert "left this request" in line, "the line must name the REQUEST's allowance, not a walk's"
    assert "429" in line


def test_the_cycle_summary_publishes_the_rate_limit_budget_share(tmp_path, monkeypatch):
    """The per-cycle line is the only artifact these readings have -- the
    breadth cycle row does not carry them -- so a fraction that is not in
    this dict is not measured anywhere."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    db = str(tmp_path / "b.duckdb")
    seq = [
        _FakeResp({}, status=429, headers={"Retry-After": "1"}),
        _FakeResp({"markets": [_mkt("A", 5)], "cursor": ""}),
    ]

    class S:
        def get(self, url, params=None, timeout=None):
            return seq.pop(0)

    out = breadth.collect_breadth_once(db, n=10, session=S(), lock_file=str(tmp_path / "l"))

    assert out["retries"]["rate_limit"] == 1
    assert out["rate_limit_budget_frac"] == round(1 / (kalshi.RATE_LIMIT_TRIES - 1), 3)
    # NOT folded into the walk fraction: the two allowances have no shared
    # denominator, so a term from one in the other is arithmetic on nothing.
    assert out["walk_budget_frac"] == 0.0


# ---------------------------------------------------------------------------
# 2026-09-23: the transport ladder's concurrency unit, and the 429 class with
# no ladder at all. `collector.breadth` is a 3.5s oneshot publishing four
# retry fields for 19 retried 429s per 48h; `collector.sweep` is a 10.5h run
# over ~3,700 series that published none, while its journal carried 714
# trade-tape 429s over 17 days. Both halves are instrument, not policy: no
# budget is re-sized here (#70).
# ---------------------------------------------------------------------------


def test_the_transport_budget_keyword_is_required_so_a_call_site_names_its_unit():
    """THE DEFECT MECHANISM. Three of this module's four multi-request loops
    got a fresh PER-REQUEST transport budget against a module policy that
    says per WALK -- not by decision, by omitting a keyword argument, which
    nothing failed on. A default that silently picks a concurrency unit is
    the #79 shape: the next call site must state which unit it is."""
    import inspect

    sig = inspect.signature(kalshi._get_with_429_retry)
    param = sig.parameters["transport_budget"]
    assert param.default is inspect.Parameter.empty, "the unit is defaultable again"
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_every_multi_request_loop_passes_a_budget_it_names():
    """Derived from the source, not re-typed: every `_get_with_429_retry`
    call in the client must hand it a budget. A new loop that forgets now
    fails to import-time-resolve rather than silently choosing per-request."""
    import ast
    import pathlib

    src = pathlib.Path(kalshi.__file__).read_text()
    tree = ast.parse(src)
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "_get_with_429_retry"
    ]
    assert len(calls) >= 4, "a call site vanished; this guard is measuring nothing"
    for c in calls:
        assert any(kw.arg == "transport_budget" for kw in c.keywords), ast.dump(c)


def test_the_worst_transport_budget_survives_the_budget_that_held_it(monkeypatch):
    """A per-request budget is discarded the moment its request returns, so a
    reduction computed by the caller would read the survivors only. The worst
    one must be recorded where it is spent."""
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    kalshi.reset_retry_counts()
    assert kalshi.transport_budget_frac() == 0.0

    budget = kalshi._TransportBudget(tries=2)
    budget.take()
    assert kalshi.transport_budget_frac() == 0.5
    del budget  # the request is over and its budget is gone
    assert kalshi.transport_budget_frac() == 0.5, "the spent budget took its reading with it"

    # WORST, not mean: a later healthy budget must not average the bad one away.
    kalshi._TransportBudget(tries=2)  # constructed, never spent
    assert kalshi.transport_budget_frac() == 0.5

    spent = kalshi._TransportBudget(tries=2)
    spent.take()
    spent.take()
    assert kalshi.transport_budget_frac() == 1.0
    kalshi.reset_retry_counts()
    assert kalshi.transport_budget_frac() == 0.0


def test_the_trade_tape_429_ladder_counts_retries_and_the_fatal_one(monkeypatch):
    """714 of these over 2026-09-07..23, ~42 per sweep run, every run, when
    `get_trades` had no ladder at all (mistakes #116 gave it a per-page one).
    The retries it spends count as rate-limit retries; the one that exhausts
    it -- raised to the caller, nothing recovered -- counts as unretried."""
    import pytest
    import requests

    class _Resp:
        status_code = 429
        headers: dict = {}

        def raise_for_status(self):
            raise requests.HTTPError(response=self)

    class S:
        def get(self, url, params=None, timeout=None):
            return _Resp()

    monkeypatch.setattr(kalshi, "_log_429_headers", lambda *a: None)
    monkeypatch.setattr(kalshi.time, "sleep", lambda s: None)
    kalshi.reset_retry_counts()
    with pytest.raises(requests.HTTPError):
        kalshi.get_trades("KXTEST-1", session=S())

    n = len(kalshi.TAPE_PAGE_429_WAITS)
    counts = kalshi.retry_counts()
    assert counts["rate_limit_unretried"] == 1
    assert kalshi.rate_limit_unretried() == 1
    # The fatal one is NOT a retry: nothing was spent on it and nothing
    # recovered. Folding it into `total` would overstate recoveries.
    assert counts["rate_limit"] == n
    assert counts["total"] == n
    assert kalshi.rate_limit_budget_frac() == 1.0
    kalshi.reset_retry_counts()
    assert kalshi.retry_counts()["rate_limit_unretried"] == 0


def test_the_sweep_publishes_the_retry_ledger_it_spent():
    """The biggest consumer of these ladders in the repo published nothing
    about any of them. Derived from the source: the run must reset the
    counters to scope them to itself, and print the worst budget FRACTION --
    not `retries / TRANSPORT_TRIES`, which is a sum over thousands of
    per-request budgets divided by one budget's denominator."""
    import pathlib

    src = pathlib.Path("collector/sweep.py").read_text()
    assert "kalshi.reset_retry_counts()" in src, "the ledger spans every run ever"
    assert "kalshi.transport_budget_frac()" in src
    assert "kalshi.rate_limit_budget_frac()" in src
    assert "rate_limit_unretried" in src
    # CODE only: the comment above the print names the wrong arithmetic in
    # order to rule it out, and a substring check cannot tell the two apart.
    code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
    assert "TRANSPORT_TRIES" not in code, "the sweep divided a sum by one budget's denominator"


def _refused_by(pid: int):
    """`writer_burst` exhausting its open ladder against a reader holding the file."""

    def _cycle(*a, **k):
        raise breadth.duckdb.IOException(
            'IO Error: Could not set lock on file "/x/hyxlab.duckdb": Conflicting lock '
            f"is held in /usr/bin/python3.14 (PID {pid}) by user devs."
        )

    return _cycle


def test_a_cycle_refused_by_a_live_reader_is_a_skip_not_a_crash(monkeypatch, capsys):
    """2026-10-07 15:37Z and 16:07Z: a sibling project's read-only attach held
    the archive past the burst ladder, and breadth exited 1 with a traceback --
    the digest's RECENT line could not tell it from a broken unit, while the
    collector, refused by the same reader in the same window, exited 75 naming
    it. Contention gets the collector's exit and the collector's attribution."""
    import os

    monkeypatch.setenv(breadth.ENABLE_ENV, "1")
    monkeypatch.setattr("sys.argv", ["breadth", "--once", "--db", "/x/hyxlab.duckdb"])
    monkeypatch.setattr(breadth, "collect_breadth_once", _refused_by(os.getpid()))
    with pytest.raises(SystemExit) as exc:
        breadth.main()
    assert exc.value.code == 75
    out = capsys.readouterr().out
    assert "archive attach refused" in out
    assert f"pid {os.getpid()}" in out


def test_a_refusal_naming_no_live_holder_stays_loud(monkeypatch):
    """A dead PID is a lock left behind -- an incident, not contention."""
    monkeypatch.setenv(breadth.ENABLE_ENV, "1")
    monkeypatch.setattr("sys.argv", ["breadth", "--once", "--db", "/x/hyxlab.duckdb"])
    monkeypatch.setattr(breadth, "collect_breadth_once", _refused_by(2**22 + 7))
    with pytest.raises(breadth.duckdb.IOException):
        breadth.main()


# ---------------------------------------------------------------------------
# 6. the hold line (2026-10-19)
# ---------------------------------------------------------------------------


def _run_main_once(monkeypatch, tmp_path, cycle):
    """`main --once` against a tmp archive, with `cycle` standing in for
    `collect_breadth_once` (no network, no live lock)."""
    import sys as _sys

    db = tmp_path / "t.duckdb"
    monkeypatch.setattr(breadth, "collect_breadth_once", cycle)
    monkeypatch.setattr(_sys, "argv", ["breadth", "--once", "--enable", "--db", str(db)])
    breadth.main()
    return db


def test_a_cycle_publishes_the_hold_it_took_on_the_archive(monkeypatch, tmp_path, capsys):
    """The writer burst is this unit's whole exclusion of the 5-minute
    collector's file, and for ten weeks nothing printed it: the burst
    lives in `collector.sweep.writer_burst`, so the unit-scan in
    `tests/test_hold_discipline.py` saw no attach name in this module.
    The line is db-scoped and rendered by the one renderer (#95)."""
    lock_path = str(tmp_path / "writer.lock")

    def cycle(db, **kw):
        with sweep.writer_burst(db, lock_file=lock_path):
            pass
        return {"universe": 0}

    _run_main_once(monkeypatch, tmp_path, cycle)
    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if ln.startswith("[breadth] attach_wait:")]
    assert len(line) == 1, out
    assert "on t.duckdb 1 attaches" in line[0] and "held 1 for" in line[0], line[0]


def test_the_hold_line_is_printed_even_when_the_cycle_dies(monkeypatch, tmp_path, capsys):
    """#102: publish from a `finally`, so a cycle that held the file and
    then raised still says what it held. The raise still propagates
    (`--once` re-raises a non-contention failure)."""
    lock_path = str(tmp_path / "writer.lock")

    def cycle(db, **kw):
        with sweep.writer_burst(db, lock_file=lock_path):
            pass
        raise RuntimeError("after the burst")

    with pytest.raises(RuntimeError):
        _run_main_once(monkeypatch, tmp_path, cycle)
    out = capsys.readouterr().out
    assert "[breadth] cycle failed: RuntimeError" in out
    assert sum(ln.startswith("[breadth] attach_wait:") for ln in out.splitlines()) == 1, out
