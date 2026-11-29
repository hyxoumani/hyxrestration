# Pre-registration: Tier-1 weather backtest on the live gridpoint forecast (WeatherNWS v2)

**Registered 2026-11-27, BEFORE any backtest on this sample was run and
before the runner that can run it exists** (the v1 runner cannot select
a forecast source or a target-date window). Thresholds and
configuration are fixed here first; the results section is appended
after, unmodified. Repo at registration: `734260c`.

This is a new registration, not a rescue of v1 (FAIL, 2026-07-06,
`prereg_weather_backtest.md`): v1's verdict stands and its sample
(2026-04-30..07-05) is not re-read. One thing differs from v1 -- the
forecast the model is centred on -- and no parameter does.

## Disclosure: prior data contact

- `research/weather_forecast_error_probe.md` (2026-11-27) read the
  forecasts and the observed highs for this exact window: gridpoint
  error sd 2.39 F / bias -0.09 pooled at D-1 12Z, per-station tables,
  and the finding that a walk-forward per-city (bias, sigma) did not
  calibrate better than the fixed (0, 2.7). That finding is why the
  parameters below are v1's and not per-city fits. **No market price,
  candle value, fill or PnL for this window has been read.** Candle
  ROWS were counted for coverage (below), values unread.
- v1's result is known: gross about break-even on MEX MOS, fees decided
  the sign. The expectation going in is FAIL -- the NWS point forecast
  is public and the market has had it all along. The test is run to
  close strategy-queue item 3 on evidence rather than leave it open.
- This is trial 2 of the WeatherNWS family (for DSR deflation).

## Hypothesis

A gaussian around the latest archived NWS gridpoint forecast high,
traded against Kalshi daily-high brackets before the target day begins
and only when the fee-adjusted model edge exceeds 5 cents, earns
positive settled PnL at Tier-1 fidelity over 2026-07-08..11-25.

## Fixed configuration (binding)

- Strategy: `WeatherNWS(sigma=2.7, bias=0.0, min_edge=0.05, max_qty=20,
  trade_same_day=False)` -- `strategies/weather.py` unchanged from
  `734260c`. Identical to v1.
- Markets: every `KXHIGH{NY,CHI,MIA,AUS,DEN}` market with
  `target_date` in 2026-07-08..2026-11-25 inclusive and a result of
  yes/no. Counted at registration on the 11-27 03:30Z backup slot:
  4,230 settled markets over 141 days x 5 series, 4,164 of them with
  hourly candles (period 3600 s; 159,955 rows). The 66 markets with no
  candles cannot fill and are reported as a count, not repaired.
- Fills: candle-close snapshots (`candles_as_snapshots`), taker at the
  candle's yes-ask / no-ask close, Kalshi fee model, held to
  settlement, one entry per market, simulator defaults as of `734260c`
  (including whatever crossed-candle handling the default has).
- Forecasts: ONLY rows of `nws_forecasts` with `fetched_at >=
  2026-07-06 19:36:00` (the live gridpoint pull). The backfilled MEX
  MOS rows are excluded by that bound. Served strictly as-of the
  snapshot timestamp, as the simulator already does.
- Data source: a backup slot of `hyxlab.duckdb` taken after
  2026-11-27 09:04Z (the first to hold the observed highs through
  11-25), named in the results.
- The runner change this needs (a forecast-source bound and a
  target-date window on `simulator.run_backtest`) is plumbing only. It
  ships with tests before the run, and the run's command line is
  recorded in the results.

## Validity gate (before reading PnL)

v1's Addendum-1 form, unchanged: per station, the runner's day-ahead
forecast MAE in [1.0, 5.0] F AND exact-match rate under 60%. Any
station outside -> the run is invalid and no PnL is read. (The probe
puts every station inside: MAE 1.1-2.1.)

## Endpoints

**Primary** -- total settled net PnL (payout - cost - fees) across all
five cities, and ROI = PnL / settled cost:

- **PASS**: PnL > 0 AND ROI >= +5% AND >= 200 settled fills.
- **FAIL**: ROI <= 0.
- **INCONCLUSIVE**: 0 < ROI < +5%, or < 200 settled fills.

