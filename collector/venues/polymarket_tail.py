"""Polymarket Data API: the prints of up to 20 markets SINCE a cutoff, as one
merged feed -- the poly sweep's walk for an open market it already holds.

Its own module, not `collector.venues.polymarket`: the stream daemon imports
that one (the top-volume refresh), so a change there restarts the stream at
the next promote for code the daemon never calls (mistakes #197's cost, by
import instead of by whitespace). Only `collector.poly_sweep` imports this.
"""

from __future__ import annotations

from typing import Any

import requests

from collector.venues import polymarket as poly

#: Rows per page: the contract's maximum (`limit` `max 1000`; the cursor
#: carries the size, so every page is this). Measured 2026-12-04 on 150 open
#: markets, each single tail fetched at 500 and at 1000: 303 requests against
#: 203, the same prints on 134 of the 134 markets under the 3,000 cap.
#: `polymarket.TAIL_PAGE` is still v1's 500 -- "so a tail costs the same
#: request count the sweep's 420-463 min band was measured on", a budget
#: preserving the cost it was fitted to; it moves with the next promote that
#: restarts the stream for a reason of its own.
SINCE_PAGE = 1000
#: Distinct ids one `condition=` may carry (the 21st is a 400 naming the
#: limit, probed 2026-12-05).
SINCE_BATCH = 20


def trades_since(
    condition_ids: list[str],
    cutoff_ts: int,
    session: requests.Session | None = None,
    max_pages: int = 30,
) -> tuple[list[dict[str, Any]], str, int]:
    """Every print of up to `SINCE_BATCH` markets newer than `cutoff_ts`
    (epoch seconds), as ONE merged newest-first feed: `(rows, how, requests)`.

    The venue serves no `since` for a market's tape (`start`/`end` are
    `honored on the user shape only`), so the stop is the client's: pages are
    walked until one holds a print older than the cutoff. `condition=` with
    several ids is one keyset feed on `(block_timestamp, sequence_id)` --
    probed 2026-12-05 on three batches of 20 (top, mid and low volume rank):
    timestamps non-increasing across pages, no row of another market, every
    page the full `limit`, and over a 48 h window the same prints as the 20
    single tails (3,982 against 3,983; the one extra landed between the two
    fetches).

    `how` says why the walk ended, and only the first two are a complete
    answer: `cutoff` (a page reached past it), `end` (the tape of all the
    markets ended first), `stopped` (a body that is not a page -- the
    429/408/500 class `trades_tail` records per market), `deep` (`max_pages`
    walked without reaching the cutoff). On the last two the rows are a
    PARTIAL window for an unknown subset of the markets; the caller falls
    back to each market's own tail, which keeps the stop ledger per market.
    The rows may run past the cutoff by the rest of the last page."""
    sess = session or requests.Session()
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    for n in range(1, max_pages + 1):
        params: dict[str, Any] = {"condition": ",".join(condition_ids), "limit": SINCE_PAGE}
        if cursor:
            params["cursor"] = cursor
        resp = sess.get(f"{poly.DATA_API}{poly.TAIL_PATH}", params=params, timeout=30)
        body = resp.json()
        page = body.get("data", False) if isinstance(body, dict) else False
        if page is False or not (page is None or isinstance(page, list)):
            print(
                f"[poly] trades_since {condition_ids[0][:16]}+{len(condition_ids) - 1} stopped"
                f" at {len(out)} prints (non-list body, status"
                f" {getattr(resp, 'status_code', '?')}); falling back to single tails",
                flush=True,
            )
            return out, "stopped", n
        if not page:
            return out, "end", n
        out.extend(page)
        if min(int(t["timestamp"]) for t in page) < cutoff_ts:
            return out, "cutoff", n
        pagination = body.get("pagination") or {}
        cursor = pagination.get("next_cursor")
        if not pagination.get("has_more") or not cursor:
            return out, "end", n
    return out, "deep", max_pages
