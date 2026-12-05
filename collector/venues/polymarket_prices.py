"""Polymarket CLOB: the price history of up to 20 tokens in one request.

Its own module, not `collector.venues.polymarket`, for `polymarket_tail`'s
reason: the stream daemon imports that one, and a change there restarts the
stream at the next promote for code the daemon never calls.

NOT YET CALLED (2026-12-05): the poly sweep still asks `/prices-history` once
per token, two requests and half a second of pause a market -- 13,942 of them
for the 6,971 markets the 12-05 run fetched, and most of an open segment the
since-walk left at 125.8 min. The plan that batches them is the next change;
this is the venue's contract as probed, with tests.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import requests

from collector.venues import polymarket as poly

BATCH_PATH = "/batch-prices-history"
#: Tokens one request may name: the 21st is a 400 `'markets' exceeds maximum
#: of 20` (probed 2026-12-05 at 21, 50, 100, 200 and 400). A repeated id is
#: answered once.
BATCH_TOKENS = 20
#: Seconds one request may span. 14 d and 15 d answered; 20 d and up are a 400
#: `'startTs' and 'endTs' interval is too long` -- tighter than the single
#: endpoint, which refuses past ~30 d. 14 d is `prices_history_range`'s chunk.
BATCH_MAX_SPAN_S = 14 * 86400


def prices_batch(
    token_ids: list[str],
    start_ts: int,
    end_ts: int | None = None,
    fidelity_min: int = 60,
    session: requests.Session | None = None,
) -> dict[str, list[dict[str, Any]]] | None:
    """token -> `[{'t': epoch_s, 'p': price}]` for every token asked, from
    ONE request; `None` when the venue did not answer with a history map.

    Probed 2026-12-05 (three probes, ~75 paced requests): the body is
    `{"markets": [...], "start_ts", "end_ts", "fidelity"}` (snake_case; the
    single endpoint's camelCase names are a 400 here) and the answer
    `{"history": {token: [...]}}`. For 20 of 20 tokens checked -- six at the
    top of the volume ranking and eight near rank 1,900 over 2 days, four
    over 14 days, two more in the first probe -- the list is the single
    endpoint's, point for point. A token the venue does not know is ABSENT
    from the map, not an empty list, so an absent token is returned as `[]`
    and is not an error. No rate-limit header comes back.

    A refusal (any status but 200, or a body with no history map) returns
    `None` with a line: the caller asks each token singly, which keeps
    `prices_history`'s 5xx ladder and its counters. More than `BATCH_TOKENS`
    distinct tokens or a span past `BATCH_MAX_SPAN_S` is the caller's error
    and raises before any request -- the venue would refuse all of it."""
    distinct = list(dict.fromkeys(token_ids))
    if len(distinct) > BATCH_TOKENS:
        raise ValueError(f"{len(distinct)} tokens in one batch; the venue takes {BATCH_TOKENS}")
    end_ts = end_ts or int(datetime.now(UTC).timestamp())
    if end_ts - start_ts > BATCH_MAX_SPAN_S:
        raise ValueError(
            f"a {(end_ts - start_ts) / 86400:.1f} d span in one batch;"
            f" the venue takes {BATCH_MAX_SPAN_S // 86400}"
        )
    sess = session or requests.Session()
    body = {"markets": distinct, "start_ts": start_ts, "end_ts": end_ts, "fidelity": fidelity_min}
    resp = sess.post(f"{poly.CLOB}{BATCH_PATH}", json=body, timeout=60)
    history = None
    if resp.status_code == 200:
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        history = parsed.get("history") if isinstance(parsed, dict) else None
    if not isinstance(history, dict):
        print(
            f"[poly] prices_batch {distinct[0][:10]}+{len(distinct) - 1} refused"
            f" (status {resp.status_code}); falling back to single requests",
            flush=True,
        )
        return None
    return {t: list(history.get(t) or []) for t in distinct}
