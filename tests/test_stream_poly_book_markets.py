"""`polymarket_book_markets`: Polymarket books held with no pair claimed.

The stream's Polymarket universe was "the top 50 by volume + verified pairs",
and no pair has ever been verified. A week before the 2026-12-09 Fed decision
the five Polymarket markets on it ranked 64-88 by volume -- outside the page --
while Kalshi's `KXFEDDECISION` books were streamed: one side of the event
captured, the other not, and a forward book cannot be collected afterwards.
The key names condition ids to hold books for; it asserts no pairing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from collector import streamd
from collector.venues import polymarket as poly
from hyxlab.streamstore import StreamStore

A, B, C = "0x" + "a" * 64, "0x" + "b" * 64, "0x" + "c" * 64


def _gamma(cid: str, yes: str, no: str, closed: bool = False) -> dict:
    return {"conditionId": cid, "clobTokenIds": json.dumps([yes, no]), "closed": closed}


def _daemon(tmp_path, monkeypatch, watchlist: dict, named: list[dict], top: list[dict]):
    asked: list[dict] = []

    def fake_named(session=None, **params):
        asked.append(params)
        return named

    monkeypatch.setattr(poly, "get_gamma_markets", fake_named)
    monkeypatch.setattr(poly, "iter_markets_by_volume", lambda *a, **k: top)
    return streamd.Daemon(StreamStore(tmp_path / "s.duckdb"), watchlist), asked


TOP = [_gamma("0x" + "1" * 64, "top-yes", "top-no")]


def test_a_book_markets_tokens_are_held_beside_the_top_page(tmp_path, monkeypatch) -> None:
    d, asked = _daemon(
        tmp_path, monkeypatch, {"polymarket_book_markets": [A]}, [_gamma(A, "a-yes", "a-no")], TOP
    )
    assert d._poly_token_set() == ["a-no", "a-yes", "top-no", "top-yes"]
    assert asked == [{"condition_ids": [A], "limit": 1}]


def test_no_book_markets_asks_gamma_nothing_extra(tmp_path, monkeypatch) -> None:
    d, asked = _daemon(tmp_path, monkeypatch, {}, [_gamma(A, "a-yes", "a-no")], TOP)
    assert d._poly_token_set() == ["top-no", "top-yes"]
    assert asked == []


def test_a_row_that_was_not_asked_for_is_not_subscribed(tmp_path, monkeypatch) -> None:
    """A filter the API ignores returns its default page; none of that page's
    markets is one the watchlist named."""
    d, _ = _daemon(
        tmp_path, monkeypatch, {"polymarket_book_markets": [A]}, [_gamma(B, "b-yes", "b-no")], TOP
    )
    assert d._poly_token_set() == ["top-no", "top-yes"]


def test_a_closed_market_is_dropped_and_named(tmp_path, monkeypatch, capsys) -> None:
    d, _ = _daemon(
        tmp_path,
        monkeypatch,
        {"polymarket_book_markets": [A, B]},
        [_gamma(A, "a-yes", "a-no"), _gamma(B, "b-yes", "b-no", closed=True)],
        TOP,
    )
    assert d._poly_token_set() == ["a-no", "a-yes", "top-no", "top-yes"]
    out = capsys.readouterr().out
    assert "1 of 2 watchlist book market(s) open and resolved to tokens" in out
    assert f"not open or not served: {B[:12]}" in out


def test_the_resolution_is_logged_when_it_changes_not_every_refresh(
    tmp_path, monkeypatch, capsys
) -> None:
    named = [_gamma(A, "a-yes", "a-no")]
    d, _ = _daemon(tmp_path, monkeypatch, {"polymarket_book_markets": [A]}, named, TOP)
    d._poly_token_set()
    d._poly_token_set()
    assert capsys.readouterr().out.count("watchlist book market(s)") == 1
    named[0]["closed"] = True
    d._poly_token_set()
    assert "0 of 1 watchlist book market(s)" in capsys.readouterr().out


@pytest.mark.parametrize("failing", ["named", "top"])
def test_one_failed_read_drops_both_so_the_caller_keeps_its_set(
    tmp_path, monkeypatch, failing
) -> None:
    """The caller resubscribes to any non-empty set that differs from the one
    it holds. A set built from the read that succeeded would silently drop
    the other read's books until the next refresh."""
    d, _ = _daemon(
        tmp_path, monkeypatch, {"polymarket_book_markets": [A]}, [_gamma(A, "a-yes", "a-no")], TOP
    )

    def boom(*a, **k):
        raise OSError("gamma unreachable")

    monkeypatch.setattr(
        poly, "get_gamma_markets" if failing == "named" else "iter_markets_by_volume", boom
    )
    assert d._poly_token_set() == []


def test_verified_pairs_survive_a_failed_refresh(tmp_path, monkeypatch) -> None:
    d, _ = _daemon(
        tmp_path,
        monkeypatch,
        {"polymarket_pairs": [["m", "p-yes", "p-no"]], "polymarket_book_markets": [A]},
        [],
        TOP,
    )
    monkeypatch.setattr(poly, "iter_markets_by_volume", lambda *a, **k: 1 / 0)
    assert d._poly_token_set() == ["p-no", "p-yes"]


def test_the_shipped_watchlist_names_condition_ids_and_claims_no_pair() -> None:
    """Books only. A pair enters `polymarket_pairs` / `cross_venue_pairs` when
    a human has verified both venues' resolution rules, and not before."""
    wl = json.loads(Path("hyxlab/watchlist.json").read_text())
    ids = wl["polymarket_book_markets"]
    assert ids and len(set(ids)) == len(ids)
    assert all(re.fullmatch(r"0x[0-9a-f]{64}", c) for c in ids)
    assert wl["polymarket_pairs"] == [] and wl["cross_venue_pairs"] == []
