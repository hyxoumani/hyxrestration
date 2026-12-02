"""The registered cross-venue read: its gates, its verdict rule and its
slot reader, on a synthetic archive. No archived price is read here or
anywhere before the gates open (`docs/hyxpredict/prereg_xvenue_fed_decision.md`).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hyxlab.backupslot import Slot
from hyxlab.store import duck_connect
from simulator import run_xvenue_fed as rx
from simulator.xvenue import Bucket, Gap, Opportunity

B = Bucket("hold", "KX-H0", "0xcond", "tok-yes", "tok-no")
B2 = Bucket("cut25", "KX-C25", "0xcond2", "tok2-yes", "tok2-no")
T0 = datetime(2026, 12, 3, 12, 0, 0)
SLOT = Slot(Path("/nowhere/hyxstream.Thu.duckdb"), rx.WINDOW_END + timedelta(hours=9))


def t(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


# -- the registration's own shape -------------------------------------------


def test_the_registered_buckets_are_the_five_december_markets_both_venues_list():
    wl = json.loads(Path("hyxlab/watchlist.json").read_text())
    assert [b.kalshi for b in rx.BUCKETS] == [
        f"KXFEDDECISION-26DEC-{s}" for s in ("C25", "C26", "H0", "H25", "H26")
    ]
    # every Polymarket leg is one the stream holds books for, and no id repeats
    assert {b.poly_condition for b in rx.BUCKETS} <= set(wl["polymarket_book_markets"])
    assert "KXFEDDECISION" in wl["kalshi_book_series"]
    ids = [x for b in rx.BUCKETS for x in (b.kalshi, b.poly_condition, b.poly_yes, b.poly_no)]
    assert len(set(ids)) == 20


def test_the_window_ends_at_kalshis_close_and_books_are_seeded_before_it_starts():
    assert rx.SEED_FROM < rx.WINDOW_START < rx.WINDOW_END == datetime(2026, 12, 9, 18, 59)


# -- gates ---------------------------------------------------------------------


def test_no_bucket_is_verified_while_the_watchlist_names_no_pair():
    wl = json.loads(Path("hyxlab/watchlist.json").read_text())
    assert rx.verified_buckets(wl["cross_venue_pairs"]) == []


def test_a_bucket_is_verified_by_its_ids_in_either_order_and_by_nothing_else():
    hold = rx.BUCKETS[2]
    pair = ["kalshi", hold.kalshi, "polymarket", hold.poly_condition]
    assert rx.verified_buckets([pair]) == [hold]
    assert rx.verified_buckets([pair[2:] + pair[:2]]) == [hold]
    assert rx.verified_buckets([["kalshi", hold.kalshi, "polymarket", "0xother"]]) == []
    assert rx.verified_buckets([["kalshi", hold.kalshi, "polymarket", hold.poly_yes]]) == []


def test_the_read_is_gated_on_the_pair_first_then_the_close_then_a_slot():
    after = rx.WINDOW_END + timedelta(days=1)
    assert "cross_venue_pairs" in rx.gate_reason(after, [], SLOT)
    assert "window is open" in rx.gate_reason(rx.WINDOW_END - timedelta(seconds=1), [B], SLOT)
    assert "no backup slot" in rx.gate_reason(after, [B], None)
    assert rx.gate_reason(after, [B], SLOT) is None


def test_a_gated_run_opens_nothing_and_says_why(monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("a gated read attached an archive")

    monkeypatch.setattr(rx, "held_attach", boom)
    assert rx.main(["--backup-dir", "/nonexistent"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("[xvenue-fed] GATED: no registered bucket is in watchlist.json")


# -- verdict ---------------------------------------------------------------------


def _opps(n: int, days: int, buckets: int) -> list[Opportunity]:
    return [
        Opportunity(
            f"b{i % buckets}:K-yes/P-no",
            T0 + timedelta(days=i % days, minutes=i),
            T0 + timedelta(days=i % days, minutes=i, seconds=5),
            0.02,
            1,
        )
        for i in range(n)
    ]


@pytest.mark.parametrize(
    ("n", "days", "buckets", "covered", "want"),
    [
        (10, 3, 2, 0.5, "LEAD"),
        (9, 3, 2, 0.9, "NULL"),
        (10, 2, 2, 0.9, "NULL"),
        (10, 3, 1, 0.9, "NULL"),
        (0, 1, 1, 0.9, "NULL"),
        (50, 5, 5, 0.4999, "INVALID-COVERAGE"),
        (0, 1, 1, 0.0, "INVALID-COVERAGE"),
    ],
)
def test_verdict_is_the_registered_rule(n, days, buckets, covered, want):
    assert rx.verdict(_opps(n, days, buckets), covered) == want


# -- a slot, read end to end ------------------------------------------------------


def _slot(tmp_path, rows, gaps=()) -> Path:
    path = tmp_path / "hyxstream.Thu.duckdb"
    conn = duck_connect(path)
    try:
        conn.execute(
            "CREATE TABLE book_events (venue VARCHAR, market_id VARCHAR, recv_ts TIMESTAMP,"
            " src_ts TIMESTAMP, sid INTEGER, seq BIGINT, kind VARCHAR, side VARCHAR,"
            " price DOUBLE, qty DOUBLE)"
        )
        conn.execute(
            "CREATE TABLE stream_gaps (venue VARCHAR, channel VARCHAR, started_at TIMESTAMP,"
            " ended_at TIMESTAMP, reason VARCHAR, shard INTEGER)"
        )
        conn.executemany("INSERT INTO book_events VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        if gaps:
            conn.executemany("INSERT INTO stream_gaps VALUES (?,?,?,?,?,?)", gaps)
    finally:
        conn.close()
    return path


def _k(ts, kind, side, price, qty, seq, market="KX-H0"):
    return ("kalshi", market, ts, None, 1, seq, kind, side, price, qty)


def _p(ts, kind, side, price, qty, token):
    return ("polymarket", token, ts, None, None, None, kind, side, price, qty)


def _rows():
    """Kalshi YES ask 0.45 / NO ask 0.60, Polymarket NO ask 0.54 / YES ask
    0.47, 100 each, from t(0): 1c gross on K-yes/P-no, under water after
    fees. The Polymarket NO offer drops to 0.40 for 5 s at t(100) (a 15c
    gross lock), then for 1 s at t(200)."""
    rows = [
        _k(t(0), "snap", "no", 0.55, 100, 1),
        _k(t(0), "snap", "yes", 0.40, 100, 1),
        _p(t(0), "snap", "ask", 0.54, 100, "tok-no"),
        _p(t(0), "snap", "ask", 0.47, 100, "tok-yes"),
        _k(t(1), "snap", "no", 0.99, 100, 1, market="KX-UNREGISTERED"),
        _p(t(1), "snap", "ask", 0.01, 100, "tok-unregistered"),
    ]
    for at, secs in ((100, 5), (200, 1)):
        rows.append(_p(t(at), "delta", "ask", 0.40, 100, "tok-no"))
        rows.append(_p(t(at + secs), "delta", "ask", 0.40, 0, "tok-no"))
    return rows


def _score(path, gaps_from=None, **kw):
    with rx.held_attach(path) as conn:
        gaps = rx.read_gaps(conn, t(-60), t(3600))
        return rx.score(
            lambda: rx.read_events(conn, [B], t(-60), t(3600)),
            gaps,
            [B],
            start=t(0),
            end=t(3600),
            **kw,
        )


def test_a_slot_is_scored_end_to_end_with_fees_and_persistence(tmp_path):
    report = _score(_slot(tmp_path, _rows()))
    yes_no = report["locks"]["hold:K-yes/P-no"]
    # 1 - 0.45 - 0.40 = 0.15 gross; Kalshi fee ceil(1.7325) = 1.74, Polymarket 0.24
    assert yes_no["max_gross_edge"] == pytest.approx(0.15)
    assert yes_no["max_net_edge"] == pytest.approx(0.15 - 0.0174 - 0.0024)
    assert yes_no["net_ge_theta_s"] == 6.0  # 5 s + 1 s
    assert (yes_no["opportunities_persist_0s"], yes_no["opportunities"]) == (2, 1)
    assert yes_no["opportunities_persist_10s"] == 0
    assert yes_no["gross_ge_0_s"] == 3600.0  # 1c gross the whole hour ...
    assert yes_no["net_ge_0_s"] == 6.0  # ... and the fees eat all of it but the dips
    assert [o["lock"] for o in report["opportunities"]] == ["hold:K-yes/P-no"]
    assert report["opportunities"][0]["seconds"] == 5.0
    assert report["covered_frac"] == 1.0 and report["verdict"] == "NULL"
    assert report["locks"]["hold:K-no/P-yes"]["opportunities_persist_0s"] == 0


def test_an_opportunity_in_a_late_hour_is_listed_and_not_counted(tmp_path):
    report = _score(_slot(tmp_path, _rows()), late_hours=frozenset({T0}))
    assert report["opportunities"] == []
    assert len(report["opportunities_in_late_hours"]) == 1


def test_gap_rows_of_both_venues_and_the_daemon_are_read_and_others_are_not(tmp_path):
    gaps = [
        ("polymarket", "market", t(300), t(360), "reconnect", None),
        ("kalshi", "books", t(400), t(401), "reconnect", 0),
        ("*", "*", t(500), t(560), "daemon_start", None),
        ("kalshi", "trades", t(600), t(601), "reconnect", None),
        ("kalshi", "books", t(-900), t(-800), "reconnect", 0),  # over before the read begins
    ]
    path = _slot(tmp_path, _rows(), gaps)
    with rx.held_attach(path) as conn:
        got = rx.read_gaps(conn, t(-60), t(3600))
    assert got == [
        Gap(t(300), "polymarket", None),
        Gap(t(400), "kalshi", 0),
        Gap(t(500), "*", None),
    ]
    report = _score(path)
    # known for the first 300 s only: nothing re-seeds the Polymarket book after its gap
    assert report["locks"]["hold:K-yes/P-no"]["covered_s"] == 300.0
    assert report["verdict"] == "INVALID-COVERAGE"


def test_watch_counts_rows_per_leg_and_selects_no_price(tmp_path):
    assert "price" not in rx.WATCH_SQL and "qty" not in rx.WATCH_SQL
    path = _slot(tmp_path, _rows())
    with rx.held_attach(path) as conn:
        lines, stale = rx.watch(conn, [B, B2], t(-60), t(3600))
    text = "\n".join(lines)
    assert stale == ["cut25 kalshi", "cut25 polymarket yes", "cut25 polymarket no"]
    assert "hold kalshi" in text and "snap 2 row(s) at 1 instant(s)" in text
    assert "hold polymarket no" in text and "delta 4 row(s) at 4 instant(s)" in text
    assert "cut25 kalshi             NO ROWS" in text
    assert "3 of 6 registered leg(s) have rows -- MISSING: cut25 kalshi" in text


def test_watch_reads_the_newest_slot_and_never_the_live_archive(tmp_path, capsys):
    path = _slot(tmp_path, _rows())
    stamp = (rx.SEED_FROM + timedelta(hours=13)).replace(tzinfo=rx.UTC).timestamp()
    os.utime(path, (stamp, stamp))
    assert rx.main(["--watch", "--backup-dir", str(tmp_path)]) == 1  # every leg stale
    out = capsys.readouterr().out
    assert "WATCH (no price read): hyxstream.Thu.duckdb" in out
    assert "0 of 15 registered leg(s) have rows" in out  # synthetic ids are not the registered ones


def test_watch_calls_a_leg_stale_when_it_stopped_landing_inside_the_span(tmp_path):
    """Cumulative rows hide a leg that died yesterday: every leg of `hold`
    has rows, and only the Kalshi leg has one in the newest 24 h."""
    rows = _rows() + [_k(t(40 * 3600), "delta", "yes", 0.30, 1, 9)]
    with rx.held_attach(_slot(tmp_path, rows)) as conn:
        lines, stale = rx.watch(conn, [B], t(-60), t(41 * 3600))
    text = "\n".join(lines)
    assert stale == ["hold polymarket yes", "hold polymarket no"]
    assert "3 of 3 registered leg(s) have rows" in text and "MISSING" not in text
    assert "STALE, no row in the last 24 h of the span: hold polymarket yes, hold" in text
    assert "last 24 h: 1 row(s)" in text and "last 24 h: 0 row(s)" in text


def _watch_exit(tmp_path, monkeypatch, taken, stale):
    root = tmp_path / f"slots{len(list(tmp_path.iterdir()))}"  # one directory per call
    root.mkdir()
    path = _slot(root, _rows())
    stamp = taken.replace(tzinfo=rx.UTC).timestamp()
    os.utime(path, (stamp, stamp))
    monkeypatch.setattr(rx, "watch", lambda *a, **k: (["  (stubbed)"], stale))
    return rx.main(["--watch", "--backup-dir", str(root)])


def test_the_watch_unit_fails_on_a_stale_leg_while_the_window_can_still_be_fixed(
    tmp_path, monkeypatch
):
    inside = rx.SEED_FROM + timedelta(days=2)
    assert _watch_exit(tmp_path, monkeypatch, inside, ["hold kalshi"]) == 1
    assert _watch_exit(tmp_path, monkeypatch, inside, []) == 0


def test_the_watch_unit_goes_quiet_after_the_windows_last_slot(tmp_path, monkeypatch):
    late = rx.WATCH_ALARM_UNTIL + timedelta(hours=1)
    assert _watch_exit(tmp_path, monkeypatch, late, ["hold kalshi"]) == 0
