# Simulation honesty (why backtest results can be trusted, and how far)

Governing idea: a result may only be wrong in ways already priced in.
Five properties (design doc `docs/plans/hyxlab-v2/proposal.md` §0):
Provenance, Determinism, Bounded optimism, Self-verification, Durability.

## No-lookahead is structural, not conventional

Strategies see data only through `Context`/FeatureView: settlement
results hidden (a fallthrough bug once leaked them — now the
"adversarial peeker" test attempts to cheat every channel and must come
up empty), forecasts served strictly as-of the snapshot timestamp.

## Latency model (landed 2026-07-07 late)

`Simulator(latency=Δ)`: orders/cancels decided at t execute against the
FIRST subsequent snapshot of their market at ts ≥ t+Δ — the
decision-time quote is never fillable; orders whose market never prints
again are counted (`n_dropped_pending`), not filled. Δ=0 is exactly the
legacy engine. Tier-2 feed: `bookreplay.load_stream_snapshots()` replays
archived WS books into ms-fidelity snapshots (gap-honest: books unknown
inside stream_gaps until re-seeded, and since 2026-11-02 a gap row that
names its books `shard` blanks only the books that connection archived —
the sid prefix — while a shard-less row blanks all; snapshot images emit
only complete — partial images are states that never existed). First real sweep
(2026-07-07 stream, 313k snapshots/455 markets, tight-spread probe):
1s latency ≈ +0.4¢/contract and ~1% orders unfillable; 30s ≈ +0.6¢.
Latency sensitivity is now a standard verdict dimension.

## Fill model biases (Tier 1–2, v1/v2 engine)

- Taker fills at displayed touch, capped at displayed size: OPTIMISTIC
  (assumes the quote survived you).
- Maker fills only when the touch strictly crosses the limit:
  CONSERVATIVE (real makers also fill without the touch moving).
- Candle-derived snapshots have unknown depth (∞): strategies must
  self-limit via max_qty.
- Reactive market impact is **bounded, never modeled**: size-sensitivity
  sweeps + pessimism haircuts + persistence filters; the residual is
  delegated to the tier ladder (candles → book replay → live shadow).

## Queue-position bounds (design input for Tier-2 WalkBookFill, 2026-07-07)

