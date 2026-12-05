# Venues: Kalshi & Polymarket

Two separate markets by design (user-confirmed principle). Cross-venue
strategies are explicit consumers of both, never a blurring.

## Book structure (load-bearing difference)

- **Kalshi = one mirrored book per market.** Buying NO *is* selling YES:
  `no_ask ≡ 1 − yes_bid` (verified: 0 violations across all live data).
  Consequence: YES+NO<$1 intramarket arb is **impossible by venue design**.
- **Polymarket = independent YES/NO token books** (separate CLOB token
  ids). Intramarket rebalance arb is possible there only.

## Data availability

| Data | Kalshi | Polymarket |
|---|---|---|
| Quote history | hourly candles w/ bid+ask OHLC, **~60–90d retention then purged** | none (last-price series only) |
| Trade tape | REST endpoint, same retention | data API + **permanent on-chain (Polygon)** |
| Book depth/deltas | live WS only, never historical | live WS only, never historical |
| Order-level flow | never exposed | never exposed |

**Self-archiving is the moat**: old Kalshi events survive as empty shells;
markets/candles are unrecoverable. Streams are unrecoverable everywhere.

## APIs & limits (verified 2026-07-06/07)

- Kalshi REST `api.elections.kalshi.com/trade-api/v2`: public reads, no
  auth. `/series` returns all ~11,170 series in ONE response (category,
  fee_type, fee_multiplier). Candlesticks endpoint 429s hard: ~2 rps safe
  with Retry-After backoff (documented 30 rps does not hold).
