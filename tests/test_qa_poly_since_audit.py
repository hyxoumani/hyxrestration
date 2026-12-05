"""QA reads the poly sweep's own audit of its since-walk (2026-12-05).

The sweep walks an open market's prints since its last fetch and, one day in
seven per market, fetches the full tail as well and counts the tail's prints
the walk did not return (`tail_since.audit_missed`, mistakes #278). That
count was on the done line and in nobody's check: the walk's one standing
witness, read only by a pass that happened to open the journal.
"""

import ast
import inspect
import json
from datetime import UTC, datetime

import pytest

from collector import poly_sweep as ps
from collector import qa

NOW = datetime(2026, 12, 5, 17, 10, tzinfo=UTC)
NAME = "polymarket since-walk audited clean"


@pytest.fixture(autouse=True)
def _clean_ledger():
    for lst in (qa._failures, qa._ran, qa._skipped):
        lst.clear()
    yield
    for lst in (qa._failures, qa._ran, qa._skipped):
        lst.clear()


def _block(**over) -> dict:
    """A clean run's block, built by the PRODUCER so a key the sweep renames
    is a key this check stops finding (#95)."""
    conds = [f"0x{i:05x}" for i in range(140)]
    plan = ps.TailPlan(conds, dict.fromkeys(conds, datetime(2026, 12, 4, 4, 15)), {}, set(), NOW)
    blk = plan.block()
    assert blk["markets"]["since"] > 100 and blk["markets"]["full_rotation"] > 5
    blk.update(batches=7, requests=9, prints=6100, audit_markets=blk["markets"]["full_rotation"])
    blk.update(audit_prints=420)
    blk.update(over)
    return blk


def _line(
    blk: dict | None, at: str = "2026-12-05T08:41:07+0000", prices: dict | None = None
) -> str:
    done = {"markets": 19300, "errors": 0, "segments": {}}
    if blk is not None:
        done["tail_since"] = blk
    if prices is not None:
        done["prices_batch"] = prices
    return f"{at} hyz python[4242]: [poly] done: {json.dumps(done)}"


def test_a_clean_audit_passes_and_says_what_it_audited(capsys):
    blk = _block()
    qa.qa_poly_since_audit(_line(blk), NOW)
    assert qa._failures == [] and qa._ran == [NAME]
    out = capsys.readouterr().out
    assert "12-05 08:41Z run" in out
    assert f"audit {blk['audit_markets']} market(s), 420 print(s), 0 missed" in out
    assert "7 batch(es) / 9 request(s), 6,100 print(s) fetched" in out


def test_a_print_the_walk_did_not_return_fails_and_names_the_switch(capsys):
    qa.qa_poly_since_audit(_line(_block(audit_missed=3)), NOW)
    assert qa._failures == [NAME]
    out = capsys.readouterr().out
    assert "3 of 420 print(s) inside the walked window" in out
    assert "SINCE_WALK = False" in out


def test_a_row_of_a_market_nobody_asked_for_fails(capsys):
    qa.qa_poly_since_audit(_line(_block(foreign_rows=2)), NOW)
    assert qa._failures == [NAME]
    assert "2 row(s) of a market the merged request did not name" in capsys.readouterr().out


def test_most_markets_falling_back_fails_as_a_cost_and_a_few_do_not(capsys):
    qa.qa_poly_since_audit(_line(_block(fallback_markets=40, fallback_stopped=2)), NOW)
    assert qa._failures == []
    qa.qa_poly_since_audit(_line(_block(fallback_markets=100, fallback_stopped=5)), NOW)
    assert qa._failures == [NAME]
    assert "100 of 140 walked market(s) fell back" in capsys.readouterr().out


def test_rotation_markets_with_none_audited_is_a_silent_witness_not_a_clean_one(capsys):
    qa.qa_poly_since_audit(_line(_block(audit_markets=0, audit_prints=0)), NOW)
    assert qa._failures == [NAME]
    assert "none audited: the witness is silent" in capsys.readouterr().out


def test_every_batch_falling_back_is_reported_once_as_the_fallback():
    """Nothing was walked, so nothing could be audited: one fault, not two."""
    blk = _block(audit_markets=0, audit_prints=0, fallback_markets=140, fallback_stopped=7)
    qa.qa_poly_since_audit(_line(blk), NOW)
    assert qa._failures == [NAME]


@pytest.mark.parametrize(
    "text, why",
    [
        (None, "journal is unreadable"),
        ("", "no done line carrying `tail_since`"),
        (_line(None), "no done line carrying `tail_since`"),  # a run on the old code
    ],
)
def test_no_block_to_read_is_unverified_never_green(monkeypatch, capsys, text, why):
    monkeypatch.setattr(qa, "_journal", lambda *a, **k: text)
    qa.qa_poly_since_audit(None, NOW)
    assert qa._failures == [] and qa._ran == []
    assert qa._skipped == ["poly-since-audit"]
    out = capsys.readouterr().out
    assert out.startswith(f"SKIP  {NAME}") and why in out


def test_the_journal_read_is_the_sweeps_unit_over_the_lookback(monkeypatch):
    asked = []
    monkeypatch.setattr(qa, "_journal", lambda *a: asked.append(a) or _line(_block()))
    qa.qa_poly_since_audit(None, NOW)
    ((unit, since, until),) = asked
    assert unit == "hyxlab-poly-sweep.service" and until == NOW
    assert (until - since).total_seconds() / 3600 == qa.POLY_SINCE_AUDIT_LOOKBACK_H


def test_the_newest_done_line_is_the_one_judged():
    text = "\n".join([_line(_block(audit_missed=9), "2026-12-04T09:00:00+0000"), _line(_block())])
    qa.qa_poly_since_audit(text, NOW)
    assert qa._failures == []


