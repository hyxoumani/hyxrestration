# Data pipeline (hyxlab archive)

Two DuckDB files (gitignored, **irreplaceable — need off-box backup**):
`data/hyxlab.duckdb` (polled archive; collectors/sweeps write, sim reads)
and `data/hyxstream.duckdb` (WS stream archive; the stream daemon is its
sole writer — separate file because DuckDB's single-writer rule would
deadlock a long-lived daemon against the 5-min collector).

## Tables

Append-only facts: `candles` (hourly price+bid/ask OHLC, volume, OI),
`snapshots` (live top-of-book), `nws_forecasts` (fetched_at = as-issued
time; 5 watchlist stations on the collect cycle, 580k rows, the ground
truth `strategies.WeatherNWS` trades against — and unrecoverable, since
NWS publishes only the CURRENT forecast), `observations` (climate-report
highs, the KXHIGH* settlement truth; written daily by `hyxlab-signals`
since 2026-11-27 -- through today - 2 UTC, trailing 7 days re-read for
corrected reports -- after 144 days with no live writer, mistakes #251). Reference: `markets`
(metadata + settlement result), `series` (category/fee metadata),
`sweep_log`, `watermarks`, `schema_meta`.

**Which tables QA watches is DERIVED, not listed**
(`tests/test_qa_table_coverage.py`, 2026-09-04). The CREATE TABLE set in
`store.py` is compared against the SQL parsed out of `collector/qa.py`,
and a table QA never reads fails the suite unless it is declared in
`UNREAD` with a reason. This exists because the same defect landed twice:
`breadth_snapshots` went unread for a month, and the derivation's first
run immediately found the second one, `nws_forecasts` (580,270 rows,
written in the same 5-min cycle as `snapshots`, never named in qa.py).
Three tables are declared unread today — `series` and `watermarks` (sweep
bookkeeping, witnessed by "sweep ran in last 36h") and `trades` (watched
harder, per-market, through `trades_swept`). `observations` was the
fourth until 2026-11-27 ("no live writer"): it now has one and QA's
`observed highs each fresh (<= 3 d old)` reads it per station, the owed
set being the pull's own station map (mistakes #251). **Per-WRITER attribution is not
derivable**, and that is pinned rather than assumed: every archive write
goes through `store.py`, so all 8 unit import closures contain it and
closure attribution would assign all 16 tables to all 8 writers. What the
test does NOT claim: "read" is weaker than "checked for freshness"
(`markets` is read only through `close_time`, a business column), so it
catches the defect that has happened twice, not staleness in general.

**That stronger question is derived too** (`tests/test_qa_staleness_
coverage.py`, 2026-09-04). Per table it asks whether qa.py ever asks the
age of the table's INGEST STAMP — declared in `STAMP`, and required to be
a real column of that table's DDL — crediting only the two unambiguous
shapes: a `_check_freshness(table, col)` call, or `max(<col> ...) FROM
<table>`. The recency-window shape (`<col> > ? - INTERVAL`) is
deliberately NOT credited, because its two live users behave oppositely
on an empty window: "sweep ran in last 36h" counts and FAILS at zero,
while the poly swept-universe tripwire guards on `len(runs) >= 2` and
SKIPS at zero — exactly what a dead sweep produces. Nothing static
separates them, so both tables carry a declared `WITNESS` instead and the
derivation errs toward naming a table that IS watched, never toward
missing one that is not. A join may not lend one table another's stamp
(pinned directly, since qa.py has no multi-table `max()` query today).
Its first run named **`candles`** — the only live-written table with
neither an age check nor a witness.

`candles` is the one archive table with **no ingest stamp at all**:
`end_ts` is the candle's period end and the sweep walks settled history,
so `max(end_ts)` moves BACKWARDS on a healthy run. `sweep ran in last
36h` is not a witness for it: `sweep.py` logs `status='ok'` on the MARKET
count, so a candlestick endpoint returning `{"candlesticks": []}` under
HTTP 200 (renamed field, dropped `period_interval`) inserts nothing while
the trade tape riding in the same loop keeps landing — sweep_log fills
with ok entries, `trades_swept` stays fresh, everything reads green. The
nws shape exactly: two payloads in one loop, one silent failure. So
`candle ingest landing (36h)` asks the writer's own log for the stamp the
table lacks — `sum(sweep_log.n_candles)` over the same 36h window,
nested under `ok_sweeps` (no sweep, no candle to expect, and the cause is
already named once). The `> 0` budget is a DEATH threshold on purpose and
the measurement says it can be no tighter: over 30 days of hourly-stepped
36h windows the sum runs median 312,296 and min 5,726 (the 2026-08-20 box
outage) — a 55x benign spread that no percentile budget survives.
Production 2026-09-04: 211,257 candles over 3,872 ok sweeps.

**The third derivation asks whether the check is EMITTED at all**
(`tests/test_qa_silent_guards.py`, 2026-09-05). Coverage proves the
question is asked; it does not prove the answer is loud, and a check
behind a guard is not asked at all when the guard is false. So every
named `check()` in qa.py is compared against the guards that gate it, and
the guard is classified from its own SQL rather than declared:

- **MONOTONE** — the guard's names trace only to an UNWINDOWED whole-table
  count (`n_breadth`, `n_nws`, `n_poly`, `n_news`). Nothing in this repo
  deletes archive rows (derived by the same file; venue retention purges
  upstream, we only accumulate), so such a guard means "was this feed ever
  turned on", is false only on a deployment that never enabled the writer,
  and never reverts. Silence is the right answer to a deliberate choice.
- **WINDOWED** — anything else. It empties on a dead writer, which is when
  the check it gates matters most, so it must be DECLARED with what stays
  loud: an emitting `else` branch (derived — the `orelse` must really
  emit), or another check that reds on the same input.

Its first run named **`poly swept universe not shrinking`** — the one
guard in qa.py computed from a windowed read (`len(runs) >= 2`, the last
10 days of `poly_market_stats`), and it had no else branch: the tripwire
simply stopped being printed, with no line to miss. Two ways in, both
silent before 2026-09-05: (a) the stats half of the poly walk goes inert
(renamed column, raised insert) while the CLOB prices half keeps landing,
so `poly prices fresh` stays green and `runs` empties; (b) the universe
collapses BELOW the 500-market floor and stays there ten days, so the
guard that exists to make the shrink RATIO meaningful consumes the
collapse it was protecting against. The check written because a silent
universe shrink went unnoticed could itself go missing unnoticed.

The fix is the `qa_signals_fetch` shape against a different witness:
`poly prices fresh (< 30h old)` decides it, because the same sweep writes
both tables. Fresh prices with no settled stats run = the stats writer is
inert -> **FAIL** (`TRIPWIRE INERT`), once `SKIP_MAX_AGE_H` has passed
since the tripwire last actually MEASURED something. Stale prices = the
sweep itself is down, already reported one line above -> **SKIP**, since
two red lines for one cause is the `candles`/`ok_sweeps` rule. The 36h
grace is loose on the measurement: over the 30 days to 2026-09-05 the
trailing-10d window held median 9 and minimum 9 settled runs at every one
of 721 hourly steps — never once below the 2 the guard needs — and the
widest gap between consecutive run starts over all 64 runs is 26.4h.
`ok_sweeps` is the other declared guard, and it needs no else: `sweep ran
in last 36h` counts the same window and fails at zero.

**The fourth derivation asks whether the SECTION stays**
(`tests/test_qa_early_returns.py`, 2026-09-05). The third covers a check
gated by an `if` and says nothing about a check whose section RETURNS
before reaching it — a guard skips one check, an early exit drops the
rest of the function. So every `return` in a `qa_*` section must have an
EMITTER (`check`/`_check_freshness`/`_check_continuity`/`_reachable`/
`print`) on its path — a preceding statement in its own or an enclosing
block, or the TEST of an enclosing `if`, which is what credits the two
`_reachable` exits, whose only emitter lives inside the condition. "On
its path" is path-sensitive on purpose: an emitter inside a nested `if`
fires on one branch while the return stays silent on the other, and
crediting it would have read this pass's own fix as complete.

Its first run named **`qa_econ_pull_live`'s empty-table return** — the
one exit in qa.py that emitted nothing at all. Its guard IS monotone by
the third derivation, so on a deployment that never enabled the econ pull
silence is right; but monotone is an argument about the GUARD, not about
what else can empty the table. `signals.main` calls `record_fetch`
BEFORE the locked DuckDB write, so a fetch that succeeds and a write that
does not leaves ok series in the sidecar and nothing in `econ_vintages`,
and `diff_vintages` cannot explain it away — on an empty table every
fetched observation is new. An econ pull broken from the day it was
installed printed no line, and everything econ-side downstream read
"cannot decide" (`pull_age_d` is None, so `qa_signals_fetch` skips too).

Decided against the sidecar, in the `qa_signals_fetch` shape: ok series
fetched within `ECON_PULL_GAP_BUDGET_D` + empty table = the fetch works
and the write does not -> **FAIL** (`INGEST NEVER LANDED`); no sidecar
run = the feed was never enabled -> quiet, the declared case; a run older
than the budget = the pull is stopped and `qa_signals_fetch` already says
so once -> quiet. `read_signals_fetch` is now the single parser of that
file, because the two questions asked of it (is a series being dropped /
is the ingest landing at all) must not disagree about what it says.

**All four derivations read qa.py as TEXT; the fifth asks whether what
it prints is READ** (`tests/test_qa_prior_run.py`, EXP-1383, 2026-09-05).
Measured across the tree, the answer was nothing: `hyxlab-qa.service` is
`Type=oneshot` with no `OnFailure=`, no `ExecStopPost=`, no `Restart=`
and no notifier; there is no `systemctl is-failed`, no `--failed` and no
other reader of a unit's state anywhere; `read_batch_runs` is the only
journal consumer in the project and `BATCH_RUN_BUDGET_H` covers
`hyxlab-sweep`, `hyxlab-tradepass` and (since 2026-10-17) `hyxlab-poly-sweep`
only (the fade arm reads `KALSHI_BATCH_UNITS`, which excludes poly); `autoloop.sh` never invokes
qa. So `sys.exit(1)` set a `failed` state nothing queried, and the `NOT a
full pass` line exits 0 — for that one even systemd's own state read
clean. `test_nothing_outside_qa_reads_qa` keeps the premise honest: if a
real consumer is ever added, it fails and this section is rewritten.

The consequence is structural, not a matter of taste: the only consumer
available to QA is the NEXT QA run, so `qa_prior_run` is made one. It
runs LAST, is handed this run's own findings, and reports the two states
nothing else in the project can see:

  * **the run did not HAPPEN** — the record is older than
    `QA_RUN_GAP_BUDGET_H` = 36h. The timer is daily (17:10Z since
    2026-12-04, 10:00Z before; mistakes #275) with
    `Persistent=true`, so consecutive records sit 24h apart and one
    missed slot is 48h; 36h is the midpoint, tripping on a single miss
    with 12h of slack for a late start or a boot catch-up.
  * **something went unread and HEALED** — a name the prior run FAILED
    or SKIPPED that is green today. The freshness checks are
    instantaneous (EXP-1359), so a defect that repairs itself between
    two 10:00Z runs leaves yesterday's line in a journal nobody reads
    and today's run green.

**Only the healed set, and the production steady state is what decided
it.** `collect-skips` reports UNVERIFIED — hence SKIPPED — on every run
of a healthy box, so "the prior run was partial" is the NORMAL verdict
here and an arm that fired on it would FAIL every night forever. A name
that is still open today is reported by today's own line and bounded by
its own clock (`SKIP_MAX_AGE_H`); repeating it here would be a second
opinion about a live state. What is repeated nowhere is the name that
went quiet. The record carries `_own_findings()` — this run's failures
MINUS its own prior-run report — so a healed failure is named exactly
once and the naming does not re-arm off its own echo; the filter is
re-read after the check rather than reused from before it, so the
exclusion is live rather than an artifact of statement order (that was
one of the two mutants the first shape survived).

**What it cannot do**, stated so the next pass does not assume it: report
its own non-execution. No in-process check can, which is why the gap arm
reads the record's AGE instead of trusting that a run occurred — a
crash-looping QA is named by the first run that completes, and until one
does, no reader inside this process exists to name it. The record lives
under the `run` key of `reports/qa/sections.json`; an unparseable or
older-format one reads as "no prior run" rather than failing on the day
the check ships.

Three tables have no ingest stamp (`candles`, `trades`,
`watermarks`, plus `schema_meta` which has no time column at all) and
four carry a witness rather than their own check: `markets` (written in
the SAME transaction from the SAME fetch as the snapshots that witness it
— `collect.py`'s per-series try builds `cyc.infos` and `cyc.kalshi_snaps`
from one `get_markets` pair, so unlike the nws pull it cannot go stale
while "collector fresh" passes), `series`/`watermarks` (the 06:10Z sweep),
`poly_market_stats` (same walk as `poly_prices`, whose freshness is
checked), and `sweep_log` (its own count-window check, which is stronger
than a `max()` since it ignores `truncated` rows).

`breadth_snapshots` (EXP-928) is the archive's only EXCHANGE-WIDE quote
history and deserves its own line: `snapshots` covers the 23-series
watchlist, so a series family we have never studied has no price a
strategy could have traded at, and can be evaluated retrospectively ONLY
out of this table. Same columns as `snapshots` plus `volume_24h` and
`rank`; one `ts` per cycle, ~1,000 rows. 8.26M rows since 2026-08-03.

Stream archive (`streamstore.py`): `book_events` (kalshi snap qty =
absolute level, delta qty = SIGNED change; poly delta qty = new ABSOLUTE
size; poly market_id = CLOB token id), `stream_trades`, `stream_gaps`
(closed intervals of broken coverage — reconnects, Kalshi seq jumps,
daemon downtime; replay must treat books as unknown inside a gap until
the next snapshot re-seeds; since 2026-11-02 a per-connection row names
its books `shard`, NULL = the whole channel, so one shard's flap no
longer blanks the other ~13 shards' replayed books).
**POLY L2 IS ABSENT, NOT THIN, BEFORE 2026-09-24.** The `price_change`
parser read the venue's documented list key (`changes`, asset on the
frame) instead of the wire's (`price_changes`, asset per ENTRY), so every
delta parsed to nothing from the first day of capture: 242,828,734 poly
`book_events` over 07-08 → 09-24, **zero** of them `delta`. What is
archived is only the reconnect/refresh `book` seed, ~35 per token per
day — 13.6% of poly trades in the last 14 days have a book frame within
2s of them, median 26s, p90 23 min. No verdict rests on it
(`simulator.capabilities` already declares polymarket
`INDEPENDENT_NO_BOOK`), but no analysis may read that span as a book
either. Fixed + instrumented 09-24 (mistakes #82): poly now writes
`kind='void'` rows for any frame that archives no level, `streamd`
publishes `poly_void` apart from `poly_events`, and QA's void check is
per-venue with `price_change` deliberately NOT benign.
**Kalshi weekly maintenance, Thursdays 03:00-05:00 US Eastern (07-09Z under EDT, 08-10Z under EST; QA excuses an hour each side via `qa.kalshi_closure_windows`, and the digest's STREAMFLOW line prints `VENUE-CLOSED` for dead air inside it -- mistakes #182; the hours below were written under EDT)**: 26-38 `dead_air`
gaps, each followed by a reconnect that comes back silent. Kalshi trades
fall to ~2k in the 07Z hour, against 200-400k/h on either side. Replay and
event studies must exclude this window rather than read it as illiquidity.
On 09-17 the server also sent a books `unsubscribed` ack mid-window (QA
treats it as a benign control frame).

This was first recorded 09-17 as "every Thursday **since 08-13**", which
was an artefact of looking at recent weeks only. Re-measured the same day
over the whole 71-day stream retention: the storm is on **all 11 Thursdays
in the record**, back to 07-09 — what changed on 08-13 is its SIZE (~50
lost minutes on 07-09, ~450 on 08-27), not its existence. Its hour bounds
are the record's, not a published schedule: storms open in hour 06 or 07
every time, and the one latest-bleeding (07-30) opened its last gap inside
hour 09 — hence the 4h span QA excuses. **When a weekly pattern is found in
the recent window, re-measure it over the whole retention before writing
down a start date; "since <date>" is a claim about the data's edge as often
as about the world.**

**The venue's own schedule, read 2026-10-15** (`GET /trade-api/v2/exchange/
schedule`, no auth): `standard_hours.thursday` is two sessions, 00:00-03:00
and 05:00-24:00, i.e. a published weekly closure **03:00-05:00 ET** (07:00-
09:00Z in EDT), and `maintenance_windows` is empty. Confirmed live the same
morning: `exchange/status` read `trading_active: false` on all five exchange
indices at 08:59:22Z and `true` on all five at 09:00:04Z. The closure is
total, not a WS artefact: REST snapshots kept landing (587 markets per 5-min
cycle, 0 errors) with `volume` frozen on EVERY market from the 07:05Z cycle
to 09:00Z, on 10-01 and 10-08 as well (22-23 frozen cycles each), while
Polymarket flowed at ~50k events per 5 min throughout. So a replay across
the window sees flat books and flat volume, not missing rows -- which is
why it must be EXCLUDED rather than read as illiquidity. The record-derived
06-10Z excuse brackets the ET window with an hour each side; the hours are
ET, so **after DST ends (2026-11-01) the closure sits at 08:00-10:00Z** and
its reopen bleed (~5-6 min of reconnect gaps) lands in the first minutes of
the NEXT 10:00Z QA slot, outside the excuse and against the 30-min budget.
First Thursday to read: 2026-11-05. **Read 11-05 and 11-12, as predicted: kalshi GAP lines in hours 08-09Z with the reopen bleed in hour 10 (10-29, EDT: hours 07-08Z only); the excuse window follows the Eastern clock since 2026-11-12 (mistakes #182).** **2026-10-22 (Thursday) added a second failure mode inside the
closure:** REST `/markets` returned `HTTP 503` on every walk from 07:12:00Z
to 08:00:15Z (0 x 503 in the same window on 10-08 and 10-15), which aborted
the 06:10Z kalshi sweep at 07:14Z (designed exit 75, 714/4042 series,
watermarks intact, 10-23 is the catch-up) and failed breadth 10x; the
collector completed every tick with 4 errors / ~530 of 597 snaps. One
observation; if it recurs on 10-29 the Thursday sweep needs a closure-aware
pause rather than the abort. The streamd journal under
`--since "7 days ago"` starts mid-storm on the matching weekday, so a
per-day gap count over that range under-counts the oldest Thursday -- the
10-15 pass nearly chased a 100-vs-8 "drift" that was this truncation.

**`stream_gaps` volume is budgeted by QA** (`kalshi capture gaps within
budget outside venue maintenance`, 30 min per channel per 26h). Every other
reader spends a gap row as an EXCUSE — it suppresses a seq hole, skips a
market in the book reconstruction, bounds a shadow/replay window — so
before this check degrading capture made the whole check surface QUIETER
instead of louder. Outside the maintenance window the per-channel load is
0.0-5.6 min/day; the budget was calibrated by replaying the check over all
71 historical 10:00Z slots (fails 3, all genuine capture loss, and none of
the 11 storms). Minutes INSIDE the maintenance window are printed every run
but never budgeted, so the storm's own drift stays readable.
Since 2026-11-22 the books clause carries a by-shard split (`[by shard: A
min with one shard out alone, B min with two or more or the whole channel;
worst kalshi-books-K ...]`, mistakes #233): the budgeted figure is a UNION
over every books connection, so since the 10-23 shard expansion it reads
0.9-20.8 min/day (median 7.4) where one connection read
1.2-2.2 the week before. The verdict stays on the union; read the split before
calling a FAIL "the channel was dark".

## Key decisions

- **Naive-UTC timestamps everywhere** via `store._naive_utc()`. DuckDB
  silently converts tz-aware inserts to BOX-LOCAL time otherwise
  (machine-dependent corruption). Migration 1 fixed legacy rows,
  verified against unix ground truth. **A migration fixes ROWS, not the
  CODE PATH**: `poly_market_stats`, added after migration 1, reacquired
  the bug and sat `America/Chicago` behind the whole archive until
  2026-08-23 (migration 2 + a writer-level test). Every writer taking an
  aware `now` needs `_naive_utc` AND a test asserting it.
- **Idempotent inserts**: `insert_new()` anti-join on natural keys; any
  backfill/sweep re-run is safe. (Fixed a real dup-on-rerun defect.)
- **Single writer**: DuckDB blocks even read_only connects while a
  writer is open. All scheduled writers flock `data/writer.lock`;
  ad-hoc reads must wait for the 5-min collector (seconds) — but the
  **poly sweep holds the archive open for HOURS** (~7h observed
  2026-07-08 walking 4k+ markets). Sim-side readers must degrade
  gracefully and retry lazily (simui's `ensure_metadata` pattern),
  never block on it.
- **The sim-side databases are owned by a LOCK, not by DuckDB**
  (EXP-1372, 2026-08-26). `hyxstream.duckdb` and `hyxshadow.duckdb` are
  each written by one daemon, and "the daemon owns it" was a claim with
  nothing behind it: both writers open the file, write, and CLOSE it
  (`StreamStore.flush` every ~15s, `ShadowLedger.persist` per ~20s poll),
  so DuckDB's exclusive file lock exists only for those milliseconds.
  **Measured: two StreamStore writers on one file, 20 and 15 flushes,
  ZERO declines** — a second `streamd` is not refused, it INTERLEAVES,
  and `book_events`/`stream_trades` have no key and no dedupe anywhere,
  so a duplicated delta replays as a wrong book in data neither venue
  will serve again. `streamd` and `shadow` now hold `<db>.owner.lock`
  (file-scoped, `hyxlab.lockid`) for their whole life and exit 75 naming
  the holder; enumerated in `tests/test_owned_db_discipline.py`.
- **Collector cycle profile, measured (2026-08-05, 213 `timings=`
  cycles spanning 0–2 concurrent Kalshi-API writers)**: fetch is a
  ~29s pagination floor (median with NO other consumer; the watchlist's
  own `get_markets` paging) plus a contention tax — median 44s / p90
  ~65s with sweep+tradepass both running. Write is a flat ~3.6s
  (post-EXP-963). The real tail is **flock wait, not fetch**: during
  2-writer mornings ~half the cycles wait >1s on the archive lock, and
  the sweep holds one ~6-min continuous stretch around 07:28–07:34Z
  (observed both 08-04 and 08-05) that costs exactly one collect cycle
  per day — skipped, billed to `data/collect_skips.jsonl` with holder
  attribution, and inside `qa_collect_skips`' 3/24h budget. One
  sweep-window skip/day is the normal signature; more is drift.
- **Enumeration tripwire** (`collector/qa.py::qa_archive`, "poly
  swept universe not shrinking"): the Gamma offset-cap regression
  (see [venues](venues.md)) would have silently halved the poly sweep;
  it was caught by a lucky dead probe, not QA. It reads
  `poly_market_stats`, NOT `poly_prices`: the stats table holds one row
  per market per sweep RUN stamped with that run's start, so a `ts`
  group IS one run and `count(DISTINCT market_id)` IS the enumerated
  universe. The 2026-07-11 version read `poly_prices` (a CLOB PRINT
  time) and therefore counted markets that TRADED, which decays toward
  the floor by construction as later sweeps backfill history — it
  measured maturation, not enumeration. Now: last COMPLETED run vs the
  prior 10 days' peak, 0.75x, with a 20h settle window excluding the
  in-flight walk. 0.75 because the enumeration series is flat
  (16,391-16,952 over the nine runs to 2026-08-22, a 3.4% band), so the
  check now catches a quarter of the universe going missing rather than
  only a halving. A settled group is not a finished run: since
  2026-11-29 a group stamped inside a run the unit ABORTED (read from
  the poly sweep's journal by `qa.poly_cut_runs`, before the archive
  hold) is left out of both sides and named on the line -- the 11-28
  run, cut by a poweroff at 2,400 of 19,359 markets, had printed as a
  collapse to 12% (mistakes #255).
- **Provenance**: every signal row carries when it became knowable
  (forecast runtime, vintage release, poll time). The no-lookahead
  boundary is enforced by this column, not convention.

## Deployment (stable worktree — since 2026-07-07)

All three systemd units run from `/home/devs/workspace/hyxrestration-stable`,
a git worktree pinned to the `stable` branch with its own venv
(`scripts/requirements-stable.txt`) and symlinks to the dev tree's
`data/`, `.env`, `.secrets`. Dev-tree churn can therefore never break
running capture (daemons restart into whatever code is on disk).
**Ship collection changes ONLY via `scripts/promote.sh`** — it runs the
suite, fast-forwards `stable`, syncs deps, smoke-imports, restarts the
stream daemon. The import boundary (tests/test_boundaries.py) keeps
collection deployable without sim-side churn: collection ↛ sim, sim ↛
collection, both may use the kernel (models, store, streamstore, fees,
migrate, watchlist, stations).

### Shell lint gate (shellcheck, since 2026-09-05)

The deploy path is shell — `promote.sh` sources `restart_decision.sh`,
which decides every daemon restart — and until this date **nothing
checked any of it**. ruff does not read shell, and there was no
shellcheck in the project: 4 operator scripts and 14 `.claude/` hooks
were covered by no gate at all.

    .venv/bin/shellcheck --severity=warning $(git ls-files '*.sh')

pinned via `shellcheck-py` in `requirements.txt` (dev-only — the stable
venv installs no linters), enforced by `tests/test_shell_lint.py`.

**What the first run found**, both in `restart_decision.sh`:

- **SC2148** — no shebang, so shellcheck could not tell the dialect.
  Correct in substance: the file is *sourced*, never executed, so a
  shebang would be a lie. Answered with `# shellcheck shell=bash`, which
  states out loud the assumption promote.sh has always made.
- **SC1010** — `local ts now then` declares a variable named after a
  reserved word. Measured on this box's bash: it *does* localize, so the
  finding was latent, not live. Renamed to `started` regardless; a
  reserved word as an identifier is a parser dare with no upside.

plus **SC2155** in `.claude/evals/run-smoke.sh` (`local X=$(cmd)` masks
the command's exit status, so `set -e` cannot see it fail).

**Why the floor is `warning`, measured.** At shellcheck's default (style
and up) the tree carried 8 findings: the 3 above plus 5 in two families —
SC2001 ×3 ("use `${var//a/b}` instead of sed") and SC2016 ×2
("expressions don't expand in single quotes"). The SC2016 pair is a false
positive **by construction**: both sites are sed/grep *scripts* whose
backticks must not expand, so the only way to satisfy the finding is a
`disable` comment. A gate whose findings are answered by disable comments
teaches the operator to write disable comments. SC2001 has no failure
mode, and one of its sites (`sed 's/^/    /'` over multi-line input) has
no parameter-expansion form at all. The floor is **not** an amnesty:
`BELOW_FLOOR_FAMILIES` names the two excused codes with reasons, and a
*new* below-floor family fails the suite until someone rules on it.

**Scope is discovered, not listed** — the same defect `test_lint_scope.py`
closed for Python, where an enumerated directory list could not fail on
the day `scripts/` appeared. The glob has its own blind spot (a shell
script named without `.sh` is invisible to it), closed by asserting the
naming convention holds rather than by complicating the command: a
tracked file with a shell shebang and no `.sh` extension fails the suite
and names itself. The shebang classifier is unit-tested against strings,
since it matches nothing in the repo today and would otherwise be
untested code passing by matching nothing.

Six mutants red, one test each.

### systemd unit gate (`systemd-analyze verify`, since 2026-09-06)

The shell gate closed the blind spot for `*.sh`. It closed it for `*.sh`
only. The 21 files in `scripts/systemd/` that promote.sh copies verbatim
into `~/.config/systemd/user/` were **parsed by nothing before install**.
`tests/test_systemd_units.py` reads them as *text*: it greps `ExecStart`
for a `-m module` name, `OnCalendar` for a timezone suffix, `Description`
for prose. Every one of those checks passes on a unit systemd itself
refuses to load, and on a unit whose interpreter does not exist.

    SYSTEMD_UNIT_PATH=$PWD/scripts/systemd:/etc/systemd/user:/usr/lib/systemd/user \
      systemd-analyze verify --user scripts/systemd/hyxlab-*

enforced by `tests/test_systemd_verify.py`. Three measurements shaped it.

**The exit code is a liar for warnings.** systemd 260, measured
2026-09-06: `Type=oneshot` + `RuntimeMaxSec=` prints
`RuntimeMaxSec= has no effect in combination with Type=oneshot. Ignoring.`
and exits **0**. Hard errors (missing `ExecStart` binary, unparseable
`OnCalendar`) exit 1. So the class of finding that reads as a *silently
ignored directive* — present, plausible, doing nothing — is exactly the
class a return-code gate lets through. The gate asserts an **empty
report** as well as a zero exit, and
`test_a_warning_only_finding_exits_zero` pins the measurement so that if
systemd ever starts failing on warnings, the extra arm is known to have
become redundant rather than staying load-bearing by accident.

**The tool is not hermetic by default.** `verify --user` resolves through
the full user unit search path, which includes `~/.config/systemd/user` —
and on this box that directory holds an **unrelated project's** units. A
bare run reports two findings belonging to `hylshi-*`. Since the gate
must read stdout (above), it would fail on files this repo does not own.
`SYSTEMD_UNIT_PATH` replaces the search path with the repo's own
directory plus the *system* user-unit dirs; those are required, because
without them every unit fails on `Unit basic.target not found`, an
artefact of the isolation and not a defect in the unit. The isolation is
asserted against a pure function, not against what this box has
installed.

**What it does not check.** `WorkingDirectory=` and `EnvironmentFile=`
pointing at nonexistent paths both verify clean and exit 0 (measured).
The one filesystem fact it *does* check is the `ExecStart` command's
existence — which is the fact that matters, because every hyxlab unit's
ExecStart is an absolute path into the stable worktree's venv
(`…/hyxrestration-stable/.venv/bin/python`) and **nothing in the tree
opened that path**. A stable venv rebuilt, renamed or half-deleted leaves
every daemon failing at start while `git diff` shows perfect units. That
arm is why the suite is deliberately not portable to a box without the
stable worktree: there the failure is correct.

**First run: the vendored units and the installed copies are both clean**
(parity 21/21). The gate's value is prospective — it is the check that
would have caught the 2026-08-03 timer defect's *unparseable* sibling,
and it is the only thing that opens the interpreter path.

Five mutants red: a warning-only finding added to a real unit (rc still
0, caught by the report arm); the user unit dir admitted to the search
path; the documented command stripped of its `SYSTEMD_UNIT_PATH` prefix;
promote.sh widened to a set the gate does not verify; a vendored unit
re-pointed at a missing interpreter.

### Health digest (`collector.health`, since 2026-09-06) — the box's one egress

Five passes in a row built a checker and then found its verdict read by
nothing. This one asks the question those passes deferred three times:
**does any signal leave this box?** Measured 2026-09-06:

- **Nothing notifies.** No smtp, no webhook, no mail, no push client —
  zero hits across `*.py`, `*.sh`, `*.service`, `*.timer`.
  `collector.backup` defaults `--dest` to `data/backups`; since
  2026-11-08 (EXP-2203) the backup and QA units set `HYXLAB_BACKUP_DIR=
  /home/devs/hyx-backups` -- outside every git work tree but on the SAME
  btrfs subvolume, so the backups still stay on the disk they protect.
- **One thing leaves, and it carries only prose.** `scripts/autoloop.sh`
  pushes to `origin main` every six hours. `/data/` and `/reports/` are
  gitignored — rooted, deliberately — so no checker's *output* can ride
  it. What leaves is exactly what an agent typed into `status.md`.

So the smallest honest egress is not a new channel: it is a
machine-written **input** to the one that exists. The autoloop's
cold-start prompt runs `python -m collector.health`, which re-reads what
the manager and qa already wrote down. It **runs no check and opens no
DuckDB** — a health report that took the archive lock to say things look
fine could hurt the thing it watches (ops rule, mistakes #20) — and it
exits 0 unconditionally, because a gate whose failure nothing reads is
the very defect it exists to answer. Preferred to a `WantedBy` on a
checker unit for the readback pass's reason: another reader inside
journald is another unread verdict.

**The `RECENT` line says why (since 2026-11-15).** For each unit's newest
`exit-code` failure the digest prints the failed run's own last line:
`... CLEARED: exit-code/1 11-15 17:52Z | the 17:52Z run's last line:
requests.exceptions.HTTPError: 500 Server Error ... /markets?...`. A
Python crash ends on its exception, QA on `[qa] N FAILURES: [...]`, a
skip on the line naming the holder. The run's log does not end with the
main process -- `ExecStopPost` (`cgmem.sh`, QA's `--clear-snapshot`)
prints under the same invocation id -- so the main PID is taken from the
last record at or before the manager's "Main process exited" record
(`health.parse_last_line`, `tests/test_health_failure_cause.py`). One
indexed journal read per failing unit; kills are not read (no last word,
and the kernel's attribution is already on the row). First reading: that
17:52Z breadth failure was ONE Kalshi 500 on the first `/markets` page,
the only fatal Kalshi 500 in the journal's 55 days (retention floor
09-22); the next slot ran clean. `_GATEWAY_STATUSES` still excludes 500:
one lost 5-minute slot in ~15,800 does not move it.

**`HOSTNET`: the uplink (since 2026-11-20, mistakes #216).** One digest
line from three reads, none a DB: `journalctl -u NetworkManager` (spans
between a not-`CONNECTED_GLOBAL` transition and the next `CONNECTED_GLOBAL`;
a `-- Boot --` separator inside one tags it `across a REBOOT`), `journalctl
-k` (`<iface>: Link is Up|Down`), and `/proc/net/route` (lowest-metric
default route; WiFi if `/sys/class/net/<if>/wireless` exists). First
reading: `1 offline episode(s), 11.7 min: 11-20 01:59:41Z..02:11:23Z
(11.7 min, CONNECTED_LOCAL) | link: enp7s0 1 link-down(s), DOWN since 11-20
01:59:35Z | default route via wlp6s0 (WIFI)`.
Since 2026-11-20 20:20Z (mistakes #221) the `-k` read also parses WiFi
roams (`<iface>: disconnect from AP X for new auth to Y`): an episode that
starts within 90 s of one is charged from the roam (`no path from a roam
45 s earlier = 1.0 min`; NM's own line moves only when its 45 s DHCP timer
gives up), and the link half counts roams by the radio roamed onto and how
many were followed by an episode (first reading `14 wifi roam(s), 5 followed
by an offline episode (5 of 7 onto ..f5:98, 0 of 7 onto ..f5:9c)`).
`STREAMFLOW` cross-reads the same spans (`health.net_dead_spans`, roam to
new lease): a dead episode or LOW round overlapping one ends `uplink had no
path for N min of it (HOSTNET)`, and the dead-tick clause counts the
instants within 15 s (one flush) of a span. No annotation = no overlap;
with NetworkManager's journal unread nothing is cross-read.
Since 2026-11-26 the NetworkManager read also counts WiFi ASSOCIATION
LOSSES (`device (<iface>): supplicant interface state: completed ->
disconnected`; a roam goes `completed -> authenticating` and is not one)
and reads each against the stream's `rx_gap` periods within 30 s
(`health.assoc_loss_clause`): `1 wifi association loss(es) (not roams), 1
with every stream connection silent 4 s or more in the same period (11-26
12:46:15Z 18.7 s) -- the default route is WIRED: if it was then, that is
the gear both legs share stalling, not the WiFi leg`. Measured: on the
wired route the WiFi leg carries nothing (6 kB against 18 MB in 20 s), yet
2 of the 3 losses since 11-23 sit inside the only two whole-path silences
of those days (11-24 19:51Z 11.1 s, 11-26 12:46Z 18.7 s; the 11-24 09:24Z
loss cost nothing, `rx_gap` 0.47 s), with no `enp7s0` link event and no
NetworkManager episode either time. Both legs meet at one mesh node (`ip
neigh`: four wired neighbours behind `16:4a:95:2d:8f:9f`; the radio
associates to `10:5a:95:2d:8f:9e/9f`). The gear is the USER's.
Since 2026-11-25 (mistakes #242) each closed episode is read against the
stream's `rx_gap` periods (`health.episode_alive_gap`): wholly inside
measured periods with the longest all-connection silence under 2 s and
under its own length, it prints `stream received throughout, longest
silence N s`, the total says `N of them (M min) with the stream receiving
throughout: NetworkManager's connectivity probe, not the path`, and it is
dropped from the spans STREAMFLOW cross-reads. First reading: 7 of 7
(`CONNECTED_SITE`, 3-51 s, silences 0.28-0.81 s). An episode with no such
clause is either a real loss or unmeasured (stream down / restart hole).
Since 2026-11-26 those episodes are COUNTED and no longer listed (15 of 15
on 11-26 02:15Z printed 2.4k characters of non-outages): the count clause
carries `(longest silence N s in the one at <when>, newest <when>)` and
only the others follow, after `-- the rest:`. Every episode the row spells
out is now one to chase.

**`ENOSPC`: failed writes, and whether the journal was there (since
2026-11-21, mistakes #222).** One digest row under `HOSTFS`, two clauses.
The count: journal lines of this repo's units carrying `Errno 28` or `No
space left on device`, by unit, grouped into episodes (lines <= 300 s
apart), the span printed as a span of failed attempts. The witness: the
journal is on the same filesystem and journald stops growing under 4 GB
free (`SystemKeepFree` default), so the stream unit's journal is checked
for holes longer than 600 s (its stats line is owed every 300 s; widest
318 s in 21 d, zero holes). `0 ... failure lines` is a clean window only
beside `journal continuous`; `JOURNAL SILENT` means the daemon was down
or the journal was refusing, and failures inside it are uncounted.
`hyxlab-autoloop.service` is excluded (its journal is prose about the
string).

**`HOSTFS` ends with btrfs's own allocation (since 2026-11-15).** Every
other number on the line is `statvfs`, which on btrfs is an estimate: a
write fails ENOSPC when metadata cannot grow, while `df` still reads free
space -- the half mistakes #174 left unrehearsed. Measured 21:10Z, 3.1 d
from full: 55.8 GB unallocated + 126.2 GB free inside data chunks (their
sum is statvfs's 182 GB), metadata 5.47 of 12.0 GiB at 0.33% of data, so
the 6 GiB of room covers the rest of the disk and the day count stands.
`health.btrfs_text` says `METADATA TIGHT` when under 1 GiB of metadata
room is left past the global reserve AND less than a DUP chunk (2 GiB
raw) is unallocated (`tests/test_health_btrfs.py`).

Four properties of systemd's persisted state had to be measured before
they could be reported. Each is a way a naive digest lies:

1. **`Result` is the PRIOR run's while a unit is in flight.** At 09:15Z
   `hyxlab-sweep`, `hyxlab-poly-sweep` and `hyxlab-autoloop` all read
   `ActiveState=activating` with `Result=success` — success belonging to
   yesterday, with today's run still executing. `RUNNING` is its own
   state and quotes no result, so the long multi-hour units (whose
   failures matter most) are never reported in the past tense.
2. **`ExecMainStatus=0` is a default, not a measurement.** Every unit
   that has never exited reports 0 — the daemons up since 08-29 do, and
   so would a unit that has never run. The status is read only when
   `ExecMainExitTimestamp` is populated.
3. **An empty `NextElapseUSecRealtime` is not a broken timer.** systemd
   clears it while the triggered service is active; that is why
   `list-timers` prints `-` for the sweeps. Lateness is asked only of an
   *idle* service, or the digest would cry wolf on every long sweep,
   daily, on a healthy box. The slack (300s) is one full period of the
   fastest timer in the tree (`OnCalendar=*:0/5 UTC`).
4. **An uninstalled unit answers quietly.** `systemctl show` on an
   unknown name exits 0 with `LoadState=not-found`. The unit set is
   discovered from `scripts/systemd/`, so a unit committed but never
   promoted reads `UNLOADED` instead of dropping out of the digest.

**The live defect it found on its first run.** `qa.STATE`
(`reports/qa/sections.json`) is a **relative** path, so the dev tree and
the stable worktree keep *separate* records. On 2026-09-06 dev read
`09-05T20:25Z` (a hand run) while production read `09-06T10:00Z` — the
same morning, and the dev copy is the one a naive reader prints.
`qa_record_path` takes the path from the unit's own `WorkingDirectory`
(stripping systemd's optional-`-` prefix). `judge_qa` then adds the arm
qa cannot have: qa reads its record from inside the process that writes
it, so it alone cannot notice that the manager *started* a run whose
record never landed here. The unit's start time and the record's
timestamp are two independent facts about the same run, and the digest is
the only place both are in hand.

qa's parser is reused rather than reimplemented — `_load_state(path)` and
`_prior_run(state)` take the record as a parameter, resolved at **call**
time (a default argument would bind the module-load `STATE` and silently
defeat the suite's monkeypatch; that is how the first version broke 29
existing tests).

**A standing skip is not a partial run (2026-09-07).** The digest's first
QA line read `skipped [...] — NOT a full pass` off any non-empty skip
set — and `collect-skips` is SKIPPED on every run of a healthy box, by
the same design decision recorded above. So the line the autoloop reads
at every cold start carried that phrase every six hours, forever, on
green; and the day a *real* skip appeared it would still read `NOT a full
pass`, differing only in the contents of a list nobody could see change.
That is both halves of the defect: the fatigue `qa_collect_skips`
explicitly refuses to manufacture one layer down and `qa_prior_run`
refuses one layer up, reintroduced by their reader, plus the masking of
the signal it exists to carry.

`qa.STANDING_SKIPS` now names the exempt set, at the one site that
appends it (`COLLECT_SKIP_SECTION` — the literal is gone from all three
of qa's uses, so a rename cannot desync the producer from its reader),
and `judge_qa` partitions the record's skips against it. A standing name
is still **reported** — unread is not the goal — but as a parenthetical
that does not move the verdict: `clean (standing skip: collect-skips)`.
Only a skip qa did *not* expect makes the run partial, and it alone is
listed in the partial set.

The membership criterion, so a fifth skip is not quietly added to the
quiet set: `collect-skips` is the only section deliberately exempt from
`_skip_age_h`. Every other skip name means something could not be
MEASURED — `fade-window` and `batch-run-budget` need a readable journal,
`poly-universe` and `signals-fetch` escalate to FAIL after
`SKIP_MAX_AGE_H` — so their presence is news and this one's is not. A
test reads the `_skipped.append` sites out of `qa.py`'s source and pins
both the set and the constant-not-literal call, so a new standing claim
fails there rather than silencing itself.

**Unit drift — the second section, added 2026-09-06.** The unit-gate
pass named this successor: `test_systemd_units.py` greps the *repo's*
unit files, `test_systemd_verify.py` parses them, `promote.sh` copies
them into `~/.config/systemd/user/` and never looks back. Between two
promotes the installed set is owned by nobody. The obvious check is
`diff scripts/systemd/x ~/.config/systemd/user/x`, and it reports CLEAN
in three of the four states that matter. All four were measured against
a throwaway `hyxprobe-drift.service` — never a hyxlab unit:

| verdict | field | what a file diff sees |
| --- | --- | --- |
| `SHADOWED` | `FragmentPath` | clean — unit lookup walks a search path, so a copy in a higher-priority directory is what loaded. Both diffed files are correct; neither is running. |
| `STALE-IN-MEMORY` | `NeedDaemonReload` | clean — active unit, fragment edited without `daemon-reload`: `show` still reports `Description=probe` while the file says `EDITED BY HAND`. repo == disk, manager runs neither. This is what a promote whose reload failed leaves behind. |
| `DROP-IN` | `DropInPaths` | clean — `<unit>.d/*.conf` with `ExecStart=` + `ExecStart=/bin/echo hijacked` replaced the command outright, fragment byte-identical. A live practice on this box (`hylshi-watchdog.service.d`). |
| `DRIFT` | fragment text | the one state it does catch. |

Two measured complements keep either arm from being redundant: a drop-in
added *before* a reload reads `DropInPaths=` empty with
`NeedDaemonReload=yes`, so each covers the other's blind window; and an
**inactive** unit always reads `NeedDaemonReload=no`, because systemd
garbage-collects the unreferenced unit and re-reads the file on demand —
not a hole, since nothing stale is in memory there, and the text
comparison is the whole answer for those units.

The set is globbed to all **21 files promote installs**, not the 12
services `discover_units` returns: a hand-edited *timer* changes when
everything downstream runs and appears in no service. `INSTALL_DIR` is
asserted against promote.sh's own `cp` line, because if the destination
moved every verdict would silently become `SHADOWED` against the old
path — a checker crying wolf on a healthy box. An uninstalled unit reads
`SKIP`, not a match: `judge` already prints `UNLOADED` for it, and two
lines about one fact train the reader to skim. Twelve mutants red. First
run: **21/21 clean**, so its value is prospective.

Nine mutants red. A tenth defect was found by promote.sh, not by the
pre-commit run: the premise scan read raw text and matched the word
"webhook" in `health.py`'s **own docstring** — the file documenting the
measurement became its counter-example, and only once committed, since
`git ls-files` lists tracked files only. The scan now strips comments and
string literals and asks the question of *code*, which is the same
self-match trap the ops rules name for `pkill -f`.

**`KALSHI429` line (since 2026-10-28, mistakes #145).** The Kalshi
public-API budget is one bucket per host and two projects draw on it,
so a 429 count from this repo's journal is this repo's SHARE of the
refusals, not the bucket's state. The digest prints both ledgers on one
line over 24h: `[kalshi] ... HTTP 429` lines by unit from journald (the
poly sweep's `status 429` is Polymarket's bucket and is excluded), and
the sibling project's governor grant trace
(`~/.local/state/hylshi-research/public_api_governor.trace.jsonl` plus
rotations, one JSON line per `slot` grant and per `429`, each naming its
`caller` -- twelve jobs on 2026-12-04, the 5-minute `family_book_collector`
about half the grants; the row prints the top three and sums the rest,
mistakes #274), read as a file
-- never through the sibling's code -- with `host` printed only when
both are known. An absent trace prints as absent, an unreadable journal
as unreadable; neither is a zero. First live read 2026-10-28 08:50Z:
`hyxlab 1290 (collect 747, sweep 477, stream 41, breadth 25) | sibling
297 x 429 of 54462 requests | host 1587`.

## Running pieces

- `hyxlab-collect.timer` (systemd user, 5 min): `collect --once` —
  Kalshi focus top-of-book, NWS, Polymarket pairs (pairs still empty).
- `hyxlab-sweep.timer` (daily 06:10 UTC): `sweep --days 2` incremental
  (candles + trade tape per settled market), category allowlist
  (8 categories ≈ 2,240 series). **Sports/entertainment/politics stay
  excluded — USER-CONFIRMED 2026-07-08**: ~8.2k series that dominate
  settle volume, ~10× archive/sweep load, least strategy relevance;
  their live prints are still captured by the stream firehose. The
  allowlist is one line in `sweep.py` if ever revisited.
- `hyxlab-poly-sweep.timer` (daily 05:00 UTC): `poly_sweep` —
  Polymarket metadata + volume/liquidity series + watermarked price
  capture (~60d retention) + trade tails, volume-desc to $10k.
  Since 2026-10-17 every attach it takes on the collector's file (the
  watermark read and one `_flush` burst per batch, both through the
  `_open` wrapper under `charge_hold`) is summed on one `[poly]
  attach_wait: on hyxlab.duckdb N attaches ... held N for Xs` line after
  `done:`; first production line at the 10-18 04:15Z run (the 10-17 run
  started before the promote). `tests/test_hold_discipline.py` now also
  asserts the rule one level up: any unit whose ExecStart module attaches
  a live archive must publish `attach_wait_block` or be named in
  `UNIT_NON_PUBLISHERS` with its argument (only `collector.collect`).
  **The flush's cost is per flush, not per row** (2026-10-25, mistakes
  #138): the trades dedup reads all of `trades.market_id` (703M rows on
  the 10-24 backup) at ~7s whatever the batch size, and the staging in
  front of it was `executemany` at 80-240 us/row inside the hold. Since
  2026-10-25 `Store._stage_rows` binds a list per column (0.29s for 70k
  rows) and `FLUSH_MARKETS` is 100 (was 25; 775 flushes held the
  collector's file 8544.8s on the 10-25 run, worst 670.8s, one collector
  cycle skipped). Read the next done line's `flush_min` and `held N for
  Xs` against 166.8 min / 775 / 8544.8s; the QA budget stays 8.0h.
  **Since 2026-12-05 the trigger is rows, not enumerated markets**
  (`FLUSH_ROWS` 100,000 or `FLUSH_MARKETS` 1,000, mistakes #280; see
  "When a batch becomes a burst" below).
- `hyxlab-breadth.timer` (5 min, offset to :02,:07,... so it does not
  contend with the collector for `data/writer.lock` on the same minute):
  `collector.breadth --once` — one paginated `/markets?status=open` pass
  ranks the open universe by `volume_24h` and IS the snapshot, so top-N
  costs the same requests as top-1. `HYXLAB_BREADTH_CLOSE_WINDOW_H=24` is
  what makes it affordable: the unwindowed universe is >200k markets,
  almost all zero-volume parlay legs. **DEFAULT DISABLED in code —
  installing and enabling the timer IS the enabling act**, because it
  shares Kalshi's rate budget with the live trader. `Persistent=false`:
  a missed cycle is a missed instant, and replaying it at boot would
  stamp a stale quote with a fresh `ts`.
- `hyxlab-tradepass.timer` (daily 06:37 UTC, `AccuracySec=1s`; 06:35 until
  2026-10-17 -- ON the collector's :0/5 tick, which cost the collector's
  06:35Z cycle 9-15 x 429 retries and the band's slowest fetch six days of
  six, see mistakes #125): `collector.trades_backfill`
  — retro-pass over the trade tape, catching the gaps `sweep` leaves when
  a per-market fetch raises HTTPError and is swallowed. Since 2026-10-17
  every attach it takes on the collector's file (the flocked schema
  burst, the proven-empty mark, the pending read, one `_flush` per
  market batch) goes through `held_open`, and the run's whole exclusion
  prints as one `[tradepass] attach_wait: on hyxlab.duckdb N attaches ...
  held N for Xs` line after `done:` (the #96/#102 shape; `signals` was
  the previous instance). Expect `held` = 3 + flushes; the first
  production line, 10-17 06:35Z: 55 markets, 2 flushes, `held 5 for 6.5s
  in total, worst 5.5s`, 0 contended -- 5 = 3 + 2 as predicted; the
  collector's same-minute cycle read `wait_s 0.0` (its write landed after
  the pass closed), so the file cost it nothing and the API cost it 36s.
- `hyxlab-qa.timer` (daily 07:00 UTC): data-quality checks, both
  archives; FAIL lines land in the journal with exit 1. It watches
  tradepass through `qa_tape_coverage` (per-market persistence, plus a
  `TAPE_SWEEP_STALL_H` floor for "the sweeper itself is dead") and its
  wall-clock budget through `qa_batch_run_budget`. Breadth was NOT
  watched at all until 2026-09-04; it now has the collector's own pair —
  `breadth fresh (< 20 min)` and `breadth continuous over last 24h`,
  sharing `_check_continuity` with `snapshots` so a second 5-min writer
  cannot ship with a different window, anchor or budget. Both are guarded
  on the table being non-empty, so a deployment that never enabled
  breadth stays green rather than alarming about a deliberate choice.
  `nws_forecasts` got the same pair on 2026-09-04 (`nws forecasts fresh
  (< 20 min)` / `... continuous over last 24h`), and both halves are now
  shared helpers — `_check_freshness` and `_check_continuity`, the latter
  parameterised on the cycle column so `fetched_at` works like `ts`.
  **`snapshots` freshness is not a witness for the NWS pull**: the pull
  runs inside the collect cycle under a per-station try/except, so an NWS
  outage, a DNS failure or a station rename drops forecasts silently
  while snapshots keep flowing and every other archive check reads green.
  **And the table-wide pair is a check on the luckiest station**: the
  pull is five independent sub-pulls under five excepts, so one station
  failing on every tick leaves `max(fetched_at)` fresh off the other
  four (measured 2026-10-22: AUS pulled nothing for 19 ticks on a
  null-temperature period, mistakes #133). Since 2026-10-22 QA also
  runs `nws stations each fresh (< 20 min old)` — per-station
  `max(fetched_at)` over the stations that pulled inside 24h, stale ones
  named with their age; a station removed from the watchlist ages out of
  the owed set after a day. The parser side: `nws.get_daily_highs` skips
  a daytime period whose `temperature` is null (NWS serves one for the
  running period at times) and prints `[nws] {station}: {period} {date}
  temperature null, skipped` — the journal is the only witness that
  today's high was not pulled, since the archive records no absences.
  **The class, all three per-source loops (Kalshi series / NWS stations /
  Polymarket books):** `qa_collect_source_errors` (section
  `collect-source-errors`) FAILs any source past
  `COLLECT_SOURCE_ERR_MAX_24H` = 5 cycles in 24h, named with its
  exception class. Benign band 1 error/source/day; the 10-22 503 storm
  printed 9 per series and the AUS episode 21, so the 10-23 10:00Z QA
  FAILs this line on both until they age out (AUS 20:25Z 10-23). **Since
  2026-10-23 the archive is the witness:** `collect_cycles` holds one
  row per (cycle, source) -- `ts, source, name, n_rows, wall_s, error`
  (exception class, NULL when the fetch returned) -- written by
  `Store.insert_collect_cycle` INSIDE `write_cycle`'s one transaction
  (both the snapshots and the account, or neither; pinned by
  `tests/test_collect_cycles.py`, the arm that is red against a
  post-commit mutant being "a failing record rolls the snapshots back",
  NOT "a failing snapshot write leaves no record"), and carried through
  the spool (`spool.ROW_MODELS["sources"]`, `hyxlab.models.SourceResult`).
  So a Kalshi series with no open market is `n_rows 0, error NULL` --
  a quiet source, absent from the error map -- and one whose fetch failed
  is `n_rows 0, error 'HTTPError'`. `_archive_checks` reads the map under
  its hold (`read_archive_collect_source_errors`, keyed `nws AUS` /
  `kalshi KXLOWTNYC` / `polymarket books` exactly as the journal reader
  keys it) and the check prefers it, printing `[archive]` -- but ONLY
  when the table's first row predates the window, since a map over part
  of a window read as the whole passes the transition day over an episode
  the journal still holds (10-23 would have read the AUS 21 as clean);
  otherwise the journal scrape judges (`[journal]`), and an unreadable
  journal there is a SKIP. First `[archive]` read: 10-24 10:00Z. ~38 rows per cycle, ~11k/day.
  Not yet judged: a source quiet for a whole day (a watchlist series with
  no open market for 24h) -- the data to judge it now exists.
  **Since 2026-10-23 the Kalshi walk is PACED, not refused:** the
  collector's ~64 `/markets` requests per cycle (32 series x open+settled)
  went out back-to-back at ~18 req/s and drew 3-5 x 429 every cycle for
  48h, the FIRST 429 at 0.84-1.75s into every fetch and each later one
  5.0-6.4s after the previous -- the ladder's 5s fallback sleep plus
  ~0.8s of admitted requests, i.e. a ~15-20 request bucket read from the
  victim's side (#92), so ~85% of a 13.6-34.1s `fetch_s` was back-off
  (status 2026-10-23 03:15Z / 03:45Z, measured off `collect_cycles.wall_s`
  and `data/rate_limit_headers.jsonl` against the cycle walls, nothing
  else walking the key). `kalshi.set_pace(interval_s)` puts a floor
  between request STARTS, applied by `kalshi._pace()` immediately before
  EVERY `sess.get` in the module (the 429 ladder's GET, the trade tape's
  pages, the one-shot `/series`), under one lock so streamd's
  `to_thread` refreshes serialise; `collect --pace` (default
  `kalshi.COLLECT_PACE_INTERVAL_S` = 0.125s, 8 req/s, under every
  documented tier -- Kalshi's public docs say 10-20 read/s and the
  measured bucket fits 20/s) switches it on, so the walk costs ~8s with
  nothing refused. OFF by default (0.0), like `transport_budget=` makes a
  site name its unit: the sweep's 12.5h wall and breadth's 200-page walk
  keep their shape until the collector reading says what a floor costs.
  PER PROCESS by construction (#125): it bounds one process's burst, and
  two paced processes on one tick still sum past the bucket. The cycle
  line's `timings=` carries `pace_s` (seconds of `fetch_s` slept on the
  floor, `kalshi.pace_stats()['slept_s']`, reset per cycle) so the price
  is in the journal, not in the constant. The pre-registered clean
  reading (sweep idle: 0 x 429, `fetch_s` 8-12s, `pace_s` 6-8s) was
  owed to the 10-23 20:15Z run, whose sweep ran 19h and left no idle
  window, and was then carried unread for four days (the "documentation,
  not a deadline" rule). **Read 2026-10-27 14:15Z over two sweep-idle
  nights (10-25 16Z -> 10-26 06Z, 10-26 16Z -> 10-27 06Z): FALSIFIED.**
  With nothing else on the key but streamd's phase-locked walks (56 in
  the window, 0-2 retried 429 each, max 138.8s, none reaching a tick),
  the paced collector still draws 21-35 x 429/h = 1.8-2.9 per cycle (2
  of 168 cycles clean; distribution 1:40 2:62 3:46 4:11 5+:7), `fetch_s`
  17-25s, `pace_s` 3.3-4.7s, the first 429 at p10 2s / median 3s / p90
  6s into the walk = the ~15-20-request bucket at 8/s, uniform across
  the :00/:05/:10 tick phases (129/128/130) and 10-20s into the cycle
  for 60% of them. So the sink's SUSTAINED rate is below 8 req/s and the
  floor halved the refusals (3-5 -> 1.8-2.9) and the back-off share (85%
  -> ~60%) without clearing them. The sink cannot name the rate: the
  EXP-1333 header capture holds 195,354 organic 429s (150 MB, 1.3-3.6k
  per day, uncapped) and NOT ONE carries `Retry-After` or any
  `*ratelimit*` header -- every one is `X-Cache: Error from cloudfront`,
  an edge rule, so the ladder's fixed 5s is the only clock. Since 2026-10-27 the sink skips a 429 whose header keys are all in `kalshi.ROUTINE_429_HEADER_KEYS` (that CloudFront set) and still writes one carrying anything else, so it stops growing on the answer and stays armed for the question. Since
  2026-10-27 the cycle line's `timings=` carries `kalshi_req` (requests
  the floor paced) and `kalshi_429` (retried 429s), both reset PER CYCLE
  (`tests/test_kalshi_pacer.py`, red against a dropped reset), so the
  rate the floor must respect is 429s per request read off the journal;
  the floor is re-set from a day of those two numbers, not guessed.
  **Under the Kalshi sweep (06:10Z -> ~16-18Z) the same collector pays
  double, all three days measured (10-25/26/27):** 52-88 x 429/h =
  4.3-7.3 per cycle, `fetch_s` mean 31-56s (max 120s), 0 cycles over
  300s from it; the poly sweep hours alone (04-06Z) show nothing. From
  the other side, 65% of the sweep's own 429s (214 of 330 today, 279 of
  434 on 10-26) land inside the 60s after a collector tick, against 20%
  for uniform -- the two share one edge bucket and the sweep's candle
  ladder is unpaced. Cost to the sweep: 330-434 x 5s = 28-36 min of a
  9.2-12.5h run. NOT changed: a sweep that yields 45s per tick is +15%
  wall against a 12.5h budget touched twice in October, and the
  collector's loss is latency (+18s mean), not cycles. The collector's
  floor is the lever, once `kalshi_req` says what the bucket admits.
  **RE-SET 2026-10-27 20:15Z from 70 instrumented cycles** (30 sweep-idle
  17:50-20:15Z: 2000 req / 50 x 429 = 0.025 per request, 1.67 per
  cycle, 2 of 30 clean, `fetch_s` 8.3s + 5s per 429; 40 under the
  sweep: 0.078 per request, 5.47 per cycle). A token bucket of ~21
  requests refilling at ~2.6 req/s with the ladder's 5s sleep as the
  only clock fits every reading -- 10-23 at 18/s: first 429 at
  21/(18-2.6) = 1.4s (1.16s measured), 15 admitted per 5.84s sleep;
  10-27 at 8/s: first 429 at 3.9s (median 3s), 1.8 x 429 per 65-request
  cycle (1.67 measured) -- and a 10s sliding window is refuted (nothing
  leaves it 5.84s after a 1.16s burst, yet 15 were admitted). So
  `COLLECT_PACE_INTERVAL_S` = **0.35s, 2.86 req/s**: the walk drains the
  bucket at 0.26/s, ~6 of 21 tokens over its 22.75s. Pre-registered for
  the first sweep-idle night under it: >= 90% of cycles `kalshi_429 0`,
  `fetch_s` 22-25s, `pace_s` 15-17s; an idle mean >= 1 x 429 refutes the
  bucket and the next step is 0.40s, not another halving; under the sweep
  fewer than 5.47 per cycle and a fall in the sweep's own 429s (65% land
  inside 60s of a tick). Idle price: +6s deterministic wall per cycle
  against the 16.7s the refusals averaged; no lock is held while fetching.
  `tests/test_kalshi_pacer.py` (9; the every-`sess.get` arm red-verified
  against a tape-site mutant; the constant is pinned at 0.35).
  First sweep-idle night read (21:40-02:15Z, 10-27/28, 56 cycles):
  **48 clean = 85.7%, FAIL on the >= 90% line**; `fetch_s` 22.6-22.8 /
  `pace_s` 18.7-19.5 on clean cycles (the 15-17s band was mis-derived,
  corrected 20:55Z to 18-20s before the read), idle mean 0.18 x 429 per
  cycle, so the bucket is NOT refuted and 0.40s is not taken. The 8
  non-clean cycles cluster in the 23-01Z evening peak and 4 follow the
  stream's hourly-rollover snapshot burst (`books_added` +200-260 at
  :02-:07): the residual is the shared bucket drawn by other tenants
  (stream REST snapshots, `hyxlab-breadth` at `*:2/5`, the sibling
  `hylshi-family-books` on the same `*:0/5` tick), not the walk
  (mistakes #144). Residual price 50s over 56 cycles vs 182s for 0.40s.
  By-the-tick read, 2026-10-28 08:35Z (mistakes #145): the tenant is the
  sibling project's `hylshi-family-books.service` (`*:0/5`, a 150-175s
  Kalshi pass every 5 min at ~1.2 req/s, ~183 requests per pass, stdout
  NOT in journald; its governor trace at
  `~/.local/state/hylshi-research/public_api_governor.trace.jsonl` is
  the instrument). Same night: 14,619 sibling requests, 41 sibling 429s
  vs hyxlab's 18, 7 of hyxlab's 14 failing cycles paired with a sibling
  429 within 10s, and 7 sibling 429s in the 21-22Z hour hyxlab read as
  clean. One bucket per host; the stream's walk and `hyxlab-breadth`
  are not it. Timer coalescing (collector on the sibling's :13 wakeup,
  44/80 cycles) is measured NOT to matter: :13 starts fail 16%, :00
  starts 19%. Pre-registered candidate, not taken: collector at `*:3/5`
  (sibling idle :02:50-:05:00), >= 90% clean at the same 0.35s floor.
  QA COVERAGE IS NOW DERIVED, NOT HAND-KEPT — see below.
- `hyxlab-stream.service` (long-running, Restart=always, live since
  2026-07-07): `python -u -m hyxlab.streamd` — Kalshi exchange-wide
  trade firehose (~105 ev/s quoted since 07-07; re-measured 2026-09-18
  over 174h, median **136/s**) + orderbook_delta for watchlist series'
  open markets (median **96/s**; re-resolved hourly, reconnect re-seeds
  books) — **the two share ONE buffer, so what sizes it is the sum,
  median 249/s, p90 320, busiest hour 433** (`StreamStore.BUFFER_ROWS_PER_S`;
  quoting the trade channel alone mis-sized both buffer constants by 2.4x,
  mistakes #58); Poly
  books for the top-50 volume markets' tokens + any watchlist pairs
  + the watchlist's `polymarket_book_markets` (books only, condition
  ids resolved through Gamma; since 2026-12-02, first the ten Dec/Jan
  Fed-decision markets -- no pair claimed; the journal prints `N of M
  watchlist book market(s) open and resolved to tokens` when that
  changes) (hourly refresh). Flushes every 15 s;
  `--smoke N` for a bounded live test. **Watch disk**: observed rate
  extrapolates to low-single-GB/day; parquet rotation is the lever if
  it bites. Box uptime now matters — stream data is unrecoverable.
  **The flush backlog is measured** (2026-09-11, `data/stream_stalls.jsonl`
  + `qa_stream_stalls`). A flush that cannot take the archive's write lock
  holds its rows in RAM and retries; past `SPILL_CAP` the oldest go to a
  JSONL sidecar. Measured over the 7 days to 2026-09-11 (101 episodes):
  **median 15 s, 76 of them a single flush, tail 1756/1801/1876 s, and two
  of that tail hit SPILL_CAP** (34,691 and 286 rows spilled). The cause is
  a long-lived READ-ONLY reader — a duckdb read-only handle takes a shared
  lock the writer cannot get past, and `simulator.shadow` is the named
  holder in both. QA fails on the SPILL, never on duration: a stall inside
  the buffer loses nothing and multi-hour readers are legitimate -- **for
  as long as the daemon outlives the stall.** Since 2026-12-02 QA also
  fails on a buffer that DIED: an episode whose last ledger record is a
  plain `open` heartbeat followed by a daemon start (a kill writes neither
  `closed` nor a handoff). Under the disk floor nothing spills, so that
  was the only trace of 26 cgroup kills on 12-01/02 -- at least 173.8M
  rows by the last heartbeats -- and the spill-only verdict printed PASS
  (mistakes #266).
  **What a flush WRITES is the tables' row-group count, not its rows**
  (measured 2026-12-02 on a reflink copy of the Wed slot, DuckDB 1.5.2,
  `~/scratch/tmp/ckpt/ckpt_bytes.py`; `book_events` 19.6B rows / ~160k row
  groups, `stream_ticker` 2.9B / 24k, `stream_trades` 1.8B / 15k). Bytes
  written at connection close, by what the attach touched: nothing 0 MB;
  one row in `stream_heartbeats` (six row groups) 16-18 MB; ten rows in
  `stream_trades` 20 MB; TEN rows in `book_events` 76-93 MB; 105,000 rows
  in `book_events` 87-95 MB plus 10 MB of WAL at commit. The checkpoint
  rewrites the row-group metadata of every table the attach changed
  (~0.5 KB a row group) and the pointer list of the rest (the ~17 MB
  floor), so a production flush -- all three big tables -- writes ~123 MB
  beside its ~17 MB staged CSV: sampled live at 0.5 s, six flushes of
  132-152 MB `write_bytes`, 16-18 MB of each cancelled when the CSV is
  deleted. The daemon's `/proc/<pid>/io` over its 11.7 h run: 348 GB
  written, 39.5 GB cancelled = ~26 GB/h = **~630 GB/day reaching the
  device for an archive growing ~10 GB/day (x66)**, about a third of
  everything written to the NVMe since boot (2,588 GB in 40.3 h), and it
  grows ~2 MB a flush (~12 GB/day) per day of `book_events`. The same
  rewrite is STREAMHOLD's `close` seconds. It is NOT the host's IO stall:
  over 180 s at 46% `full`, 15% of the stall fell inside the flush windows
  (22% of the clock; 32% stalled inside them, 50% outside -- a sibling
  scope was reading 48 MB/s). The digest's `ARCHBURN` row carries the
  reading since 2026-12-02 (`hyxlab-stream.service wrote N GB to the
  device in the H h of this run (... GB/day ...): xR the ... its archive
  grew`). Priced against the DRIVE on 2026-12-04 (mistakes #273, the
  digest's `HOSTWEAR` row): the device took 5.74 TB in the 3.43 d since
  boot, 1.68 TB/day = 612 TB/year against a rated 1,200 TB over 5 years
  (Samsung 990 EVO Plus 2TB) -- 2.0 years from new at this rate. By
  top-level cgroup (`io.stat`): `user.slice` 64%, 36% charged to no
  cgroup (btrfs's own metadata, DUP, and log commits); the stream daemon
  is 62% of `user.slice`'s bytes, the largest single term. The head
  split's "a third of the bytes" is therefore ~450 GB/day off a 1.68
  TB/day device before any of the metadata share follows it. The lever is the archive's LAYOUT (a small head file the daemon
  flushes into, rolled into the big file once a day, makes the per-flush
  rewrite follow a day of row groups instead of the archive's), which
  moves every reader of `book_events` -- a design item, not taken.
  **Measured 2026-12-03 (reflink copy of the Wed slot, 6G unit, stable
  venv; `docs/plans/stream-head-split/proposal.md`): the split does not
  need a second file.** Rename the table to `book_events_base`, flush
  into `book_events_head`, and leave the NAME as a view (`UNION ALL`):
  the migration is 1.02 s and 16 MB with no row copied; a flush's close
  writes 16-26 MB against 115-133 and takes 1.10-1.30 s against
  1.96-2.07; a shadow-shaped poll holds 0.16-0.50 s against 1.41-1.47,
  because a cursor past the base's newest row prunes the base on its
  table-level statistics (with head rows INSIDE the base's time range
  there is no saving: 1.71-2.09 s). 54 sealed tables behind the view
  cost the plan 0.004 s, and a weekly roll is another rename (1.06 s).
  What is left, ~17 MB and ~1.1 s a flush, is the file's own floor (a
  separate head file: 3 MB, under 0.44 s). What it breaks: an UNFILTERED
  aggregate through the view loses the statistics fold -- `max(recv_ts)`
  75-79 s against 1.1, `count(*)` 52-55 s against 0.29 -- which is seven
  statements of ours in five modules, listed in the proposal; and old
  writer code on the new schema fails every flush (`INSERT INTO
  book_events` -> `CatalogException: book_events is not an table`).
  With the REAL flush (`StreamStore.flush_outcome`, 116,600 rows, one
  store instance before and after a by-hand split, no restart): hold
  1.14-1.20 s against 1.76-2.39 (load 0.05, commit 0.02-0.07 against
  0.38-0.43, close 1.05-1.11 against 1.33-1.94) and 41-44 MB written
  against 134-191, staged CSV included. Readers, writer and a by-hand tool
  (`collector.streamsplit --split | --roll | --unsplit`) are built on
  branch `stream-head-split`: the writer reads its insert target from
  the catalog on every load, so it runs on either layout; the tool takes
  the file's owner lock (EXP-1372 -- it runs on a stopped daemon's file
  or a copy) and its two rehearsals on copies of the real archive held
  1.23-1.38 s for the split, 1.10-1.27 s for a roll and 13.7-15.9 s in 8
  attaches for the inverse, row counts exact. The weekly roll inside the
  daemon is not built. Not merged; the live
  file is untouched.
  **What the archive's growth is made of, and what a RETENTION would do
  to it (measured 2026-12-02 20:40-20:47Z on reflink copies of the Wed
  slot in 6G transient units, stable venv, DuckDB 1.5.2; scripts and
  outputs in `~/scratch/tmp/ret/` and `~/scratch/tmp/stream_cost.py`; the
  copies are deleted).** Composition over 11-22..11-28, the last seven
  normal days (counts only): 497M rows a day -- `book_events` 419M (84%),
  `stream_ticker` 62.5M (13%), `stream_trades` 15.3M (3%) -- about 6.0
  GB/day of books at ~14.3 B/row and ~3.5 GB/day of ticker + trades at
  ~45: the two small tables are a third of the bytes. Books by series
  over the week: KXBTCD 15.2%, KXBTC15M 12.8%, KXNCAAFSPREAD 9.0%,
  KXNBASPREAD 5.0%, KXETH15M 4.7%, KXNBATOTAL 4.5%, KXNBAPTS 3.9%, all
  of Polymarket 3.4%; seven Kalshi series are 55%, sixteen groups 79% of
  111. Read a WEEK: on Saturday 11-28 alone KXNCAAFSPREAD was 28.4% and
  KXBTCD 4.1%. The ticker has no head (5,583 series, the top sixteen
  28.9%); trades are KXBTC15M 25.1% and KXMVECROSSCATEGORY 17.0%.
  Retention = `DELETE FROM book_events WHERE recv_ts < bound`, one
  transaction per bound, checkpointed at commit. (1) **Cheap in time:**
  54 chunks of 4.7M-314M rows took 1.9-4.7 s each and wrote 56-86 MB
  each, no WAL left behind; everything older than 30 days (5.33B rows,
  < 11-02) went in about 2.3 min of write attach in total. (2) **Bounded
  per transaction, not in total:** at `memory_limit` 3 GB a 314M-row
  delete passes (peak RSS 3.65-3.87 GB) and a 1.03B-row one raises
  `OutOfMemoryException: failed to pin block` and rolls back clean -- a
  retention deletes by the 6 h, never "everything older than". (3) **The
  blocks are freed INSIDE the file and reused; the file does not
  shrink:** `free_blocks` 58 -> 377,487 of 1,942,560 (92.2 GiB; 14.5
  B/row for rows before 10-21, 20.0 for 10-21..11-02, the pre-#178
  order) with the file at 509.23 GB throughout, and a 20M-row append
  after the deletes took 940 free blocks and left `total_blocks` where
  it was. So a 30-day retention on books alone stops the file growing
  for ~10 days (99 GB at 9.8 GB/day) and then holds the book share flat;
  it returns nothing to the filesystem. (4) **It is the flush and reader
  lever too:** on the retained copy (159.6k -> 116.4k row groups, -27%) a
  production-sized write attach (105,000 rows) closes in 1.09-1.14 s
  against 1.56-1.70 and writes 71-72 MB against 97-99 -- 0.61 KB a row
  group on both sides, no floor for the table touched -- and a bounded
  read attach holds 1.02-1.04 s against 1.17-1.19. NOT taken: deleting
  archived books is irreversible and the user's call, and the raw frames
  that could rebuild a window are 14 days deep. **All three tables at 30
  days (a third copy, 20:50Z):** `stream_ticker` (it begins 10-22) gives
  up 633M rows in four chunks of 68-196M (1.5-2.5 s, 27-30 MB each; 28.8
  GiB freed, 48.8 B/row) and `stream_trades` 1.28B rows in six of
  159-274M (2.2-3.0 s, 19-23 MB; 25.2 GiB, 21.1 B/row); with the books'
  5.33B that leaves `free_blocks` 599,389 of 1,942,576 -- **146 GiB, 31%
  of the file, reusable** -- and 328 GiB in use for the last 30 days
  (~11.7 GB a day). A production-shaped flush (105,000 book + 9,000
  ticker + 2,000 trade rows in one attach) on that copy closes in
  1.14-1.19 s against 1.71-2.07 on an untouched one and writes 74-77 MB
  against 126-141: -30% of the row groups (197.8k -> 138.9k) is -46% of
  the bytes, the ticker and trade tables' metadata being the heavier per
  group. Untested: where it would run (the daemon owns the file, so
  inside `streamd` or with it stopped), and a delete racing a flush.
  **A holder's refusal is retried once after 2s** (`LOCK_RETRY_SECS`,
  2026-10-27, EXP-1391): 263 of 273 closed episodes over 10-20..27 were
  the shadow's 20s read poll (kernel-measured hold p50 0.167s), each
  parking the buffer a full `FLUSH_SECS` behind a sub-second reader, and
  the rate doubled every ~2 days with event volume (17 -> 81/day, ~20
  min/day of archive lag). **The doubling stopped**: 10-30..11-08 the
  stream journal's `flush FAILED` lines run 114, 81, 146, 179, 151, 131,
  124, 142, 150, 150 per day -- a plateau, and the arithmetic of two
  independent periodic processes: the shadow's hold averages 0.36 s per
  20 s poll (`held_s_total` 8,697 s / 24,010 polls on its 20:12Z line,
  `held_s_max` 5.46 s) against 5,760 flushes/day, ~1.8% x 5,760 ~ 105
  expected; the observed 140-150 includes the hold's tail. Every episode
  closes on the 2 s retry (span 4-5 s, `spilled 0`), so the standing cost
  is ~5 min/day of archive lag and zero rows. A day that leaves this band
  without a `books_held` move is the finding; a day inside it is nominal. The flusher comes back in 2s after the FIRST
  refusal of an episode and returns to the period if that fails too, so a
  long holder costs one extra ~20ms attach attempt. The record carries
  `retry_s` when the early retry closed it; `qa._hold_phrase` reads a
  short single-fail span against that floor, not against `period_s`.
  **The sidecar drains in committed chunks** (`DRAIN_CHUNK_ROWS` 100k,
  byte-offset checkpoint `<sidecar>.done`) since 2026-10-07: the
  whole-file drain cost ~750 B/row resident, so a 1.69M-row sidecar
  OOM-looped streamd for 1h53m, 189 restarts each re-running the same drain
  (mistakes #112). Peak at 1.7M rows is now 378 MB, flat in sidecar size.
  **Poly volume is dominated by one market** since the 10-06 20:20Z restart:
  a token pair snapshotting its full book every ~1s, ~580k snap rows/h
  against ~8k/h before. The buffer fill rate is ~2x `BUFFER_ROWS_PER_S`
  while it stays in the top-50, so SPILL_CAP is ~12 min of firehose, not ~27.
- **Stream coverage expansion (branch `coverage-expansion`, 2026-10-23,
  promoted 2026-10-23 12:45Z).** Books for `kalshi_book_series` (books-only: the REST
  collector never reads the key) beside `kalshi_series`, sharded at
  `kalshi_book_shard_max` markets per connection (`collector/bookcov.py`;
  shards > 0 store `sid + idx * SHARD_SID_STRIDE`); the set follows
  `market_lifecycle_v2` and is edited in place with `update_subscription`,
  so a set change no longer reconnects (REST reconciliation every 15 min is
  the backstop). New exchange-wide tables `stream_ticker` and
  `stream_lifecycle` (KXMVE dropped unless `kalshi_{ticker,lifecycle}_include_mve`),
  gap channels `ticker`/`lifecycle`. Every Kalshi frame is also kept raw in
  `data/raw_frames/<date>/<HH>-<channel>.jsonl.zst` (`recv_ts\tconn\tframe`
  per line, stdlib zstd -- level 9 since 2026-11-11, measured -30% books /
  -33% ticker against level 3 on the wire's own files, mistakes #177). The
  insert path is now a staged CSV + `read_csv`
  (the stable venv has no pandas/pyarrow): FLUSH_ROWS_PER_S 7,100 -> 100,000.
  Buffer constants re-sized from a 10-min staging run (~4,200 rows/s):
  SPILL_CAP 2M (~8 min, memory-bound). Raw frames kept 14 days. Measured
  growth ~8.6 GB/day DuckDB (~19 B/book row, ~48 B/ticker row; since
  2026-11-11 each flush's book events are stored grouped by connection,
  `_book_order`, measured -31% to ~14 B/row on a real slice, mistakes #178; since
  2026-11-19 each flush's ticker rows are stored grouped by market,
  `_ticker_order` -- rebuilt in production-shaped 15 s flushes from the Thu
  backup slot, 49.9 -> 44.4 B/row at 14k rows a flush and 51.8 -> 41.1 at
  33k, where the 11-11 slice at ~9k rows a flush had read -6%; the ceiling
  is the sort WINDOW, 26.5 / 20.9 / 19.4 B/row at 1 / 5 / 20 min buckets,
  which a 15 s flush cannot reach. Measured the same pass on the Wed and
  Thu slots: the file has no free blocks (75 of 1,482,379), a day adds
  12.86 GB for 656.7M rows = 19.6 B/row blended -- book 544.2M at ~14.3,
  ticker 94.5M at ~49 (4.6 GB/day, a table with no reader in this repo),
  trades 17.6M at ~26 -- and the ticker table as written matches one bulk
  load of the same rows in arrival order, 48.0-49.1 B/row, so the per-flush
  checkpoint itself costs no compression) + ~8 GB/day
  raw -- the full-file hyxstream backup is unbounded at that rate.
  **Re-measured in production 2026-10-24 (mistakes #136):** `hyxstream.duckdb`
  43.99 GB at the 10-23 03:30Z backup -> 51.41 GB at 10-24 03:30Z (7.4 GB
  over the 14.75h since the 12:45Z promote) -> 59.53 GB at 20:20Z (+8.1 GB
  in 16.8h): **11.6-12.1 GB/day**, ~1.4x the staging figure; `data/raw_frames`
  18 GB in 31.5h = **13.7 GB/day**, ~1.7x, plateauing at ~190 GB after its
  14-day retention. Nothing in this repo deletes stream rows, so the DuckDB
  file is unbounded; /home had 960 GB free at 20:20Z, ~2 months at these
  rates before any backup churn. `qa_disk_headroom` now burns from the
  filesystem's own free-space series (`reports/qa/disk_free.jsonl`), not
  the rotation model. **The rotation is NOT x8 (measured 2026-10-25,
  mistakes #139):** `collector.backup` reflinks on btrfs, so the 14 slots
  hold 3.03 GB exclusive of 534.5 GB nominal (0.57%; stream slots 30-65 MiB
  each) -- dropping `hyxstream` from the rotation would free ~0.3 GB, not
  7x66 GB. The model's terms are now `live + backups (exclusive/span) +
  raw_frames` (`btrfs filesystem du -s --raw`; full copies only when it
  cannot measure): 10-25 reads `39 d` = `4.56 live + 0.51 backups + 17.58
  raw_frames`, with `raw_frames` the largest term until its 14-day window
  fills (~11-06, ~190-240 GB plateau). The filesystem burn is the WORST rate
  over every day-old sample in the 14-d window (a step shows from its
  first day and stays until it ages out), so the line also prints
  `(latest X GB/day over 1.0d)`, the youngest day-old sample's pace
  (`qa._fs_burn_latest`, 2026-10-28): read `latest` for what the disk is
  doing now, the max for the verdict. The model counts only this repo's
  files; the gap to the measured burn is the OTHER tenants of /home, and
  on 2026-10-28 (47.7 GB/day over the last day vs a 23.7 model) it was the
  sibling hylshi project's: its `hylshi-backup.timer` at 12:00Z writes
  ~7 GB/day (a 4.95 GB source tarball reflinked into two trees -- one
  physical copy -- plus ~1.7 GB of DB snapshots, `--keep 14`), its
  nightly parquet partitioning of OUR stream archive into
  `~/.local/share/hylshi-research/partitions/` ~4-5 GB/day (05:27Z step),
  and its `rfq/` recorder ~3 GB/day; the `fs_free_b` hourly series shows
  the two steps (7.0 and 5.3 GB) on a ~1.5 GB/h baseline. The capacity decision (stream
  retention purge, drop hyxstream from the 7-slot rotation -- now known to
  buy nothing -- or an off-box backup) is user-gated.
- **Raw-frame burn drift: the TICKER channel doubled on 2026-11-07/08
  (read 2026-11-09 02:15Z, no DB attached).** `data/raw_frames` per day:
  17-18 GB on 11-03..11-06, then 23.9 GB (Sat 11-07) and 26.1 GB (Sun 11-08);
  by channel the step is `ticker` 5.6-6.0 -> 10.6 / 11.8 GB/day, while `books`
  moved 10.6-12.1 -> 12.4 / 13.3 (the EXP-2070 series are books-only and the
  ticker subscription is market-wide, `subscribe_ticker()` with no filter, so
  this is NOT the series add). The step lands 11-07 13Z-16Z (0.16 -> 0.62 GB/h)
  and persists: 11-09 00-01Z read 0.68/0.62 GB/h against 0.50/0.40 on the same
  Friday hours, and the prior weekend showed no bump (10-31 5.9, 11-01 5.6).
  The stats counters agree: `kalshi_ticker` kept rose from 3-5M/h to 5-7M/h
  and `kalshi_ticker_mve_dropped` from 1-2M/h to 5-7M/h over the same hours.
  Sampled frame by frame from the files (stdlib zstd, `b'"KXMVE'` test):
  11-08 19Z 12.14M frames / 6,093 MB uncompressed (745 MB on disk, ~8.2x),
  50.3% KXMVE by count and 50.9% by bytes (508 B/frame vs 496 B); 11-06 19Z
  6.05M frames, 38.9% KXMVE; 11-01 17Z (that day's 0.64 GB spike hour) 9.77M
  frames, 74.7% KXMVE. So BOTH halves roughly doubled on the NFL weekend,
  and the KXMVE parlay half -- which `streamd` drops before DuckDB
  (`kalshi_ticker_include_mve` false) -- is ~half of a ~11-12 GB/day channel.
  Consequences: (1) QA's `raw_frames` term is the newest complete day, so the
  11-09 10:00Z headroom line will carry ~26 GB where the model had ~17, and
  since the oldest day is hard-linked by the sibling's lake (mistakes #164)
  the prune frees none of it -- the host's measured 41 GB/day net burn (3.4 d
  to the kubelet threshold at 02:15Z) includes this +8; (2) the kept half is
  also a DuckDB burn, ~7M rows/h x ~48 B = ~0.3 GB/h into `stream_ticker` at
  the Sunday peak; (3) the LEVER is raw scope -- not writing KXMVE ticker
  frames raw would cut ~3 GB/day on weekdays and ~6 on game weekends -- but
  the raw files are hard-linked into the sibling's lake, so their scope is
  the sibling's input and a USER/sibling decision, not this lab's to change
  unilaterally. Since 2026-11-09 08:15Z the digest reads the split: the
  `RAWFRAMES` line (`collector.health.raw_frames_line`, a `stat` per file,
  no attach) prints the newest complete day by channel against the median
  of the 7 complete days before it (a median that straddles a weekend lands
  on a weekday) naming a `STEP` on any channel over +50%, then the running
  day's CLOSED hours against the same hour files 1 d and 7 d back -- a step
  that holds against both is not a weekend effect. **Since 2026-11-13 the
  line compares only files as the writer left them:** the sibling's hourly
  `hylshi-raw-frames-recompress-d1` rewrites each closed day of this
  directory in place at `zstd -19 --long=27` (10-24..11-08 halved by
  11-13 02:32Z; mtime and name preserved), so a rewritten file is told by
  its zstd frame header (window 2^27 vs the writer's 2^21-22) and a
  rewritten file counts at the size the 5-min collector ledgered while it
  was still as written (`collector.rawsizes` ->
  `data/raw_frames_sizes.jsonl`, one line per closed hour file); a file
  with no ledger line is left out of the median or the clause says `NOT
  COMPARABLE` (mistakes #188). First reading, 08:30Z:
  `11-08: 26.1 GB (books 13.3, ticker 11.8, trades 0.9) vs median of 7 prior
  day(s) 17.4 GB (books 11.1, ticker 5.9, trades 0.8) -- STEP over +50%: ticker +100%
  | today through 07Z: 8.2 GB; same hours 1 d ago 9.9 GB: total -17% (ticker
  -26%); same hours 7 d ago 4.5 GB: total +79% (books +70%, ticker +112%)` --
  Monday 11-09 00-07Z ticker ran +23..+55% over the same Friday hours and
  ~2x the prior Monday, so the weekend step decays with a residual uplift
  (books +70% vs 11-02 is the EXP-2070 add, promoted 11-06). Read that line
  before calling any raw-frame step a weekend effect.
- **WS book adds, phase 1 (hylshi EXP-2070; merged + promoted 2026-11-06
  14:04:45Z by the user, stream restarted, shadow deferred).** 14 series
  appended to `kalshi_book_series` -- KXBALLONDOR, KXFEDDECISION, KXUECLGAME,
  KXUEFANLGAME, KXUELGAME, KXMLB, KXNFL1H, KXNFLTOTAL, KXNFL1QSPREAD,
  KXNFL1HSPREAD, KXLALIGABTTS, KXNFLTD, KXNFLPASSTDS, KXNFLPASSYDS -- books
  only, so the REST collector and the shadow universe (`kalshi_series`) do
  not move. Prediction (hylshi `research/ws-adds-2026-11-05.md`, fit on the
  97 booked series, LOO p50 x1.25 / p90 x1.59): 19.4M book rows/day,
  1.23 GB/day (p90 1.96), +1,614 open tickers, 18-19 connections, walk p50
  <= ~125 s. **First boot read (14:04-14:20Z):** `9636 open tickers across
  111 series on 20 connection(s)` (vs 7,644 on the last 97-series walk,
  +1,992 = 1.23x the census add on a Thursday with UCL/UEL/NFL game-day
  series open; one shard more than predicted, since 9,636 / 500 rounds up
  to 20); first walk `125.3s (14:18:00 -> 14:20:05), 9627 tickers`
  against a 24h pre-promote p50 105.3 / p90 119.8 -- AT the predicted
  bound, and it now ends ~5 s PAST the collector's :X5 tick, which the
  `RECONCILE_OFFSET_S = 180` design (V2-378) chose to avoid; the one
  overlapped cycle (14:20Z) paid `kalshi_429: 2, fetch_s 32.8`, inside its
  sweep-hour band. The pre-registered read for the 20:15Z run: :X5 cycles'
  `kalshi_429`/`fetch_s` vs :X0 cycles' over the post-promote hours; a
  :X5 excess moves the knob to ~170 (`HYXLAB_RECONCILE_OFFSET_S`, the
  research note's own lever), and no excess leaves it. **READ 2026-11-06
  20:15Z, CLOSED -- no excess, the knob stays at 180.** Sweep-hour arm
  (14:20-16:19Z, 12+12 cycles): :X5 mean 2.00 x 429 / fetch 33.2 s vs :X0
  2.25 / 34.1. Sweep-IDLE arm (18:30-20:15Z, the kalshi sweep's done line
  landed 18:30:01Z; 11+11 cycles): :X5 0 x 429 / fetch 22.7 s vs :X0 0 /
  22.8 -- identical to the tenth of a second, with every walk's last 5 s
  overlapping the :X5 tick. The REST collector's cost on the shared
  budget is the sweep's, not the walk's (#146's shape again). Book-event rate
  4,593/s over the first full 5-min interval vs 4,223/s pre-promote the
  same hour (+9%, within the venue's hour-to-hour swing; yesterday's boot
  with 97 series ran ~6,700/s at this hour). anon 237 MB, `arena_mb`
  58/73, `sock_throttled` 0, `raw_dropped` 0, `raw_errors` 0. Remaining
  checks (the note's list): the sibling's `tools.collector_pass_budget`
  headroom p50 over a post-promote-only window (its 24h read at 14:15Z,
  mostly pre-promote: -0.8 s to the trade line); Sunday 11-08 peak 5-min
  book rate vs the 14.2k mean / 29k upper (phase 2 waits on it) -- **READ
  2026-11-08 20:30Z, with the late slate (21:25Z kickoffs, SNF 01:20Z)
  still to land: the two arms of the prediction DISAGREE.** (a) The
  LOAD arm holds: peak 10-min frames/s from `raw_written` deltas 16,103
  at Sun 02:55Z (Saturday night, NOT the NFL window) and 15,119 at the
  18Z kickoff hour, vs the model's 14,164 mean / 28,956 upper -- 1.14x
  the mean arm, 0.56 of the upper; peak book events/s 12,495 (5-min);
  anon 376-406 MB all day (`rss_anon_mb`), far under the 1.45 GiB mean
  arm; `sock_throttled` 0, 0 GAP lines in the 18-20Z peak. (b) The
  ROWS arm is blown: one ledgered 6.45 s read-only attach (bounded on
  `recv_ts`, `split_part(market_id,'-',1)` as the series) over the 24h
  11-07 20:16Z -> 11-08 20:16Z found **43.3M book rows for the 14 added
  series, 2.2x the 19.4M/day prediction and 1.4x its p90 (x1.59), with
  only two in-game hours in the window** -- 520.0M rows total (99% of
  the counter's 525.4M events over the same span), so the add is 8.3% of
  the day's rows. By hour: Saturday night 0.13-0.28M/h (0.4-0.7%),
  Sunday pre-kickoff 12-17Z 0.6-4.1M/h (8-25%), **18Z 12.47M (39.1% of
  the hour), 19Z 9.82M (36.0%)** -- KXNFLTOTAL 4.36M, KXNFL1HSPREAD
  2.66M, KXNFLTD 2.33M, KXNFLPASSYDS 1.37M in the 18Z hour. Why the arms
  disagree: the load model prices TOTAL frames (the added series are a
  minority of the weekend-night peak, which other series drive) while
  the rows fit priced the add from manifests (ticker rows, prints) and
  cannot see in-game book CHURN -- a 1H spread or TD-scorer book
  re-quotes on every snap. A full NFL Sunday (~9 in-game hours at
  10-12M/h) puts the add near 80-100M rows / 5-6 GB on game day alone,
  i.e. the rows-per-series x1.59 p90 is a weekday multiplier. **For the
  sibling's phase 2 gate** (hylshi `research/ws-adds-2026-11-05.md`
  §4, "after one weekend read"): the load arm says go, the rows arm says
  the NFL in-game series (KXNFL1HTOTAL, KXNFL1QTOTAL in phase 2) will
  each cost several x their fit on Sundays; price them on this read, not
  on the manifest fit. Disk: +2.75 GB in this 24h at 63.4 B/row, ~6% of
  the HOSTFS gross burn (47 GB/day) -- not the disk driver. **Late-slate read 21:23Z (1.01 s ledgered attach, landed
  between flushes, no stall entry):** 20Z 7.66M added of 28.63M (26.8%;
  KXNFLTOTAL 4.04M, KXNFLTD 1.85M, KXNFLPASSYDS 1.47M), 21Z first 22 min
  2.15M of 9.16M (23.5%) as the 21:25Z games kick off -- so the in-game
  share holds at a quarter to two fifths of every NFL hour, and the
  18-20Z total for the add is 29.95M in three hours, 1.5x the whole
  daily prediction; peak 10-min frames/s 12,101 at 20:05Z, anon 378-396
  MB, 0 GAP/WARNING 20-21Z. The 21Z-05Z remainder is the 11-09 02:15Z
  run's read if wanted (one bounded attach); the next
  partition nightly's manifest rows within x1.59 of the JSON; a week of
  `tools.disk_ledger` (<= 2 GB/day up); shadow events/poll unchanged. The
  hylshi dated-subscriptions row (`lake/subscriptions_dated.jsonl`,
  `applies_from 2026-11-06T14:04:45`) is committed there.
- Initial 60-day retention capture COMPLETE 2026-07-07: 35,144 markets,
  2.6M candles. `python -m hyxlab.sweep --doctor` = health check for
  BOTH archives (includes mirror tripwire + stream counts/size).
- Backfills: `python -m hyxlab.backfill` (Kalshi candles + IEM).
- Migrations: `python -m hyxlab.migrate` (numbered, schema_meta-gated).

## Gotchas

- **A batch unit's wall clock does not tell you whether it worked**
  (EXP-1351, 2026-08-22). systemd emits `Consumed ... over ... wall
  clock time` for FAILED runs exactly as for successful ones, so any
  check that reads duration alone is blind to aborts — and blind in the
  dangerous direction, because an abort TRUNCATES wall clock and makes a
  dying unit look further inside its budget than a working one. The
  sweep's designed `ABORT after 25 consecutive series errors` (exit
  75/TEMPFAIL, "venue degraded; watermarks intact, next run resumes")
  is a normal, expected event on a bad venue night, so this is not a
  rare path. `qa.read_batch_runs` now reads the outcome lines that
  precede the cgroup accounting into `BatchRun.ok`; judge budgets on
  healthy runs only.
- **An aborted sweep makes the NEXT run long.** 08-20 aborted 1h21m in
  at 600/3458 series (7,744 of ~46,000 markets); 08-21 then ran 14.64h
  against a 12.5h budget with 2h15m CPU, near double the usual 1h15m,
  carrying the backlog. 08-22 came back at ~9.6h. So a post-abort breach
  is catch-up, NOT a stale constant — re-measuring the budget upward to
  "fix" it bakes a one-off in and blinds the check to real drift. QA
  attributes this automatically now. The tail risk worth watching: the
  sweep starts 06:10Z and the fade window opens 23:00Z, leaving 16.83h;
  the catch-up run used 14.64h of it, so a deeper abort on a heavier day
  could push a catch-up run into the live window.
- **So does a slot the host was off for.** No run fails, `Persistent=`
  fires the slot at boot, and the run walks everything closed since the
  last one: the Kalshi sweep started 11-23 17:40Z (59.5 h after the prior
  start) ran 15.51 h over 86,558 ladder markets and the one started
  11-28 18:58Z (36.8 h) ran 13.11 h over 72,587, against 52.6-63.7k and
  9.6-11.3 h on its slot, at an unchanged 0.45-0.48 s a market. Since
  2026-11-29 QA certifies a breach that started 30 h or more after the
  prior run's start as `catch-up after a missed slot` -- FAIL once,
  WATCH after, the abort class's rule (mistakes #256).
- **And one catch-up run does not finish a backlog the per-series
  budgets cut.** After the 11-30 and 12-01 aborts the 12-02 run walked
  94,593 markets in 15.82 h and still left 7 series `TRUNCATED`, 294.8 h
  of close-time behind between them; the 12-03 run, on its own slot
  behind a run that exited 0, cut five of the same seven again (177.1 h
  between them; KXXRP and KXXRPD caught up) and ran 15.58 h over 93,976
  markets. The walk is the wrong thing to watch while series sit at their
  budget (every run walks the same budget-shaped total); the frontiers
  are what move: KXETHD closing 6.6 h a day, KXSOLD/KXSOLE 12, the daily
  batch series (KXNASDAQ100U: one 2,800-3,200-market batch a run against
  a budget of 2,000 cut at a whole close-time) only on the weekend's
  empty days. Since 2026-12-03 QA certifies an over-budget run as
  `catch-up carried over` when the run before it exited 0, was itself a
  certified catch-up, left a backlog, and this one left fewer hours of it
  (`qa.run_backlog`: the summed frontier lag of the series a run cut,
  from `sweep_log`, read inside the archive hold) -- FAIL once, WATCH
  after. A run whose hours owed do not fall gets no clause: that is a
  stale budget, repaired at `sweep.SERIES_MAX_MARKETS` or the constant
  (mistakes #271).
- **2026-12-04: the sweep's unit of cost is no longer the market
  (mistakes #277). Read this before the model in the next bullet, which
  describes every run through 12-04 and none after.** Until then
  `sweep_series` made one candlesticks request per settled market, and
  the wall was `~0.45 s x markets`: on 12-04, 77,559 of 83,385 requests
  and 576 of 783 min went to 35 ladder series. Kalshi's batch endpoint
  (`GET /markets/candlesticks`, venues.md) answers up to 100 markets
  and 10,000 candles a request at the rate-limit charge of one, so
  markets with IDENTICAL `(open_ts, close_ts)` -- a ladder event's
  100-300 strikes -- now share a request (`sweep.BATCH_CANDLES`,
  `sweep.batch_ahead`, `collector/venues/kalshi_batch.py`). A lone
  market, a window too long to share (past ~5,000 hourly periods), a
  refused batch and any market a batch did not answer for still go
  through the per-market request; the tape rule is unchanged (a tape is
  fetched unless the candles prove it empty), and the pause now follows
  each REQUEST rather than each market, so the request rate is never
  above what it was.
  **Rehearsed live, both arms into scratch archives, 20:22-20:54Z**
  (`--refetch-from/--refetch-to` windows on KXETHD 2 h, KXHIGHNY 6 d,
  KXBTCD 1 h, KXFED 90 d, KXNASDAQ100U 1 d, KXSOLE 1 h; 3,941 markets):
  `candles` 108,224 rows, `trades` 77,492, `markets` 3,941,
  `trades_swept` 3,941 -- zero rows in either arm alone on every data
  column (`sweep_log` differs in KXFED's purge-horizon floor, which is
  the clock). Wall 1,718 s per-market against 202 s batched; by series
  0.402 -> 0.030 s/mkt (KXETHD), 0.429 -> 0.038 (KXNASDAQ100U, 2,800
  markets in 28 requests), 0.436 -> 0.021 (KXSOLE), 0.459 -> 0.096
  (KXBTCD), and unchanged where the tape is the cost (KXHIGHNY 0.93 ->
  0.79, every market traded; KXFED 1.79 -> 1.79, 11 markets each past
  5,000 periods, none batched). 46 batch requests served 3,930 markets,
  0 sent back; all 13 of the rehearsal's 429 retries were in the
  per-market arm.
  **What the first production run should read (06:10Z 12-05), with the
  arithmetic:** the ladder class is batches plus tapes -- ~780 batch
  requests (~7 min) and the ladder's share of the ~16,500 tapes the
  candles do not prove empty (12-04: 83,385 fetched - 66,917 skipped) at
  ~0.45 s each, ~60-120 min -- against 576; `small` (~164 min, a listing
  request per series) and `dense` (~43 min, KXBTC15M's tape pages) do
  not move. So `elapsed_min` ~270-330 where 12-04 read 783, a done line
  near 10:40-11:40Z, the ladder class at 0.04-0.10 s/mkt, and
  `candle_batches` on the done line with `fallback_markets` at or near 0
  (anything else is the venue changing under us: read the `candle batch
  of N refused` lines). The progress line's ETA is weighted by the
  PRIOR run's per-series walls and will over-read by hours on that first
  run. Not changed, on purpose, until three such runs are read: the
  12.5 h budget (`qa.BATCH_RUN_BUDGET_H`), the 2,000 / 8,000 per-series
  market budgets (they bound TIME at the old rate -- a truncated series
  could now take its whole backlog in one run), and the KXHYPE/KXHYPED
  untraded skip (#179 gave up quote-only candles to save 65 min a day
  that is now under a minute). `sweep.BATCH_CANDLES = False` is the way
  back.
  **The sweep also reads the venue's rate-limit bucket now (same day,
  `sweep.BucketGauge`; the bucket itself is in venues.md):** the done
  line's `bucket` is `{n, min, mean, under_100, under_300, refused,
  no_header}` over every response of the run's session, and each
  progress line ends `bucket min N mean N of 600 over N (N under 100, N
  refused)` for the stretch since the line before -- the level of the
  HOST's bucket just after one of our requests, so `under_100` counts
  the moments the next request from anyone on the box, the collector's
  `/markets` included, was about to be refused. First live reading
  (21:16-21:17Z, scratch): a ladder window `min 506 mean 548`, then a
  weather series whose 30 tapes ended one second into the 21:17:00Z
  breadth tick, `min 37 mean 306` -- whose draw the 37 was is not
  attributed. What the
  batch does NOT change is the sweep's request RATE inside its hours
  (tapes run back to back at the same 0.35 s pause), so the collector's
  429s per sweep-hour should stay at 17-40; the sweep's hours fall from
  ~13 to ~5, so the collector's day should fall from 395 (12-04) to
  about 150-200 (5 h x ~25 + 19 h x ~3). The lever that reading opens,
  not built: a sweep that waits while `remaining` is low yields the
  bucket to the 5-minute cycle it cannot backfill, and may run faster
  than 0.35 s when the bucket is full -- thresholds from the first
  runs' tags, not from a guess.
- **A healthy sweep's wall is the venue's OPEN-MARKET COUNT, not drift
  (measured 2026-10-15 over 14 healthy runs 09-27..10-14):**
  `wall_min = 97 + 8.4 x (markets / 1000)`, r = 0.89, residual sd 23
  min -- 0.50 s per market, which is `CANDLES_PAUSE_S` 0.35 plus
  ~0.15 s of request latency, times one candlesticks request per
  market. The 12.5h budget is therefore crossed at ~77,800 markets,
  and 10-14 swept 74,681 in 12h28m (748.4 min, +28 residual), one
  minute inside it; 10-09..10-13 swept 59-72k in 10.3-11.3h. The count
  is Kalshi's 15-minute/hourly crypto and index ladders -- on 10-14
  KXSOLD/KXSOLE/KXETH/KXETHD ~7.2k each, KXHYPE 4.9k, KXBTC/KXBTCD
  ~4.5k, KXHYPED/KXNASDAQ100U ~2.8k -- so a day the venue lists ~3k
  more of them breaches, and the breach would be filed as a
  `stale_budget` FAIL that keeps failing. Rate limits are NOT the
  driver: 429 retries fell 2,701/day (10-06) to 525 (10-14) while wall
  rose. This answers the question `BATCH_RUN_BUDGET_H`'s comment left
  open in August (8k-budget backlog or steady state?): steady state,
  proportional to the listing count, with ~4% headroom at the 10-14
  count. The constant stays until a healthy breach is read -- a
  breach IS the finding the check exists to print -- and the response
  to one is a per-market cost or a category decision, never a
  budget bump (the fade-window clearance has 4.3h to spare, so the
  bump would be free and would say nothing).
  **Re-read 2026-10-30 over the 16 done lines 10-14..10-29:** the
  model holds on every healthy line (residual -11..+46 min; the 10-23
  06:10Z -> 10-24 01:19Z coverage-expansion catch-up is +115, the one
  outlier, and it ages out of QA's window 10-31). Something moved on
  10-26 that nobody attributed: CPU per market 0.075-0.083 s on the
  13 runs through 10-25 -> 0.056-0.064 s on 10-26..10-29 (disjoint
  sets, -25%), the run's `attach_wait ... held` total on hyxlab.duckdb
  2,846-3,215 s -> 2,139-2,381 s (-25%), worst hold 100-132 s -> 60-94
  s. Cause: `577c59a` (promoted 10-25 14:32Z, after that day's sweep
  had started) replaced `executemany` staging with `Store._stage_rows`
  inside `insert_new`, which `insert_candles`/`insert_trades` share
  with the poly sweep it was measured for -- the kalshi sweep got the
  saving unannounced, and 10-26 was its first run under it. Wall per
  market moved only ~0.02 s (0.605-0.630 -> 0.579-0.601) because the
  wall is the 0.35 s pause plus latency, not CPU: refit on 10-26..10-29
  `wall_min = 63 + 8.88 x (markets/1000)`, r 0.99 (10-14..10-21 alone:
  `58 + 9.40/1k`, r 0.99), 12.5h ceiling ~77.4k markets vs ~73.7k on
  the pre-change fit. The constant stands (reports.md: no retuning
  without a healthy breach); the series count grew 3,910 -> 4,102 in
  16 days while markets/run stayed 53-75k, so the ceiling is still ~4%
  above the worst day seen (10-24, 75,269).
  **Verified 2026-10-30 18:08Z, the first done line after the re-read:**
  73,470 markets, `elapsed_min 718.0` vs fit 715.4 (+2.6 min, inside
  the 583-748 band), CPU 0.0586 s/mkt. The `held` total was 2,579.6 s,
  ABOVE the 2,139-2,381 s band written above -- because that band is
  a TOTAL and today's count is the largest in it. Read the hold as a
  RATE: held/market 0.0506 s pre-change (10-25) -> 0.0336-0.0378 s on
  10-26..10-30 (today 0.0351), -30%. The per-market band is the one a
  bigger run cannot breach by being bigger; a reading outside
  0.033-0.038 s/mkt is a finding, a bigger total is not.
  **The ceiling has a time derivative (read 2026-10-30 from
  `sweep_log` first-seen dates, read-only):** the series count is
  3,897 (10-10) -> 4,102 (10-30), +205 in 20 days, ~10/day (36 on
  10-30 alone: 22 `KXRAIND*` daily per-city rain + 12 `KXSNOWXMAS*`,
  weather families shaped like `KXHIGH*`; 13 on 10-29, a `KXCOFFEE*`
  15M/D/H/EOY family that has settled 0 markets in two runs -- NOT a
  ladder yet; if it grows a KXSOLD-shaped book it is +50 min/run and a
  category decision). Of today's 4,102 series, **3,846 (94%) settled
  ZERO markets** and still cost one listing call each -- MEASURED
  from consecutive `swept_at` differences (rows are written in sorted
  order, so the difference is the series' wall): median 0.54 s (p10
  0.52, p90 2.49 -- the 429-retry tail), mean 1.03 s, **66.3 min of
  the 718 (9%)** enumerates series with nothing to fetch (10-25: 3,912
  such series / 77.5 min; 10-26: 3,874 / 65.8 -- the 577c59a cut is
  visible here too), and every new series joins that term for good.
  So the intercept grows ~10 s/day (10 x 1.03 s), ~5 min/month, i.e.
  the 12.5h ceiling falls ~580 markets/month: the worst count seen
  (10-24, 75,269 -> fit 731.4, 18.6 min under 750) breaches on series
  growth alone around 2027-02-15 at this rate, with no change in the
  market count. (The small class's "~1.2 s/series" fit intercept above
  is the mean over 429 tails and the 1-9-market series' own fetches;
  the zero-market floor is the 0.35 s pause plus one round trip.) The response then is the one reports.md
  prescribes (per-market cost or a category decision -- e.g. skipping
  the listing call for a series with no open market at the prior run,
  which needs its own no-lookahead argument), never a budget bump.
  Re-read the first-seen histogram when the small class's `s/ser`
  moves off 1.8-2.6 at a flat market count.
  **The ladder class has its own derivative (read 2026-10-31 08:20Z
  from `sweep_log`, two read-only attaches of 0.16 s / 0.18 s, the run
  still at series 744 of 4,120):** today's first 744 series carry
  11,844 markets vs 10,353 for the same series on 10-30 (+1,491, +14%),
  and the sweep's own ETA at the 700 mark read `~751 min left` (x1.16)
  -- a 13.9h projection against the 12.5h budget. Attributed in full:
  (a) the crypto ladders are a per-HOUR rate times the window between
  the prior run's watermark and this listing -- KXBTC settled 4,028 on
  a 22h window (10-29), 4,028 on 10-30, 4,374 on a 24h window today,
  ~183 markets/h on both ends; KXBNB/KXBNBD 1,540/1,615 -> 1,850/1,805
  the same way -- so a `n_markets` step on a ladder is read against
  `max_close - min_close` BEFORE it is read as listings (+846 of the
  +1,491 is this, and it is not growth). (b) The five Treasury-yield
  hourly ladders `KX{2,5,7,10,30}YRRATEH` ARE growth: ~250 markets on
  10-21 (above), 0 on 10-26, 210-233 each on 10-27 (a 3-day window,
  ~70/day), 294-343 (10-29), 200-420 (10-30), 490 each today on a
  24h weekday window (~20/h; +610 of the +1,491, 2,450 markets in the
  family = +18.6 min/run at the ladder rate 0.456 s/mkt, vs ~+8 min
  at their 10-27 size). KX5YRRATE15M is flat at 48-57. Projection for
  tonight's done line: ladders 68,472 (10-30) + ~1.5k here + whatever
  the other 24 ladders' windows add, ~75-77k markets -> fit 729-747
  min vs the 750 budget, i.e. the done line (~18:15-19:15Z, lands in
  the 20:15Z run) is at the band's edge; a breach would be HEALTHY
  (ladder s/mkt flat at 0.449-0.456 on 10-28..10-30, small 2.20-2.31
  s/series, dense KXBTC15M ~40 min) and is the listings breach the
  paragraph above prescribes a category decision for -- the candidate
  is the rates family (weekday-only: a Saturday window should settle
  ~0 on 11-02's run, which is the cheap test of whether it is a market-
  hours ladder or a 24h one), never a budget bump. Read the done line's
  `wall by class` ladder markets against 68,472 and the ETA's x-factor
  against the window lengths first.
- **Where the sweep's wall goes, per series (measured 2026-10-16 from
  `sweep_log.swept_at` differences -- each series writes its row in its
  own closing burst, so consecutive gaps are per-series wall; the method
  reproduces the 10-15 done line, 655.4 vs 655.7 min).** 10-15 run:
  16 series over 10 min = 420.5 of 655.4 min (64%) for 50,327 of 64,026
  markets (79%); crypto families (BTC/ETH/SOL/BNB/DOGE/XRP/HYPE/CRYPTO)
  399.7 min (61%) for 44,653 markets. The big ladders are a FLAT
  0.43-0.52 s/market (KXETHD 5,440 mkts 40.4 min; KXSOLD/KXSOLE 5,475
  each 40.0; KXETH 38.8; KXBTCD 33.4; KXBTC 30.2; KXPLATINUMH 23.5;
  KXNASDAQ100U 22.4; KXHYPED/KXHYPE 22.2/19.4 truncated at budget) --
  so for them wall IS listing count, as the paragraph above says. The
  exception is the 15-minute family, which costs per PRINT, not per
  market: **KXBTC15M 44-51 min on every run 10-11..10-15 for 91-98
  markets (27.8-31.8 s/market)** -- 13-14 mid-series flushes of ~275k
  trades = ~3.5-4M prints a day for ~96 fifteen-minute markets, 7% of
  the run's wall for 0.15% of its markets; KXETH15M 7-9 min (4.6-5.3
  s/mkt), KXGOLD15M 7-8 (4.7-5.1), KXXRP15M 4.5-6.8 (3.3-4.2), KXSOL15M
  3.7-5 (2.6-3.1), KXDOGE15M 3-4 (2.0-2.6); the family 92-115 min/run
  since 10-11 (23-30 before it). Per run 10-09..10-15: 678 / 639 / 617
  / 653 / 676 / 748 / 655 min. **The 10-11 step is the TRUE cost
  arriving, not a regression**: KXBTC15M cost 0.8-2.0 min on 10-06..
  10-10 with the same 91-96 markets because those were the 429-storm
  runs (28,562 / 20,105 / 17,933 / 2,286 / 2,836 sweep 429s) in which a
  mid-tape 429 restarted the tape, so its ~3,500-page tape never
  completed -- the journal has ZERO `KXBTC15M mid-series flush` lines
  on those five days against 12-13 on 10-03, 10-04 and every day from
  10-11. `b6971c5` (resume the refused page) and `edba964` (pace pages
  at the caller's 0.35s) on 10-10 made the tape complete again from the
  10-11 run, at the paced price: ~3.5M prints / 1,000 per page = ~3,500
  pages x 0.35s = 20 min of pacing alone, ~47 min with the fetches
  (10-04, unpaced, was 21.2 min for the same 12 flushes). VERIFIED
  2026-10-16 from the journal alone: the 10-16 run's 13 `KXBTC15M
  mid-series flush` lines sum to 3,559,822 prints before the closing
  remainder (<250k), i.e. 3.56-3.8M prints / ~3,600-3,800 pages; the
  flushes land every ~3.3 min for ~270k rows = ~1,370 rows/s, so a page
  costs ~0.73s -- the 0.35s pause plus ~0.38s of fetch, about half each.
  The tape's cost is therefore not reducible below ~23 min by any pacing
  change; only skipping or truncating the tape moves it. The five
  storm days' BTC15M prints were recovered by `hyxlab-tradepass`, which
  drained the 51,777-market backlog at 11.9M / 11.3M / 11.5M prints per
  run on 10-10..10-12 and has been at 49-94 pending since 10-13. So a breach has two candidate responses
  and the attribution line tells them apart: a per-market cost (the
  BTC15M tape, ~50 min = 6.7% of the 12.5h budget, more than the ~4%
  headroom the 10-14 run left) or a category decision (the crypto
  ladders, 61% at the flat rate). Neither is taken until a healthy
  breach is read. The sweep now prints `[sweep] wall attribution: top 5
  of N series = X of Y min (Z%): TICKER Mmin/N mkts (R s/mkt), ...` at
  the end of every run and carries the same five in `totals["slowest"]`
  (`collector.sweep.wall_attribution_line`; first production line at the
  10-17 06:10Z run, expected to name KXBTC15M at ~30 s/mkt beside four
  ladders at ~0.45). **10-16 done line: 740.5 min for 73,245 markets**
  (12h20m; 9.5 min under the 750-min budget, the second run in three
  inside 10 min of it; the 10-15 fit `97 + 8.39 x markets/1k` predicts
  711, residual +29 min, 1.3 sd, after +22 on 10-15 -- two positive
  residuals in a row, so the per-market rate may be edging up from 0.50
  s; the 10-17 attribution line is the read). Budget crossing at the
  fit is ~77.8k markets; the 10-14 run swept 74.3k. **Decomposed by
  hand-differencing `sweep_log` over 10-14 / 10-15 / 10-16** (read
  20:58Z 10-16): the 33 ladders (>= 200 markets, BTC15M aside) cost
  528 / 454 / 538 min for 69,536 / 59,847 / 68,773 markets = 0.456 /
  0.456 / **0.469** s/mkt; the ~3,900 small series a flat 170 / 154 /
  156 min at 2.4-2.6 s/series (the fit's intercept); KXBTC15M 49.8 /
  46.9 / 46.6 min at 30.4-30.9 s/mkt. So the 10-16 residual is a +2.9%
  ladder rate on one day, carried by KXSOLE and KXETH (0.44 -> 0.47)
  while KXSOLD/KXETHD held 0.43-0.44 -- one day, not a trend; the
  attribution line reads it daily from 10-17. Budget headroom restated
  on the ladders, which is where the listings grow: 750 - 156 - 47 =
  ~547 min for ladders = ~70k ladder markets at 0.469 s; 10-14 swept
  69.5k of them. ~2% headroom, not the linear fit's ~4%.
- **The sweep's `~N min left` is weighted by the previous run's
  per-series wall** (2026-10-16, `collector.sweep.prior_series_wall` /
  `eta_minutes`; first production line at the 10-17 06:10Z run). The old
  line was series-rate -- remaining series / series per second -- and
  the cost is per market, with the ~7k-market crypto ladders past index
  3000 of ~3950: on 10-16 it read `~330 min left` at 400/3958 (703
  actual) and `~152` at 3100 (190 actual), and three passes projected a
  done time off it and missed by 1-2h. `sweep_log` has one `swept_at`
  per series, in the same sorted order every run, so consecutive
  differences within the previous run are each series' wall (a read
  inside the listing-refresh burst, no extra attach; the largest run in
  a 30h window, so a hand `--series` repair cannot stand in for the
  day). The remainder is priced at those walls -- median for a series
  with none -- scaled by today's pace over the series already done.
  Replayed on the 10-16 run with the 10-15 prior: 717 vs 703 at 400,
  379 vs 378 at 1600, 164 vs 190 at 3100 (the 3 unpriced series there
  were ladders), 34 vs 38 at 3700. The tag on the line names which
  estimate it is: `(prior-run weighted x1.12, 3 unpriced)` or
  `(series-rate)` when no prior exists. An ETA is advisory: a failed or
  stubbed prior read is `{}`, never an aborted run.
  **First production run, 10-17 06:10Z (done 17:28Z, 677.8 min):** the
  weighted line read 55-70 min HIGH from index 800 to 2500 (555 vs 484
  actual at 800, 429 vs 375 at 1500, 255 vs 202 at 2500 -- 13-22%), then
  174 vs 175 at 3100, 73 vs 65 at 3200, 35 vs 36 at 3700, 2 vs 2 at 3800.
  The cause is structural, not a bug: the prior (10-16) had 68,773
  ladder markets and 10-17 had 61,750, and a series' market count is
  learned only when that series is fetched, so the remainder is priced
  at yesterday's listings until the ladders themselves are done. Read
  the line as an upper bound while the ladders are ahead (indices
  ~700-3200), and as the ETA after.
  **10-20 run (done 18:35Z, 744.4 min; mistakes #130):** the scale read
  x1.16-1.19 from 2700 on and every tail line over-read ~15% (`~244` at
  3100 vs 213 actual, `~103` at 3200 vs 88, `~52` at 3700 vs 38) while
  the 3200 -> done tail ran 88 min = 10-19's 88 to the minute. The pace
  was learned on the first 3100 series, which carried the day's growth
  (KXNASDAQ100U 0 -> 2,800 markets in one 29-min leg against a ~2 s
  "no settled markets" prior; the index/rate ladders settle nothing
  into a Monday run), and applied to a tail that had none. A trailing
  window would have been worse (2500 -> 3100 ran x1.45). The error is
  inside the 5-14% replay band -- read the line with that band, and
  never pre-register a band narrower than it.
  **The progress line carries the by-class terms of the series done so
  far** (2026-10-20, `collector.sweep.class_terms_tag`; first production
  line at the 10-21 06:10Z run): `| done: ladders 25/59244 mkts 0.473
  s/mkt, small 141 min, dense 44 min`. Read against yesterday's line at
  the same index: ladder markets up at the same s/mkt is LISTINGS (the
  ETA's scale over-reads the tail), the same markets at a higher s/mkt
  is PACE (429s, a hold). The scale alone cannot tell the two apart.
  **QA's batch-budget breach clause prints the same rate per class**
  (2026-11-03, `qa._segments_clause`, `(0.452 s/mkt)` after each
  `by_class` wall; promoted 6371572): the 11-03 done line's 709.4 min
  read on the status page as above a 582-648 band that was three
  low-enumeration days, while the ladder rate sat at 0.442-0.477
  s/mkt over all 14 done lines 10-20..11-03 (53,953-71,112 ladder
  markets, wall 582-744 min). The wall model is `~0.45 s/mkt x ladder
  markets + small 125-167 min + dense 37-48 min`; at that rate the
  12.5h budget (750 min) falls at ~74k ladder markets, 8% above the
  11-03 count, and a breach at the band's rate is listings, not pace.
  **The run names its listings delta on its first line and in the done
  dict** (2026-10-21, `collector.sweep._prior_run` / `listings_delta` /
  `listings_line`, `totals['new_series']` / `['dropped_series']`; first
  production line at the 10-22 06:10Z run): `[sweep] listings: 4031
  targets vs 3963 swept last run | +84 new (KXBEAVERSNOW, ... +72) | -0
  dropped`. The delta is against the prior run's SERIES SET (the wall
  dict drops the run's first series, which would read as new daily);
  no prior run is `None` / "no prior run in the lookback", never
  "everything is new". Why: the 10-21 run's 4,031 targets vs 10-20's
  3,963 were legible only as `68 unpriced` on the ETA tag, and naming
  them cost a contended 8.2s read-only attach on the live archive
  mid-run (held 0.0s). What they were: 84 series the 10-20 run never
  swept -- 54 Financials = nine international index families (FTSE 100,
  Hang Seng, Ibovespa, KOSPI 200, Nikkei 225, Nifty 50, Russell 2000,
  Shanghai Composite, EURO STOXX 50) x six variants (annual close/high/
  low, daily, weekly, monthly close); 14 MVE exotics (KXMVE*); 13 ski-
  resort openings/snowfall; KXBRENT15M (fifteen_min, 0 markets at its
  07:22Z sweep); 2 MVE mentions. Sized against the existing families
  on 10-20: the big index ladders are the HOURLY ones (KXNASDAQ100U
  2,800 / KXINXU 420 / KXDJI 399 markets); the daily range series are
  ~30 (KXINX 30, KXNASDAQ100 30) and weekly/monthly/annual 0-6. So the
  nine new daily-close series are ~30 each at most, ~270 ladder-class
  markets, inside the ETA's 5-14% band, NOT a new 2,800 term.
  **The prior is the latest COMPLETE run in a three-day window**
  (2026-10-23, `ETA_PRIOR_LOOKBACK_H` 30 -> 78, `ETA_PRIOR_COMPLETE_FRAC`
  = 0.8; mistakes #135; first production line at the 10-24 06:10Z run):
  after the 10-22 abort (715 of 4,031 series) the 30h window held only
  the abort, so the 10-23 line read `4043 targets vs 715 swept last run
  | +3328 new` and the tag `3328 unpriced`, priced at the median of the
  cheapest 715 series -- `~80 min left` at 3100 with ~3h ahead. The pick
  is now the latest run at least 80% the size of the largest in the
  window (an abort, a `--series` repair or a tradepass never is; two
  complete days differ ~2%), else the largest, and the listings line
  stamps the prior's end: `... vs 4031 swept last run (ended 10-21
  17:47Z) | ...`. A reader who sees a stamp a day older than yesterday,
  or a `vs N` far below the targets, is looking at the abort.
- **The sweep prints its wall in the three terms the budget model is
  written in** (2026-10-17, `collector.sweep.wall_by_class` /
  `wall_class_line`, `totals['by_class']`; first production line at the
  10-18 06:10Z run): `[sweep] wall by class: ladders (>=200 mkts) 32
  series 478.4 min/61750 mkts (0.465 s/mkt); dense (>=10 s/mkt) 1 series
  51.2 min/96 mkts (32.0 s/mkt) [KXBTC15M]; small 3924 series 148.2
  min/3541 mkts (2.27 s/series); loop 677.8 of 677.8 min` -- that is the
  10-17 run through the function, and it reproduces the hand read to
  the tenth. Classes are name-free: a ladder is >= 200 markets (count
  first, so a 28 s/mkt ladder is still a ladder); dense is >= 10 s/mkt
  on >= 10 markets (measured over the ~100-130 sub-ladder series with
  >= 10 markets on 10-13..10-17: KXBTC15M 27.8-32.0, next 4.7-6.1
  (KXGOLD15M / KXETH15M), a 20 s gap); the rest is small. The rate, not
  a wall: KXSOL15M swept 0 markets on 10-16 and caught up 192 on 10-17
  (606 s at 3.2 s/mkt), which a wall threshold would have classed dense
  for one day and moved 10 min between classes. **The 10-15 linear fit
  `97 + 8.39 x markets/1k` is RETIRED as the predictor**: its +22/+29/
  +32 residuals (10-15/16/17) were its intercept -- the flat block is
  148-170 min plus 44-51 for KXBTC15M, ~200 min, and the fit lumped
  that into its slope, so every run with fewer listings came in over
  it. Five-run decomposition: ladders 28-33 series, 0.456-0.469 s/mkt
  (10-17: 0.465, flat after 10-16's 0.469); small 138-170 min at
  2.27-2.64 s/series; KXBTC15M 44.1-51.2 min (10-17 is the high, 32.0
  s/mkt, 96 markets). Predictor: `small + dense + ladder_mkts x rate`
  = 148 + 51 + 61,750 x 0.465 / 60 = 678 on 10-17. Headroom unchanged:
  750 - 155 - 50 = ~545 min of ladders = ~70k ladder markets at 0.469.
  Weekend note: the FX / metals / commodity 15M series settle few or no
  markets into a Saturday run (10-11: KXEURUSD15M, KXGOLD15M,
  KXSILVER15M, KXUSDJPY15M all 0; 10-17: 14-36; Sunday 10-12: 56-75)
  while the crypto 15M series hold ~92-97 every day -- market hours,
  not a capture hole.
  **Six-run check, 10-15..10-20:** markets 64.0k/73.2k/65.4k/53.0k/
  62.6k/71.6k against elapsed 655.7/740.5/677.8/551.7/652.5/744.4 --
  ~10.4 min per 1k markets, residuals -10/-21/-2/0/+2/0 -- while
  candles ran 322k/208k/249k/90k/126k/311k, uncorrelated. The market
  count is the venue's SETTLEMENTS in (watermark, now]: the crypto
  ladders a flat ~7.2-7.6k each, the index (KXNASDAQ100U ~2,800,
  KXINXU ~420, KXDJI ~400), rate (KX7YRRATEH / KX10YRRATEH ~250) and
  metals/WTI hourly ladders (+330..+610 on a weekday) absent from the
  run that covers a Sunday. The small class is not a flat block either:
  1.79/2.16/2.55 s/series on 2,125/3,217/4,594 markets (10-18/19/20) =
  ~1.2 s/series + ~1.1 s/mkt, within 4 min on all three.
  **Candles are a close-WEEKDAY term, not a drift (measured 10-21 from
  `sweep_log`, 16 runs 10-06..10-21):** a market's candle count is the
  span from its open to its close, and the index ladders close daily at
  20:00Z, so the Monday-close markets (swept by the TUESDAY run) carry
  the weekend: KXNASDAQ100U 110,662 / 116,724 on the 10-20 / 10-13
  Tuesday runs vs 42,690-45,906 on every Wed-Sat run (same 2,800
  markets); KXINXU 26,194-26,411 vs 8,019-8,397 (420); KXGOLDD 2,510-
  2,824 vs 1,209-1,373 (40). The two index ladders alone are ~137-143k
  on a Tuesday, ~39-54k Wed-Sat, 0 Sun/Mon. So the 10-21 done line's
  195,594 vs 10-20's 311,207 (-115,613, 86k of it those two series,
  the rest series that settled nothing into a Wednesday: the weekly
  gas/diesel series, the one-day KX*SHARE/VREQ AI family) is the
  calendar, and `tapes_skipped` FELL 58,851 -> 56,326, so the 10-19
  resolved-tape skip pruned nothing. Compare a run's candles to the
  SAME WEEKDAY of the prior week, never to the prior day.
- **The poly sweep skips the two fetches for a market a PRIOR run
  archived as resolved** (2026-10-19, `Store.poly_resolved_complete` /
  `collector.poly_sweep._fetch_market`; first production run 10-19
  04:15Z; `"skipped_resolved": N` on the done line). Why: the 10-18 run
  took 1,049.8 min (17.57h unit wall, over the 17.5h budget, FAIL as
  pre-registered) and the per-leg regression of its journal (93 progress
  lines, 10-17 and 10-18) put ~80% of the wall in a FIXED per-market
  term (2.7-2.8 s/market), not in content: tail stops cost one request
  each (`trades_tail` has no retry), prices explained nothing, and the
  slow 6,000-7,800 block (5-8 s/market both days, 09:00-11:45Z) matched
  no content term -- time of day, not index. The 10-18 03:30Z backup
  (`data/backups/hyxlab.Sun.duckdb`, read without touching any live
  file) then showed the structure: the enumeration is `closed=false`
  (6,038 open) PLUS `closed=true` with `end_date_min` = now - 7d, and
  Gamma's `endDate` is the NOMINAL end (resolved markets average 17
  days of future endDate), so 12,458 of 18,496 markets (67%) were
  resolved, costing 45,140 of 57,224 price chunks and 23,875 of 35,805
  tail pages (74% of ~93k requests, plus ~0.25 s pacing each; pacing
  alone was ~315 min of the 1,003) for 0 new rows: the 10,179 resolved
  markets dormant 2+ days carried 0 new prints in a 41h window (1
  outlier of 10,179). Also measured and NOT used: 946 markets have no
  price watermark at all (10 empty chunks + 2 s of pauses daily); 2,221
  tokens have watermarks older than 7 days (multi-chunk empty walks);
  Gamma `volumeNum` is unchanged for 12,703 markets but drifts on 695
  resolved ones with no trades, so it is not a trade signal. The skip
  needs BOTH Gamma's `closed` AND `markets.result` set by a prior run:
  the 1,334 markets closed under 2 days carried 716,835 prints -- the
  final tape lands in the run that first sees the close -- and a
  resolved market with a tail stop no later run has out-fetched is
  excluded (`qa.qa_poly_tail_absorbed`'s re-visit oracle is a later
  `poly_market_stats` row, which a skipped market still writes so the
  universe-shrink tripwire stays flat). Expected: ~11,100 markets
  skipped, wall ~7-8h from 17.5h; the ETA line on the first run is
  priced by yesterday's full walls at a tiny pace scale and reads LOW
  for the open markets, then corrects from 10-20. Tail-side levers
  measured for later: newest-first paging confirmed live (page 0 vs
  offset 500), so a watermark stop would cut the open markets' 12,474
  tail pages to 6,833; `REQUEST_PAUSE_S` 0.25 x 3-11 pauses per market.
  **First skip run, read (10-19 04:15Z -> 12:02Z):** `elapsed_min`
  463.1 (7.72h; unit wall 7h47m against 17h34m on 10-18, -56%),
  `skipped_resolved` 10,798 of 12,370 closed (1,572 closed markets still
  fetched: first seen closed today, or owing a tail stop), `n_prices`
  1,015,149 vs 1,002,505 on 10-18 (the skipped markets contributed ~0
  price rows, as the backup measure said), `n_trades` 809,606 vs
  901,182 / 847,020 / 941,184 on 10-18/17/16 (the low end of the band,
  Sunday->Monday; not attributable without the 10-20 backup diff),
  `n_tail_stops` 8 vs 49, errors 6 (4 clob HTTP 500 in one 05:36Z
  minute, 2 ReadTimeouts), CPU 2h34m vs 3h45m. Hold on the collector's
  file: 741 attaches held 6,088.7s total (vs 9,090.6 / 8,998.8), worst
  29.4s, 53 contended / 106.0s slept (vs 32 / 64.0s -- the run now sits
  entirely inside the kalshi sweep's window, 06:10Z on, so more of its
  flushes meet one). PSI 56.8s = 0.20% of 7.78h (vs 0.10-0.11% on
  16-17h runs: same absolute stall, half the wall), peak 6G == cap with
  8.7M reclaim events, oom_kill 0 -- immaterial. **The progress trace
  across the boundary:** trades 91,758 at index 6,000 (the 6,105 open
  markets) and 809,606 at done, so ~718k of the run's trade rows -- 89%
  -- came from the ~1,570 closed-but-fetched markets, the final prints
  before a close, at ~6.7 s/market (190 min over indices 6,000-18,475,
  of which the 10,798 skipped cost ~0) against 2.7 s/market for the
  open segment (275 min / 6,105). Hand-differenced; **so the done line
  now carries `"segments"`** (shipped 10-19 ~14:40Z, first production
  line 10-20 04:15Z): `open` / `closed_fetched` / `closed_skipped`, each
  with `markets`, FETCHED `prices` / `trades` (pre-dedup, counted at the
  fetch, so the skipped segment is 0 by construction; `n_prices` /
  `n_trades` stay the post-dedup insert counts) and `wall_min` (loop
  wall per segment), plus `flush_min` beside them so the four walls sum
  to `elapsed_min` less the enumeration. Read on 10-20: closed_fetched
  markets (expect ~1,300-1,800) and its trades share (expect the
  majority), closed_skipped wall (expect ~0), open s/market vs 2.7.
  The ETA pair on this run, mean HIGH / window LOW from 7,200 on (at
  12,000: `~190 / ~129` for 112 actual; 14,400: `~112 / ~61` for 69;
  16,800: `~43 / ~21` for 29): the pre-registered bracket, held;
  from 10-20 the prior-weighted line prices each market at today's wall.
  QA: the batch-budget check reads the worst completed run in 7d, so
  `hyxlab-poly-sweep.timer 17.57h/17.5h` (the 10-18 run) stays FAIL and
  the digest ATTENTION until that run ages out on 10-25. Re-measured
  2026-10-21 on the first three skip-era done lines (10-19 463.1 min /
  10-20 419.9 / 10-21 452.2; unit walls 7.72 / 7.00 / 7.61h, the last
  carrying 393 fetch errors from the CLOB 500 incident): the budget is
  **8.0h**, the max rounded up to the half hour, the sweep's convention.
  **10-22 (first run on the fixed code, with the 322 unmarked markets
  back in the fetch path): 486.3 min / 8.17h unit wall = FAIL by 10
  min, and the whole excess is in `closed_fetched`** -- 1,604 markets /
  134.0 min vs 1,056 / 88.8 (10-20) and 1,225 / 112.2 (10-21), i.e.
  ~5.0 s per closed market fetched, so the repair cost 322 x 5.0 s =
  27 min; `open` 6,289 / 236.4 min (6,081 / 222.3, 6,168 / 227.8: +~7
  min/day with the universe, ~2.26 s/market), `flush` 115.8 (108.7,
  112.2). 486 - 27 = 459, inside the 420-463 band: **the 8.0h constant
  stands**, the 10-22 line FAILs until it ages out on 10-29, and from
  10-23 the QA breach line carries the segments so the reading is on
  the line (`BatchRun.segments`, mistakes #132). The Kalshi sweep's
  `by_class` dict-repr done line is read the same way (ladder / dense /
  small, `wall_s` rendered as min). The 10-23 line is the
  first clean read on the fixed code: expect closed_fetched ~1,200-1,350
  and elapsed ~455-470 -- note the band's ceiling (463) is now within
  ~5 days of the universe trend's reach of 480 even with nothing
  wrong, which is the drift the check exists to show, not a reason to
  pre-raise it.
  **A market whose fetch RAISED keeps neither its Gamma row nor its
  stats row** (2026-10-21, `collector.poly_sweep.sweep` except branch;
  first production run 10-22 04:15Z). The skip's premise is "a prior
  run saw the market closed AND fetched to that instant", but the loop
  appended the Gamma row (which sets `markets.result` for a closed
  market) and the stats row (the tail oracle's "a run fetched after
  the stop") BEFORE the two fetches and kept both when the fetch raised
  -- so a market first seen closed on an incident day was archived as
  resolved with no prices and no tail, and the next run skipped it for
  good (prices are a ~60-day rolling window, the tail capped at 3,000).
  Measured 2026-10-21: 87 CLOB `500 Server Error` on prices-history
  from 09:04Z (10-18: 0, 10-19: 4, 10-20: 0), 1-7 a minute, still
  landing as the loop crossed the open/closed boundary at 09:17Z;
  `prices_history` has no 5xx retry, so one 500 ends the market's day.
  Now the except branch truncates `infos`/`stats` back to the market's
  entry; the sweep-log row (the ETA's prior) and whatever prices the
  first token put in the batch still land (the watermark is max(ts), so
  a partial token re-reads tomorrow). The 10-21 run itself ran the OLD
  code, and its done line (11:51Z) carried `errors 393` (`HTTPError`
  377, `ReadTimeout` 15, `ConnectionError` 1), 330 of them after the
  09:17Z boundary; 322 of those markets were archived with `result`
  set (306 first seen that day, 24 with any trades). Repaired the same
  day with `collector.poly_unmark_errors` (dry run by default; `--since
  "2026-10-21 09:17" --until "2026-10-21 12:00" --commit`): it parses
  the sweep's `[poly] <Class> at <cond16>:` lines in a UTC window,
  resolves the prefixes exactly as `poly_tail_backfill` does (zero or
  many matches dropped, never guessed; 330/330 unique), and clears
  `result` through one `writer_burst` (`Store.poly_unset_results`; held
  0.2s over two attaches, 0 contended) -- so the 10-22 04:15Z run, the
  first on the fixed code, sees them as unresolved and fetches prices
  from the watermark and the tail from offset 0, and its Gamma row sets
  `result` again. The stats rows stay (no tail stop exists for them to
  absorb, and deleting them would move the universe tripwire). The
  before-values are in `data/poly_unmark_2026-10-21.tsv` (gitignored).
  Not a direct re-fetch: nothing trades on a closed market, their
  `endDate` keeps them in the 7-day closed enumeration window, and the
  API was still returning 500s at the done line. The 63 pre-boundary
  errors were open-segment markets, re-fetched tomorrow by construction.
  A second one-shot of the same shape, 2026-11-29:
  `collector.poly_result_repair` re-derives archived settlements from the
  venue (mistakes #253). Dry run by default; `--out FILE` keeps the
  change list and `--apply FILE --commit` writes it without asking the
  venue again. It asks Gamma for `condition_ids` 75 at a time with
  `closed=true`, compares `gamma_result` of each row with the archive and
  writes only rows that still carry the result it read
  (`Store.poly_rewrite_results`). First run: 884 `no` -> `void` of
  194,647 rows, nothing else.
- **The poly sweep's `~N min left` prints two named estimates**
  (2026-10-17, `collector.poly_sweep.eta_minutes`; first production line
  at the 10-18 04:15Z run): `~404 min left (mean rate; ~330 at the last
  200's rate)`. The mean rate since the start carries the run's slow
  opening to its last line -- 10-17 read `~404` at 11,600/18,497 for 328
  actual and `~60` at 17,400 for 48 -- and three passes pre-registered a
  17.5h budget FAIL off it (the run closed at 1007.2 min, 16.8h). The
  second number prices the remainder at the trailing window's rate.
  **First production read (10-18 04:15Z run): the two converge by
  market 4,800 (`~675 / ~681`) and are both ~100 min LOW there**,
  because the trade-heavy markets sit mid-rank (10-17: trades 91k at
  4,800 -> 770k at 14,200, 10-13 min per 200 through 9,000-14,000 vs 7
  at 4,000; 10-18: 18-24 min per 200 through 6,000-7,200), and by
  10,000 the mean has carried those legs past the point they are done
  and both read ~85 min HIGH (`~509 / ~506` at 14:09:55Z against
  yesterday's 423 min from the same index). A rate from either end of
  the run is wrong in the direction of whatever it has or has not yet
  seen. **Fixed the way the kalshi sweep was (2026-10-18,
  `collector.poly_sweep.prior_market_wall` / `eta_weighted`,
  `poly_sweep_log`; first rows written by the 10-19 04:15Z run, first
  weighted line the 10-20 run):** the loop now records each market's
  own wall -- `(market_id, swept_at, wall_s)`, one row per market per
  run, written in the same `_flush` burst as its prices, keyed so a
  re-flushed batch dedups -- and the next run prices every remaining
  market at its own latest wall within 30h (median for a new one),
  scaled by today's pace over the markets done. The line is TAGGED
  `(prior-run weighted x1.05, 12 unpriced; ~M at the last 200's rate)`
  or, with no prior, `(mean rate; ...)` -- the window estimate stays as
  the pace reading. Per-market, not positional: Gamma's volume-desc
  order moves between runs (10-17's trade-heavy block sat at
  10,200-11,200, 10-18's at 6,200-7,000) and the prior follows the
  market. Until the first weighted line, the done-time projection is
  yesterday's wall from the same index. **Two prices corrected after the
  first weighted run (2026-10-20, mistakes #128/#129):** a market the run
  SKIPS (`skipped_ids`, decided up front) costs 0.0 on both sides of the
  scale whatever its prior says -- a market resolved between the two runs
  was FETCHED yesterday and is skipped today, and 1,671 of those (median
  5.3 s, 132 min unscaled) read `~125 min left` at 11,600 for 75 actual
  while walking the scale 1.44 -> 1.24; and an unpriced CLOSED market is a
  first-seen-closed fetch (1,056 ran 5.0 s each on 10-20, 88.8 min) and
  costs the median prior of yesterday's first-seen-closed set -- today's
  skip members whose prior is above `SKIP_WALL_MAX_S` (0.01 s; the skip
  branch is microseconds, a fetch is a round trip) -- not the open-
  dominated 1.56 s fetched median. Replayed on the 10-20 backup against
  the 10-20 journal the corrected line is within ~10 min through 11,600
  (old: +42; skip-fix alone: -75). First production line: the 10-21
  04:15Z run. **And the per-200 wall rises ~30-40% for ~45 min in
  the kalshi sweep's `KXBTC15M mid-series flush` window** (10-17
  07:57-08:42Z, 10-18 from 07:39Z: ~280k-trade flushes every 3.5 min on
  the same `hyxlab.duckdb`), with flat content per leg and the
  collector's `wait_s` on that file rising in the same minutes -- lock
  contention, not drift; ~12-15 min per poly run, bounded by the leg.

  **What those markets are (measured 2026-11-10, mistakes #173):** over
  closes 10-01..10-07 each hourly crypto ladder lists 4.3-6.8k markets a
  day and 87-99% of them never trade (KXHYPE 6,770 listed / 79 traded,
  KXSOLE 6,800 / 92, KXETH 6,770 / 143, KXBTCD 4,292 / 549). An untraded
  market's candlesticks response is one quote-only hourly row, and the
  `/markets` listing already carries `volume_fp` (zero listing volume ->
  trade-free candle on 60 of 60 sampled; candle volume == listing volume
  on 15 of 15 traded). So the per-market 0.46 s is mostly paid for rows
  that say nothing traded; skipping them is the open design option in
  `status.md` (per-series first, KXHYPE/KXHYPED; fleet-wide only after
  checking what hylshi reads from the untraded strikes' quotes).
  The 'KXHYPE 4.9k' above is what a TRUNCATED run delivered, not what
  the venue listed.
  **Shipped 11-11 (#179), first production run read 2026-11-12:** KXHYPE
  50,390 listed / 49,882 untraded / 508 fetched, KXHYPED 50,400 / 49,272
  / 1,128; each watermark advanced 7.4 days of close-time in one run
  (10-20 16:00Z and 10-19 14:00Z), so the ~23-day backlog clears in about
  four more runs. Both stopped at the LISTING cap (`UNTRADED_LIST_MAX`),
  not the fetch budget; since #183 the note and the journal line
  (`[sweep] KXHYPE: N of M untraded by listing ... listing cap 50000
  markets reached`) say which. `sweep_log.n_candles` counts NEW rows (70
  and 1,235) -- the archive holds 779 and 2,907 for those markets, the
  rest were already archived when the sweep reached them (writer not
  traced; candidates are the 5-min collector and breadth).

- `pgrep -f` matches your own command string — quote patterns or match
  the python binary path; this caused false "sweep alive" reads.
- Long background jobs: use `python -u` (buffered stdout hid 4h of
  sweep progress).
- Kalshi candle bid/ask closes are unsynchronized within the hour →
  crossed/sentinel quotes (1.3% of candles). Excluded at replay by the
  gate in `candles_as_snapshots` — see [simulation-honesty](simulation-honesty.md).
- Data written before 2026-07-06 tz fix was box-local; already migrated.
- **Identical per-series truncation counts across runs are NOT stall**
  (verified 2026-08-05): fixed-cadence crypto series (KXETH 3600,
  KXETHD 3340, KXSOLD/KXSOLE 3375) settle a deterministic number of
  markets per day, and the windowed budget accepts ~one day's
  production per run, so the truncation count is a constant of the
  series, not a cursor position. Rot is judged from `sweep_log`
  watermark advancement, never from the count: each run must advance
  `max_close` ~18–25h; the steady state is a constant ~2-day lag,
  safe against the 60–90d purge. A watermark that repeats across runs
  is the real stall signature.
- **Venue-side outages trip the sweep's circuit breaker** (2026-08-06):
  Kalshi's `/markets` endpoint degraded for ~1h (503s + a 429 storm
  that outlasted the 4-try exponential backoff) — every series from
  ~550 onward errored while `/markets/trades` kept serving (tradepass
  succeeded mid-window). `run_sweep` now aborts after
  `ABORT_CONSEC_ERRORS` (25) unbroken series failures and `main` exits
  75 so systemd records the failure; watermarks stay untouched, so the
  next timer firing resumes exactly where the aborted run stopped.
  One success resets the count — scattered organic errors never trip
  it (`tests/test_hyxlab_sweep_breaker.py`). Since 2026-11-26 the abort
  also needs the unbroken run to have lasted `ABORT_CONSEC_MIN_S`
  (900 s), and from the 5th consecutive error the loop waits 30 s
  before the next series (`error_pace_s` on the done line): 25 fast
  failures are ~30 s, and a 500 burst that short aborted the 11-26
  sweep 900 series in (mistakes #247). An outage run is a
  DELAYED sweep, never a lost one; the recovery signal is the next
  run's larger-than-usual market count, not any repair action.
- **A full disk has its own branch in that loop** (2026-11-21, mistakes
  #223): a `duckdb.Error` carrying `No space left on device` is counted
  in `disk_full_skips` (never `lock_skips`), the run waits in
  `wait_for_space` -- statvfs every 15 s until 2 GB is free, at most
  1,500 s -- and goes on; it aborts (exit 75, `the archive's disk is
  FULL`) only when space does not return in that budget or five writes
  in a row are refused with space reading free. The done line carries
  `disk_full_skips` and `disk_full_wait_s`; the skipped series are
  logged `busy` with the ENOSPC text as the reason. The lock fuse
  (`ABORT_CONSEC_LOCK_SKIPS`, 5 x a 300 s open ladder) is for a held
  file only (`tests/test_hyxlab_sweep_busy.py`).
- **A recovery-scale series can turn the per-series writer burst into a
  multi-minute lock hold** (measured 2026-08-07): KXBTC's post-outage
  backlog buffered ~3.85M trade rows and the single end-of-series
  `writer_burst` held `data/writer.lock` for ~21 min — four consecutive
  collect cycles exited 75, a 20-min capture gap and the QA
  skipped-cycles FAIL. Fixed same day: `sweep_series` flushes its
  buffers mid-series every `FLUSH_ROWS` (250k) rows, keeping each burst
  under collect's 300s open budget. Crash-safety is unchanged — every
  intermediate write is idempotent and the watermark advances only in
  the final burst (`tests/test_hyxlab_writer_lock.py`). The QA FAIL was
  truthful; the budget (3 skips/24h) was not touched.
- **The negative econ-vintage age was by design; the CHECK reading it
  was not** (2026-08-06 explanation, corrected 2026-08-24 / EXP-1360).
  The stamp is correct and stays: `alfred.pessimistic_knowable_at`
  puts vintages at 23:59 US/Eastern on the FETCH date, the signals
  timer fires 04:40Z (already the next ET date), so the stamp lands
  ~04:00Z the following day — up to ~28h ahead of a morning QA run.
  Pessimism only DELAYS knowability, so it can never create lookahead.
  What the 08-06 note got wrong is the conclusion drawn from it: it
  explained the number and left the check measuring it. `now -
  max(knowable_at)` is (ingest staleness − pessimism margin), so
  `econ vintages fresh (< 8 days)` read `age -0.6d` and PASSED, and a
  5-day outage would have read inside a 4-day budget. **A freshness
  measure that can go negative is not measuring freshness.** Replaced
  by `econ pull live (any series, last vintage date)`, which measures
  the vintage DATE recovered from the stamp — cancelling the nuisance
  exactly, because the stamp is a deterministic function of it. See
  mistakes #31.
- **Per-series econ coverage is NOT visible in the archive.**
  `econ_vintages` gains a row only when a value CHANGES, so a monthly
  series ALFRED has dropped and one that simply has not printed yet
  are the same table for a month; and `fetch_alfred` retries three
  times, prints, and moves on with the series absent from its result.
  On 2026-08-24 four of seven series sat 10.2–15.2d stale under a
  green pooled check. The witness is `data/signals_fetch.jsonl`
  (`collector.signals.record_fetch`, one JSON line per pull with each
  series' fetch outcome), read by `qa_signals_fetch`, which decides an
  absent sidecar against the archive rather than trusting it.

- **The July 2026 focus tape has a DAILY ~11:10-11:45Z hole (measured
  2026-10-15, read-only):** over 07-09..08-02 every day with snapshots
  has zero collector cycles between 11:10Z and 11:40Z while the cycles
  on either side are present (07-22: cycles at 11:05 then 11:50; 5-6 of
  the 7 possible cycles in the neighbouring half-hours). Closed from
  08-03 on (6/6 cycles in the window on 08-05 and 08-06), which is the
  08-02 breadth/watchlist widening's first days. The cause is outside
  journal retention (boots start 09-06) and is recorded as UNRESOLVED,
  not guessed. Why it matters: the hole sits exactly on the one window
  the econ-claims registration reads (`[close-60min, close-50min]` on
  a 12:25Z close), so the 07-16/07-23/07-30 `KXJOBLESSCLAIMS` events are
  quoted but NOT scorable, and the registration's sample starts 08-06.
  A strategy that reads one fixed window a day is blind to a daily hole
  at that window in a way a continuity check averaging over the day is
  not -- check the window, not the day.

## Gotchas (stream)

- **Box clock is ~20 s fast; NTP is OFF** (found by the 2026-07-07 stream
  audit: recv_ts − src_ts constant ≈ +19.5 s across trades AND deltas;
  confirmed vs Kalshi HTTP Date). All box-generated timestamps
  (recv_ts, collector snapshot ts) carry this skew until the user runs
  `sudo timedatectl set-ntp true`. Venue-sourced timestamps (src_ts,
  candle end_ts) are true time — prefer src_ts for stream analysis.
  When NTP lands, the daemon's clock tripwire logs the backward step as
  a `clock_step_*` gap row.

- Kalshi WS frames use STRING-DOLLAR fields (`yes_price_dollars`,
  `count_fp`, `price_dollars`, `delta_fp`, `{yes,no}_dollars_fp`) — NOT
  the integer cents older docs suggest. Re-probed live 2026-07-07; the
  first build assumed cents and captured zero rows.
- Polymarket WS has no sequence numbers: disconnects are the only
  detectable gaps; every reconnect logs one and the fresh `book` re-seeds.

## Next (planned, user-approved)

Trade-tape retro-pass B3.5 (races retention); then ALFRED/GDELT
ingestion behind a `FeatureView` as-of API.

## Related
- [venues](venues.md) — sources and their limits
- [hyxlab-architecture](hyxlab-architecture.md) — where this layer sits


## Signal feeds & backups (B4, 2026-07-11/12)

- `hyxlab-xvwatch.timer` (daily 03:57 UTC; since 2026-12-02): rows landed
  per REGISTERED leg of the cross-venue Fed-decision measurement (5 Kalshi
  tickers, 10 Polymarket tokens; `docs/hyxpredict/prereg_xvenue_fed_decision.md`)
  from the newest backup slot -- `simulator.run_xvenue_fed --watch`, counts
  and instants only, no price or size column, never the live archive. Exit 1
  (a FAILED unit, its STALE / MISSING line on the digest's RECENT row) while
  a leg has no row in the newest 24 h of the slot: a book not captured
  before the 12-09 18:59Z close cannot be collected after it. Quiet once the
  window's last slot is 36 h past; disable the timer after the read.
- `hyxlab-econwatch.timer` (daily 03:52 UTC; since 2026-11-24): counts the
  EconClaimsRW pre-registration's scorable and lost events on the newest
  backup slot (`simulator.run_econ_claims --watch`; no replay, no PnL); red
  for 8 days after an event loses its decision window (mistakes #241).
- `hyxlab-atlas.timer` (weekly, Mon 02:48 UTC; since 2026-10-17): the
  calibration atlas (`simulator.atlas`) on the settled corpus of the
  collector's file. Replaces a ~6-day hand cadence (09-26, 10-07,
  10-13, 10-17). Weekly, not daily, because every reading is a LOOK at
  the quoted tier (`quoted_looks`). The hour is the only window in
  which no multi-hour writer of `data/hyxlab.duckdb` is alive (poly
  sweep 04:15Z + up to 17.4h, Kalshi sweep 06:10Z + 12.5h), pinned by
  `tests/test_systemd_units.py::test_the_atlas_runs_while_no_sweep_holds_the_archive`
  against the sweeps' own timers; the seconds follow the tradepass rule
  (mistakes #125). Measured: 3.8s wall, 2.6G peak, one 3.2s hold.
  Reports land in the shared `reports/atlas/` (HYXLAB_REPORTS_DIR); the
  report's own stability fields read the priors from there, so the
  decision rule stands: re-ask pre-registration only when
  `quoted_verdict.family.confirmed_family` is non-empty.
- `hyxlab-signals.timer` (04:40 UTC): ALFRED econ vintages (7 series,
  value-diffed daily — the keyless endpoint restamps knowable_at each
  fetch day, a naive insert would forge vintages) + GDELT bulk GKG
  (15-min grid from the news watermark; filter-and-discard against
  collector/queries/gdelt.json). QA guards the pull's liveness
  (`econ pull live`) and its per-series coverage (`econ series all
  fetched`) SEPARATELY — see the gotcha above for why one check
  cannot do both.
- ALFRED gotcha: a timed-out request wedges the shared keep-alive
  session; every later request on it times out. Fresh session per
  attempt (collector/signals.py).
- `hyxlab-backup.timer` (03:30 UTC): holding a read-only DuckDB attach
  excludes writers → consistent file copy; 7-slot weekday rotation in
  `/home/devs/hyx-backups` since 2026-11-08 (EXP-2203: outside any git
  work tree, so one `git clean -fdx` cannot take the tape and its copies
  together; `data/backups` is a symlink there; same btrfs subvolume, the
  staged copy still lands by rename; `scripts/clean_guard.sh` keeps an
  empty nested repo at `data/.git` so `git clean -x` needs `-ff` to reach
  data/); point HYXLAB_BACKUP_DIR at a mount for off-box (standing user
  item). Since 2026-10-16 the attach goes through
  `hyxlab.store.held_attach` (30 x 2.0s, the same budget the hand-rolled
  ladder had), so `hold` on the per-file journal line IS the ledger's
  `held_s` -- timed from the open to the close, recorded in `finally` --
  and each file is followed by a db-scoped `[backup] attach_wait: on
  <file> ...` line through the one renderer. The hand clock it replaces
  started after the open, stopped before the release, and printed
  nothing when the copy raised. `collector/backup.py` is in the pinned
  publisher set (`tests/test_hold_discipline.py`); the
  `test_connect_discipline.py` RETRY allowlist entry was deleted, not
  emptied.
- Poly PRICE day-bucket counts MATURE for many days (later sweeps
  backfill history into past days), so fresh-vs-matured comparisons
  overstate decline without bound — measured 2026-08-23: 10,984 at
  nine days back vs 6,302 at one day back, with nothing wrong. This
  was recorded here in 2026-07 with the conclusion "the shrink
  tripwire's 0.5 threshold absorbs it", which was WRONG: a threshold
  cannot absorb an unbounded drift, and the tripwire was structurally
  pinned just above its floor. Never compare a maturing count across
  ages; use `poly_market_stats`, which is stamped once per run and does
  not mature.

## Polymarket trade tail: Data API v2 (2026-11-03)

Polymarket retired Data API v1 on 2026-11-03 (HTTP 410 on every
`/trades` request). `collector.venues.polymarket.trades_tail` now
speaks v2: `GET /v2/trades?condition=<id>&limit=500`, cursor-only
paging (`pagination.next_cursor` until `has_more` is false; `offset` and
`market` are 400s), `{data, pagination}` envelope, snake_case rows
(`condition_id`, `token_id`, `transaction_hash`); `data: null` is a
documented miss (end of tape), not a stop. The 3,000-print cap is now
the client's own (v2 pages past v1's server cap) and the page size stays
500 so the sweep's 420-463 min band keeps its request profile.
`poly_trade_row` renders an integral `size` as v1's JSON did so the daily
overlap dedupes against the v1-keyed archive. The 11-03 run archived 0
trades with `errors: 0` (mistakes #154); QA's `poly trade tail fresh
(< 20h old)` now reads the tail's own endpoint (clean 1.5-6h at 10:00Z,
one dead run ~25.5h; the first 36h budget passed the dead run; at the
17:10Z slot QA has run in since 2026-12-04, 8.7-13.2h and ~32.7h). Contract:
`https://data-api.polymarket.com/v2/openapi.json`.
Since 2026-11-04 QA also READS the stop ledger's `status` column
(`qa_poly_tail_stop_classes`, "polymarket tail stops in the absorbed
classes and band"): the #81 absorber was measured on 429/408 only
(3,418 stops, 2026-09-06..11-02, nothing else; `POLY_TAIL_STOP_CLASSES`),
so any other class in the last 24h FAILS and is named, and the absorbed
classes past `POLY_TAIL_STOP_BUDGET` = 1,000/day (worst clean day 446 on
10-01, median ~25) FAIL as the edge of the evidence, not a loss model. The
11-03 run would have read `7871 of 7871 ... 410 x7871`; the freshness
check sees only a TOTAL tail death, this one a partial failure or a new
class on the first day. Live baseline for the v2 endpoint, 2026-11-04
02:25Z: one tail 134 prints in 0.26 s, 0 stops.
**500 is an absorbed class since 2026-11-15**, licensed per market and
per depth: the Data API began answering a sparse 500 on tail pages on
11-14 (7 stops that run, 4 on 11-15, 11 distinct markets, stops at 0-2,500
prints), and the 11-15 sweep re-fetched all 7 of 11-14's deeper than the
stop -- 4 open markets (2000/0/500/0 at the stop -> 5,764/3,094/4,654/1,850
archived) and 3 first seen CLOSED (5-minute BTC markets; 1000/0/500 ->
1,642/1,546/1,864), the cohort whose re-fetch exists only because
`Store.poly_resolved_complete` keeps a market that owes a tail out of the
skip set. A live re-read of 11-15's four 3.5 h after their stops: 26
pages, 0 x 500 -- the fault is transient, not per market. The class
carries its own band, `POLY_TAIL_STOP_CLASS_BUDGET[500]` = 50/day (~7x
the worst measured run), under the shared 1,000: 500 by the hundred is
their incident and reads red. It also stops refusing the day as the
ETA's prior (`11-14 refused: 7 x 500` rode every 11-15 progress line).
Not taken: an in-run retry of a 500 page in `trades_tail` -- it would
recover the tail the same day, but `collector/venues/polymarket.py` is in
the stream daemon's import closure, so it rides the next promote that
restarts the stream for its own reason.

## Polymarket trade tail: the since-walk (2026-12-05)

Until 2026-12-05 every fetched market's tail was read from offset 0 every
day. On 12-04 the open segment fetched 4,390,886 prints in ~11,700 requests
(191.4 min) and the whole run inserted 823,004; on a 150-market sample a
market had median 1 and mean 22 prints newer than 24 h, so ~3% of what the
open segment fetched was new (mistakes #278). Since the 12-05 promote an
OPEN market a prior run fetched is walked only SINCE that run:

```
enumeration -> tail plan (one read of poly_market_stats + poly_tail_stops)
  open market, per `poly_sweep.tail_mode`:
    since          -> batches of <= 20 sharing a floor -> ONE merged request
                      `condition=c1,...,c20&limit=1000`, paged newest-first
                      until a page holds a print older than floor - 1 h
                      (`collector.venues.polymarket_tail.trades_since`)
    full_rotation  -> walked in its batch AND its full tail (1 day in 7,
                      crc32 of the id): the absorber and the run's audit
    full_owed      -> full tail: a tail stop at/after its floor (hole BELOW
                      the newest print; keeps `qa_poly_tail_absorbed` true)
    full_new       -> full tail: no run in 4 days fetched it
    full_resolved  -> full tail: listed open, archived resolved
  closed market    -> full tail, as before (its fetch is its last)
  a walk that ends `stopped` / `deep` -> every member's own full tail
```

The **floor** is the START of the newest run that fetched the market
(`poly_market_stats.ts`, written only when the fetch did not raise). The
premise -- no print older than a run's start first appears after that run
fetched -- was measured on two backup slots (`hyxlab.Thu`/`Fri`, 12-03 and
12-04 03:30Z): the 12-03 run added 98,542 prints to the 5,307 open markets
both runs fetched and none was older than the 12-02 run's start (1,260,775
prints of the 30 days before it, the same count in both slots). The 1 h
margin is on top of that. The merged feed itself was probed on three
batches of 20 (top / mid / low rank): non-increasing timestamps, no foreign
rows, full pages under the cursor, and over 48 h the 20 single tails'
prints exactly (3,982 vs 3,983, the extra one landed between the fetches).

Rehearsal 12-05 02:26-02:36Z, 214 open markets (the top 10 and every 28th),
no prices: arm A the promoted code into a scratch archive (453 requests,
176,273 prints, 314 s); arm B the new code on a copy rolled back 24 h
(trades at or after X deleted, stats restamped X, 3 markets owed a tail,
3 never fetched): 83 requests (13 merged walks for 208 markets, 70 for the
28 full tails), 143 s, and `trades` IDENTICAL on every print
older than A's start less 10 min -- 176,249 rows in each, 0 in either
alone -- with the audit at 0 missed of 896 on 22 rotation markets.

Read on the done line: `tail_since` = `markets` by mode, `batches`,
`requests`, `prints`, `fallback_stopped/_deep/_markets`, `foreign_rows`,
`audit_markets/_prints/_missed`. `audit_missed` > 0 is the alarm (the
merged walk returned fewer prints than the tail inside its own window):
`SINCE_WALK = False` restores the full tail everywhere. QA reads the
newest done line daily (`qa_poly_since_audit`, "polymarket since-walk
audited clean", journal-only): FAIL on `audit_missed` > 0, on any
`foreign_rows`, on more than half the walked markets falling back (a cost,
not a loss) and on rotation-day markets with none audited; SKIP,
unverified, when the last 30 h hold no done line with the block. What the audit
cannot see is a print the feed served later than the margin and outside
the tail's own fetch -- the weekly rotation absorbs it, uncounted.
`segments.open.trades` now counts prints FETCHED by walks and rotation
tails.

**The closed segment and the 3,000 cap (`CLOSED_WALK`, built 12-05, ON from the 12-06 run).**
`trades_tail`'s 3,000 has been this client's own cap since v2 (the venue
pages past it: 4,350 prints of one market read in 5 pages, 8,146 in a
merged walk), and it binds on closing days -- the one fetch a closing
market ever gets. Of 238 markets that closed between the 12-02 and 12-03
runs, four came back at exactly 3,000 new prints and the venue still
serves 109, 1,021, 19 and 1,335 more of theirs from after the 12-02 run's
start (two controls under the cap: 0 each): 2,484 prints in a day, all
recoverable while the venue's three-year window holds. With the switch on,
a closed market the run fetches and that has a floor is walked (batches of
closed markets only, 100-page bound, rows kept however the walk ends) AND
tailed, and the two are joined -- the tail stays because this is the
market's last fetch, so the join can only add. `tail_since` then carries
`markets.closed_walked`, `closed_batches/_requests/_prints/_partial` and
`walk_extra` (prints a walk held that the tail did not: the cap's former
loss, rotation days included); a complete closed walk is audited like a
rotation one. Rehearsal 03:03-03:06Z on 65 markets closed in the last 3
days (the top 25 by volume and 40 across the rest), archive rolled back 3
days: 0 rows only in the tails-only arm, 728 only in the joined arm, all in
one market whose tail was at the cap; for that market the venue serves
3,020 distinct prints since the cutoff, the tails-only arm held 3,000 and
the joined arm 3,020 with 0 missing and 0 foreign; audit 0 missed of
13,618 on 65 markets; 16 extra requests on 208. 708 of the 728 are OLDER
than the cutoff -- the rest of the walk's last page, real prints from below
the tail's 3,000. Left off for the 12-05 run on purpose: the open
segment's predictions (status.md) are registered against the code as
promoted, and nothing is lost for good meanwhile. Turned on 12-05 after
that done line read clean (next paragraph but two); predictions C1-C2 for
its first run are in status.md's 12-05 09:30Z entry.

**A market with no floor (`FIRST_SEEN_PAGES`, 0 = off).** A first-seen
market whose tail comes back at `TAIL_CAP` is walked from the top of its
own tape with no cutoff, that many pages at most, and joined
(`first_deep`, `first_deep_requests/_extra/_cut` on the done line). 4-15
markets a day meet the cap on first sight (five nightly slots). Rehearsal
03:16-03:24Z at 50 pages, the same 65 closed markets into an empty
archive: 92,532 prints with tails only, 754,669 with the walk (x8.2), 0
rows only in the tails arm, the gain all in the 21 capped markets, 8 of
them still paging at the bound; three checked against the venue's whole
tape (4,226 / 4,458 / 5,119 distinct ids): 0 missing, 0 foreign; 731 more
requests.

**How far the cap reaches (tape probe 12-05 03:10Z).** 6,584 of the
archive's 209,882 Polymarket markets hold 3,000+ prints (26.1M prints).
Every 274th by archived count, paged at the venue to the end of its tape
or 50 pages: of 21 tapes that ended, 19 are longer than the archive's copy
(median x1.17, max x10.7) and 2 equal it; 3 were still paging at 50,000.
The venue served prints back to 2025-06-03, markets resolved in 2025
included, so the v1-era truncations are recoverable as well. Until a
backfill runs, **a busy Polymarket market's rows in `trades` are a sample
of its tape, densest at the newest end** -- any volume, VWAP or
trade-count read of a market holding 3,000+ prints is biased the same way.
Not done: dropping the closed segment's full tail (81.5 min on 12-04) --
only after the audit has a week of zeros; the backfill itself (a bounded
one is ~50k requests and an unknown 1-5 GB: disk first); and
`polymarket.TAIL_PAGE` stays 500 because that module is in the stream
daemon's import closure (it moves with a promote that restarts the stream
anyway).

**The since-walk's first production run (12-05, done line 08:46:27Z).**
`tail_since`: 271 batches in 300 requests, 300,000 prints, 0 fallbacks, 0
foreign rows, `audit_missed` 0 of 14,621 prints on 842 rotation-day
markets. Open segment 125.8 min and 981,094 prints fetched (191.4 min and
4.39M on 12-04); `elapsed_min` 267.2 (313.5). What did NOT move: flush
`trades` 34.7 min (34.5) -- see the next paragraph.

**When a batch becomes a burst (`flush_due`, 12-05; mistakes #280).** The
trades dedup reads every Polymarket `trade_id` once per flush whatever
the batch holds (#138; re-measured 12-05 on the Sat slot: 3.3 s at 500
markets / 415,480 staged rows and 3.3 s at 1,000 / 777,709). The trigger
was 100 ENUMERATED markets, so the 12-05 run flushed 195 times -- 138 of
them in a closed segment that fetches 1,284 of 13,770 markets, the rest
resolved skips with a Gamma row and nothing else -- and held the
collector's file 2,505.9 s. A batch is now due at `FLUSH_ROWS` = 100,000
staged price + trade rows (the batch the 100-market trigger was priced at
when every market brought a full tail) or `FLUSH_MARKETS` = 1,000
enumerated markets (the bound on skipped markets' bookkeeping rows and on
the fetching a kill loses, ~22 min of a quiet open segment). Read the
next done line's `attach_wait: N attaches` (predicted 26-46),
`flush_steps_min.trades` (3-8 min) and `held ... in total` (350-800 s).

**Prices 20 tokens to a request (`PRICES_BATCH`, built 12-05, OFF).** Each
fetched market costs two `/prices-history` requests and half a second of
pause: 13,942 requests on 12-05, ~107 min of that run's 225 min of fetch
walls at the measured 0.46 s each. The CLOB serves 20 tokens to a request
(`POST /batch-prices-history`, contract in [venues](venues.md)): each
token's list is the single endpoint's point for point (23 of 23 tokens),
and a token's sample times do not depend on the request's start (4 of 4),
so a batch can start at the oldest watermark among its tokens. On the
slot, every token that gained points in a run had its watermark inside
26 h of the run's start (median 20 new points). `poly_sweep.PricePlan`:
batches of watermarked tokens in loop order, a market's two together, each
token cut at its own start; singles for a token with no watermark inside
13 days and for a refused batch; on a market's rotation day both ways,
the single archived and `audit_missed` counting what the batch lacked.
The done line gains `prices_batch`. Rehearsal on 100 markets from the
12-05 slot's watermarks: 200 singles in 92 s against 10 batches + 38
audit singles in 22 s; 4,046 settled points identical on 200 of 200
tokens; audit 0 missed of 744. Estimated ~87 min off a run (`elapsed_min`
267 -> ~180). Off until the 12-06 run (flush trigger, closed walk) is
read; the flip and its predictions are in status.md's 12-05 third entry.
QA's `polymarket since-walk audited clean` reads the block's audit from
the same done line (FAIL on `audit_missed`, on most planned tokens
falling back, on 100+ batched tokens with none audited).

**First-seen tokens ride the plan too (12-05 14:30Z, same switch, still
OFF).** A token with no watermark is asked `FIRST_SEEN_DAYS` = 62 days
back, which the single path walks as five 14-day requests per token --
~2,960 requests for 12-05's 296 new markets. `PricePlan` now batches such
tokens 20 to a batch APART from watermarked ones (a first-seen batch is a
request per 14-day chunk, so a watermarked token must never ride in one),
over the same five windows; a refused chunk refuses the whole batch and
its tokens go to the single path whole; the rotation-day audit applies
unchanged. Only a token whose watermark is older than 13 days is still
single. The block gains `first_tokens` and `requests` (`batches` counts
batches, and a first-seen batch is five requests); the plan line ends
`(N of them first seen, asked 62 d back)`. Rehearsal 14:22-14:28Z on 60
markets asked from scratch -- the venue's 30 newest open markets (7-40
points a token) and 30 established ones (to 1,413 points): the plan, 30
batch requests + 16 audited tokens' singles, 53 s; the single path, ~600
requests, 268 s; **66,301 settled points identical on 120 of 120 tokens**
as multisets, 0 only in either arm; audit 0 missed of 10,417 points.
At 12-05's counts that is ~150 batch requests + ~85 audited tokens' 425
singles for 2,960 -- about 18 min of the run.

**The settled audit (`collector/settled_audit.py`, built 12-05; the
Kalshi sweep's last step since 12-06; mistakes #282).** The Kalshi sweep's per-series listing is by close time
from a watermark and filtered to `settled`, so a market that settles after
a later-closing sibling was swept is below the watermark for good. The
reconcile's trade-wire census repairs those that traded, two days later
and inside its request budget; those that never traded are on no wire. The
venue's `/markets` also filters on settlement time with no series
(`min_settled_ts`, `max_settled_ts`, `mve_filter=exclude`; contract in
[venues](venues.md)), so the audit walks everything that settled in a
window, hour by hour, and flags a market of a swept series that has no
`trades_swept` row and no `markets` row and closes at or below the
series' watermark -- whenever it settled, since every later sweep asks
from the watermark up (until 12-05 21:4xZ one that settled after the
series' newest sweep was left to the next day's audit, and was never
judged when that series errored or was skipped on the next run). A series
with no watermark keeps the older test: settled 10 min before its newest
completed sweep, which asked from its `--days` floor. `--commit` runs
`sweep_series(refetch_from=close, refetch_to=close)` per distinct close
time: the sweep's own repair, watermark neither read nor moved. A day of
window is ~105 requests and one ~0.35 s read-only hold. First run 12-05
15:09Z over 34 h: 133,968 settled, 74 never listed (KXSILVERH 71,
KXMISOINDM 3), repaired. The same walk proves a series EMPTY -- on the
rehearsed day 4,588 of 4,901 series had nothing settle, and none of the
285 the sweep found markets in was absent from it -- which is the lever
on the sweep's small class (153.8 of 311.3 min on 12-05, one listing
request per series); not built.

*As a step of the sweep (2026-12-06, `sweep.SETTLED_AUDIT_STEP`).* After
the per-series loop of a STANDING run (no `--series`, `--limit` or
`--refetch-from`; an aborted run does not audit), `sweep.main` calls
`settled_audit.run_step` and puts its block on the done line as
`settled_audit`:

```
 run N-1 start      run N-1 audit        run N start         run N audit
     |--- series swept one by one ---|       |--- series ... ---|
     ^                               ^                          ^
     floor of run N's window         a market settling here     walks [floor - 1 h, now):
     (less STEP_MARGIN_S = 1 h)      was "settled_after_sweep"   judges it against run N's
                                     for run N-1's audit         sweep of its series
```

The window starts at the START of the last run whose audit completed, not
at that audit's end: a market that settled after run N-1 reached its
series could not be judged then, and if it closed below the watermark run
N will not list it either. `data/settled_audit.jsonl` is the step's ledger
(one record a step: `run_start`, `lo`, `hi`, `complete`, the block); no
complete record means a 48 h first window, and a floor older than 168 h
is clipped and said (`clipped`). The read of the archive is under
`data/writer.lock` (`sweep._audit_read`), because the step overlaps the
poly sweep's write bursts and a queue waits exactly as long as the holder
holds (#167). Each distinct close time of each missed market goes through
the sweep's own repair (at most `STEP_MAX_RANGES` = 1,000 a step, three
consecutive raising ranges stop the asking), and the missed tickers are
then READ BACK: a market with neither a `trades_swept` nor a `markets`
row after its range was asked is `unrepaired`, whatever the repair
counted. The repair is asked UNCLAMPED (`sweep_series(purge_clamp=False)`):
12-03's batch settled 1,414 markets that had closed 08-03..09-25, the
clamped repair asked an inverted range for each of their 237 close times
and logged `no settled markets`, and a probe on 12-05 20:36Z found the
venue still listing them by close time (40 markets at `KXPLATINUMH`
08-03 22:00Z) with a quote candle -- the purge horizon counts from close
and says nothing about a market on today's settled listing. One range
by hand through the unclamped repair: 40 markets, 2 candles, one batch
candle request, 16.4 s, all 40 with a `trades_swept` row. A missed
market with no close time on the listing cannot be asked by one:
`no_close`, counted apart.
`status` is one of `clean`, `repaired`, `unrepaired`, `incomplete` (a
range raised or the budget ran out), `error` (the walk or the read
raised: nothing judged), `not_run`; only the first three complete the
audit and move the next floor. The block's classes partition `listed`:
`excluded + outside_universe + swept + settled_after_sweep +
above_watermark + tape_owed + missed`. QA's `kalshi late settlers audited
and repaired` (`qa_kalshi_settled_audit`, the sweep unit's journal from
the sweep's newest 06:10Z slot on -- a fixed lookback read the late done
lines of 12-02 and 12-03 as the next day's) passes on `clean` /
`repaired`, fails on the other three and on `clipped`, and is UNVERIFIED
on `not_run` or no block. The module no longer imports `collector.sweep`
at module level -- the sweep runs as `__main__`, and an import of it from
here would be a second copy of every counter it keeps -- so the sweep
hands the step its own `sweep_series` as the repair. The suite refuses
the walk's venue call (`settled_audit.fetch_markets`, conftest) and
redirects the ledger; a sweep test that drives `main` pins the step off
or fakes it.

**The tape backfill (`collector/poly_tape_backfill.py`, built 12-05, by
hand, NOT yet run).** Counts the population on the newest backup slot
(`--min-prints/--max-prints`, default exactly 3,000: 4,297 markets on the
12-05 slot; 1,721 more at 3,001-6,000), walks each tape from the top
with nothing held (`trades_since([cond], 0)`, 1,000 a page, `--max-pages`
50, 0.25 s between requests), lands 20 markets to a `writer_burst`
through `insert_trades`' id-scoped dedup and ledgers each walk in
`data/poly_tape_backfill.jsonl` (how it ended, requests, prints served,
prints inserted) -- after the burst, so a kill re-walks and never skips.
A re-run skips a tape that reached its end, and one cut by the page bound
unless `--max-pages` is higher now; a walk the venue stopped keeps its
prints and is walked again. It stops with exit 75 under `--min-free-gb`
(20), after three stopped or failed walks in a row, or when a second copy
holds `data/poly_tape_backfill.instance.lock`. Rehearsal on six capped
markets in a scratch archive: 29 requests, 28 s, 6 of 6 tapes ended in
4-7 pages, each longer than the archive's copy (+141 to +3,249 prints,
x1.05-x2.08), each insert equal to the venue's count less the archived
3,000, and the archived 3,000 the newest end of the tape every time. For
the 4,297: ~21k requests, ~5.6 h, ~5M prints. Run it outside the poly
sweep's hours, from a transient unit in the stable worktree (the command
is in the module docstring), when the disk has room.