**Robustness** (a PASS is downgraded to WEAK PASS unless all three hold):

- R1: settled PnL positive in >= 3 of 5 cities.
- R2: no single city accounts for > 80% of total positive PnL.
- R3: settled PnL positive in both halves of the window by target date
  (2026-07-08..09-16 and 2026-09-17..11-25).

## Binding interpretation clauses

1. Parameters and window are frozen. Any re-run with a different
   sigma / bias / min_edge / max_qty / window / forecast bound is
   EXPLORATORY, labelled as such, and cannot upgrade the verdict.
2. Tier-1 fills are optimistic (no displayed-size cap at candle
   granularity). A full PASS green-lights only Tier 2 (forward
   top-of-book replay), never capital. A FAIL kills the gaussian-
   around-the-public-forecast thesis on both sources, and queue item 3
   closes with it: no per-city variant is permitted afterwards, since
   the probe already showed the per-city fit does not calibrate better.
3. Capital is out of scope regardless of outcome (user-only decision).
4. One run. If the run aborts on the validity gate or a bug, the fix
   and the reason are logged in an addendum BEFORE the rerun, as in v1.

## Addendum 1 (2026-11-27, before any PnL was read)

The runner plumbing shipped the same day: `--forecast-since` and
`--target-from/--target-to` on `simulator.run_backtest`
(`tests/test_run_backtest_scope.py`, 9 tests, 8 mutants red). It adds
a scope line and a settled-PnL breakdown by half of the target window
(the R3 split, first half through 2026-09-16); strategy, simulator and
fee model are untouched.

Rehearsed once on the 11-27 03:30Z slot, chosen BECAUSE it must abort:
that slot's observed highs end 2026-07-06, so the validity gate has no
station to judge and the runner stops before the replay. It did --
`4230 markets, 4230 settled, 4164 with usable candles, 1342859 forecast
rows`, empty diagnostic, `ABORT`, 3 s wall, 2.4 s hold on the slot, no
fill and no PnL computed. The counts match the registration. This is
not the registered run and not a clause-4 abort.

The registered run, once, on the first slot taken after 11-27 09:04Z:

    .venv/bin/python -m simulator.run_backtest \
      --db /home/devs/hyx-backups/hyxlab.Sat.duckdb \
      --forecast-since 2026-07-06T19:36:00 \
      --target-from 2026-07-08 --target-to 2026-11-25

(check the slot's mtime is 2026-11-28 before running: the Sat slot is
last week's until 03:30Z.)

## Results (appended after the run -- do not edit above this line)

**Run 2026-11-29 02:23:55Z, once.** Repo `e80dc6f`: `strategies/`, the
simulator engine and the fee model are byte-identical to `734260c`; the
commits between are Addendum 1's plumbing (`simulator/run_backtest.py`
and the scope arguments on `hyxlab/store.py`'s forecast and candle
loads), the pair report, tests, the Polymarket result derivation and
the autoloop launcher. Slot:
`/home/devs/hyx-backups/hyxlab.Sat.duckdb`, mtime 2026-11-28 03:30:01Z --
the first taken after 11-27 09:04Z. Command, as registered in Addendum 1:

    .venv/bin/python -m simulator.run_backtest \
      --db /home/devs/hyx-backups/hyxlab.Sat.duckdb \
      --forecast-since 2026-07-06T19:36:00 \
      --target-from 2026-07-08 --target-to 2026-11-25

41 s wall, 3.0 s hold on the slot, nothing live attached.

**Validity gate: PASSED.** Day-ahead MAE 1.16-1.96 F (inside [1.0, 5.0])
and exact-match 15-31% (under 60%) at all five stations, n = 141 each.

**Primary: FAIL.** 3,116 settled fills, cost $19,730.40, payout
$17,720.00, fees $599.32: settled net PnL **-$2,609.72, ROI -13.2%**
(threshold for FAIL: ROI <= 0). Unlike v1, fees do not decide the sign:
gross of fees the run is -$2,010.40 (-10.2%).

