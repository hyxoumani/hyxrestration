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
from collector import sweep as sweep_mod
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


def test_below_a_watermark_a_settled_market_is_missed_whenever_it_settled():
    """Every later sweep asks from the watermark up: one that settled a
    second ago, under it and with no row, is asked for by nobody."""
    for settled in (LOOK - sa.SETTLE_MARGIN_S, LOOK - 1, LOOK + 3600):
        missed, counts = _find({LATE: sa.Settled(CLOSE, settled, 0.0)})
        assert [m.ticker for m in missed] == [LATE], settled
        assert counts["settled_after_sweep"] == 0


def test_a_series_that_errored_on_the_next_run_does_not_hide_its_late_settler():
    """The blind spot of the first rule. Day 1: the series is swept and its
    watermark set. The market settles after that sweep, below the watermark.
    Day 2: the series ERRORS (a read timeout, a full disk), so its newest
    completed sweep is still day 1's and the old rule said `settled after
    the sweep: tomorrow's`. Day 3's window starts at day 2's run and no
    longer contains the settlement. Under the watermark it is missed on the
    first audit that sees it, whatever the sweep's age."""
    day1_sweep = _e("2026-12-03 09:54:40")
    settled = _e("2026-12-03 15:26:29")
    missed, counts = sa.find_missed(
        {LATE: sa.Settled(CLOSE - 86400, settled, 0.0)},
        {"KXSILVERH": day1_sweep},
        {"KXSILVERH": WM - 86400},
        set(),
        set(),
    )
    assert [m.ticker for m in missed] == [LATE] and not any(counts.values())


def test_with_no_watermark_a_market_settled_after_the_sweep_is_the_next_floors():
    """No watermark: the next sweep asks from its `--days` floor and may yet
    take it, so only one settled before the sweep looked is missed."""
    t = "KXMISOINDM-01NOV26-T90"
    edge = LOOK - sa.SETTLE_MARGIN_S

    def find(settled):
        listing = {t: sa.Settled(CLOSE, settled, 0.0)}
        return sa.find_missed(listing, {"KXMISOINDM": LOOK}, {}, set(), set())

    missed, counts = find(edge + 1)
    assert missed == [] and counts["settled_after_sweep"] == 1
    assert [m.ticker for m in find(edge)[0]] == [t]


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
    monkeypatch.setattr(sweep_mod, "sweep_series", sweep_series)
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
    # Unclamped: a market on today's settled listing is served whatever
    # its close time.
    assert cli["repairs"] == [
        ("KXSILVERH", None, {"refetch_from": at, "refetch_to": at, "purge_clamp": False})
    ]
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


# --- the audit as a step of the daily sweep (2026-12-06) ------------------------

NOW = _e("2026-12-06 11:30:00")
RUN = _e("2026-12-06 06:10:00")
EXCL = ("KXMVE",)


def _step(tmp_path, monkeypatch, listing, *, rows=None, repair=None, ledger=None, **kw):
    """`run_step` over one faked walk. `rows` is the archive as a mutable
    pair of sets the fake repair may add to: (swept, listed)."""
    rows = rows if rows is not None else (set(), set())
    seen = {"walks": [], "reads": [], "repairs": []}

    def walk(lo, hi, sess):
        seen["walks"].append((lo, hi))
        return (listing if len(seen["walks"]) == 1 else {}), 4

    def read(db, tickers, since):
        seen["reads"].append(list(tickers))
        return {"KXSILVERH": LOOK, "KXMVEX": LOOK}, {"KXSILVERH": WM}, set(rows[0]), set(rows[1])

    def default_repair(series, at):
        seen["repairs"].append((series, at))
        rows[0].update(t for t in listing if sa.series_of(t) == series)
        return 2, 5, False

    monkeypatch.setattr(sa, "walk_settled", walk)
    blk = sa.run_step(
        "unused.duckdb",
        None,
        RUN,
        repair=repair or default_repair,
        excluded=EXCL,
        read=read,
        ledger=ledger or tmp_path / "ledger.jsonl",
        now=NOW,
        **kw,
    )
    return blk, seen