- **Kalshi has a BATCH candlesticks endpoint, and it is charged per
  request, not per market (measured 2026-12-04, mistakes #277).**
  `GET /markets/candlesticks?market_tickers=A,B,...&start_ts=&end_ts=&period_interval=`
  answers `{"markets": [{"market_ticker", "candlesticks": [...]}]}` with the
  same candle objects as `/series/{s}/markets/{t}/candlesticks`. Caps, from
  the venue's own 400s: `requested 101 markets, max markets: 100`, and
  `requested candlesticks across all markets: 15000, max candlesticks:
  10000` -- tickers x periods of the REQUESTED window (100 x 150 h refused,
  100 x 99 h answered), whatever the markets hold. `collector/venues/
  kalshi_batch.py` is the client; the daily sweep uses it for markets that
  share one open and one close (data-pipeline.md).
- **Successful responses now carry the rate-limit bucket (same day):**
  `x-ratelimit-limit: 600`, `x-ratelimit-cost: 50`, `x-ratelimit-remaining`,
  `x-ratelimit-reset: 0.25` on the per-market candlesticks request, on
  `/markets/trades` (`limit=1` and `limit=1000` alike) and on the batch
  request for 1, 10 and 100 tickers alike; `/markets` carries none of them.
  **The bucket, measured 20:56Z (six back-to-back requests 39 ms apart,
  then idle reads):** `remaining` 550, 507, 465, 423, 380, 347 -- each
  request takes 50 and ~7.5 come back per 39 ms -- then 356 after 0.25 s
  idle, 423 after 0.5 s, 550 after 1 s; `reset` is `(600 - remaining) /
  200` on every line. So: **600 deep, refilled at 200 a second = 4
  candle/tape requests a second sustained, 12 in a burst.** The old
  per-market sweep (~2.3 requests/s) was 58% of the refill by itself.
  **And it is ONE bucket for every unauthenticated process on this box:**
  a read every 2 s for 50 s from a fresh session saw `remaining` 550 on a
  quiet second and 540, 545, 522, 483, 481 on others -- other processes'
  draws, the three lowest at 20:56:57-20:57:03Z, the `*:2/5` breadth tick.
  (540 is NOT a 10-cost request, as this page said for half an hour: a
  deficit decays at 200 a second, so it is someone's 50 taken ~0.2 s
  earlier.) That is #146's "one host bucket closing" seen from the inside,
  and it makes `x-ratelimit-remaining` on any costed response a reading
  of the HOST's bucket, not of the caller's own use. The Kalshi sweep
  records it since 12-04 (`sweep.BucketGauge`, a response hook on the
  run's session: `bucket` on the done line, `bucket min N mean N of 600
  over N (N under 100, N refused)` on each progress line); the 5-minute
  collector does not yet -- its hook belongs in `kalshi.py`, which the
  stream daemon imports. The 429s themselves still carry no header
  (`data/rate_limit_headers.jsonl` rule unchanged).
- **`/markets` draws the SAME bucket and does not say so (probed
  21:10-21:14Z 12-04).** Method: a costed request (`/markets/trades`,
  50) before and after the request under test, from a full bucket; the
  second reading's shortfall against the 200/s refill is what the middle
  request took (a 60-80 ms sleep in its place reads 0-1, 13 of 16; the
  other three 10-11, another tenant's draw mostly refilled). Ten DISTINCT
  `/markets?series_ticker=X&status=settled` queries: 50, 90, 71, 70, 81,
  70, 1, 70, 61, 60. One such query REPEATED eight times: 51, then 10,
  10, 11, 0, 11, 11, 10. Distinct `status=open` queries: 50-61 on 3 of
  10 and 0-11 on the rest; one repeated: 50, then ~1. So a listing the
  venue has not just served costs about what a candlesticks request
  does, a repeat costs ~10 or nothing (a cache, presumably -- and other
  clients asking the same open listings would explain the cheap distinct
  ones; not tested), and none of it appears in a header. `/events` says
  50 and takes 50-100. `/series/{s}` and `/exchange/status`: no header,
  no draw. `/markets/{t}/orderbook` says `cost: 10` of a `limit: 600` and
  took nothing measurable from this bucket in 4 reps (0, 1, 20, 0).
  **This is why the collector is refused under the sweep (#125, #146):**
  on 12-04 the sweep spent 11Z, 15Z and 16Z inside one ladder series --
  no `/markets` request of its own, 27-36 candlestick 429s an hour --
  and the collector took 19, 18 and 20 x 429 in those hours, every one
  on `/markets`; 2 an hour at 04Z and 05Z with the sweep idle, 5 at 19Z
  (the sweep ended 19:13Z), 7 at 20Z under the rehearsal's per-market
  arm. One bucket of 200 a second, the sweep's candles at ~115 and the
  collector's cycle at 0.35 s a request (~143 when every listing is a
  fresh one): 258 against 200 drains 600 in about ten seconds of overlap.
- **Two retry budgets, and they are not the same failure.** A 429 is a
  RESPONSE (`kalshi._get_with_429_retry`, status-code branch, Retry-After
  honoured, 4 tries). A `ReadTimeout`/`ConnectionError` raises before any
  response exists, so that branch cannot see one — it gets its own budget
  (`_TransportBudget`, 2 retries, 2s/4s backoff), spent PER WALK so a
  multi-page enumeration cannot multiply the worst case by its page count.
  Measured 2026-09-08: two `ReadTimeout`s killed two whole `breadth` cycles,
  each discarding 8 pages that had already succeeded, each recovering
  unaided on the next 5-minute firing (~5.7s/page typical vs a 30s timeout —
  a blip, not a budget that is too small). Retries are counted and surfaced
  as `http_retries` on the cycle summary, because a retried timeout no
  longer fails the unit and would otherwise be invisible to the health
  digest's failure history. Only transport errors are retried: `HTTPError`
  and `TooManyRedirects` are answers, not lost packets.
- Kalshi WS `.../trade-api/ws/v2`: **auth required** — RSA-PSS(SHA256)
  over `ts_ms + "GET" + path`, headers KALSHI-ACCESS-{KEY,TIMESTAMP,
  SIGNATURE}. Creds: `.env` + `.secrets/kalshi.pem`. `trade` channel =
  exchange-wide firehose (~105 ev/s); book/ticker channels need
  market_tickers. **`seq` is CONNECTION-scoped and restarts at 1 on
  every reconnect, and `sid` does NOT distinguish connections** — the
  server hands `sid=1` to the first subscription of each new connection,
  so the archive holds many disjoint seq runs under one sid (measured
  2026-07-29: 8 reconnects in a 26h window, all sid=1). Any query that
  groups book events by `sid` alone is counting across reconnects; the
  in-flight `SeqTracker` is safe because the daemon builds a fresh one
  per connection, but archive-side continuity must segment on a
  backwards `seq` first (`collector/qa.py`). Likewise `seq` is unusable
  as a replay ordering key — key on `recv_ts`.
- Polymarket WS `ws-subscriptions-clob.polymarket.com/ws/market`: no
  auth; send `{"type":"market","assets_ids":[...]}`; initial `book` per
  token then `price_change` deltas; ~5 connections/IP.
- Polymarket Gamma/CLOB REST: public; Gamma has market-level `volume`.
  **Gamma `/markets` rejects offset > 2000** (appeared 2026-07-08,
  hours after that day's sweep enumerated 4,200 markets — would have
  silently halved the next sweep). Deep listing goes through
  `/markets/keyset`: chain `after_cursor` ← response `next_cursor`,
  same order/filter params plus server-side `volume_num_min`
  (`iter_markets_by_volume` does this; params from
  gamma-api.polymarket.com/openapi.json).
- Polymarket Data API `/v2/trades` (contract `/v2/openapi.json`, probed
  2026-12-05): `condition=` takes up to 20 comma-separated ids (the 21st
  is a 400) and serves ONE merged newest-first keyset feed on
  `(block_timestamp, sequence_id)`; `limit` max 1000 and the cursor
  carries it; `start`/`end` are honoured on the `user` shape only, so a
  market's tape has no server-side `since`; `taker_only` defaults true
  (the default and `true` return the same rows). A print reaches the feed
  late by under the sweep's ~4 min enumeration: 0 of 98,542 prints one
  run added were older than the previous run's start (two backup slots).
  The poly sweep's since-walk stands on these
  ([data-pipeline](data-pipeline.md)).
- Polymarket CLOB `POST /batch-prices-history` (probed 2026-12-05, 57
  paced requests): body `{"markets": [token, ...], "start_ts", "end_ts",
  "fidelity"}` -- snake_case; the single endpoint's `startTs`/`endTs` are
  a 400 here -- answer `{"history": {token: [{t, p}, ...]}}`. At most 20
  tokens (`'markets' exceeds maximum of 20`); spans to 15 d answer, 20 d
  is `interval is too long` (the single endpoint takes ~30 d). An unknown
  token is ABSENT from the map; a repeated id is answered once; no
  rate-limit header. Point for point the single endpoint's list on 23 of
  23 tokens checked. `GET /prices-history` with a comma list answers 200
  and an EMPTY history -- never batch that way. A token's sample times
  do not depend on the request's start (4 of 4: points asked from 2.7 h
  earlier, cut at the later start, are the later start's points). Client:
  `collector/venues/polymarket_prices.py` (`prices_batch`); the sweep calls
  it under `poly_sweep.PRICES_BATCH` (off on 12-05). Five consecutive
  14-day batch requests return a token's 62 days as the single chunked
  path does: 123 of 123 tokens (3 probed, 120 through the plan's
  rehearsal, 66,301 points).
- **Kalshi `/markets` lists by SETTLEMENT time across all series**
  (probed 2026-12-05, 7 + 135 + 149 requests): `status=settled` with
  `min_settled_ts` / `max_settled_ts` (epoch s, inclusive) and no
  `series_ticker` answers 1,000 rows a page under a cursor in 0.05-0.15 s;
  every row's `settlement_ts` was inside the 10 minutes asked (2,500 rows),
  so the parameter is applied, not ignored. `min_close_ts` / `max_close_ts`
  work the same way with no series (one hour: 3,124 rows, 4 requests, a
  superset of the 2,512 the per-series sweep archived for it). Rows carry
  no `series_ticker`; the series is the ticker up to its first hyphen
  (2,558 of 2,558 against the archive). No rate-limit header; two 429s in
  135 requests at one a second. ~3,100-4,500 markets settle an hour with
  `mve_filter=exclude`, most 2-4 min after close (p50 164 s, p99 243 s in
  one window) -- and some 9 h to 3.5 d after (mistakes #282).
- **Kalshi's purge clock is not the CLOSE time for a market that settles
  late** (probed 2026-12-05 20:36Z, 2 requests). 1,414 markets that closed
  08-03 .. 09-25 (`KXPLATINUMH`, `KXPALLADIUMH`, `KXGOLD15M`,
  `KXSILVER15M`, `KXCOPPER15M`) settled in one batch on 12-03
  21:27-23:13Z, 70-124 days after their close. On 12-05 the per-series
  listing by close time (`series_ticker=KXPLATINUMH`, `status=settled`,
  `min_close_ts`/`max_close_ts` around 08-03 22:00Z) returned all 40
  markets of that close time with `result`, and the candlesticks endpoint
  a quote candle (bid 0.20 / ask 1.00) for the first asked; the batch
  candlesticks request served the same range (40 markets, one request, 2
  of 40 ever quoted). So `sweep.PURGE_HORIZON_DAYS` (60, from close) is a
  cost bound on a dormant series' resume, not evidence that a given old
  market is gone: the late-settler repair asks unclamped
  (`sweep_series(purge_clamp=False)`). The clock that does apply is
  SETTLEMENT (probed 12-05 21:44Z, 11 listings of one hour each by
  `min_settled_ts`, plus one candle request): rows for hours 61, 62, 63,
  64 and 66 days back (the last settled 09-30 22:44Z), none for 68, 71,
  75, 90, 120 or 180 -- so the settled listing ends between 66 and 68
  days after settlement, and a market settled 61 days ago still served
  18 hourly candles. A never-listed market is repairable for about 66
  days from the day it SETTLED, whatever its close.
- **Gamma 500s on the LAST page of a long keyset chain** instead of
  returning `next_cursor: null`. Triggered by the walk's own volume
  FLOOR, not by the clock and not by the page index — banded probes
  failed at pages 70 / 65 / 38, each a row-group short of its own
  bottom, while shallow bands terminated clean. Because `min_volume`
  is the same every night, the failure looks like a nightly fault
  window and is not one (mistakes #23). Fix (db1e214, live since
  2026-08-23): `volume_num_max` is honoured, so a failed page drops
  the cursor and re-opens a fresh chain ceilinged at the last row
  collected; restarts must strictly LOWER the ceiling so the walk
  cannot spin, boundary rows dedupe by id, and a walk with nothing
  collected below which to restart still reports `INCOMPLETE`.
  Confirmed on the first production walk: page 116 failed at 11,600
  markets for the fifth consecutive night, then
  `chain restart 1 below volume 10058.2` and the walk COMPLETED at
  17,004 — no `INCOMPLETE`, and the enumeration phase dropped from
  22m31s to **5m15s** because the ladder is 4 attempts (~65s), not 7
  (~18 min). The old ladder was sized for the window that does not
  exist; the tail fault is persistent, so waiting longer buys nothing.
  Prior nightly totals (16,859–16,952) were a FLOOR, not a count.

## Fees (verified against schedules + /series metadata)

Both parabolic: `factor × count × P × (1−P)`, peak at 50¢.
- Kalshi taker 0.07 (ceil-to-cent on total). Makers **FREE** on
  `quadratic` series (11,040/11,170); ¼-taker on
  `quadratic_with_maker_fees` (130). Resolve via `fees.kalshi_model()`.
- Polymarket US: taker 0.05, maker REBATE −0.0125.
  **Stale as a single rate (re-read 2026-12-02).** The venue's fee page
  (docs.polymarket.com/trading/fees) is now a table by CATEGORY, same
  formula, takers only: 0.05 for sports, finance, tech, elections,
  combos and "other"; **0.01 for economics**, non-election politics,
  culture, weather, mentions and non-BTC-5/15-min crypto; 0 for
  geopolitics. The per-market truth is on Gamma: `feeType` and
  `feeSchedule {rate, exponent, takerOnly, rebateRate}` -- the ten
  Fed-decision markets read `economics_fees`, rate 0.01, exponent 1,
  takerOnly, rebateRate 0.25 (a share of fees paid out by a maker
  programme, not a per-fill credit). `fees.FEE_MODELS["polymarket"]` is
  still the 0.05 / −0.0125 pair: 5x too high for an economics market and
  a rebate the venue does not pay per fill. No simulator path charges a
  Polymarket fill today (book replay is Kalshi-only), so nothing
  archived is wrong; a reader that prices a Polymarket leg takes the
  market's own schedule (`simulator.run_xvenue_fed.P_FEE` does) and the
  model wants a per-market rate before the first Polymarket fill.
- Fee wall: taker-taker cross-venue near 50¢ ≈ 3¢/share at the 0.05
  rate — **≈ 2¢ for an economics market (0.07 + 0.01), ≈ 0.4¢ at a 5¢
  tail**. Still the Kalshi leg's wall; no longer "kills it" by itself.

## Other data sources

- **IEM** (mesonet.agron.iastate.edu): archived NWS climate reports
  (settlement truth) + MOS forecasts as-issued, decades deep.
- **ALFRED**: point-in-time econ vintages, keyless via
  `alfredgraph.csv?id=X&vintage_date=Y` (`vd=` is silently ignored!).
- **GDELT**: 1 req/5s hard limit, throttles via **empty {} with HTTP
  200**; bulk 15-min GKG files are the high-volume path (filter-and-
  discard, ~480MB/day raw).
- **Alpaca news**: Benzinga wire back to 2016, creds in `.env`.

## Related
- [data-pipeline](data-pipeline.md) — how these get archived
- [simulation-honesty](simulation-honesty.md) — mirror theorem as a gate