def test_the_sweeps_printed_done_line_is_one_this_check_can_read(monkeypatch, tmp_path, capsys):
    """The producer's real line through the consumer: `poly_sweep.main`'s
    own print, wrapped as journald wraps it."""
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps.poly, "iter_markets_by_volume", lambda *a, **k: [])

    class _Lock:
        def close(self):
            pass

    monkeypatch.setattr(ps, "instance_lock_or_reason", lambda name: (_Lock(), ""))
    monkeypatch.setattr("sys.argv", ["poly_sweep", "--db", str(tmp_path / "t.duckdb")])
    ps.main()
    done = next(ln for ln in capsys.readouterr().out.splitlines() if "[poly] done:" in ln)
    blocks = qa.poly_since_blocks(f"2026-12-05T08:41:07+0000 hyz python[1]: {done}")
    assert len(blocks) == 1 and set(blocks[0][1]) >= {"markets", "audit_missed", "foreign_rows"}


def test_the_daily_run_calls_the_audit_outside_every_archive_section():
    """Journal-only, so no archive lock may gate it: it is called from
    `main` itself, as a statement of its own."""
    tree = ast.parse(inspect.getsource(qa.main))
    calls = [
        n.value.func.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Expr)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Name)
    ]
    assert "qa_poly_since_audit" in calls


# --- the price plan's audit rides the same done line (PRICES_BATCH) -------------


def _prices(**over) -> dict:
    """A clean run's `prices_batch`, built by the PRODUCER (#95)."""
    markets = [(f"0x{i:05x}", (f"y{i}", f"n{i}")) for i in range(140)]
    # The last ten markets are first seen: one batch of twenty, five requests.
    wms = {t: datetime(2026, 12, 4, 9, 0) for _, pair in markets[:130] for t in pair}
    blk = ps.PricePlan(markets, wms, NOW).block()
    assert (blk["planned_tokens"], blk["first_tokens"]) == (280, 20)
    assert blk["audit_missed"] == 0 and blk["requests"] == 0
    blk.update(batches=14, requests=18, batched_tokens=280, points=5600)
    blk.update(audit_tokens=40, audit_points=800)
    blk.update(over)
    return blk


def test_a_line_with_no_price_block_is_judged_on_the_walk_alone(capsys):
    qa.qa_poly_since_audit(_line(_block()), NOW)
    out = capsys.readouterr().out
    assert out.startswith("PASS") and "prices:" not in out


def test_a_clean_price_audit_passes_and_says_what_it_audited(capsys):
    qa.qa_poly_since_audit(_line(_block(), prices=_prices()), NOW)
    out = capsys.readouterr().out
    assert out.startswith("PASS") and qa._failures == []
    assert (
        "prices: 280 of 280 planned token(s) (20 first seen) from 18 batch request(s),"
        " 0 asked singly"
    ) in out
    assert "audit 40 token(s), 800 point(s), 0 missed" in out


def test_a_price_block_from_before_the_request_count_reads_its_batches(capsys):
    """Until first-seen batches a batch was one request and the block had
    no `requests`; such a line must not print `from 0 batch request(s)`."""
    blk = _prices()
    del blk["requests"], blk["first_tokens"]
    qa.qa_poly_since_audit(_line(_block(), prices=blk), NOW)
    out = capsys.readouterr().out
    assert "planned token(s) (0 first seen) from 14 batch request(s)" in out


def test_a_price_point_the_batch_dropped_fails_and_names_the_switch(capsys):
    qa.qa_poly_since_audit(_line(_block(), prices=_prices(audit_missed=2)), NOW)
    out = capsys.readouterr().out
    assert out.startswith("FAIL") and qa._failures == [NAME]
    assert "2 of 800 price point(s)" in out and "PRICES_BATCH = False" in out


def test_most_planned_tokens_falling_back_is_a_cost_alarm_and_a_few_are_not(capsys):
    qa.qa_poly_since_audit(
        _line(_block(), prices=_prices(fallback_tokens=140, fallback_batches=7)), NOW
    )
    assert capsys.readouterr().out.startswith("PASS")
    qa.qa_poly_since_audit(
        _line(_block(), prices=_prices(fallback_tokens=141, fallback_batches=8)), NOW
    )
    out = capsys.readouterr().out
    assert out.startswith("FAIL") and "141 of 280 planned token(s) fell back" in out


def test_batched_tokens_with_none_audited_is_a_silent_witness_but_a_smoke_run_is_not(capsys):
    qa.qa_poly_since_audit(_line(_block(), prices=_prices(audit_tokens=0, audit_points=0)), NOW)
    out = capsys.readouterr().out
    assert out.startswith("FAIL") and "none audited" in out
    small = _prices(
        audit_tokens=0, audit_points=0, batched_tokens=qa.POLY_PRICE_AUDIT_MIN_TOKENS - 1
    )
    qa.qa_poly_since_audit(_line(_block(), prices=small), NOW)
    assert capsys.readouterr().out.startswith("PASS")


def test_the_price_block_read_is_the_newest_judged_lines_not_an_older_runs():
    old = _line(_block(), at="2026-12-04T09:32:43+0000", prices=_prices(audit_missed=5))
    new = _line(_block(), at="2026-12-05T08:46:27+0000")
    assert qa.poly_price_block(old + "\n" + new) is None
    assert qa.poly_price_block(new + "\n" + old)["audit_missed"] == 5
    # A done line with no `tail_since` is not the judged line and lends no block.
    assert qa.poly_price_block(_line(None, prices=_prices())) is None