LISTING = {
    LATE: sa.Settled(CLOSE, SETTLED, 11.0),
    "KXSILVERH-26DEC0401-T43.499": sa.Settled(CLOSE, SETTLED, 0.0),
    "KXSILVERH-26DEC0402-T1": sa.Settled(CLOSE + 3600, SETTLED, 0.0),
    "KXMVEX-1": sa.Settled(CLOSE, SETTLED, 0.0),
    "KXOTHER-1": sa.Settled(CLOSE, SETTLED, 0.0),
}


def test_the_module_does_not_import_the_sweep_at_module_level():
    """`python -m collector.sweep` is `__main__`: an import of
    `collector.sweep` from here would be a second copy of the module, and
    the step's repairs would count into counters no done line prints."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(sa))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            names = {f"{node.module}.{a.name}" for a in node.names} | {node.module}
            assert "collector.sweep" not in names, ast.dump(node)
        elif isinstance(node, ast.Import):
            assert all(a.name != "collector.sweep" for a in node.names)


def test_the_first_step_reaches_two_days_back():
    assert sa.step_floor([], NOW) == (NOW - 48 * 3600, False)


def test_the_floor_is_the_last_audited_runs_start_less_the_margin():
    recs = [
        {"run_start": RUN - 3 * 86400, "complete": True},
        {"run_start": RUN - 2 * 86400, "complete": True},
        # A run whose audit failed or stopped short audited nothing to its
        # end: the window it owed is still owed.
        {"run_start": RUN - 86400, "complete": False},
        {"run_start": RUN - 3600, "complete": "yes"},
    ]
    assert sa.step_floor(recs, NOW) == (RUN - 2 * 86400 - sa.STEP_MARGIN_S, False)
    # The margin covers a series swept the second the run started.
    assert sa.STEP_MARGIN_S >= sa.SETTLE_MARGIN_S


def test_a_floor_older_than_the_widest_window_is_clipped_and_says_so():
    recs = [{"run_start": NOW - 30 * 86400, "complete": True}]
    assert sa.step_floor(recs, NOW) == (NOW - int(sa.STEP_MAX_WINDOW_H * 3600), True)


def test_a_missing_or_torn_ledger_is_no_record(tmp_path):
    assert sa.read_ledger(tmp_path / "absent.jsonl") == []
    p = tmp_path / "l.jsonl"
    p.write_text('{"run_start": 5, "complete": true}\n{"run_start": 9, "compl\n[1]\n')
    assert sa.read_ledger(p) == [{"run_start": 5, "complete": True}]


def test_a_clean_step_says_clean_and_its_counts_partition_the_listing(tmp_path, monkeypatch):
    listing = {k: v for k, v in LISTING.items() if not k.startswith("KXSILVERH")}
    blk, seen = _step(tmp_path, monkeypatch, listing)
    assert blk["status"] == "clean" and blk["error"] is None
    assert (blk["missed"], blk["ranges"], blk["unrepaired"]) == (0, 0, 0)
    assert seen["repairs"] == []
    parts = ("excluded", "outside_universe", "swept", "settled_after_sweep", "above_watermark")
    assert blk["listed"] == sum(blk[k] for k in (*parts, "tape_owed")) + blk["missed"] == 2
    assert blk["excluded"] == 1 and blk["outside_universe"] == 1


def test_a_missed_market_is_repaired_by_close_time_and_read_back(tmp_path, monkeypatch):
    blk, seen = _step(tmp_path, monkeypatch, LISTING)
    assert blk["status"] == "repaired"
    assert (blk["missed"], blk["missed_traded"], blk["missed_series"]) == (3, 1, 1)
    at = lambda t: datetime.fromtimestamp(t, tz=UTC)  # noqa: E731
    assert seen["repairs"] == [("KXSILVERH", at(CLOSE)), ("KXSILVERH", at(CLOSE + 3600))]
    assert (blk["ranges"], blk["repaired_ranges"], blk["failed_ranges"]) == (2, 2, 0)
    assert (blk["repaired_markets"], blk["repaired_candles"]) == (4, 10)
    # The read-back asks for exactly the missed tickers, after the repairs.
    assert sorted(seen["reads"][-1]) == sorted(t for t in LISTING if t.startswith("KXSILVERH"))
    assert blk["unrepaired"] == 0 and blk["unrepaired_eg"] == []
    assert blk["listed"] == 5 and blk["requests"] == 8  # two day-chunks, 4 each


def test_a_repair_that_lands_no_row_is_unrepaired_whatever_it_counted(tmp_path, monkeypatch):
    """The repair is the sweep's listing by close time: a market it does not
    return is still a hole, and only the archive says so."""
    blk, _ = _step(tmp_path, monkeypatch, LISTING, repair=lambda series, at: (71, 12, False))
    assert blk["status"] == "unrepaired"
    assert blk["unrepaired"] == 3 and len(blk["unrepaired_eg"]) == 3
    assert blk["repaired_ranges"] == blk["ranges"] == 2


def test_a_listed_row_counts_as_repaired_too(tmp_path, monkeypatch):
    rows = (set(), set())

    def repair(series, at):
        rows[1].update(t for t in LISTING if t.startswith("KXSILVERH"))
        return 3, 0, False

    blk, _ = _step(tmp_path, monkeypatch, LISTING, rows=rows, repair=repair)
    assert blk["status"] == "repaired" and blk["unrepaired"] == 0


def test_a_market_that_closed_months_ago_is_asked_like_any_other(tmp_path, monkeypatch):
    """Measured 12-05: KXPLATINUMH closed 08-03 and settled 12-03 -- the
    venue lists it by close time and serves its candle 124 days on."""
    old = NOW - 124 * 86400
    listing = {"KXSILVERH-OLD-1": sa.Settled(old, SETTLED, 0.0)}
    blk, seen = _step(tmp_path, monkeypatch, listing)
    assert seen["repairs"] == [("KXSILVERH", datetime.fromtimestamp(old, tz=UTC))]
    assert (blk["status"], blk["missed"], blk["no_close"], blk["unrepaired"]) == (
        "repaired",
        1,
        0,
        0,
    )


def test_a_market_with_no_close_time_cannot_be_asked_and_is_said(tmp_path, monkeypatch):
    listing = {
        "KXSILVERH-NOCLOSE": sa.Settled(None, SETTLED, 0.0),
        "KXSILVERH-26DEC0401-T9": sa.Settled(CLOSE, SETTLED, 0.0),
    }
    blk, seen = _step(tmp_path, monkeypatch, listing)
    assert (blk["missed"], blk["no_close"], blk["ranges"]) == (2, 1, 1)
    assert len(seen["repairs"]) == 1
    # The read-back is of the asked one only; the other is its own count.
    assert seen["reads"][-1] == ["KXSILVERH-26DEC0401-T9"]
    assert blk["status"] == "unrepaired" and blk["unrepaired"] == 0


def test_a_range_that_raises_leaves_the_step_incomplete_and_the_rest_asked(tmp_path, monkeypatch):
    calls = []

    def repair(series, at):
        calls.append(at)
        if len(calls) == 1:
            raise OSError("read timed out")
        return 1, 0, False

    blk, _ = _step(tmp_path, monkeypatch, LISTING, repair=repair)
    assert blk["status"] == "incomplete"
    assert (blk["ranges"], blk["repaired_ranges"], blk["failed_ranges"]) == (2, 1, 1)
    assert "read timed out" in blk["error"] and len(calls) == 2


def test_three_ranges_raising_in_a_row_stop_the_asking(tmp_path, monkeypatch):
    listing = {f"KXSILVERH-D{i}-A": sa.Settled(CLOSE + i * 3600, SETTLED, 0.0) for i in range(8)}
    calls = []

    def repair(series, at):
        calls.append(at)
        raise RuntimeError("venue down")

    blk, _ = _step(tmp_path, monkeypatch, listing, repair=repair)
    assert len(calls) == sa.STEP_ABORT_CONSEC_FAILS == blk["failed_ranges"]
    assert blk["status"] == "incomplete" and blk["ranges"] == 8


def test_a_success_between_failures_resets_the_run_of_them(tmp_path, monkeypatch):
    listing = {f"KXSILVERH-D{i}-A": sa.Settled(CLOSE + i * 3600, SETTLED, 0.0) for i in range(6)}
    calls = []

    def repair(series, at):
        calls.append(at)
        if len(calls) % 3 == 0:
            return 1, 0, False
        raise RuntimeError("flaky")

    blk, _ = _step(tmp_path, monkeypatch, listing, repair=repair)
    assert len(calls) == 6 and blk["failed_ranges"] == 4 and blk["repaired_ranges"] == 2


def test_the_range_budget_bounds_a_step_and_leaves_it_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "STEP_MAX_RANGES", 2)
    listing = {f"KXSILVERH-D{i}-A": sa.Settled(CLOSE + i * 3600, SETTLED, 0.0) for i in range(5)}
    blk, seen = _step(tmp_path, monkeypatch, listing)
    assert len(seen["repairs"]) == 2 and blk["ranges"] == 5
    assert blk["status"] == "incomplete"


@pytest.mark.parametrize(
    "exc", [OSError("Connection reset"), RuntimeError("did not drain"), sa.duckdb.IOException("x")]
)
def test_a_walk_or_read_that_raises_is_an_error_block_never_a_raise(tmp_path, monkeypatch, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(sa, "walk_settled", boom)
    blk = sa.run_step(
        "unused.duckdb",
        None,
        RUN,
        repair=lambda s, a: (0, 0, False),
        excluded=EXCL,
        read=lambda *a: ({}, {}, set(), set()),
        ledger=tmp_path / "l.jsonl",
        now=NOW,
    )
    assert blk["status"] == "error" and type(exc).__name__ in blk["error"]
    (rec,) = sa.read_ledger(tmp_path / "l.jsonl")
    assert rec["complete"] is False and rec["run_start"] == RUN


def test_a_test_bug_is_not_swallowed_as_a_venue_error(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("reached the live venue")

    monkeypatch.setattr(sa, "walk_settled", boom)
    with pytest.raises(AssertionError):
        sa.run_step(
            "unused.duckdb",
            None,
            RUN,
            repair=lambda s, a: (0, 0, False),
            excluded=EXCL,
            read=lambda *a: ({}, {}, set(), set()),
            ledger=tmp_path / "l.jsonl",
            now=NOW,
        )


@pytest.mark.parametrize(
    "repair, status, complete",
    [
        (None, "repaired", True),
        (lambda s, a: (0, 0, False), "unrepaired", True),
        (lambda s, a: (_ for _ in ()).throw(OSError("x")), "incomplete", False),
    ],
)
def test_only_an_audit_that_ran_to_its_end_moves_the_next_floor(
    tmp_path, monkeypatch, repair, status, complete
):
    ledger = tmp_path / "l.jsonl"
    blk, seen = _step(tmp_path, monkeypatch, LISTING, repair=repair, ledger=ledger)
    assert blk["status"] == status
    (rec,) = sa.read_ledger(ledger)
    assert rec["complete"] is complete and rec["status"] == status
    assert (rec["run_start"], rec["hi"], rec["lo"]) == (RUN, NOW, NOW - 48 * 3600)
    # The next day's step: its floor is THIS run's start when this audit
    # completed, and this step's own floor again when it did not.
    nxt = NOW + 86400
    lo, _ = sa.step_floor(sa.read_ledger(ledger), nxt)
    assert lo == (RUN - sa.STEP_MARGIN_S if complete else nxt - 48 * 3600)


def test_the_step_walks_from_the_ledgers_floor_to_now_a_day_at_a_time(tmp_path, monkeypatch):
    ledger = tmp_path / "l.jsonl"
    prior = RUN - 2 * 86400
    ledger.write_text(json.dumps({"run_start": prior, "complete": True}) + "\n")
    blk, seen = _step(tmp_path, monkeypatch, {}, ledger=ledger)
    lo = prior - sa.STEP_MARGIN_S
    assert seen["walks"][0][0] == lo and seen["walks"][-1][1] == NOW
    assert all(a[1] == b[0] for a, b in zip(seen["walks"], seen["walks"][1:], strict=False))
    assert blk["window_h"] == round((NOW - lo) / 3600, 1) and blk["clipped"] is False


def test_a_ledger_that_cannot_be_written_is_said_and_not_raised(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("a file where the ledger's directory should be")
    blk, _ = _step(tmp_path, monkeypatch, {}, ledger=tmp_path / "f" / "l.jsonl")
    assert blk["status"] == "clean" and "Error" in blk["ledger_error"]


def test_the_walks_default_fetch_is_refused_in_the_suite():
    """The conftest pin: a step test that forgets to fake the walk fails
    here, not at the venue."""
    with pytest.raises(pytest.fail.Exception, match="live settled-markets listing"):
        sa.walk_settled(0, 60, None, pause_s=0)
