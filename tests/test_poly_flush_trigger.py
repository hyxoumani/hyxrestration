"""When the poly sweep's batch becomes a writer burst.

The trades dedup costs a scan of every Polymarket print per FLUSH, whatever
the batch holds. Until 2026-12-05 the trigger counted enumerated markets, so
the closed segment -- nine fetched markets in a hundred -- paid a scan per
nine markets, and a since-walked open batch one per ~17k prints.
"""

import pytest

from collector import poly_sweep as ps


def _batch(infos=0, prices=0, trades=0):
    return {"infos": [0] * infos, "prices": [0] * prices, "trades": [0] * trades}


@pytest.mark.parametrize(
    ("batch", "want"),
    [
        (_batch(infos=ps.FLUSH_MARKETS - 1, trades=ps.FLUSH_ROWS - 1), False),
        (_batch(infos=1, trades=ps.FLUSH_ROWS), True),
        (_batch(infos=1, prices=ps.FLUSH_ROWS), True),
        (
            _batch(infos=1, prices=ps.FLUSH_ROWS // 2, trades=ps.FLUSH_ROWS - ps.FLUSH_ROWS // 2),
            True,
        ),
        (_batch(infos=ps.FLUSH_MARKETS), True),
        (_batch(), False),
    ],
)
def test_a_batch_is_due_at_its_rows_or_at_its_enumerated_markets(batch, want):
    assert ps.flush_due(batch) is want


def test_the_row_bound_is_the_batch_the_hundred_market_trigger_was_priced_at():
    """74k prints a batch plus its prices, when every market brought a full
    tail: what a failed flush carried, and still does."""
    assert 75_000 <= ps.FLUSH_ROWS <= 164_000
    assert ps.FLUSH_MARKETS == 1000


def _sweep(monkeypatch, tmp_path, n_open, n_closed, resolved, tail_rows):
    """Run `sweep` over fake markets with `_flush` replaced by a recorder
    that clears the batch as the real one does: `(infos, rows)` per burst."""
    bursts: list[tuple[int, int]] = []
    opened = [{"conditionId": f"0xo{i:05d}"} for i in range(n_open)]
    closed = [{"conditionId": f"0xc{i:05d}", "closed": True} for i in range(n_closed)]

    def flush(db, batch):
        bursts.append((len(batch["infos"]), len(batch["prices"]) + len(batch["trades"])))
        for k in ("infos", "stats", "prices", "trades", "tail_stops", "swept"):
            batch[k] = []

    class _Store:
        def poly_price_watermarks(self):
            return {}

        def poly_resolved_complete(self):
            return {m["conditionId"] for m in closed[:resolved]}

        def close(self):
            pass

    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        ps.poly,
        "iter_markets_by_volume",
        lambda *a, **k: list(closed) if k.get("closed") else list(opened),
    )
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: ("yes-token", "no-token"))
    monkeypatch.setattr(ps.poly, "gamma_market_info", lambda m: (m["conditionId"],))
    monkeypatch.setattr(ps.poly, "prices_history_range", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "price_rows", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: [cond] * tail_rows)
    monkeypatch.setattr(ps.poly, "poly_trade_row", lambda t: ("polymarket", t, "id", None))
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(ps, "_flush", flush)
    monkeypatch.setattr(ps, "_open", lambda db: _Store())
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    totals = ps.sweep("unused.duckdb", min_volume=0.0)
    return bursts, totals


def test_fetched_markets_flush_at_the_row_bound_not_every_hundred(monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "FLUSH_ROWS", 1000)
    monkeypatch.setattr(ps, "FLUSH_MARKETS", 10_000)
    bursts, totals = _sweep(monkeypatch, tmp_path, n_open=450, n_closed=0, resolved=0, tail_rows=5)
    # 450 markets x 5 rows: a burst each time 200 markets have staged 1,000
    # rows, then the loop's last market, then the closing flush of nothing.
    assert bursts == [(200, 1000), (200, 1000), (50, 250), (0, 0)]
    assert totals["markets"] == 450 and totals["segments"]["open"]["trades"] == 2250


def test_skipped_markets_do_not_buy_a_burst_until_the_enumerated_bound(monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "FLUSH_ROWS", 1000)
    monkeypatch.setattr(ps, "FLUSH_MARKETS", 300)
    bursts, totals = _sweep(
        monkeypatch, tmp_path, n_open=0, n_closed=700, resolved=700, tail_rows=10
    )
    assert bursts == [(300, 0), (300, 0), (100, 0), (0, 0)]
    assert totals["skipped_resolved"] == 700


def test_a_closed_segment_of_mostly_skips_flushes_by_what_it_fetched(monkeypatch, tmp_path):
    """The 12-05 shape: 138 bursts for 1,284 fetched markets among 13,770."""
    monkeypatch.setattr(ps, "FLUSH_ROWS", 1000)
    monkeypatch.setattr(ps, "FLUSH_MARKETS", 10_000)
    # 1,000 closed markets, the first 900 resolved skips, the last 100 fetched.
    bursts, totals = _sweep(
        monkeypatch, tmp_path, n_open=0, n_closed=1000, resolved=900, tail_rows=10
    )
    assert bursts == [(1000, 1000), (0, 0)]
    assert totals["segments"]["closed_fetched"]["markets"] == 100
