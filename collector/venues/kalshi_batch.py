"""Kalshi's batch candlesticks endpoint: one request, up to 100 markets.

`GET /markets/candlesticks?market_tickers=A,B,...&start_ts=&end_ts=&period_interval=`
answers `{"markets": [{"market_ticker": ..., "candlesticks": [...]}, ...]}`, each
list the same objects the per-market endpoint
(`/series/{s}/markets/{t}/candlesticks`) returns for the same three parameters.

Measured against the live API on 2026-12-04 (mistakes #277):

* a 12-market KXSOLE event and the per-market endpoint: 12 of 12 lists equal;
* the caps are stated by the venue's own 400s -- `requested 101 markets, max
  markets: 100`, and `requested candlesticks across all markets: 15000, max
  candlesticks: 10000` for 100 tickers over a 150 h window at 60 min (100 x
  99 h answered 200), so the candle cap is tickers x periods in the REQUESTED
  window, whatever the markets hold;
* the rate-limit charge is per REQUEST: `x-ratelimit-cost: 50` of an
  `x-ratelimit-limit: 600` bucket for 1, 10 and 100 tickers alike, and the
  per-market candlesticks and `/markets/trades` requests cost the same 50.
  `/markets` carries no such header.

So a ladder event of 300 strikes sharing one open and one close is 3 requests
instead of 300. The daily sweep spent 77,559 of its 83,385 candle requests on
35 such series that day (576 of 783 min of wall).

This lives beside `kalshi.py`, not in it: `collector.streamd` imports that
module, and a change to it restarts the stream daemon at the next promote.
"""

from __future__ import annotations

from typing import Any

import requests

from collector.venues import kalshi

#: The venue's own limits (see the module docstring for the 400s that state them).
MAX_TICKERS = 100
MAX_CANDLES = 10_000


def batch_capacity(start_ts: int, end_ts: int, period_interval: int = 60) -> int:
    """How many markets ONE request may carry over this window.

    The venue counts tickers x periods of the requested window against
    `MAX_CANDLES`. Its period count for 150 h at 60 min was 150; one more is
    charged here so a rounding rule not probed cannot turn a full batch into
    a 400. Under 2 means the window is too long to share a request at all
    (past 5,000 periods): that market goes to `kalshi.get_candlesticks`, which
    chunks it.
    """
    span = max(0, int(end_ts) - int(start_ts))
    period_s = period_interval * 60
    periods = -(-span // period_s) + 1
    return min(MAX_TICKERS, MAX_CANDLES // periods)


def get_candlesticks_batch(
    tickers: list[str],
    start_ts: int,
    end_ts: int,
    period_interval: int = 60,
    session: requests.Session | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Candles for several markets over ONE shared window, by ticker.

    Returns only the tickers the venue answered for, and only ones that were
    asked: a requested ticker missing from the result was NOT answered, which
    is different from answered-with-no-candles (`[]`), and the caller must
    fetch it singly rather than read the absence as an empty market.

    Raises `ValueError` for a request the venue would refuse (too many
    tickers, or too many periods for that many) -- those are the caller's
    arithmetic, not the venue's weather. 429s and transport errors go through
    `kalshi._get_with_429_retry` exactly as the per-market request does.
    """
    if not tickers:
        return {}
    cap = batch_capacity(start_ts, end_ts, period_interval)
    if len(tickers) > cap:
        raise ValueError(
            f"batch of {len(tickers)} markets over {end_ts - start_ts}s exceeds the"
            f" venue's capacity of {cap} for that window"
        )
    sess = session or requests.Session()
    resp = kalshi._get_with_429_retry(
        sess,
        f"{kalshi.BASE}/markets/candlesticks",
        {
            "market_tickers": ",".join(tickers),
            "start_ts": start_ts,
            "end_ts": end_ts,
            "period_interval": period_interval,
        },
        transport_budget=kalshi._TransportBudget(),
    )
    asked = set(tickers)
    out: dict[str, list[dict[str, Any]]] = {}
    for m in resp.json().get("markets") or []:
        t = m.get("market_ticker")
        if t in asked:
            out[t] = list(m.get("candlesticks") or [])
    return out
