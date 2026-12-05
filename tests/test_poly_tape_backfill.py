"""The by-hand walk of a Polymarket market's tape past the tail's 3,000-print
cap (mistakes #279).

These pin what the tool must not do: count another venue's prints into the
population, insert a print the archive already holds, call a stopped walk an
answer, ledger a market whose rows did not land, or keep spending a disk that
is under its gate.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
import requests

from collector import poly_tape_backfill as tb
from hyxlab import diskfloor
from hyxlab.store import Store

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _row(market, i, venue="polymarket"):
    return (venue, market, f"{market}-{i}", T0 + timedelta(seconds=i), 0.5, 1.0, "yes", False)


def _db(tmp_path, held):
    """`held`: (venue, market) -> archived print count."""
    db = tmp_path / "a.duckdb"
    store = Store(db)
    for (venue, market), n in held.items():
        store.insert_trades([_row(market, i, venue) for i in range(n)])
    store.close()
    return str(db)


def _counts(db):
    store = Store(db, read_only=True)
    got = dict(
        store.conn.execute(
            "SELECT market_id, count(*) FROM trades WHERE venue = 'polymarket' GROUP BY 1"
        ).fetchall()
    )
    store.close()
    return got


def _walker(tapes, calls=None):
    """`tapes`: market -> (tape length, how). The tape's first prints are the
    archive's own ids, as the venue's are."""

    def walk(cond):
        if calls is not None:
            calls.append(cond)
        n, how = tapes[cond]
        return [_row(cond, i) for i in range(n)], how, max(1, n // 2), 0

    return walk


def _ledger(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def lock(tmp_path, monkeypatch):
    monkeypatch.setattr("collector.sweep.LOCK_FILE", str(tmp_path / "writer.lock"))


HELD = {
    ("polymarket", "0xa"): 3,
    ("polymarket", "0xb"): 3,
    ("polymarket", "0xsmall"): 2,
    ("polymarket", "0xbig"): 5,
    ("kalshi", "KX"): 3,
}


def test_the_population_is_polymarket_markets_inside_the_bounds_in_id_order(tmp_path):
    store = Store(_db(tmp_path, HELD), read_only=True)
    assert tb.capped_markets(store.conn, 3, 3) == [("0xa", 3), ("0xb", 3)]
    assert tb.capped_markets(store.conn, 3, 5) == [("0xa", 3), ("0xb", 3), ("0xbig", 5)]
    assert tb.capped_markets(store.conn, 3, 5, limit=1) == [("0xa", 3)]
    store.close()


def test_only_prints_the_archive_lacks_are_inserted_and_each_market_says_how_many(tmp_path, lock):
    db = _db(tmp_path, HELD)
    ledger = tmp_path / "l.jsonl"
    code, totals = tb.run(
        db,
        [("0xa", 3), ("0xb", 3)],
        _walker({"0xa": (7, "end"), "0xb": (3, "end")}),
        ledger=ledger,
    )
    assert code == 0
    assert _counts(db)["0xa"] == 7 and _counts(db)["0xb"] == 3
    assert totals["inserted"] == 4 and totals["venue_prints"] == 10
    assert totals["by_how"] == {"end": 2}
    recs = {r["market_id"]: r for r in _ledger(ledger)}
    assert recs["0xa"]["inserted"] == 4 and recs["0xa"]["venue_prints"] == 7
    assert recs["0xa"]["archived_before"] == 3
    assert recs["0xb"]["inserted"] == 0


def test_a_rerun_skips_a_finished_tape_and_rewalks_a_stopped_one(tmp_path, lock, monkeypatch):
    db = _db(tmp_path, {("polymarket", "0xa"): 3, ("polymarket", "0xb"): 3})
    ledger = tmp_path / "l.jsonl"
    tapes = {"0xa": (7, "end"), "0xb": (4, "stopped")}
    monkeypatch.setattr(tb, "MAX_CONSEC_BAD", 99)
    argv = ["--db", db, "--select-db", db, "--ledger", str(ledger), "--commit"]
    argv += ["--min-prints", "3", "--max-prints", "3"]
    calls: list[str] = []
    monkeypatch.setattr(tb, "BAD_BACKOFF_S", 0.0)
    assert tb.main(argv, walk=_walker(tapes, calls)) == 0
    assert calls == ["0xa", "0xb"]
    # The stopped walk's prints are real and were kept.
    assert _counts(db)["0xb"] == 4
    calls.clear()
    # 0xa now holds 7 and left the population; 0xb holds 4 and did too -- ask
    # for both by widening the bounds: only the stopped one is walked again.
    argv[-1] = "7"
    assert tb.main(argv, walk=_walker(tapes, calls)) == 0
    assert calls == ["0xb"]


@pytest.mark.parametrize(
    ("rec", "max_pages", "want"),
    [
        (None, 50, False),
        ({"how": "end", "max_pages": 5}, 50, True),
        ({"how": "deep", "max_pages": 50}, 50, True),
        ({"how": "deep", "max_pages": 50}, 51, False),
        ({"how": "stopped", "max_pages": 50}, 50, False),
        ({"how": "error", "max_pages": 50}, 50, False),
    ],
)
def test_a_walk_answers_for_its_market_only_at_the_end_or_an_equal_bound(rec, max_pages, want):
    assert tb.settled(rec, max_pages) is want


def test_the_newest_ledger_record_is_the_markets(tmp_path):
    p = tmp_path / "l.jsonl"
    p.write_text(
        json.dumps({"market_id": "0xa", "how": "stopped"})
        + "\n\n"
        + json.dumps({"market_id": "0xa", "how": "end"})
        + "\n"
    )
    assert tb.read_ledger(p)["0xa"]["how"] == "end"
    assert tb.read_ledger(tmp_path / "absent.jsonl") == {}


def test_an_unreadable_ledger_line_refuses_the_run(tmp_path):
    p = tmp_path / "l.jsonl"
    p.write_text(json.dumps({"market_id": "0xa", "how": "end"}) + "\n{torn\n")
    with pytest.raises(ValueError, match=":2: unreadable ledger line"):
        tb.read_ledger(p)


def test_without_commit_nothing_is_asked_and_nothing_is_written(tmp_path, lock, capsys):
    db = _db(tmp_path, HELD)
    ledger = tmp_path / "l.jsonl"
    calls: list[str] = []
    argv = ["--db", db, "--select-db", db, "--ledger", str(ledger)]
    argv += ["--min-prints", "3", "--max-prints", "3"]
    assert tb.main(argv, walk=_walker({"0xa": (7, "end"), "0xb": (7, "end")}, calls)) == 0
    assert calls == [] and not ledger.exists()
    assert _counts(db)["0xa"] == 3
    out = capsys.readouterr().out
    assert "2 market(s) holding 3..3 prints; 0 settled" in out and "2 to walk" in out
    assert "plan only" in out


def test_three_bad_walks_in_a_row_end_the_run_with_what_it_holds_landed(tmp_path, lock):
    db = _db(tmp_path, {("polymarket", m): 3 for m in ("0x1", "0x2", "0x3", "0x4", "0x5")})
    ledger = tmp_path / "l.jsonl"
    calls: list[str] = []
    slept: list[float] = []
    tapes = {
        "0x1": (6, "end"),
        "0x2": (4, "stopped"),
        "0x3": (4, "stopped"),
        "0x4": (4, "stopped"),
        "0x5": (9, "end"),
    }
    code, totals = tb.run(
        db,
        [(m, 3) for m in sorted(tapes)],
        _walker(tapes, calls),
        ledger=ledger,
        sleep=slept.append,
    )
    assert code == tb.EXIT_TEMPFAIL
    assert calls == ["0x1", "0x2", "0x3", "0x4"]
    assert "3 markets in a row" in totals["stop"]
    assert slept == [tb.BAD_BACKOFF_S, tb.BAD_BACKOFF_S]
    got = _counts(db)
    assert got["0x1"] == 6 and got["0x4"] == 4 and got["0x5"] == 3
    assert [r["how"] for r in _ledger(ledger)] == ["end", "stopped", "stopped", "stopped"]


def test_a_good_walk_between_bad_ones_resets_the_count(tmp_path, lock):
    db = _db(tmp_path, {("polymarket", m): 3 for m in ("0x1", "0x2", "0x3", "0x4", "0x5")})
    tapes = {
        "0x1": (4, "stopped"),
        "0x2": (4, "stopped"),
        "0x3": (6, "deep"),
        "0x4": (4, "stopped"),
        "0x5": (4, "stopped"),
    }
    code, totals = tb.run(
        db,
        [(m, 3) for m in sorted(tapes)],
        _walker(tapes),
        ledger=tmp_path / "l.jsonl",
        sleep=lambda s: None,
    )
    assert code == 0 and totals["markets"] == 5


def test_a_transport_failure_is_a_bad_walk_not_a_traceback(tmp_path, lock):
    db = _db(tmp_path, {("polymarket", "0x1"): 3, ("polymarket", "0x2"): 3})
    ledger = tmp_path / "l.jsonl"

    def walk(cond):
        if cond == "0x1":
            raise requests.ConnectionError("no route")
        return [_row(cond, i) for i in range(5)], "end", 1, 0

    code, totals = tb.run(db, [("0x1", 3), ("0x2", 3)], walk, ledger=ledger, sleep=lambda s: None)
    assert code == 0
    assert totals["by_how"] == {"end": 1, "error": 1}
    recs = {r["market_id"]: r for r in _ledger(ledger)}
    assert recs["0x1"]["how"] == "error" and not tb.settled(recs["0x1"], tb.MAX_PAGES)
    assert _counts(db)["0x2"] == 5


def test_under_the_free_space_gate_the_run_lands_what_it_holds_and_stops(
    tmp_path, lock, monkeypatch
):
    db = _db(tmp_path, {("polymarket", m): 3 for m in ("0x1", "0x2", "0x3")})
    ledger = tmp_path / "l.jsonl"
    calls: list[str] = []
    readings = iter([30 << 30, 19 << 30])
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: next(readings, 19 << 30))
    code, totals = tb.run(
        db,
        [(m, 3) for m in ("0x1", "0x2", "0x3")],
        _walker({m: (6, "end") for m in ("0x1", "0x2", "0x3")}, calls),
        ledger=ledger,
        min_free_b=20 << 30,
    )
    assert code == tb.EXIT_TEMPFAIL
    assert calls == ["0x1"]
    assert "free space 19.0 GB under 20.0" in totals["stop"]
    assert [r["market_id"] for r in _ledger(ledger)] == ["0x1"]


def test_a_burst_refused_at_the_archives_floor_ledgers_nothing_it_did_not_land(
    tmp_path, lock, monkeypatch
):
    db = _db(tmp_path, {("polymarket", "0x1"): 3})
    ledger = tmp_path / "l.jsonl"
    # The run's own gate reads a roomy disk; the burst's floor reads a full one.
    readings = iter([30 << 30])
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: next(readings, 1 << 20))
    code, totals = tb.run(
        db, [("0x1", 3)], _walker({"0x1": (6, "end")}), ledger=ledger, min_free_b=20 << 30
    )
    assert code == tb.EXIT_TEMPFAIL
    assert "1 walked market(s) not landed" in totals["stop"]
    assert not ledger.exists()
    monkeypatch.undo()
    assert _counts(db)["0x1"] == 3


def test_the_rows_land_in_bursts_of_flush_markets(tmp_path, lock, monkeypatch):
    markets = [f"0x{i}" for i in range(5)]
    db = _db(tmp_path, {("polymarket", m): 3 for m in markets})
    monkeypatch.setattr(tb, "FLUSH_MARKETS", 2)
    bursts: list[int] = []
    real = tb._flush

    def counting(db_, held, ledger_):
        bursts.append(len(held))
        return real(db_, held, ledger_)

    monkeypatch.setattr(tb, "_flush", counting)
    code, totals = tb.run(
        db,
        [(m, 3) for m in markets],
        _walker({m: (4, "end") for m in markets}),
        ledger=tmp_path / "l.jsonl",
    )
    assert code == 0 and bursts == [2, 2, 1] and totals["inserted"] == 5


def test_the_paced_session_leaves_the_pause_between_requests_not_before_the_first():
    slept: list[float] = []

    class _S:
        def get(self, *a, **k):
            return "page"

    sess = tb.PacedSession(_S(), pace_s=5.0, sleep=slept.append)
    assert sess.get("u") == "page" and slept == []
    assert sess.get("u") == "page"
    assert len(slept) == 1 and 4.5 < slept[0] <= 5.0


def test_the_http_walk_asks_for_one_market_from_the_top_and_drops_foreign_rows(monkeypatch):
    seen: dict = {}

    def trades_since(conds, cutoff, session=None, max_pages=0):
        seen.update(conds=conds, cutoff=cutoff, max_pages=max_pages)
        mine = {
            "condition_id": "0xa",
            "transaction_hash": "0xt",
            "token_id": "1" * 20,
            "price": "0.4",
            "size": "10",
            "timestamp": "1796000000",
            "side": "BUY",
            "outcome": "Yes",
        }
        return [mine, {**mine, "condition_id": "0xother"}], "deep", 7

    monkeypatch.setattr(tb.polytail, "trades_since", trades_since)
    rows, how, n_req, foreign = tb.http_walk(object(), 7)("0xa")
    assert seen == {"conds": ["0xa"], "cutoff": 0, "max_pages": 7}
    assert [r[1] for r in rows] == ["0xa"] and (how, n_req, foreign) == ("deep", 7, 1)


def test_a_second_copy_is_refused_before_it_asks_the_venue_anything(
    tmp_path, lock, monkeypatch, capsys
):
    db = _db(tmp_path, {("polymarket", "0xa"): 3})
    calls: list[str] = []
    monkeypatch.setattr(
        tb, "instance_lock_or_reason", lambda job: (None, f"another {job} holds the instance lock")
    )
    argv = ["--db", db, "--select-db", db, "--ledger", str(tmp_path / "l.jsonl"), "--commit"]
    argv += ["--min-prints", "3", "--max-prints", "3"]
    assert tb.main(argv, walk=_walker({"0xa": (7, "end")}, calls)) == 75
    assert calls == [] and _counts(db)["0xa"] == 3
    assert "another poly_tape_backfill holds the instance lock; aborting" in capsys.readouterr().out


def test_the_default_ledger_is_read_when_the_run_starts_not_when_the_module_loads(
    tmp_path, lock, monkeypatch
):
    db = _db(tmp_path, {("polymarket", "0xa"): 3})
    monkeypatch.setattr(tb, "LEDGER", str(tmp_path / "elsewhere.jsonl"))
    code, _ = tb.run(db, [("0xa", 3)], _walker({"0xa": (4, "end")}))
    assert code == 0
    assert [r["market_id"] for r in _ledger(tmp_path / "elsewhere.jsonl")] == ["0xa"]