B7 stream data (gap-free L2 deltas + trade tape, venue ms timestamps)
supports FIFO queue tracking for a simulated maker order: queue-ahead at
entry = level total (exact); fills = decrements coinciding with trade
prints, consume from the front (exact); **cancels are anonymous in L2**
— can't tell ahead vs behind, so the fill model must run BOTH bounds
(pessimistic: all cancels behind us; optimistic: all ahead) and report
the pessimistic one. Thin books narrow the bracket via exact-size
cancel↔placement matching. Preconditions: subscribe at market birth
(hourly ticker refresh may miss up to 1h — tighten when building this)
and verify Kalshi's documented price-time priority empirically before
trusting it. **Mapping verified 2026-07-14** (`python -m
simulator.prioritycheck`): the trade→book-decrement mapping the bracket
rests on (yes-taker→no-book@1-p, no-taker→yes-book@p) holds across the
archive — 18,707 prints / 8 markets / 24h, 99.65% land an exact-size
decrement at the predicted complement level within the model's 2s
window, and the naive same-side mapping fits 0 (so it is not
coincidence); residual 0.35% are no-decrement coverage gaps, not
mapping errors; timing median 0.14ms, p95 1.4ms, tail ~5ms (the ±1ms
claim is typical, not a bound; ABSORB_WINDOW=2s is safely generous).
This verifies WHICH level a trade consumes; the front-vs-back
consumption ORDER within a level stays bracketed (pess/opt), not
assumed — that needs a live maker probe (Tier-3, capital-gated).
**Re-read 2026-10-29 14:33Z** (`--series KXHIGHNY,KXHIGHCHI,KXHIGHMIA`,
the 09-20 population; `reports/priority_check/20261029T143335.json`):
the LEVEL mapping still holds on weather -- 10,859 prints / 8 markets /
24h, absorb_match 1.000, no_decrement 0, naive 12 -- but the exact
±5ms rate fell 0.978 -> 0.801 because the pairing delay widened
(median 1.54ms vs -0.82, p95 8.3ms vs 1.3, max 34ms): a stream-side
latency shift since the 10-23 book-coverage expansion, inside the 2s
window by 60x. **NOT verified on KXBTC15M**, which is now the top-8 by
prints (`20261029T143206.json`, 539,780 prints): absorb_match 0.814,
no_decrement_at_level 18.6% (0.18-0.28 per market), naive 0.65%. One in
five prints has NO decrement at the predicted level within 2s.
**ATTRIBUTED the same afternoon (15:00Z), and it is coverage, not the
mapping:** replaying the worst market's book (`KXBTC15M-26OCT282215-15`,
28% no-decrement) print by print, every one of its 19,562 misses fell
while the book was UNKNOWN -- the market traded from 02:00:00Z and its
first book image arrived 02:04:47Z; after seeding, 0 of 49,550 prints
missed. Seven of the eight markets had first-image lags of 285-291s
(the reconcile walk at :03:00 + ~106s); the eighth, created AFTER the
stream's 10-27 20:24Z restart, was subscribed at open (0.0s). The
`created` frames for the other seven arrived 10-27 20:01Z, 24-30h ahead
and 23 min before that restart, and `BookCoverage.pending_open` was
in-memory only. FIXED 2026-10-29 (`7b1380a` + `ddda611`, promoted
15:07Z): the queue is restored from the archive's `stream_lifecycle`
at boot (6,819 opens restored on the first working boot). So the level
mapping holds on KXBTC15M too, conditional on a book being held; the
foundation's gap was the first ~4m45s of each 15-minute market after a
restart, which is also where a quarter of its prints are.
**VERIFIED on the post-restore population 2026-10-29 20:16Z**
(`--series KXBTC15M --hours 5`, window from 15:15Z, 8 markets opening
15:30Z-16:15Z..., `reports/priority_check/20261029T201602.json`):
410,654 prints, absorb_match 0.9996, **no_decrement_at_level 97
(0.02%; per market 0-80, i.e. 0.00-0.17%)** against 18-28% before the
fix -- the coverage gap is closed, not reduced. exact (±5ms) 0.969,
timing median 0.10ms, p95 2.8ms. naive_would_match is 0.37% (0.19-0.66%
per market) rather than the weather reading's ~0: KXBTC15M carries
~16 book decrements per print (6.87M book rows for 411k prints), so an
exact-size decrement coincidentally landing at the same-side level
inside 2s is a density effect -- the complement mapping wins 270:1 and
it stays a watch, not a falsification (a falsification is naive
approaching absorb). Cost: one 13.1s hold on `hyxstream.duckdb`,
rss_anon peak 4.35 GB for the 1.05M-row market -- this probe is not
sized for a 1G-capped unit at this density.
**Re-read 2026-11-19 02:19Z, both populations, on the Wed backup slot**
(`--stream-db /home/devs/hyx-backups/hyxstream.Wed.duckdb`, window ending
11-18 03:30Z, 8G transient units, zero live hold; first live runs of the
11-13 copy-out path). Weather 24h (`20261119T021912.json`): 11,270
prints, absorb 0.999, exact 0.9495 (back up from 0.801), late 558,
no_decrement 11, naive 10. KXBTC15M 5h (`20261119T021929.json`): 572,586
prints, absorb 0.9999, no_decrement 41, exact 0.921 (was 0.969), late
45,110 = 7.9% (was 3.0%), over 500 ms 9,423 = 1.6% (was 0.6%), median
-0.43 ms, max 1,627 ms. **The mapping holds; what moved is the late
share, in opposite directions on the two populations.** `naive_would_match`
read 6,249, four times the 10-29 count, and that is NOT the watch above
firing: the naive level is only asked about prints that missed the ±5 ms
window, 99.8% of which the predicted level then absorbs late, so the bare
count scales with `late_decrement`. As a share of the prints it was asked
of it is 13.8% against 12.2% on 10-29 (weather 1.8%) -- the density
coincidence rate, flat. The report now carries that share
(`naive_frac_of_exact_misses`) and the count that is evidence:
`naive_only_match`, a naive fit where the predicted level never absorbed
the print -- **0 of 11,270 on weather, 11 of 572,586 on KXBTC15M** (of 68
unabsorbed prints). Read those two; never the bare `naive_would_match`.
NOT explained: why the late share moves (a pairing delay is the gap
between our trade socket's and a books shard's `recv_ts`, so it is
receive lag on this host, not the venue); the timing minimum sits at the
window edge (-1,999.9 ms), so a handful of the latest pairings may be
coincidental same-size decrements. Cost per run: 3-16 s on the slot,
rss_anon peak 2.5-2.9 GB.
**The late share, placed the same pass (02:45Z, same slot, same eight
KXBTC15M markets):** signed, the 45,111 late pairings are 31,683 with the
DECREMENT received first and 13,428 with the print first; past 500 ms it
is 9,411 against 12. So the tail is the trade socket's `recv_ts` running
behind a books shard's, and the -2 s window edge is where that tail is
cut (a pairing later than 2 s reads as `no_decrement`/`batched`: 68
prints, 0.012%). Both sockets' receive lag behind the venue's own
`src_ts` has a median of 40-46 ms all window, but its p99 climbs with the
hour: trades 106 ms (22Z) -> 150 -> 265 -> 434 -> 472 -> 498 ms (03Z),
books per market 148 -> 497 ms over the same hours, and the per-market
late share climbs with it (3.8% -> 9.8%). The 10-29 reading's window was
15-20Z. **Tested the same pass on all Kalshi trades, 48 hourly bins
11-16 03Z -> 11-18 03Z (one `recv_ts`-bounded query on the slot): it is
the hour.** Median receive lag 39-55 ms in every hour; p99 81-279 ms in
each of the 38 hours 05Z-23Z, and 250-501 ms in 00Z-04Z on BOTH nights
(11-17: 273 / 478 / 501 / 405 / 282; 11-18: 250 / 407 / 465 / 499), the
hours the tape runs 1.0-1.2M prints against 0.4-0.9M; the share past
500 ms is 0.5-1.0% there and under 0.1% in 33 of the other 38 hours. So
the late share is load at the US-evening peak, not a drift across weeks,
and the 10-29 (15-20Z) vs 11-19 (22:30-03:30Z) difference is the
window's clock time. **And it is OURS, not the venue's (02:45Z):** in
the 11-18 02Z hour, 26,711 of 1,166,031 prints were received more than
300 ms after `src_ts`, and 99.3% of them sit in 178 bursts about one
second long whose starts are 17-18 s apart (median 18, quartiles
17/18/18; the rest are multiples) -- `streamd`'s flush cycle, 15 s of
sleep plus the flush. The flush runs on an `asyncio.to_thread` worker and
its first second is pure Python under the GIL: `_book_order`'s sort, the
tuple comprehension and `csv.writer.writerows` over 200-300k rows. No one
of those calls freezes another thread (probe: a sleeping main thread's
worst stall is 16-29 ms through all three, stable interpreter), but a
thread that does I/O loses the GIL at every syscall and waits a switch
interval to get it back: a loop doing one `recv` + one `json.loads` per
iteration runs at **5.5% of its solo rate** (392,821 -> 21,510 it/s) for
the 1.14 s those steps take on 300,000 events. The daemon's main thread
averaged 30% of a core at 02:43Z, so a tenth of its capacity for a second
is a backlog of a few thousand frames, stamped `recv_ts` as it drains.
Measured levers on the same probe (`sys.setswitchinterval`): 1 ms 5.8%,
0.2 ms 15.9% with the staging 1.14 -> 1.60 s, 0.05 ms 36.0% with the
staging at 2.10 s -- the loop's share is bought with the flush's wall,
which is inside the writer's hold. NOT changed this pass: it is a
`streamd` change (a stream restart) and the lever that costs nothing is
structural -- encode each row to its CSV line on the loop at append time
(~3.7 us a row against ~75 us a frame) so the flush thread only writes
bytes. A voluntary yield between staging chunks buys the same thing at
the same price (`convoy2.py`, `time.sleep(0)` every K rows: K=2000 8.2%
of solo, 500 15.6%, 100 37.3% with the staging 1.28 -> 2.32 s; a 0.1 ms
sleep every 100 rows 42.0% at 2.74 s). The price is only a price because
the staging runs INSIDE the hold: `_insert` builds and writes every CSV
after `duck_connect` and `BEGIN`, though it needs no connection. Staged
before the open, the ~1.1 s leaves the writer's hold (1.8 s/flush, 11%
duty on STREAMHOLD) and a yield in it costs the archive nothing -- that
is the change to make, with the ENOSPC and restore-the-buffers paths
(`tests/test_stream_enospc.py`, #62, #119) re-proved around the new
order. One trap in that order: a flush refused at the open (a reader
holds the file, ~59 a day) would stage before learning it and re-stage
the whole growing buffer every tick of a long hold, so staged files have
to survive a refusal and be extended rather than rebuilt -- OR, which is
what shipped 2026-11-19 (15a7cfc), the order has a memory: a flush that
failed puts the next ones back on open-first (stage inside the hold, as
before) until one lands, so an outside hold costs ONE wasted staging and
the spill/snapshot invariants are untouched (`StreamStore._stage_in_hold`,
`tests/test_flush_stage_order.py`: the archive is writable from a second
process while a healthy flush stages, refused while it is in its
transaction; 4 mutants red). Staging yields 0.2 ms every 500 rows
(`STAGE_CHUNK_ROWS`, `STAGE_YIELD_S`). Measured on a scratch archive with
the stable interpreter, six 300k-event flushes each way
(`~/scratch/prio1119/flushbench.py`): hold 1.41-1.44 s -> 0.30-0.31 s,
flush wall 1.45 -> 1.78 s, a recv + `json.loads` loop at 41-43% of its
solo rate across the whole flush against 25%. One thing the real-ENOSPC
test caught: a staged file kept until the flush's `finally` sits on the
disk through the COMMIT and the close's checkpoint, and on a full
filesystem that is the room the commit needed -- each file is unlinked
as soon as it is loaded. FIRST PRODUCTION READING (stream restarted
14:38:08Z 11-19, all shards connected in 5 s, 0 GAP lines): Kalshi trade
`recv_ts - src_ts` over 25-min windows of the live archive (one bounded
read, held 0.39 s; `~/scratch/prio1119/lagwin.py`) -- p99 87 ms
(13:37-14:02Z) and 141 ms (14:12-14:37Z) before, 46 ms (14:39-15:04Z)
after, median 23-24 ms throughout; seconds containing a print lagged
> 300 ms 9 and 21 -> 3 (those 3 seconds carry 0.11% of prints, so one
burst that is not the flush is still there). The HOLD moved less than
the bench: `flush_hold` 1.57 s/flush over the ten stats lines before
(28.5-30.3 s per 18-19 flushes) -> 1.35 s over the four after (23.7-24.8
s per 18), worst flush 1.7-2.1 -> 1.5 s, duty 9.8% -> 8.1%. The "about
half" predicted on 11-19 02:50Z priced the staging at the bench's 300k
events a flush; production flushes ~105k rows, so the staging was ~0.2 s
of the hold and the other ~1.35 s is DuckDB's own insert, commit and
checkpoint-at-close on a 391 GB file. MEASURED BY STEP the same pass
(`flush_steps=<stage in hold>/<load>/<commit>/<close>` on the stats line,
`by step` on the digest's STREAMHOLD row; second restart 15:23:19Z): two
periods of 18 flushes, 28.1 and 27.7 s held -- load 1.80 / 1.48 s, commit
5.21 / 5.20 s, CLOSE 21.13 / 21.01 s. The hold is the checkpoint DuckDB
runs when the connection closes: 1.17 s of 1.55 s a flush (75%), commit
0.29 s, load 0.09 s. Scratch probe of the lever
(`~/scratch/prio1119/ckpt.py`, stable venv, one synthetic table): `PRAGMA
disable_checkpoint_on_shutdown` on the writer makes the close 0.002 s
and leaves a 7.8 MB WAL per 105k-row flush, which the NEXT flush's
commit checkpoints at DuckDB's 16 MB default -- one checkpoint per two
flushes; a read-only attach that meets the WAL replays it (open 0.046 s
against 0.006 s), does not remove it, and sees every committed row;
151,470,000 of 151,470,000 rows after eight such flushes. NOT
reproduced there: the cost itself -- the scratch close was a flat
0.044-0.050 s from 10M to 150M rows (82 -> 1,230 row groups), so whether
production's 1.17 s is per-checkpoint overhead of a 13B-row, ~100k-group,
seven-table file (deferral then divides it) or follows the bytes written
(deferral then only moves it) is open. **CLOSED 2026-11-19 20:27Z, and
the deferral is REFUTED before any build** (`~/scratch/prio1119/ckpt_rg.py`,
`ckpt_rg2.py`, stable venv): the missing dimension was the ROW-GROUP
COUNT, not the rows -- built at `ROW_GROUP_SIZE 2048` so 110k groups cost
226M rows, then appended to through a default attach, a 105k-row flush
holds 0.20 s at 5,000 groups (commit 0.034, close 0.153), 0.32 s at 24k,
0.40 s at 58k and 0.65 s at 107-110k (commit 0.19-0.20, close 0.44): both
steps follow the count, as production's 0.30 / 1.02 s do at ~109k groups
and seven tables. A deferred checkpoint does divide the close (0.012 s),
but the WAL it leaves makes EVERY open replay it, and the replay loads
the table's row-group metadata -- the same constant the shadow's poll
pays: the writer's own next open goes 0.007 -> 0.22-0.40 s (7.8 -> 54 MB
of WAL), a read-only attach 0.006 -> 0.20-0.41 s, and that reader's
bounded query 0.53 -> 0.84-0.88 s on top. Counted with the opens, the
writer's hold per flush is 0.65 s plain, 0.39 s at a checkpoint every 4
flushes and 0.42 s every 8 (worse: the replay grows with the WAL), while
every reader attach in three periods of four costs +0.55-0.6 s -- the
shadow's 0.73 s poll would be ~1.3 s -- and `backupslot.covering_slot`
would decline three slots in four. The hold `flush_hold` prints starts
after the open, so it would have shown the whole win and none of the
cost. What the curve does price is the layout lever: the per-attach and
per-checkpoint cost is the row-group count of the file being written, so
a writer on a young file (5k groups: 0.20 s a flush, a third of today's)
with the history in a file nobody writes is the change that moves both
`STREAMHOLD` and `SHADOWHOLD`; it is a design item (every reader's
`book_events` predicate, the backup's slot set, `covering_slot`), not
started. The cheap version of it -- a young TABLE in the same file, the
history renamed beside it under a `UNION ALL` view -- was probed the same
pass (`ckpt_tbl.py`: `hist` 110k groups + `hot` 5M rows in one 3.2 GB
file) and is HALF a lever: a reader of `hot` alone holds 0.002 s where a
reader of `hist` holds 0.46-0.50 s + 0.07-0.10 s of close, and the view
costs the same 0.002 s for a window past `hist`'s newest row (pruned on
table statistics), so the shadow's per-attach constant would go; but the
WRITER's flush into `hot` still holds 0.65-0.68 s (commit 0.03, close
0.60-0.63 against 0.18 / 0.44 into `hist`): the checkpoint at close pays
for every table in the file, written or not. The writer's hold needs a
separate FILE; the readers' needs only a separate table. Owed: the
00-04Z hours (p99 250-501 ms on both nights before) from the Fri backup
slot. Probes: `~/scratch/prio1119/convoy.py`, `convoy2.py`, `gil.py`,
`signed.py`. The before/after instrument already exists and needs no
daemon change: `recv_ts - src_ts` per hour over `stream_trades` on a
backup slot (p99 and the share past 300/500 ms), and the 17-18 s burst
spacing.
**The mapping on the VENUE's clock (same pass, shipped as the report's
`venue_clock` block; `20261119T024927.json` weather, `...024951.json`
KXBTC15M):** the same pairing with `src_ts` in place of `recv_ts` for
both the print and the decrement. KXBTC15M: 572,505 of 572,586 prints
have their exact-size decrement at the predicted level within +-5 ms
(0.9999; on our clock 0.9211), 98.5% within 1 ms, **late 13 against
45,110**, naive fits 17 against 6,249 (the 11 `naive_only` unchanged),
no_decrement 41 and batched 27 as before. Weather: 11,259 of 11,270
exact, late 0 against 558, 99.87% within 1 ms, naive 0. No row lacked a
`src_ts`. So the venue stamps a print and its book decrement in the same
millisecond, the +-1 ms claim of 07-14 is a bound on the venue's clock
rather than "typical", and everything the `recv_ts` reading called late
was this host. `ABSORB_WINDOW = 2s` in `queuebounds` pairs on `recv_ts`
and is what absorbs our jitter there; it is not generous at the peak
(the signed tail runs into the -2 s edge), and a `src_ts` pairing in the
model itself would make the window a few ms -- not changed, the bracket
is a pre-registered instrument and its next read is ~11-26.
Consequences until then: `recv_ts` carries up to ~0.5 s of our own flush
jitter once every ~18 s, on every channel at once but not equally (the
priority check's late tail is the trade socket behind a books shard); a
priority-check reading names its window's hours; pairing on `src_ts`
(both tables carry it at ms resolution) takes this out of the probe; and
a no-lookahead clock built on `recv_ts` is late, never early, so the
bias is conservative.

## Runtime accounting invariants

Checked after EVERY event, hard abort (`SimAccountingError`):
I1 cash ≡ proceeds − purchases − fees + payouts; I2 no negative
positions; I3 settlement conservation per market. An accounting bug can
never be reported as PnL. Fuzz test: 300 random snapshots × random
open/close/IOC orders must never trip them.

## Shadow ≡ replay equivalence (2026-07-12, real data)

The shadow-vs-replay divergence report on the first fully post-fix
window (run 20260712T004818: 15.3h live, 2,300 fills) shows EXACT
convergence: 2,300/2,300 fills matched, all price deltas 0, gross
cash and fees identical to the cent. The 69%/93% divergence measured
on the first report (run 20260709T234859) is fully attributed to
since-fixed infrastructure: flush-failure data loss (mistakes #12),
venue-unfiltered gap blanking (review H2), and the unrecorded trading
anchor. Replicated 2026-07-12 on a second
independent window (run 20260712T161018: 7.2h, 1,130/1,130 fills, all
deltas 0). Consequence: Tier-3 shadow and Tier-2 replay are ONE
semantics on identical data — the calibration question is now solely
about what the archive misses vs the venue (latency tail, fill-model
vs reality), not about internal consistency.

The divergence report classifies its handful of unmatched fills by
cause: `boundary` (within 60s of a window edge), `gap` (inside a
coverage break), `reseed_twin` (2026-07-17 refinement — an exact
(market, side, qty, price) counterpart exists in the OPPOSITE stream,
just time-shifted past the 2s match window: the start-of-run
seed-settling signature, where both streams produce the identical fill
at offset moments because their seeded books have not yet converged),
else `unexplained` — the only place a hidden fill-model discrepancy
could hide. On the closed 3.3-day run 20260713T064302 (11,943 fills,
99.92%/99.82% match, all price deltas 0), the twin refinement
reclassifies all 10 shadow leftovers and 15 of 16 replay leftovers
from `unexplained` to `reseed_twin`; genuine `unexplained` drops to
**1** (a single KXCPIYOY-26JUN fill at 06:47 UTC, still ~5.5 min into
seed-settling). So even the residual sub-0.2% is demonstrably
timing-shifted seed convergence, not fill-model divergence — the
taker-side haircut ≈ 0 conclusion has no unexplained residual left to
hide behind. The twin test is existence-only (asserts an identical
fill exists opposite, does not net counts).

`out_of_scope` (2026-11-16) is asked before all of them: the fill's
series is outside the universe the replay was scoped to
(`shadow_universe()`), so the replay cannot have traded it. Found on
run 20261014T030956 (10-14 -> 10-23, 61,812 shadow fills, 0.942 vs
shadow / 1.0 vs replay, reported 3,526 `unexplained`): read against the
shadow ledger, ALL 3,583 unmatched shadow fills are in 41 series outside
the universe, the first at 10-23 12:47:17Z -- two minutes after the
12:45Z promote that expanded the stream's coverage under a shadow still
running its unfiltered reader (mistakes #134) -- and the 58,229
in-universe fills are exactly the 58,229 matched. Nine and a half days,
in-universe match 1.0 both ways, price delta 0.0: the cost of #134 in
fills, not a fill-model divergence.

**2026-07-18 — first PERFECT convergence, on a second independent
multi-day run.** Run 20260716T130721 (post-restart successor to the
07-13 run; 2.3 days, 11,228 fills, first divergence check): 100.00%
match both directions, ZERO unmatched fills in either stream (all
four causes 0), every match exact-tier, all price deltas 0, fees and
gross cash identical to the cent. This run's book seed settled
cleanly inside a gap-free stream window, so there were no
seed-boundary leftovers to classify — confirming that the 07-13
run's sub-0.2% residual was start-of-run noise, and that taker
haircut ≈ 0 is a property of the machinery, not one lucky window.
Report: `reports/shadow_divergence/20260716T130721.json`.

**2026-09-09 — the first measurement in three weeks, and the first on
post-08-20 data.** Run 20260829T191841 (8.8 days, 38,143 fills, the
second-largest in the record): **100.00% match both directions, zero
unmatched in either stream, every cause 0, all price deltas 0, gross
cash 27,874.62 and fees 1,551.60 identical to the cent.** Taker haircut
≈ 0 now holds across four independent multi-day windows spanning two
months. The delay is the finding as much as the number: the report
defaulted to the run with the MOST fills, so it had been re-answering
the 08-20 question for three weeks while eight later runs went
unmeasured (mistake #46). Fee rate is stable across the gap — 1,551.60
/ 27,874.62 = 5.57% here vs 2,235.14 / 40,178.82 = 5.56% on the 08-10
run — so nothing in the fee model drifted underneath the equivalence
either. Report: `reports/shadow_divergence/20260829T191841.json`.

**The measurement now has a scheduler and a reader (2026-09-10).** Both
halves of mistake #46 were structural, and fixing the default fixed only
one. The report ran when a human remembered to run it, and its result
landed in a JSON file that nothing in the project read — so a haircut
that stopped being ≈ 0 would have been visible only to whoever happened
to open the file.

**2026-09-20 — the 2s match window's evidence could not fail, and the
field meant to carry it has never held a value.** The v2 matcher's own
design note named `nearest_dt_abs_mean_s` as the nearest tier's
calibration information. That mean is taken over the pairs the window
ADMITTED — the candidate list is filtered on `|dt| <= window` before
anything is averaged — so it is bounded by the window edge by
construction and cannot report a pairing the window missed (the
prioritycheck defect of 09-20, mistakes #67, in a second report).
Worse: it reads `None` in **all 13 archived divergence reports** — the
nearest tier has never claimed a single pair in production, so the
number offered as the window's justification has never existed.

`nearest_unpaired_dt` is the population that can answer the question:
for every fill no tier could pair, the |dt| to its nearest
same-(market, side, price) counterpart among the opposite stream's
still-unpaired fills, with no window bound at all. Measured on run
20260803T142853 (34,639/34,704 fills, 261 leftovers — the worst benign
window in the record): **182 leftovers have such a counterpart and all
182 sit beyond the 2s window** — min 2.53s, median 267.7s, max
15,543s (4.3h); 176 beyond 60s, 22 beyond 600s. The remaining 79 have
no unpaired counterpart at any dt.

So the window is vindicated, but now by a statistic that could have
said otherwise: the leftovers are not near-misses a slightly wider
window would rescue (2s → 60s would recover 6 of 182), they are the
re-seed population `reseed_twin` already identifies by existence —
225 of the 261. `no_counterpart` (79) legitimately exceeds
`unexplained` (36) because this census only counts counterparts that
were actually available to pair, while `reseed_twin` searches matched
fills too. Re-run of the newest run 20260907T142900 is **bit-identical
to the shipped report on every pre-existing field** (0 leftovers there,
so the census is correctly empty — a converged run carries no evidence
about the window either way, which is itself worth knowing).

  * `hyxlab-divergence.timer` (daily 01:20Z) runs
    `simulator.divergence --if-new`, which exits 0 in under a second when
    the selected run is already reported BY THIS CODE. The subject is
    (`latest_complete_run`, `report_code.sha`) -- mistakes #76 -- so the
    expensive path runs when the shadow daemon restarts OR any of the
    ~30 files in `simulator.divergence`'s import closure moves, and the
    second is the common trigger: 10-17, 10-19 and 10-20 01:20Z all
    re-derived run 20261005T091924 (a strategy registration promoted,
    then `hyxlab/store.py` twice for collector-only poly-sweep features).
    Cost of the expensive path, MEASURED on that run (52,887 fills,
    8.7 days): 20min 07-38s wall, ~22 min CPU, 8G peak == the unit's
    cap (reclaim, `max` 1302, PSI 0.11s), and `hyxstream.duckdb` held
    8.1-8.4s (one single-sample streamd stall episode at most). The
    08-29 run measured 30min 06s / 4G. All three re-derives reproduced
    the prior body byte for byte over its 41 subject fields -- the
    report is deterministic under code change -- and since 2026-10-21
    the report says so itself: `rederive` carries `prior_sha`,
    `identical` (None on a first derivation, never True) and the
    `changed` / `added` / `removed` field names, excluding the
    per-derivation stamp fields (`generated_at`, `report_code`,
    `attach_wait`, `rederive`); the journal line is
    `[divergence] re-derive vs prior sha ...: identical over N field(s)`.
    Since 2026-11-17 the delta also carries `detail`: HOW each changed
    field moved (`was`/`now`, or for a dict field its `added` /
    `removed` / `changed` keys with values), because the derivation
    overwrites the prior report -- its only witness. The 11-17 01:20Z
    line `changed 2: unmatched_replay_by_cause,
    unmatched_shadow_by_cause` was one new all-zero bucket
    (`out_of_scope`, from 0dbcb16), readable only by diffing two nights
    of journal; it now prints `unmatched_replay_by_cause
    (+out_of_scope=0)`.
    The closure is deliberately NOT narrowed to "files that could change
    the numbers" -- that judgment is the hand-bumped version constant
    #76 replaced; one honest re-derive per change is the price.
  * `qa_divergence` (in the daily QA run: 17:10Z since 2026-12-04, 15h50m
    after the 01:20Z timer; 10:00Z and 8h40m before)
    asserts three things: the newest FINISHED run has been measured
    within `DIVERGENCE_GAP_BUDGET_H` = 36h of becoming measurable, the
    exact-tier match rate is ≥ 0.99 in both directions, and mean
    |price delta| over matched fills is ≤ 1e-3.

Where the bounds come from, since a bound nobody can justify is the
defect this project keeps retiring. The 0.99 floor is the whole
post-matcher-v2 record: worst benign window 0.9927 (the 08-03 run, all
of it reclassified seed-settling), so ~1.4x headroom over anything the
machinery has produced, and 45x clear of the pre-fix 07-09 regime at
0.6943/0.9337 it exists to catch. A rate in [0, 1] is not a monotone
series, so a constant is the bound this failure mode earns — the test
mistakes #29 and #45 failed. The 1e-3 price ceiling is 0.1% of fills
disagreeing by a full Kalshi tick; the largest value the record holds,
broken era included, is 7e-6. It is deliberately the coarse arm — a fill
the replay never produced contributes no price delta at all, so the
match rate carries the sensitivity.

**Why this check cannot become the mask that #29 and #45 became.** Its
subject is the NEWEST finished run, not a fixed one. A run that becomes
permanently unmeasurable — its stream window aged out of the archive —
stops being the subject the moment the daemon restarts, so the check
goes green on the next run instead of staying red forever on the lost
one. That property is asserted directly
(`tests/test_qa_divergence.py::test_the_subject_advances_past_a_run_that_can_no_longer_be_measured`),
because it is the only reason this check is allowed to exist.

## The settlement leg (2026-08-02)

Until 5f05302 the shadow daemon had **no settlement path at all**.
`_settle` is reached only from `finalize()`, which sits after the
`while` loop in `main()`, and the unit runs with no `--duration` — so
the loop is `while True` and finalize never executes. However long a
run lived, it never credited a payout, never retired a settled
contract and produced no settlement record. This is a PRIOR cause to
the 100%-unobserved outcome coverage recorded on 08-01: coverage says
the data never exercised the path, this says nothing called it. See
mistakes #17. `_mark` is unaffected — it runs from `_equity` on every
snapshot, so the d07d8e8 carry fix was genuinely live.

The daemon now settles every poll (idempotent via the `qty > 0` guard)
and writes `shadow_settlements` (run_id, strategy, venue, market_id,
side, qty, result, payout, ts). The record exists because the fill
ledger holds opens and closes only: a consumer reconstructing a book
by summing signed fill qty resurrects every already-settled position —
the 7a89892 double count one level out, in the ledger instead of in
`_equity`. This is the named prerequisite for position continuity
across restart, which is not yet built.

**First realized settlement PnL, and it is a PROBE cost, not a
strategy result.** Replaying the shipped `_settle` over all 39
archived shadow runs against real `markets.result` settles 1,585
positions across 30 runs (winners and losers both retired; positions
in unresolved markets correctly left open). Pooled on MATCHED scope —
cost and fees restricted to the settled markets — payout 44,386.97
against cost 51,599.89 and fees 2,843.55: **realized -10,056.47, or
-19.5% of cost**, negative in 27 of 30 runs.

Read that number with its scope. Every shadow run to date is
`TightSpreadProbe`, a taker probe that crosses the spread to measure
fill realism; it is not a strategy under test and there is no
pre-registration, so this is **not a verdict** and nothing here kills
or clears anything. What it does measure is the round-trip cost of
crossing plus adverse selection, end to end through settlement, for
the first time — fees alone are 5.5% of cost. The settled subset is
also not a random sample of the book: it is the markets that have
resolved, which skews short-horizon (weather).

**A counting trap this measurement walked into first.** Summing
`payout` over the settled subset against `cost` over the WHOLE book
reads -19,644 and is an artifact — it is negative by construction
whenever any position is left open, because the unsettled positions
contribute cost with no possible payout. A payout summed over the
settled subset is only comparable to a cost summed over the same
subset. Same class as `flagged_day_weighted` / `new_share_vs_all` /
`tier_stability`.

**A second counting trap, same family (2026-08-23).** Comparing
equity across hours by each hour's MINIMUM measures volatility, not
level. The shadow daemon persists ~177 equity points an hour, so
`min(equity)` over an hour is an extreme of that hour's mark noise —
and the deeper an hour's noise, the lower its minimum, regardless of
where it opened or closed. Six status passes narrated an afternoon
"trough" in run `20260821T015256` from readings like "a NEW RUN LOW
−301.3 (17Z)". `simulator/shadow_diurnal.py` prices the artifact:
mean intra-hour range is 29–64 overnight but 253.2 at 17Z and **301.8
at 20Z** — 20Z is the loudest hour of the day, reading −153.1 at its
minimum and **+70.0 at its close**. The `min_gap` column (close minus
low) is 225.5 at 17Z and 223.2 at 20Z against 12–27 overnight, so
roughly 225 points of the "trough" was the sampling rule. Read at the
close the curve is one clean daily oscillation: +72 (03Z) → −247
(16Z) → +150 (22Z).

**Rule: pick a sampling convention before comparing a curve across
buckets, and publish the dispersion beside the level.** Hour-end is
the level series; the range belongs in the same row so the confound
cannot be read without seeing the noise that produced it. Same class
as `flagged_day_weighted` and the matched-scope trap above — the
statistic was fine, the comparison across unequal denominators was
not.

Corollary the same report establishes: the daily shape is a MARKING
story, not a transaction-cost one. Splitting each hour as `d_equity =
−entry_drag + reval` (a taker pays the ask and is marked at the mid,
so new fills book `(ask − mid) + fee` on entry) gives drag of 9–21/hr
against reval swings of ±195 — and the two big reval hours carry ZERO
settlements, so they are not `settle-and-slide`. The drag figure is a
MODEL: it assumes `mid == ask − half a tick`, true by construction
only under a one-tick spread gate, so a fill from an ungated strategy
nulls `reval` rather than reporting a number built on an unmeasured
spread.

## Blind-seed window: pre-registered exclusion (2026-11-14 20:16Z)

**Written and committed BEFORE any shadow report was re-run under it.**
The last `shadow_diurnal` report on disk is 2026-11-02 02:22Z; the 11-day
run `20261103T022100` has never been read by it.

Mistakes #196: from the first per-shard `stream_gaps` row
(`2026-11-02 08:29:16Z`, read from the table) until the fix (b66d2f4,
run `20261114T145455`, the first with `shadow_runs.seed_floor` set), a
shadow run seeded most books as unknown and its tradeable universe
widened over hours as shards reconnected. Its equity is real but is the
equity of a narrower book than the one the run is named for.

**Rule.**

1. *Population:* runs with `seed_floor IS NULL` and
   `started_at >= 2026-11-02 08:29:16Z`. On today's ledger that is six
   runs: `20261102T082927`, `20261103T022100`, `20261113T233700`,
   `20261114T023033`, `20261114T042655`, `20261114T143236`.
2. *Window:* every clock-hour bucket that starts before
   `started_at + 12 h`. Twelve is the upper end of the range already
   published from the 11-day run's 300 s lines (2.7% snapshots per event
   in its first 6 h, 8-13% after; "blind for its first 6-12 h") -- taken
   at the conservative end, not tuned to any downstream number.
3. *Effect:* those buckets are flagged `blind_seed` and treated exactly
   as bound 2's partial hours in `simulator.shadow_diurnal` (out of the
   profile, the panel, the level test, the by-day table); the count is
   published in the `validity` block.
4. *Not touched:* the divergence replay (it replays a legacy run as it
   ran, blind, by design -- the match rate is about the engine, not the
   universe); `shadow_attribution`/`shadow_coverage` whole-life numbers
   already published (they stand, annotated as including a blind
   window); no strategy verdict (none rests on a post-11-02 shadow run).
5. *No second look:* the window is not re-fitted after the re-run. If
   12 h turns out visibly short on some run, that is recorded as a
   finding, not as a new constant applied to the same data.

**Predicted effect, with the arithmetic** (stated before the run):
`20261103T022100` started 02:21Z, so buckets 11-03 02Z..14Z are flagged:
13, one already partial, 12 newly excluded. 11-03 was never a whole
clock (the run began at 02Z), so its panel-day count does not move;
hours-of-day 03Z-14Z each lose one draw. Expected: no status changes on
that run. The five short runs (22 min to ~18 h) lose most or all of
their whole hours; all were under `MIN_DAYS` already, so the only
movement is `underpowered` -> `unscorable` in the power census.

**Result (2026-11-14 20:18Z, `simulator.shadow_diurnal` bound 17, one
0.5 s hold on `hyxshadow.duckdb`).** The prediction held on every line.
`20261103T022100`: 13 buckets flagged (11-03 02Z..14Z), whole hours
260 -> 248, panel days 9 -> 9, profile `powered` (10 draws at the weakest
hour, unchanged), level `underpowered` both ways (9 panel days of the 10
needed), shape `does_not_repeat` both ways with the weakest pair at
rho -0.937 in both; the only movements are 10 day-pairs with 11-03 going
unscored (9 shared hours < 12), `off_panel_deltas_excluded` 44 -> 32 and
the loudest hour's mean range 341.3 -> 371.7. Short runs:
`20261102T082927` 17 -> 5 whole hours (still `underpowered`);
`20261113T233700`, `20261114T023033` and `20261114T042655` lose every
whole hour and move `underpowered` -> `unscorable`; `20261114T143236`
(22 min) has no equity row and was never in the report. Census over 66
runs: 12 powered / 40 underpowered / 14 unscorable -> 12 / 37 / 17. **No
published shadow verdict rested on a blind window**; the rule stays in
as the bound that keeps it so. This was also the first diurnal reading
of the 11-day run: the 12th powered run and the 12th `does_not_repeat`.

**Item 4's annotation, shipped 2026-11-14 21:08Z.** The rule's
definition moved to `hyxlab.shadowruns` (`blind_seed_until`,
`blind_seed_block`) so the three reports share one copy, and each run in
`shadow_attribution` and `shadow_coverage` now carries
`blind_seed_status` (`not_in_population` / `partly_blind` /
`wholly_blind` / `unplaceable` -- the last for a run the ledger has no
`shadow_runs` row for, never folded into the first),
`blind_seed_until` and `blind_seed_life_hours`. No total changes. The
hours run from `shadow_runs.started_at`, which precedes the first equity
tick by the seed, so a wholly blind run can read more blind hours than
`life_hours` (2.87 vs 1.64 on `20261113T233700`). First reading over the
66 attribution runs: 61 outside the population, 2 partly blind
(`20261102T082927` 12.0 of 17.8 h; `20261103T022100` 12.0 of 261.2 h --
4.6% of the life behind equity delta +706.0, realized +3,493.3, open
carry -2,787.3), 3 wholly blind (the 11-13/11-14 short runs, 3-86
positions, none settled).

## Replay-equivalence guarantee (2026-07-08)

Feeding the sim incrementally (simui's `ReplaySession.advance` in
arbitrary time chunks, with pending-gap bookkeeping) is proven to
produce **bit-identical fills and equity** to the canonical one-shot
`replay_snapshots → Simulator.run` path — permanent test on a seeded
synthetic stream (images/deltas/gaps/latency), plus a real-data check
on the 587k-event KXHIGHCHI-26JUL07 window (35/35 fills, 56,454 equity
points identical). Consequence: what a human trades in simui is exactly
what a backtest would score; there is one replay semantics, not two.

## Correctness gates (each caught a real defect)

- **Forecast MAE gate**: day-ahead MOS vs climate report must be
  1–5°F with exact-match <60%, else no PnL is computed. Fired on Miami
  (MAE 1.28 — legitimately easy station); leak ruled out via 25%
  exact-match before any PnL was seen.
- **Crossed-candle gate**: Kalshi candle bid/ask closes can be crossed
  or sentinel (34,055 rows = 1.3%); excluded at replay. Weather-v1
  re-run through clean data: FAIL confirmed slightly worse (−$425).
- **Mirror invariant** (landed 2026-07-07): Kalshi no_ask ≡ 1−yes_bid;
  violation = corrupt pipeline, never opportunity.
  `Store.mirror_violations()` runs in `sweep --doctor` (0 on the live
  archive) + synthetic corruption tests.
- **Capability guard** (landed 2026-07-07): strategies declare
  book-structure needs (`Strategy.requires`); callers declare feed
  capabilities (`hyxlab/capabilities.py` helpers); `Simulator.__init__`
  raises `VacuousBacktestError` on mismatch — undeclared counts as
  absent. Motivated by a vacuous PoC — rebalance arb on Kalshi candles
  can NEVER fire (complement books), and the sim returned a polite zero
  instead of an error. The guard also flushed out a vacuous determinism
  self-test (rebalance over complement quotes = zero fills) and removed
  the same dead rebalance run from `run_backtest.py`.

## Pinning & reproducibility

Golden synthetic episode (PnL exact to the cent, $6.52), determinism
probe (same inputs ⇒ identical metrics), run manifests in `data/runs/`
(git rev, params, data fingerprint, trial counts for DSR deflation).

## Gotchas

- Test helpers that derive NO quotes as YES-complements make two-sided
  discounts impossible by construction — twice caused vacuous tests.
- A backtest on candle closes is hourly-decision fidelity; strategies
  living inside the gaps (latency, MM) cannot be evaluated there.

## Related
- [strategy-verdicts](strategy-verdicts.md) — what these rules killed
- [data-pipeline](data-pipeline.md) — provenance columns feeding this
