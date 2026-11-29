"""The one-shot repair for Polymarket settlements archived under the old
`prices[0] > 0.5` derivation (mistakes #253).

These pin what the repair must not do: guess at a market the venue does
not serve, touch a row whose archived answer is right, overwrite a row a
sweep rewrote after it was read, or write anything on a dry run.
"""

import pytest

from collector import poly_result_repair as rr
from hyxlab.models import MarketInfo
from hyxlab.store import Store


def _gamma(cid, prices, **extra):
    return {"conditionId": cid, "closed": True, "outcomePrices": prices, **extra}


VENUE = {
    "0xvoid": _gamma("0xvoid", '["0.5", "0.5"]', umaResolutionStatus="resolved"),
    "0xno": _gamma("0xno", '["0", "1"]'),
    "0xflip": _gamma("0xflip", '["1", "0"]'),
    "0xopen": _gamma("0xopen", '["0.3", "0.7"]'),
}


def _fetch(ids):
    return [VENUE[i] for i in ids if i in VENUE]


def _db(tmp_path, results):
    db = tmp_path / "a.duckdb"
    store = Store(db)
    store.upsert_markets(
        [MarketInfo(venue=v, market_id=m, title="t", result=r) for (v, m), r in results.items()]
    )
    store.close()
    return db


ARCHIVED = {
    ("polymarket", "0xvoid"): "no",
    ("polymarket", "0xno"): "no",
    ("polymarket", "0xflip"): "no",
    ("polymarket", "0xopen"): "no",
    ("polymarket", "0xgone"): "no",
    ("polymarket", "0xunset"): "",
    ("kalshi", "0xvoid"): "no",
}


def _results(db):
    store = Store(db, read_only=True)
    got = dict(
        ((v, m), r)
        for v, m, r in store.conn.execute("SELECT venue, market_id, result FROM markets").fetchall()
    )
    store.close()
    return got


def test_only_polymarket_rows_filed_yes_or_no_are_read(tmp_path):
    store = Store(_db(tmp_path, ARCHIVED), read_only=True)
    got = rr.archived_results(store)
    store.close()
    assert sorted(got) == ["0xflip", "0xgone", "0xno", "0xopen", "0xvoid"]


def test_a_market_the_venue_does_not_serve_is_absent_not_undecided():
    assert "0xgone" not in rr.venue_results(["0xgone", "0xno"], _fetch)


def test_a_row_the_venue_returned_unasked_is_ignored():
    got = rr.venue_results(["0xno"], lambda ids: [VENUE["0xno"], VENUE["0xvoid"]])
    assert got == {"0xno": "no"}


def test_ids_are_asked_in_batches_no_larger_than_the_batch():
    sizes = []

    def fetch(ids):
        sizes.append(len(ids))
        return []

    rr.venue_results([f"0x{i}" for i in range(7)], fetch, batch=3)
    assert sizes == [3, 3, 1]


def test_the_batch_stays_under_the_measured_url_limit():
    assert rr.BATCH < 100


def test_changes_name_only_rows_whose_venue_answer_differs():
    archived = {"0xvoid": "no", "0xno": "no", "0xflip": "no", "0xopen": "no", "0xgone": "no"}
    got = rr.changes(archived, rr.venue_results(archived, _fetch))
    assert got == [("0xflip", "no", "yes"), ("0xopen", "no", ""), ("0xvoid", "no", "void")]


def test_commit_writes_the_venue_s_result_and_nothing_else(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path, ARCHIVED)
    monkeypatch.setattr("collector.sweep.LOCK_FILE", str(tmp_path / "writer.lock"))
    assert rr.main(["--db", str(db), "--commit"], fetch=_fetch) == 0
    out = capsys.readouterr().out
    assert "rewrote result on 3 of 3 row(s)" in out, out
    assert "1 not served (left as archived)" in out, out
    assert _results(db) == {
        **ARCHIVED,
        ("polymarket", "0xvoid"): "void",
        ("polymarket", "0xflip"): "yes",
        ("polymarket", "0xopen"): "",
    }


def test_commit_prints_one_attach_line_counting_both_holds(tmp_path, capsys, monkeypatch):
    db = _db(tmp_path, ARCHIVED)
    monkeypatch.setattr("collector.sweep.LOCK_FILE", str(tmp_path / "writer.lock"))
    rr.main(["--db", str(db), "--commit"], fetch=_fetch)
    lines = [
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[repair] attach_wait:")
    ]
    assert len(lines) == 1 and "on a.duckdb 2 attaches" in lines[0], lines
    assert "held 2 for" in lines[0] and "0 unmeasured" in lines[0], lines[0]


def test_dry_run_writes_nothing(tmp_path, capsys):
    db = _db(tmp_path, ARCHIVED)
    assert rr.main(["--db", str(db)], fetch=_fetch) == 0
    out = capsys.readouterr().out
    assert "3 differ" in out and "dry run" in out, out
    assert _results(db) == ARCHIVED


def test_a_row_rewritten_since_it_was_read_is_left_alone(tmp_path):
    db = _db(tmp_path, {("polymarket", "0xvoid"): "yes", ("polymarket", "0xflip"): "no"})
    store = Store(db)
    n = store.poly_rewrite_results([("0xvoid", "no", "void"), ("0xflip", "no", "yes")])
    store.close()
    assert n == 1
    assert _results(db) == {("polymarket", "0xvoid"): "yes", ("polymarket", "0xflip"): "yes"}


def test_a_fetch_that_fails_stops_the_run_before_any_write(tmp_path):
    db = _db(tmp_path, ARCHIVED)

    def boom(ids):
        raise RuntimeError("gamma down")

    with pytest.raises(RuntimeError):
        rr.main(["--db", str(db), "--commit"], fetch=boom)
    assert _results(db) == ARCHIVED


def test_a_kept_change_list_commits_without_asking_the_venue(tmp_path, monkeypatch):
    db = _db(tmp_path, ARCHIVED)
    out = tmp_path / "changes.csv"
    rr.main(["--db", str(db), "--out", str(out)], fetch=_fetch)
    monkeypatch.setattr("collector.sweep.LOCK_FILE", str(tmp_path / "writer.lock"))

    def never(ids):
        raise AssertionError("asked the venue")

    assert rr.main(["--db", str(db), "--apply", str(out), "--commit"], fetch=never) == 0
    assert _results(db)[("polymarket", "0xvoid")] == "void"
    assert _results(db)[("polymarket", "0xopen")] == ""


def test_a_file_that_is_not_a_change_list_is_refused(tmp_path):
    bad = tmp_path / "x.csv"
    bad.write_text("market_id,archived,venue\n0xaa,no,maybe\n")
    with pytest.raises(ValueError, match="not a change list"):
        rr.read_changes(str(bad))
