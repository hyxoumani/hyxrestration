"""The per-series sweep steps over a market that settles after a later-closing
sibling (mistakes #282); `collector.settled_audit` is the all-series walk by
SETTLEMENT time that finds such markets and hands them to the sweep's repair.

The numbers in the fixtures are the measured case: `KXSILVERH-26DEC0401`
closed 2026-12-04 06:00Z and settled 15:26Z; the sweep reached the series at
14:47Z and moved its watermark to 14:00Z.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from collector import settled_audit as sa
from hyxlab.store import Store


def _e(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp())


CLOSE = _e("2026-12-04 06:00:00")
SETTLED = _e("2026-12-04 15:26:29")
WM = _e("2026-12-04 21:00:00")  # the watermark a day later
LOOK = _e("2026-12-05 09:54:40")  # the series' newest sweep
LATE = "KXSILVERH-26DEC0401-T43.449"


def _row(ticker: str, close: int, settled: int, vol: str = "0.00") -> dict:
    iso = lambda t: datetime.fromtimestamp(t, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        "ticker": ticker,
        "close_time": iso(close),
        "settlement_ts": iso(settled),
        "volume_fp": vol,
    }


class _Venue:
    """Rows by settlement time, served `page` at a time under a cursor."""

    def __init__(self, rows: list[dict], page: int = 1000) -> None:
        self.rows, self.page, self.calls = rows, page, []

    def __call__(self, params: dict) -> dict:
        self.calls.append(dict(params))
        lo, hi = params["min_settled_ts"], params["max_settled_ts"]
        hit = [r for r in self.rows if lo <= sa._epoch(r["settlement_ts"]) <= hi]
        at = int(params.get("cursor") or 0)
        nxt = at + self.page
        return {"markets": hit[at:nxt], "cursor": str(nxt) if nxt < len(hit) else ""}


def test_the_walk_asks_by_settlement_time_with_no_series_and_follows_the_cursor():
    rows = [_row(f"KXA-E-{i}", CLOSE, SETTLED + i) for i in range(5)]
    venue = _Venue(rows, page=2)
    got, n = sa.walk_settled(SETTLED, SETTLED + 3600, pause_s=0, fetch=venue)
    assert sorted(got) == sorted(r["ticker"] for r in rows) and n == 3
    first = venue.calls[0]
    assert (first["min_settled_ts"], first["max_settled_ts"]) == (SETTLED, SETTLED + 3599)
    assert first["status"] == "settled" and first["mve_filter"] == "exclude"
    assert "series_ticker" not in first and "min_close_ts" not in first
    assert got["KXA-E-0"] == sa.Settled(CLOSE, SETTLED, 0.0)


def test_the_walks_windows_tile_the_span_with_no_second_asked_twice():
    venue = _Venue([])
    lo = _e("2026-12-04 06:00:00")
    sa.walk_settled(lo, lo + 9000, pause_s=0, fetch=venue)
    spans = [(c["min_settled_ts"], c["max_settled_ts"]) for c in venue.calls]
    assert spans == [(lo, lo + 3599), (lo + 3600, lo + 7199), (lo + 7200, lo + 8999)]


def test_a_window_that_does_not_drain_is_halved_and_nothing_of_it_is_kept(monkeypatch):
    monkeypatch.setattr(sa, "MAX_PAGES", 2)
    # Five rows in the first half hour at two a page: three pages, one too many.
    rows = [_row(f"KXA-E-{i}", CLOSE, SETTLED + 300 * i) for i in range(5)]
    rows.append(_row("KXA-E-late", CLOSE, SETTLED + 3000))
    venue = _Venue(rows, page=2)
    got, _ = sa.walk_settled(SETTLED, SETTLED + 3600, pause_s=0, fetch=venue)
    assert sorted(got) == sorted(r["ticker"] for r in rows)
    widths = [
        c["max_settled_ts"] - c["min_settled_ts"] + 1 for c in venue.calls if "cursor" not in c
    ]
    assert widths[0] == 3600 and min(widths) < 3600
    # Every accepted second lies in exactly one accepted window: the walk
    # ends where the span ends, whatever it narrowed to on the way.
    assert max(c["max_settled_ts"] for c in venue.calls) == SETTLED + 3599


def test_a_minute_that_does_not_drain_raises_rather_than_audit_a_partial_listing(monkeypatch):
    monkeypatch.setattr(sa, "MAX_PAGES", 1)
    rows = [_row(f"KXA-E-{i}", CLOSE, SETTLED) for i in range(3)]
    with pytest.raises(RuntimeError, match="did not drain"):
        sa.walk_settled(SETTLED, SETTLED + 60, pause_s=0, fetch=_Venue(rows, page=2))


def _find(listing, **kw):
    args = {
        "last_sweep": {"KXSILVERH": LOOK},
        "watermarks": {"KXSILVERH": WM},
        "swept": set(),
        "listed": set(),
    }
    args.update(kw)
    return sa.find_missed(listing, **args)


def test_a_market_settled_before_the_sweep_and_below_the_watermark_is_missed():
    missed, counts = _find({LATE: sa.Settled(CLOSE, SETTLED, 11.0)})
    assert missed == [sa.Missed("KXSILVERH", LATE, CLOSE, SETTLED, 11.0)]
    assert not any(counts.values())


def test_a_swept_market_is_not_missed():
    missed, counts = _find({LATE: sa.Settled(CLOSE, SETTLED, 0.0)}, swept={LATE})
    assert missed == [] and counts["swept"] == 1


def test_a_series_the_sweep_does_not_cover_is_outside_the_audit():
    missed, counts = _find({"KXNBASPREAD-X-1": sa.Settled(CLOSE, SETTLED, 5.0)})
    assert missed == [] and counts["outside_universe"] == 1


def test_a_market_that_settled_after_the_series_newest_sweep_is_tomorrows():
    edge = LOOK - sa.SETTLE_MARGIN_S
    missed, counts = _find({LATE: sa.Settled(CLOSE, edge + 1, 0.0)})
    assert missed == [] and counts["settled_after_sweep"] == 1
    assert len(_find({LATE: sa.Settled(CLOSE, edge, 0.0)})[0]) == 1


def test_a_market_above_the_watermark_is_the_series_own_resume():
    """A truncated or errored series resumes from its watermark and takes it."""
    missed, counts = _find({LATE: sa.Settled(WM + 1, SETTLED, 0.0)})
    assert missed == [] and counts["above_watermark"] == 1
    assert len(_find({LATE: sa.Settled(WM, SETTLED, 0.0)})[0]) == 1


def test_a_listed_market_with_no_swept_row_is_the_trade_passes():
    """`KXBTC15M-26DEC040815-15`: listed, candles taken, tape refused 429."""
    missed, counts = _find({LATE: sa.Settled(CLOSE, SETTLED, 3992636.4)}, listed={LATE})
    assert missed == [] and counts["tape_owed"] == 1


def test_a_series_with_no_watermark_misses_what_settled_below_its_floor():
    """`KXMISOINDM`: closed 12-01, settled 12-04 17:16Z, the next sweep asked
    from a two-day floor and logged `no settled markets`."""
    t = "KXMISOINDM-01NOV26-T90"
    listing = {t: sa.Settled(_e("2026-12-01 04:59:00"), _e("2026-12-04 17:16:04"), 0.0)}
    missed, _ = sa.find_missed(listing, {"KXMISOINDM": LOOK}, {}, set(), set())
    assert [m.ticker for m in missed] == [t]


def test_repair_ranges_are_the_distinct_close_times_of_each_series():
    missed = [
        sa.Missed("KXB", "KXB-2-a", CLOSE + 3600, SETTLED, 0.0),
        sa.Missed("KXB", "KXB-1-a", CLOSE, SETTLED, 0.0),
        sa.Missed("KXB", "KXB-1-b", CLOSE, SETTLED, 0.0),
        sa.Missed("KXA", "KXA-1-a", CLOSE, SETTLED, 0.0),
        sa.Missed("KXA", "KXA-x", None, SETTLED, 0.0),
    ]
    assert sa.repair_ranges(missed) == {"KXA": [CLOSE], "KXB": [CLOSE, CLOSE + 3600]}


def test_read_archive_returns_the_sweeps_the_watermarks_and_the_two_memberships(tmp_path):
    db = str(tmp_path / "a.duckdb")
    st = Store(db)
    look = datetime(2026, 12, 5, 9, 54, 40)
    st.conn.execute(
        "INSERT INTO sweep_log VALUES"
        " ('KXSILVERH', ?, NULL, NULL, 560, 0, 'ok', ''),"
        " ('KXSILVERH', TIMESTAMP '2026-12-04 14:47:25', NULL, NULL, 1701, 0, 'ok', ''),"
        " ('KXBTC', ?, NULL, NULL, 0, 0, 'error', 'Read timed out'),"
        " ('KXOLD', TIMESTAMP '2026-11-01 00:00:00', NULL, NULL, 1, 0, 'ok', ''),"
        " ('KXSILVERH', TIMESTAMP '2026-12-05 15:10:00', NULL, NULL, 71, 0, 'ok',"
        "  'repair pass (watermark untouched)')",
        [look, look],
    )
    st.conn.execute("INSERT INTO watermarks VALUES ('KXSILVERH', TIMESTAMP '2026-12-04 21:00:00')")
    st.conn.execute(
        "INSERT INTO trades_swept VALUES ('KXSILVERH-A', TIMESTAMP '2026-12-05 09:54:40', 0, 'ok')"
    )
    st.conn.execute(
        "INSERT INTO markets (venue, market_id) VALUES ('kalshi', 'KXSILVERH-B'),"
        " ('polymarket', 'KXSILVERH-C')"
    )
    st.close()
    last, wms, swept, listed = sa.read_archive(
        db, ["KXSILVERH-A", "KXSILVERH-B", "KXSILVERH-C"], datetime(2026, 12, 3, tzinfo=UTC)
    )
    # The newest COMPLETED sweep: an errored run looked at nothing, a repair
    # pass looked at one close time, and a series last swept before the
    # bound is outside the audit.
    assert last == {"KXSILVERH": LOOK}
    assert wms == {"KXSILVERH": WM}
    assert swept == {"KXSILVERH-A"} and listed == {"KXSILVERH-B"}


@pytest.fixture
def cli(monkeypatch):
    listing = {
        LATE: sa.Settled(CLOSE, SETTLED, 11.0),
        "KXSILVERH-26DEC0401-T43.499": sa.Settled(CLOSE, SETTLED, 0.0),
        "KXMVEX-1": sa.Settled(CLOSE, SETTLED, 0.0),
    }
    seen = {"tickers": None, "repairs": []}

    def read_archive(db, tickers, since):
        seen["tickers"] = list(tickers)
        return {"KXSILVERH": LOOK, "KXMVEX": LOOK}, {"KXSILVERH": WM}, set(), set()

    def sweep_series(db, series, days, sess, max_markets, **kw):
        seen["repairs"].append((series, max_markets, kw))
        return 71, 12, False

    seen["walks"] = []

    def walk_settled(lo, hi, sess):
        seen["walks"].append((lo, hi))
        return (listing if len(seen["walks"]) == 1 else {}), 4

    monkeypatch.setattr(sa, "walk_settled", walk_settled)
    monkeypatch.setattr(sa, "read_archive", read_archive)
    monkeypatch.setattr(sa.sweep, "sweep_series", sweep_series)
    return seen


def _done(out: str) -> dict:
    line = next(ln for ln in out.splitlines() if ln.startswith("[settled-audit] done: "))
    return json.loads(line.split("done: ", 1)[1])


def test_without_commit_the_tool_prints_the_repair_and_runs_none(cli, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["settled_audit", "--hours", "30"])
    sa.main()
    out = capsys.readouterr().out
    assert cli["repairs"] == []
    assert "KXSILVERH: 2 market(s) never listed (1 traded)" in out
    assert (
        "python -m collector.sweep --series KXSILVERH --max-markets 0"
        " --refetch-from 2026-12-04T06:00:00Z --refetch-to 2026-12-04T06:00:00Z"
    ) in out
    done = _done(out)
    assert (done["missed"], done["missed_traded"], done["missed_series"]) == (2, 1, 1)
    assert done["committed"] is False and done["repaired"]["ranges"] == 0
    # The family the sweep excludes by prefix is not the audit's either.
    assert "KXMVEX-1" not in cli["tickers"]


def test_with_commit_each_close_time_goes_through_the_sweeps_repair_unbudgeted(
    cli, monkeypatch, capsys
):
    monkeypatch.setattr("sys.argv", ["settled_audit", "--commit"])
    sa.main()
    at = datetime.fromtimestamp(CLOSE, tz=UTC)
    assert cli["repairs"] == [("KXSILVERH", None, {"refetch_from": at, "refetch_to": at})]
    done = _done(capsys.readouterr().out)
    assert done["committed"] is True
    assert done["repaired"] == {"ranges": 1, "markets": 71, "candles": 12}


def test_a_long_window_is_audited_a_day_at_a_time(cli, monkeypatch, capsys):
    """Each chunk is one walk and one bounded hold on the collector's file."""
    monkeypatch.setattr("sys.argv", ["settled_audit", "--hours", "60"])
    sa.main()
    walks = cli["walks"]
    assert [hi - lo for lo, hi in walks] == [86400, 86400, 43200]
    assert all(a[1] == b[0] for a, b in zip(walks, walks[1:], strict=False))
    done = _done(capsys.readouterr().out)
    assert (done["listed"], done["requests"], done["missed"]) == (3, 12, 2)