**Robustness (moot under a FAIL, reported as registered):** R1 0 of 5
cities positive (ROI -10.2% MIA .. -16.3% CHI); R3 both halves negative
(-15.1% through 09-16, -11.3% after). R2 has no positive PnL to apportion.

**One count differs from the registration:** 4,170 markets with usable
candles against the 4,164 counted on the 11-27 slot (6 more markets'
candles landed in the day between); 60 settled markets had none and
could not fill. Markets (4,230), settled (4,230) and forecast rows
(1,342,859) match the rehearsal.

**Reading, per binding clause 2:** the gaussian-around-the-public-
forecast thesis is killed on both forecast sources (MEX MOS in v1, the
live NWS gridpoint here). Strategy-queue item 3 closes; no per-city
variant is permitted. The model is centred on a forecast with MAE under
2 F and still loses 10% before fees buying what it calls a 5-cent edge:
the brackets price something the fixed-sigma gaussian does not. What
that is was not examined and is not a licence to re-fit on this window.
WeatherNWS family: 2 trials, 2 FAIL.

Runner output, verbatim:

```
[backtest] attach_wait: on hyxlab.Sat.duckdb 1 attaches, 0 contended, worst attach 0.2s of 0.2s elapsed, worst sleep 0.0s (0.0000 of it), 0.0s slept in total + 0.2s opening, 0 exhausted; held 1 for 3.0s in total, worst 3.0s, 0 unmeasured
[backtest] scope: target dates 2026-07-08..2026-11-25, forecasts fetched since 2026-07-06 19:36:00 | 4230 markets, 4230 settled, 4170 with usable candles, 1342859 forecast rows
== forecast diagnostic (day-ahead forecast vs climate report) ==
{
  "NYC": {
    "n": 141,
    "mae": 1.8368794326241136,
    "bias": 0.7021276595744681,
    "exact_match": 0.14893617021276595
  },
  "CHI": {
    "n": 141,
    "mae": 1.7375886524822695,
    "bias": -0.7446808510638298,
    "exact_match": 0.19148936170212766
  },
  "MIA": {
    "n": 141,
    "mae": 1.1560283687943262,
    "bias": 0.23404255319148937,
    "exact_match": 0.3120567375886525
  },
  "AUS": {
    "n": 141,
    "mae": 1.9645390070921986,
    "bias": -0.3900709219858156,
    "exact_match": 0.22695035460992907
  },
  "DEN": {
    "n": 141,
    "mae": 1.6950354609929077,
    "bias": -0.24822695035460993,
    "exact_match": 0.20567375886524822
  }
}

== replaying 160194 candle-snapshots over 4230 markets, 1342859 forecasts ==
{
  "weather_nws": {
    "n_fills": 3116,
    "fees": 599.3199999999978,
    "cost": 19730.400000000103,
    "settled_payout": 17720.0,
    "settled_net_pnl": -2609.720000000018,
    "settled_cost": 19730.400000000103,
    "open_cost": 0.0
  },
  "_portfolio": {
    "final_equity": -2609.7200000000194,
    "cash": -2609.7200000000194,
    "max_drawdown": 2650.710000000016,
    "n_fills": 3116.0
  }
}

== weather_nws settled PnL by city ==
  KXHIGHAUS    fills=  647 cost=$  3668.40 fees=$  119.00 pnl=$  -447.40 roi=-12.2%
  KXHIGHCHI    fills=  627 cost=$  4438.40 fees=$  123.87 pnl=$  -722.27 roi=-16.3%
  KXHIGHDEN    fills=  618 cost=$  4278.20 fees=$  120.23 pnl=$  -638.43 roi=-14.9%
  KXHIGHMIA    fills=  642 cost=$  3567.80 fees=$  117.15 pnl=$  -364.95 roi=-10.2%
  KXHIGHNY     fills=  582 cost=$  3777.60 fees=$  119.07 pnl=$  -436.67 roi=-11.6%

== weather_nws settled PnL by half of the target window ==
  ..2026-09-16 fills= 1495 cost=$  9990.00 fees=$  299.72 pnl=$ -1509.72 roi=-15.1%
  2026-09-17.. fills= 1621 cost=$  9740.40 fees=$  299.60 pnl=$ -1100.00 roi=-11.3%
```
