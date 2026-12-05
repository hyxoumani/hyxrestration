# Mistakes log

Format: what happened → root cause → error type → prevention tier
(gotcha → rule → hook). Escalate anything recurring.

## 2026-07-06/07 session

1. **DuckDB stored box-local timestamps.** tz-aware inserts silently
   converted to machine-local. Root cause: unverified assumption about
   driver semantics. Type: `wrong-assumption`. Prevention: RULE —
   `store._naive_utc()` on every insert + migration test. ESCALATED.
2. **Settlement result leaked to strategies.** Sanitizing branch built a
   cleaned MarketInfo but fell through to `return info`. Root cause:
   missing early return; no test attacked the channel. Type:
   `missing-verification`. Prevention: HOOK-equivalent — adversarial
   peeker test in CI. ESCALATED.
3. **Vacuous PoC backtest (twice, once in prod run).** Rebalance arb run
   on complement-book data where its trigger is impossible by
   construction; sim returned polite zero fills. Root cause: no
   contract between strategy assumptions and data capabilities. Type:
   `wrong-assumption`. Prevention: RULE — capability guard
   (`hyxlab/capabilities.py`, enforced in `Simulator.__init__`): a test
   that cannot fail is an error. Landing it exposed two more instances
   (vacuous determinism self-test; dead rebalance run in
   run_backtest.py). ESCALATED (2026-07-07).
4. **`pgrep -f` self-match.** Monitoring/kill commands matched their own
   cmdline; reported dead sweep as alive; pkill killed its own shell.
   Type: `tooling-footgun`. Prevention: gotcha — quote patterns / match
   binary path.
5. **4h background job with buffered stdout.** No progress visibility;
   masked the fact the sweep had died. Type: `ops-blindness`.
   Prevention: gotcha — always `python -u` + harness-tracked background
   tasks, never nohup chains.
6. **Migration double-shift near-miss.** Per-distinct-value UPDATE loop
   would have re-shifted colliding values; caught in self-review before
   running. Type: `algorithm-bug`. Prevention: gotcha — timestamp
   migrations as single atomic SQL expressions.
7. **Crossed-candle contamination (1.3%).** Fills at phantom quotes in
   weather v1; found by testing a theorem the user challenged. Type:
   `missing-context` (venue data semantics). Prevention: RULE —
   replay-time gate in `candles_as_snapshots`. ESCALATED.
8. **Weather smoke-peek before pre-registration.** 10-day NYC +23% peek
   preceded threshold lock; disclosed in prereg; full sample showed it
   was noise. Type: `process-slip`. Prevention: gotcha — pipeline smoke
   tests on synthetic data only.

9. **Kalshi WS parsers built on assumed cents-integer fields.** First
   stream-daemon smoke run captured ZERO rows: live frames use
   string-dollar fields (`yes_price_dollars`, `count_fp`, `delta_fp`,
   `{yes,no}_dollars_fp`), not the cents shapes assumed from memory.
   Root cause: probe-before-build skipped because the protocol was
   "already verified" — but the spike only verified auth + channel
   behavior, not field-level schemas. Type: `wrong-assumption`.
   Prevention: gotcha — a probe must capture the exact frames the
   parser will eat; caught same-session because the smoke test asserts
   rows landed, which is the cheap tripwire to keep.

10. **Box-local timestamp corruption RECURRED (item 1's exact failure).**
    New store writers (insert_trades, insert_poly_prices) passed
    tz-aware datetimes straight to DuckDB; 5.4M trade rows landed
    shifted −5 h before a poly unit test caught the mechanism. Root
    cause: the `_naive_utc` RULE lived per-writer, so every NEW writer
    could silently skip it. Repaired by single atomic +5 h UPDATE,
    verified against API created_time ground truth. Type:
    `wrong-assumption` (recurrence). Prevention: ESCALATED rule → test:
    store tests now assert stored ts values for tz-aware inputs on the
    new writers; any future writer must ship with the same assertion.

11. **`pgrep -f` self-match RECURRED (item 4's exact failure, twice in
    one session).** `pkill -f "hyxlab.simui"` inside compound commands
    killed the agent's own wrapper shell (the harness embeds the whole
    command line in a `bash -c` cmdline, so the pattern always
    self-matches) — aborting the rest of the script both times,
    including a server restart that then never ran. Root cause: the
    gotcha tier relied on remembering; compound commands make the
    self-match invisible. Type: `tooling-footgun` (recurrence).
    Prevention: ESCALATED gotcha → RULE (`.claude/rules/ops.md`):
    never `pkill -f <pattern>` when the pattern appears in your own
    command line — use a bracket class (`sim[u]i`) AND keep launch
    strings out of the killing command, or kill by held PID.

12. **flush() lost the batch it claimed to hold (silent archive holes,
    2026-07-11).** `streamstore.flush()` swapped buffers into locals
    *before* `duckdb.connect()`; when a reader (shadow/simui/QA) briefly
    held the file lock, connect raised and the 15 s batch was
    garbage-collected — while the flusher logged "buffer held for
    retry", which was false. 18 occurrences Jul 9–11 left unmarked holes
    that surfaced only as slowly-growing negative reconstructed book
    levels in daily QA (and even that signal was ~90% noise, because the
    QA reconstruction itself was unsound — it keyed snapshots on
    `max(seq)`, but Kalshi seq is subscription-scoped and resets per
    reconnect). Root cause chain: recovery path never tested + recovery
    log message asserted behavior the code didn't have + QA check
    written against imagined rather than observed seq semantics. Type:
    `untested-recovery-path` + `wrong-assumption` (venue seq semantics).
    Prevention: regression test now proves a failed flush preserves the
    buffer; QA reconstruction rewritten time-ordered with a seeded
    seq-reset test; the 18 lost windows retro-marked as
    `flush_failure_backfill` gap rows. Lesson worth escalating if it
    recurs: **a log line describing a recovery guarantee is a claim —
    test it like one.**

13. **ALFRED session poisoning misread as throttling (2026-07-12).**
    All 7 series timed out in-run while a lone fresh-session probe
    succeeded instantly; first diagnosis (rate throttling) led to a
    retry-pacing fix that failed the same way. Actual cause: one
    read-timeout leaves the shared requests.Session's keep-alive
    connection wedged; every subsequent request on that session times
    out. Fix: fresh session per attempt. Type: `wrong-assumption`.
    Aggravator: the runner's `| tail -N` pipe cut the earlier error
    lines, hiding that ALL series failed — diagnose from full logs or
    journals, never a tail-truncated pipe.

14. **A green check that could not go red, on a metric that was noise
    (2026-07-29).** `qa.py`'s seq-continuity check grouped Kalshi book
    events by `sid`, but `seq` is connection-scoped and `sid=1` is
    reused per connection — so 9 reconnect runs were welded into one
    min..max range and the interleaving reported as holes. The figure
    was not just wrong but window-dependent: 1,468,944 at 07:00, 0 at
    08:16, same data. Its pass condition (`holes == 0 or gaps > 0`) was
    separately satisfied by any one of production's ~392 gap rows, so
    the check had never been able to fail. Corrected reading: 44 holes
    over 9 runs, 0 unexcused. Type: `wrong-assumption` (venue semantics
    unverified) + `vacuous-assertion`. The tell that should have been
    caught earlier: the SAME file, 20 lines below, already documented
    `seq ... resets on every reconnect` for the reconstruction query —
    **a constraint recorded in one code path is not enforced in its
    neighbours; grep the invariant, don't trust the comment's scope.**
    Escalated to test (three regressions incl. a non-vacuity control)
    and to `venues.md` as durable venue semantics.

14. **2026-07-30 — the fix for #13 was vacuous in the same way, and its
    first FAIL was an artifact of its own scoping.** a556b31 replaced
    "any gap row in the window excuses any hole" with "a gap row
    overlapping the RUN excuses that run". But every completed
    connection run ends in a logged reconnect, whose gap row touches the
    run's endpoint — so every completed run was pardoned wholesale (run
    6's holes at 17:55 pardoned by the 21:29 reconnect, 3.4h later), and
    the only run that could fail was the still-open one, which failed
    spuriously and self-cleared an hour later. Narrowing a scope is not
    the same as scoping it correctly: **an excusal must be scoped to the
    thing it excuses (the hole), not to any container that happens to
    hold it.** Type: `vacuous-assertion` (second occurrence in the same
    check). The deeper defect underneath: the check asserted a property
    of the WIRE by counting ARCHIVED ROWS, and the two differ by exactly
    the frames `parse_message` discards — proven by SeqTracker logging
    zero `seq_gap` rows across 70 archived holes. **Before counting
    absences, check that the recorder writes a row for every event it
    saw; a missing row is only evidence of a missing event if it was
    ever going to be written.** Escalated to test (five regressions,
    incl. the foreign-channel case and a void-row integration test) and
    to a capture-side fix (`kind='void'` rows) so the archive records
    the full wire sequence rather than only its rowful frames.

15. **2026-07-30 — a conservatism tier that took its sample size from
    one unit and its point estimate from another.** `flagged_day_robust`
    exists because same-day ladders resolve off one underlying path, so
    it computes Wilson with n = days. But it left `implied`/`realized`
    market-weighted, so a 106-market day outvoted a 1-market day 106:1
    in the mean while both counted as a single draw in n — the tier
    applied the day model to the variance and the market model to the
    mean, and the mismatch is the very correlation it was built to
    bound. Measured: Financials 24h d8 read +0.1289 where the
    day-weighted gap is +0.0208 (6.2x). Crucially the error was **not
    conservative** — it inflated a gap wherever the largest days agreed
    with the signature, which is the direction that manufactures
    findings. Consequence: 13 "day-robust" survivors fell to 5, and
    every high-decile survivor (the "favorites realize above implied"
    half of the standing signature claim) was demoted. Type:
    `unit-of-counting` (eleventh occurrence; first one located inside a
    correction shipped for an earlier occurrence of the same class).
    **When you weaken a statistic to account for correlation, weaken
    BOTH sides — an effective sample size applied to a mean computed in
    the un-corrected unit is not a bound, it is a different statistic.**
    Escalated to test (four regressions; the load-bearing one asserts
    the day-weighted gap NUMBER, so a bug-preserving implementation
    fails on the value rather than on a missing key — verified by
    mutation) and to a reported tier (`flagged_day_weighted`).

16. **2026-07-30 — a sentinel nobody reads is not an alarm, and the fix
    for #14 removed the only detector it had.** `kind='void'` rows were
    added so a frame that archives no book level stops reading as a seq
    hole, and the code comment claimed they "make a Kalshi schema change
    loud". Nothing ever read them. The rows also carried no frame type,
    so an empty-ladder snapshot, a control ack and an unrecognised NEW
    frame type all wrote the identical row. The net effect is an
    INVERSION of detection: before the fix, a frame type this parser did
    not understand left a seq hole and turned the QA seq check red;
    after it, that frame writes a void row, the seq check reads green,
    and no other check looks — the fix traded a detectable failure for
    an invisible one while asserting the opposite. Type:
    `unverified-claim` — the same class as #12 (a comment describing a
    guarantee is a claim, not an implementation), here on a detection
    guarantee rather than a recovery one. **A fix that closes a symptom
    must say what now carries the signal the symptom used to carry; if
    the answer is a row/field, name the consumer that reads it in the
    same commit.** Escalated to test (four regressions; the load-bearing
    one asserts BOTH halves — the seq check stays silent on an unknown
    frame type, proving it is blind rather than redundant, and the new
    check fires naming the type — plus a discrimination control so the
    check is not merely always-red, both verified by mutation) and to a
    reported check (`void frames are known types`).

17. **2026-08-02 — a code path can be untriggered because it is
    UNWIRED, not because the data never reached it; three passes
    attributed the wrong cause.** The 07-31 settlement retirement
    (7a89992) was recorded three separate times as having "no live
    position to act on", and the 08-01 08:30 pass explained that with
    the shadow track's 100%-unobserved outcome coverage — "at 100%
    unobserved, 'no live position was touched' is arithmetic, not
    luck." True, and not the reason. `_settle` is called only from
    `finalize()`, which sits AFTER the `while` loop in
    `simulator/shadow.py:main`, and the unit runs with no `--duration`
    — so the loop is `while True` and finalize is unreachable in the
    daemon. Settlement never ran in production at all: no payout was
    ever credited, no settled contract ever retired, at any coverage.
    The coverage explanation is sufficient but not prior, and because
    it was sufficient it stopped the enquiry. Type: `wrong-assumption`
    — the same class as #12/#16 (a claim about our own code's
    behaviour left unverified), here about REACHABILITY rather than
    about a guarantee. **Before attributing a null result to the data,
    check that the path is wired: find the caller. A coverage
    instrument measures whether the data could have exercised a path
    and says nothing about whether anything calls it.** Note the
    contrast that makes this precise: `_mark` (d07d8e8) runs from
    `_equity` on every snapshot and WAS genuinely live — the same
    pass's conditional negative was correct for the mark fix and wrong
    for the settlement fix, and nothing distinguished them until the
    call sites were read. Escalated to test (nine regressions; the
    load-bearing one asserts cash and the retired book after a
    `poll_once` with `finalize()` never called, so a settle-at-shutdown
    daemon fails on arithmetic rather than on a missing row — verified
    by mutation, six, including the winners-only record that 7a89992
    originally survived).

18. **2026-08-04 — `git checkout <file>` as "undo the mutation" reverted
    the WORK, not just the mutation.** Mutation-verifying a new test
    (drop the dedupe clause via `sed`, expect red) on a file whose fix
    was still UNCOMMITTED, then restoring with `git checkout
    hyxlab/store.py` — which restores HEAD, i.e. the state before the
    fix existed. The set-based `upsert_markets` rewrite vanished; the
    full suite caught it minutes later only because the new empty-batch
    test happened to fail against the old code too. Type:
    `tooling-footgun` — checkout restores the last COMMIT, and on an
    uncommitted file that is someone else's baseline. Prevention: RULE —
    commit (or `git stash push`) BEFORE mutation-testing; the mutation
    then reverts with `git checkout`/`git restore` safely, and the
    verification run is against exactly what will ship.

19. **2026-08-05 — a session-tied background task is not a launch: the
    08-04 20:42Z manual tradepass drain died with the session that
    started it, silently, before sweeping one market.** The prior turn
    launched the 120-min deadline-boxed drain as a harness background
    task and ended; `trades_swept` shows the last row at 15:24Z (the
    timer run's crash) and the pending count unchanged at 16,868 —
    zero progress, zero captured output, discovered only because the
    next turn's gate-check queried the DB instead of trusting the
    status page's "launched". Type: `ops-blindness` — same family as
    #5 (uncaptured long jobs), new mode: the harness tracks the task
    only while the session lives. Prevention: RULE (ops.md) — any job
    meant to outlive the turn goes through `systemd-run --user`
    (transient unit, journald-captured, session-independent); harness
    background tasks are for work you will personally await this turn.
    The relaunch (02:17Z, unit `hyxlab-tradepass-drain`) applied it.

20. **2026-08-10 — an ad-hoc read-write connect to the shadow ledger
    killed the daemon: run 20260808T063109 died at 1d20h on an
    unhandled persist-time lock conflict.** At 02:16:14Z shadow's
    `ledger.persist` hit `duckdb.IOException: Could not set lock on
    hyxshadow.duckdb` — the lock was held by an ad-hoc python process
    (almost certainly the prior status pass querying the ledger with a
    default read-write `duckdb.connect`). The daemon had no handler on
    the persist path, exited 1, and systemd's restart opened a NEW run
    — ending the accumulating settlement-cohort series one day before
    its second cohort read. Two compounding causes, both known
    classes: (a) writers must hold-for-retry on lock declines (streamd
    got this 2026-07; shadow's ledger never did — item 12's family);
    (b) ad-hoc readers must connect read-only via
    `hyxlab.store.connect_retry` (the 07-12 recurrence-audit rule —
    this is its first WRITE-SIDE casualty: the reader's default-mode
    connect was the lock HOLDER, not the victim). Type:
    `incomplete-hardening` + rule regression. Prevention: persist
    decline now held-for-retry (regression-tested, counters advance
    only on success); ops.md rule extended — ad-hoc queries on ANY
    live DB (archive, stream, shadow ledger) are read-only, no
    exceptions.

21. **2026-08-12 — counting a journal signal by paraphrase instead of
    the literal log string produced a false zero, twice.** Monitoring
    passes track "streamd flush declines", but the actual journal line
    is `flush FAILED (...); N rows held for retry` — there is no word
    "decline" in it. The 02:35Z audit had already corrected one
    undercount (grep-window artifact); the 14:30Z pass then reported
    "ZERO new declines since 08:25" while the journal shows three in
    that window (08:40:46Z, 08:56:38Z, 10:00:01Z) — a phrase artifact
    this time. Same family as item 12: a tracked operational metric is
    a measurement, and a grep pattern is part of its definition. Type:
    `wrong-assumption` (measurement-by-paraphrase). Prevention: the
    canonical command is now recorded on the status page — count with
    `journalctl --user -u hyxlab-stream | grep "flush FAILED"`, never
    a paraphrase; when a tracked count reads zero, re-derive the
    pattern from source (`collector/streamd.py` flusher) before
    trusting it.

22. **2026-08-13 — journalctl `--since`/`--until` interpret bare
    timestamps in LOCAL time (box is UTC-5), while every tracked mark
    on the status page is UTC.** An 08:15Z pass queried
    `--since "2026-08-13 06:00"` intending 06:00Z and got `-- No
    entries --` — that timestamp is 11:00Z, the future. An empty read
    from a window mistake is indistinguishable from a true zero (same
    trap as item 21's false zero). Caught in-pass because a daemon
    known to be logging "had no entries". Type: `wrong-assumption`
    (clock-domain mismatch in a measurement). Prevention: journal
    windows use explicit UTC (`--since "2026-08-13 06:00 UTC"` works)
    or `journalctl --utc`; and an empty journal read over a window
    that should contain routine lines (stats every 5 min) means the
    window is wrong, not that the daemon was silent.

23. **2026-08-22 — a five-night failure model was never tested outside
    the window it postulated, and the fix it justified moved a timer
    for nothing.** The poly keyset walk logged `INCOMPLETE` every
    night at ~05:04Z. Four nights of that clock, with the failing page
    varying (11,600 / 11,700), was read as "the constant is the CLOCK,
    not the page" — a daily Gamma fault window — and the conclusion
    was written into the function docstring, a longer retry ladder
    (7 attempts, ~18 min), and a promoted timer shift (05:00Z ->
    04:15Z) meant to duck it. The very next walk died at 04:19Z, same
    page, and the one after that too. The model had survived five
    nights only because nobody had ever run the walk at any other
    hour: the discriminating experiment was a single daylight replay
    of the FULL walk, ~3 minutes, available from day one. Run at
    08:2xZ it reproduced the 500 on demand, and three volume-banded
    walks then pinned the trigger to each walk's own volume floor —
    Gamma 500s on the last page of a long chain instead of returning
    `next_cursor: null`. The nightly clock was never the constant; the
    *floor* was, because `min_volume` is the same every night. Type:
    `wrong-assumption` (a hypothesis confirmed only on data that could
    not discriminate it). Prevention: **a failure model that predicts
    "only under condition X" is not adopted until it has been tested
    under NOT-X.** Repeated observations under X are not evidence; the
    single cheap negative control is. Corollary, from the cost here: a
    remediation shipped on an untested model (the ladder, the timer
    shift) buys nothing and makes the model look load-bearing — one
    replay before promoting would have saved both. Note the earlier
    single-request replay of the failing *cursor* returned 200 and was
    read as supporting the window; a single request is not the walk,
    and it discriminated nothing.

24. **2026-08-23 — six status passes compared a curve across hours by
    each hour's MINIMUM, and narrated the resulting artifact as a
    market feature.** The shadow equity curve was reported with lines
    like "a NEW RUN LOW −301.3 (17Z)" and "08-21 traced the same
    15-17Z dive to −296.9", and a repeating afternoon "trough" was
    entered in the next-pass queue three times as a specific question
    to chase. But the daemon persists ~177 equity points an hour, so
    an hour's `min` is an extreme of that hour's mark NOISE — and
    min-sampling therefore manufactures depth in proportion to
    volatility, not level. `simulator/shadow_diurnal.py` measured it:
    mean intra-hour range is 29–64 overnight against 253.2 at 17Z and
    301.8 at 20Z, and the close-minus-low gap is ~225 in exactly the
    two hours being quoted against 12–27 overnight. 20Z — the loudest
    hour of the day — reads −153.1 at its minimum and **+70.0 at its
    close**. Read at the close there is no dive: one smooth daily
    oscillation, +72 (03Z) → −247 (16Z) → +150 (22Z). Type:
    `wrong-assumption` (a statistic compared across buckets with
    unequal dispersion). Prevention: **fix the sampling convention
    BEFORE comparing a curve across buckets, and publish the
    dispersion in the same row as the level.** The failure mode is
    that min/max feel like observations rather than order statistics,
    so nobody asks what they are conditioned on. Note the near-miss
    generality: the same passes also quoted whole-run `equity_min`
    from `shadow_attribution`, which is legitimate (one bucket, no
    cross-comparison) — it is the cross-hour comparison that was
    invalid, which is why this recurs so easily. Same family as the
    matched-scope trap (settled-subset payout vs whole-book cost) and
    `flagged_day_weighted`: the statistic was fine, the denominators
    were not equal.

25. **2026-08-23 — an enumeration tripwire measured price ACTIVITY, sat
    pinned just above its own floor for a structural reason, and was
    reported as a PASS for six weeks.** `poly swept universe not
    shrinking` was added 2026-07-11 as the remediation for the Gamma
    offset cap (item 5's near-miss: a lucky dead probe, not QA, caught
    the universe halving from ~4600 to ~2000). It read `poly_prices`,
    whose `ts` is a CLOB PRINT time — so it counted markets that TRADED
    on a day, not markets the sweep ENUMERATED. Because later sweeps
    backfill history, a day's count keeps growing for days afterwards,
    so the newest complete day is always the least-filled one and the
    ratio decays toward the floor by construction: 10,984 nine days
    back against 6,302 "yesterday", with nothing wrong. It could only
    ever have caught a halving of a halving. Type: `wrong-assumption`
    (a proxy column mistaken for the quantity it proxies). Same family
    as items 14/16 — a check that cannot go red — but the new part is
    the TELL: the ratio was reported as 57% of peak in a passing check
    and nobody asked why a green check lived that close to its
    threshold. **Prevention: a tripwire's headline number is itself a
    datum. If it sits near the threshold for many consecutive runs,
    that is a finding about the CHECK, not reassurance about the
    system.** And the remediation for a silent-drop incident must be
    tested against a synthetic drop of the size that actually happened,
    on the real column — the 07-11 tests seeded `poly_prices` directly
    and so validated the arithmetic while never touching the
    proxy assumption underneath it. **Sharpest detail: the maturation
    effect was ALREADY documented** in `data-pipeline.md` — "Poly
    day-bucket counts MATURE for ~2 days ... the shrink tripwire's 0.5
    threshold absorbs it." The observation was right and the conclusion
    was wrong: a fixed threshold cannot absorb an UNBOUNDED drift, and
    writing down the confound next to a reassurance retired the
    question instead of opening it. When a note says "X biases this
    check, but the threshold absorbs it", that is an unverified claim
    about magnitude and needs a number.

26. **2026-08-23 — a table added after the tz migration re-acquired the
    exact bug the migration existed to undo.** `insert_poly_stats`
    passed an aware-UTC datetime straight to `executemany`; DuckDB
    converts aware values to the BOX's local time on a naive TIMESTAMP
    column, so `poly_market_stats.ts` sat `America/Chicago` behind
    every other timestamp in the archive — the sweep stamped
    `2026-08-22 23:15` actually started `2026-08-23 04:15 UTC`. The
    convention was already documented in `_naive_utc`'s docstring and
    already enforced by `migration_1` on five columns; this table
    simply postdated it and no test covered its writer. Type:
    `regression` (a fixed class recurring in new code). Prevention:
    per the standing "recurrences jump straight to test" rule, the
    guard is now a writer-level test rather than a docstring —
    `test_poly_stats_stores_naive_utc_not_box_local`. **Generalize: a
    migration fixes ROWS, not the CODE PATH, so every migration needs a
    paired test on the writer or the next table reintroduces it.** A
    sweep of all 19 TIMESTAMP columns confirmed this was the only
    survivor. Second-order finding from the same pass: `promote.sh`
    ships code but never migrates, and nothing asserts the schema
    version at open — so a shipped migration could sit unapplied
    indefinitely while reads silently used the old convention. Now
    checked in QA (`archive schema at current version`).

27. **2026-08-23 — a pre-registered backtest burned 2h43m of replay and
    died in its own summary statistic.** The FavLongTight runner
    reached its report block after 9.3M candle-snapshots and raised
    `TypeError` from `statistics.median` over `close_time`s (median
    averages the two middle values on an even n; datetimes do not add).
    No verdict was produced, so nothing was rescued and nothing
    decided — the cost was purely the lost pass. The strategy had nine
    tests; `_band_block`, which turns its fills into the registered
    verdict, had zero. Type: `test-coverage`. Prevention: **the
    reporting stage of an expensive run is the part most worth unit
    testing, because it is the part reached last and therefore
    exercised least.** Cheap rule of thumb: if a code path can only be
    reached by spending hours, it needs a fixture that reaches it in
    seconds. `tests/test_hyxlab_favlong_tight_report.py` drives every
    threshold path in 0.2s; six of its nine tests fail against the old
    call.

28. **2026-08-23 — a mean over days was published as "the honest daily
    shape", and no day traced it.** EXP-1354 correctly killed the
    min-sampling artifact and replaced it with the hour-END series,
    then quoted the result as a specific curve: "+72 (03Z) → −247 (16Z)
    → +150 (22Z), one clean daily oscillation". Those three numbers are
    hour-of-day MEANS over 2–3 days. Measured per day (EXP-1357), the
    troughs are −269.9, −224.6 and −551.9, the peak hours are 22Z, 21Z
    and 00Z, and the weakest pair of days ranks at rho 0.262 — the
    shape DOES NOT REPEAT. The status page then queued "does the cycle
    repeat on 08-23" as the follow-up, a question the report that
    raised it structurally cannot answer, because averaging is the
    operation that destroys the evidence for recurrence. Type:
    `wrong-statistic`. Same family as #24, one dimension over: there
    the denominators were unequal, here the aggregation answers a
    different question than the one being asked of it. Prevention:
    **before quoting an aggregate as a shape, ask whether the
    disaggregated draws agree — and publish the agreement statistic
    NEXT TO the aggregate, not on request.** `shadow_diurnal.by_day`
    now does this (pairwise Spearman, UNSCORED below 12 shared hours,
    UNDERPOWERED below two scorable pairs), and the lesson generalises
    to every hour-of-day, per-category and per-band mean in the repo:
    a mean is a level, never a pattern.

29. **2026-08-23 — a QA check bounded the SUM of a signal and an
    unbounded drift, so it watched the drift.** `trade latency p99 sane`
    asserted `-2 < p99(recv_ts - src_ts) < 25`, commented "25s allows
    for the known ~20s box-clock skew until NTP lands". It had been red
    for many passes and nobody had costed it. `recv_ts - src_ts` is not
    latency: it is (box clock offset + transport latency). Measured
    over 12.6M kalshi trades in 24h, p01 25.55s / p50 25.71s / p99
    25.89s — the ENTIRE distribution is a 0.34s band sitting at +25.7s.
    So the check tracked the clock, at ~150x the amplitude of the thing
    it was named for, and once the offset ate the headroom a genuine
    stream stall would have been invisible underneath it: the check was
    not merely red, it was BLIND. Type: `wrong-statistic` + the #25-27
    drift family. Prevention: **when a measured quantity is a sum of a
    signal and a nuisance term, bound them separately — a difference of
    two quantiles of the same window cancels any constant offset.**
    Split into `trade latency dispersion sane` (p99-p50, offset-
    invariant, measured 0.03-0.18s, bound 5s) and `box clock offset
    within tolerance` (the offset, named for what it is). The second
    bound is ASYMMETRIC because the directions cost different things,
    and the cost was measured rather than assumed: a FAST clock only
    makes `sim._maker_check_and_expire` discard snapshots near the
    close, and ZERO of 1,141,594 pre-close kalshi snapshots over 7 days
    land within 26s of close (1,061 within 5 min) — the +25.7s offset
    costs the sim nothing. A SLOW clock is the dangerous side: it
    stamps post-close snapshots as pre-close and feeds the sim real
    lookahead. Hence floor -2s, ceiling 60s. Corollary worth carrying:
    **"cost it or retire it" is the right demand of any permanent red,
    and the cost has to be a measurement, not a paragraph.**

30. **2026-08-24 — every freshness check in the suite is
    INSTANTANEOUS, so an outage that heals is invisible by
    construction.** The wiki carried "the ~4h20m pre-reboot shadow
    silence on 2026-08-20, still unexplained" as an open item for four
    passes. Two things were wrong before anyone even looked at the
    cause. (a) It was read as SHADOW's silence, but the number came
    from `shadow_runs.anchor`, which is `max(recv_ts)` in the STREAM db
    at shadow's first poll — it reports how old the stream's head was,
    not how long shadow was quiet. (b) It was read as "pre-reboot",
    but the box died AT 21:33:37Z and returned at 01:52:51Z: the
    silence IS the downtime and the reboot is its END, not a
    subsequent event. Three independent writers stop within 10ms and
    resume within minutes of each other — two separate Kalshi WS
    channels, the polymarket stream, and the collector timer writing a
    different database — which no single-process fault produces.
    Type: `wrong-attribution` (a derived quantity read as if it
    measured the subsystem that stored it) + `missing-check`.
    The deeper failure is (b)'s cause: `collector fresh (snapshots <
    20 min old)` and `stream fresh (trades < 5 min old)` answer "is it
    collecting NOW", QA runs once daily at 10:00Z, and this outage
    healed 8h before the next run. **No check in the suite could ever
    have seen it**, so a 4h19m whole-box outage was recorded as a
    vague adjective instead of an alarm. Prevention: **an
    instantaneous check on a periodically-sampled monitor cannot
    detect anything shorter than its own sampling period; the
    retrospective form is a separate check, not a tuning of the same
    one.** `collection continuous over last 24h` (EXP-1359) bounds the
    largest inter-cycle gap over the window, anchored on the newest
    cycle BEFORE it so a straddling outage is not lost with its
    predecessor. Budget measured, not argued: 21 days / 6,040 cycles
    give p50 300.0s / p99 314.0s / p99.9 600.0s, worst benign gap
    25.0 min against the outage's 264.8 min; bound 60 min. Corollary:
    **before reading an unexplained number, check what the column that
    produced it actually measures** — the same discipline #29 applied
    to `recv_ts - src_ts`, one level up.

31. **2026-08-24 — a freshness check measured a stamp that is
    deliberately in the FUTURE, and pooled seven cadences into one
    max, so it printed a negative age and passed while four of its
    seven series sat past its own budget.** `econ vintages fresh
    (< 8 days)` computed `now - max(knowable_at)` over all of
    `econ_vintages` and read **age -0.6d — PASS**. Two independent
    defects, both visible in that one number. (a) **The nuisance
    term.** `knowable_at` is not an ingest time: ALFRED vintages are
    date-granular, so `alfred.pessimistic_knowable_at` stamps the
    vintage date's 23:59 US/Eastern (= vintage_date+1 03:59 UTC), a
    deliberately LATE stamp so no backtest can see a print before a
    live trader could. It therefore leads the fetch by up to ~28h, and
    the check was measuring (ingest staleness − pessimism margin). **A
    freshness measure that can go negative is not measuring
    freshness** — and the margin is not cosmetic: a 5-day outage reads
    inside a 4-day budget. (b) **Pooling.** A max over seven series
    whose print cadences run daily (DFEDTARU/DFEDTARL) to monthly
    (CPIAUCSL/CPILFESL/PAYEMS/UNRATE) is set by the fastest one,
    always. On 2026-08-24 the daily pair read 0d while the other four
    sat **10.2d, 10.2d, 15.2d and 15.2d** — every one of them past the
    check's own 8-day bound, under a green line.
    Type: `wrong-statistic` (#24/#28 family — a pooled aggregate over
    heterogeneous members reports the healthiest member, never the
    fleet) + `wrong-attribution` (#29 family — a stamp read as if it
    were an ingest time).
    Prevention (EXP-1360), and the split is the point: pooling is
    honest for exactly one question, so `econ pull live (any series,
    last vintage date)` asks only that one, on the vintage DATE
    recovered from the stamp — which cancels the nuisance exactly,
    because the stamp is a deterministic function of it. Budget
    measured, not argued: 44 distinct vintage dates over 2026-07-11 ..
    2026-08-24 (45 days), the only gap above one day being a single
    2-day gap at 07-13; bound 4 days = 2x worst observed.
    **The per-series question cannot be answered from the archive at
    all**, and that is the finding worth carrying: `econ_vintages`
    gains a row only when a value CHANGES, so a monthly series that
    ALFRED dropped and a monthly series that has not printed yet are
    the same table for a month — and `fetch_alfred` retries three
    times, prints, and moves on with the series simply absent from its
    result. So `collector.signals.record_fetch` now writes per-series
    fetch outcomes to `data/signals_fetch.jsonl` and
    `qa_signals_fetch` reads them, deciding an absent sidecar against
    the archive as an independent witness (#EXP-943's shape) — with a
    36h grace on the never-produced case, because "the recorder is
    dead" and "the recorder shipped an hour ago" are the same empty
    file until one pull cycle has had time to fire.
    **Honest limit: this is a detector, not a rescue.** The sidecar
    starts empty, so the first per-series verdict lands one pull after
    promote, and nothing here recovers whether the four stale series
    were being fetched during the days they sat quiet.

32. **2026-08-24 — a tier's headline count was a BOOLEAN over three
    outcomes that mean opposite things, so "zero survivors" was read
    five times as a measurement when it was mostly silence.** The
    calibration atlas's strictest tier, `flagged_quoted`, re-runs the
    day-weighted test on the subsample whose books were actually
    two-sided. It has read **0** on every reading since it shipped
    2026-08-02, across settled markets growing **165,814 -> 1,592,941
    (9.6x)** and the day-weighted tier growing **6 -> 22**. A bucket
    fails that boolean three ways: its gap **REVERSES** on quoted
    books (evidence AGAINST the signature), its gap collapses inside
    its own interval (weak evidence against), or it never had
    `MIN_N=200` quoted observations to test (**no evidence either
    way**). One bit cannot say which. Decomposed on the 08-24 archive:
    **19 of 22 survivors are SILENT** (quoted_n 30–191 against the 200
    bar) and only **3 were ever tested**, all three failing on the
    interval after their gap shrank 3.1–4.1x. Six of the 19 untested
    buckets **reverse sign** on their quoted point estimate — evidence
    against, invisible under the boolean. Median gap retained on
    quoted books across all 22 is **0.4215**, range [−1.0323,
    +1.0684].
    **The self-implicating part**: the 2026-08-02 pass DID separate
    these three states, by hand, in prose, over six survivors, and
    wrote down that MIN_N left most buckets silent. That decomposition
    was never encoded, so the next five readings printed one number
    and the log narrated "reads ZERO for the Nth consecutive reading"
    while the untested share grew. **A finding that lives only in the
    prose of the pass that found it does not survive its own author.**
    Type: `wrong-statistic` (#24/#28/#31 family — here a tri-state
    collapsed into a boolean rather than a pooled aggregate, but the
    same failure: the output cannot distinguish members that mean
    opposite things) + the `a-skipped-check-is-not-a-passed-one`
    family (silence read as rejection).
    Prevention (EXP-1361): every bucket carries `quoted_status`
    (`confirmed` / `not_significant` / `refuted_sign` / `silent` /
    `not_applicable`) plus `quoted_gap_dw` and `quoted_gap_retained`,
    and the report carries `quoted_verdict`, whose counts **PARTITION**
    the day-weighted tier by construction — the arithmetic is what
    stops the zero being read as a measurement again, and a test
    asserts the partition on a fixture holding all three outcomes at
    once. `wilson_quoted_lo/hi` are `None` when the test did not run,
    rather than the `(0.0, 1.0)` that printed as a test that ran and
    found the implied comfortably inside its interval.
    **NOT TUNED**: `MIN_N` stays 200 on the quoted subsample —
    lowering it to reach a verdict would be fitting the threshold to
    the answer. The point is to REPORT the silence, not abolish it.
    Three mutations checked and each reddens: folding silent into
    not_significant, restoring the (0.0, 1.0) interval, and folding
    refuted_sign into not_significant.
    **Honest limit**: this changes what the report SAYS, not what the
    archive knows. The 19 silent buckets stay silent until quoted
    observations accumulate; the conclusion's direction is unchanged
    (no bucket with quoted evidence supports the longshot-fade
    signature) and only its strength is corrected downward.

33. **2026-08-25 — the SAME boolean-over-a-tri-state defect was live at a
    second site, and #32's fix was applied only where #32 was found.**
    The maker bracket's `direction_market_significant` /
    `direction_underlying_significant` are booleans whose `False`
    covers two opposite readings: a run that TESTED a fill-model
    direction and found none (evidence against a bias), and a run whose
    power ceiling `min_sign_p = 2^-k` already exceeded `SIGN_ALPHA`, so
    no data could have produced a verdict (**no evidence either way**).
    The ceiling had been computed and reported since 2026-07-31 and the
    docstring explained how to read it — but the comparison against
    alpha was left to the reader, and the summary field collapsed it.
    The sharpest form of the miss: `strategy-verdicts.md` tells the
    reader "read `underlying_sign_p`, `underlying_min_sign_p` and
    `direction_underlying_significant`, **not** `robust`" — and the
    third of those three is the field that collapses the tri-state. The
    07-31 pass even measured the retrospective damage (31 of 34 runs
    underpowered by construction) and still shipped the boolean as the
    thing to read.
    Measured across the 7 archived reports that carry the sign fields:
    **5 of 7 underlying-tier readings were UNDERPOWERED**, including
    both 08-03 runs that read `significant_over` at the market tier
    while the underlying tier could not have reached a verdict at all,
    and the 08-06 run whose `net_disagreement = -71` has been carried
    in the log as an under-award lean.
    Type: `wrong-statistic`, #32's family at a second site.
    Root cause is the escalation rule, not the statistic: **#32 was
    fixed as an instance rather than as a class.** A defect found by a
    lens ("does this summary field distinguish members that mean
    opposite things?") should be swept against every other summary
    field in the repo the same pass, or it is only rediscovered when
    someone happens to re-run the other report.
    Prevention: both tiers carry `direction_*_status`
    (`significant_over` / `significant_under` / `not_significant` /
    `underpowered` / `no_direction`), and the report carries
    `direction_verdict`, whose counts **PARTITION** the four
    tier x bound readings by construction, with `powered` = the number
    of readings that could have rejected at all. `significant` is left
    byte-identical for cross-report comparability, and a test asserts
    `status` is a strict REFINEMENT of it rather than a second opinion.
    Four mutations checked and each reddens; a fifth (`>` vs `>=` at
    the alpha boundary) is recorded as **unreachable** — `min_sign_p`
    is `2^-k` and never equals 0.05 — rather than pinned with a fixture
    that cannot exist.
    **Honest limit**: this changes what the report says, not what the
    stream knows. It does not make the 5 underpowered readings
    informative; it stops them being read as null results. The one
    thing that WOULD widen them is a larger `--markets`, which is a
    configuration change with its own cost, not a restatement.
    **The sweep this entry demanded, run the SAME pass — and it found a
    THIRD instance immediately, in the atlas, one tier below where #32
    was fixed.** The BASE tier's `flagged` is
    `n >= MIN_N and implied outside the Wilson interval`, so its False
    covers a bucket that was never tested and a bucket that was tested
    and came back calibrated. On the 08-24 archive **200 of 395 buckets
    sit under MIN_N**: the standing headline "141 flagged of 395
    buckets" is 141 of **195** tests. Reported honestly the flagged rate
    is **72.3%, not 35.7%** — the number roughly doubles. Fixed the same
    way in the same pass (`flag_status` per bucket, `flag_verdict` with
    counts that partition the bucket set and a `tested` denominator,
    `flagged` untouched, three mutations reddening). That the sweep paid
    off within minutes is the evidence for the rule: **fix the class,
    the same pass, or the next instance waits for an accident.**

34. **2026-08-25 — a bounded-memory fix was applied as an INSTANCE, and
    the second caller of the same unbounded loop OOM-grew for five
    weeks.** `simulator.divergence` could not finish: its last completed
    run peaked at **14.3 GB**. Two independent causes, and BOTH were
    already-known classes applied at only one site.
    **(a) One materialised sort.** `_events` issued a single cursor with
    `ORDER BY recv_ts, seq` over the whole replay window. DuckDB
    materialises that sort, so peak memory is LINEAR IN RUN LENGTH —
    measured 3.14 GB for 18.5M rows, ~12.5 GB linear-scaled to the 73.1M
    of the 10.5-day default target. Walking the window in 6h slices,
    each sorted separately, holds the SORT's contribution flat (0.94 GB
    on the same 18.5M rows) at no wall-clock cost.
    **(b) The shadow OOM fix, never swept.** `sim.step` appends one
    equity point PER SNAPSHOT. `simulator/shadow.py` trims that curve
    after every poll, carrying a comment that names the mid-run kernel-
    OOM kill it was written for (2026-07-18, ~800 MB in 2.3 days) and
    two tests pinning it. `replay_run` steps the SAME sim over the SAME
    stream for a window as long as the longest shadow run — and never
    got the trim. It is pure ballast there: divergence compares fills,
    never calls `finalize()`, and never reads the curve.
    **(c) AND THE SORT DEFECT WAS LIVE AT A SECOND SITE TOO.**
    `simulator/run_l2.py` carried a near-verbatim COPY of the walk, so
    fixing (a) in divergence reached only one of the two. Patching it
    twice would have preserved the cause; the walk is now unified as
    `simulator.bookreplay.stream_events` and both local copies deleted.
    Unifying it surfaced a latent bug present in NEITHER original: the
    merged version first bound the `prefix` filter by positional slice
    (`params[2:]`), correct only when `hi` is given — with an open `hi`
    an `--markets`-scoped backtest would have SILENTLY widened to every
    market on the venue.
    **(d) AND A FOURTH, ON A DIFFERENT LOCK, found by RUNNING the
    verification rather than reading the code.** `replay_run` attached
    the LIVE archive with a bare `Store(archive_db, read_only=True)` — no
    retry, no degrade — and died at 08:58:26Z against `collector.
    poly_sweep` at 4h43m of a ~7h write. This is the class the 2026-07-12
    audit escalated to `connect_retry` after it fired three times in one
    day, and divergence was one of those three sites: fixed then for the
    STREAM attach, in this same function, two lines below the archive
    attach that was not.
    **CLASSIFICATION: `fix-the-instance`, the same failure as #32/#33 in
    a new domain — and my own first attempt at the entry committed it
    AGAIN, asserting "exactly two callers, both now bounded" while (c)
    and (d) were live.** Stating the rule is not running it. That the same shape has now appeared three times
    in two passes, in two unrelated subsystems (report summary fields,
    unbounded accumulation), is the argument for the standing rule
    rather than for three separate patches.
    **RULE (escalated from #32/#33's report-field scope to the general
    one): a fix is not done at the site where it was found. Before
    committing, enumerate every other caller/field/tier the same lens
    applies to, and sweep them THE SAME PASS.** #33 waited for someone
    to happen to re-run queuescore; this one waited five weeks for a
    report to be declared stale. Neither was found by the fix that
    should have found it.
    **AND THE COROLLARY THIS ENTRY EARNED THE HARD WAY: a sweep is only
    finished when the enumeration is written down.** Two of the four
    sites here were found AFTER the sweep was declared complete — one by
    grepping the callers (which takes a minute), one by running the
    thing (which takes 35). Prefer both to a confident sentence.
    **SECOND, SMALLER LESSON: a retry budget is calibrated against a
    reader, and the writer changed underneath it.** `connect_retry`'s
    15 x 2.0s = 30s was sized for "readers attach briefly". Against
    `collector.streamd`, which never stops, **4 of 5 real attempts died
    on a clean IOException after 30s** despite the lock sampling free
    87% of the time — a flat period can beat against a flush period
    rather than sample it. Budgets inherit an assumption about the other
    side; when a 24/7 writer appears, re-derive them rather than reuse.

35. **2026-08-26 — the fix for #24 replaced a bad statistic with one
    that carried a DIFFERENT composition defect, and the surviving
    diurnal claim was an artefact of it for three more days.** #24
    killed min-sampling and told every reader to take the LEVEL off
    `mean_equity_end`. That column is a mean over whatever DAYS that
    hour-of-day happened to have — and a run does not begin or end on
    an hour-of-day boundary, so on run `20260823T201714` 19Z had three
    readings and 20Z had two. Harmless if level were stationary; the
    daily level slid from -50 to -1800 across the run. **MEASURED:
    `mean_end` steps +433.6 from 19Z to 20Z, which reads as a nightly
    recovery; on the two days both hours SHARE it is -14.6. The step
    was 97% composition.** The "peaks 21-00Z" half of the surviving
    claim was made of exactly this — those hours silently included the
    run's opening day, when equity was still near zero. On the balanced
    panel the level declines monotonically all day and no peak exists.
    **The generalisation is not about equity.** Any panel mean compared
    ACROSS cells must hold its population fixed; when the cells draw
    from different populations, a difference between them is partly a
    difference of WHO, and nothing in the number says which part.
    **RULE: a report that publishes a mean per bucket must publish the
    bucket's population too, and any cross-bucket comparison must be
    made on the intersection.** Encoded, not remembered:
    `level_panel` + `mean_equity_end_balanced` + `balanced`, three
    tests, mutation-verified three ways. The raw column is kept —
    it is the wider sample for reading ONE hour — but the printed
    table leads with the balanced one and stars every ragged cell.
    **AND THE PROCEDURAL LESSON: the claim was queued as "re-run
    out-of-sample" for six passes and each pass deferred it behind a
    clock.** It took 20 minutes once run. A claim cheap to test and
    repeatedly deferred is a claim being protected; test it the pass
    you notice it.

36. **2026-08-26 — a guard asserted MORE than the hazard it defended,
    and reddened at the promote gate on a busy box.**
    `test_the_file_lock_excludes_nothing_between_bursts` (EXP-1372)
    proves a second stream writer is NOT excluded between flushes. It
    asserted the newcomer landed **all six** flushes with zero declines.
    But the hazard is that the newcomer gets IN — one landed flush is
    already a duplicated book in a table with no key. The extra clause
    measured whether the newcomer's flush ever collided with the
    incumbent's OPEN burst, which is scheduling luck: green 5/5 idle,
    red at 3/6 and 5/6 with eight cores busy. It failed inside
    `scripts/promote.sh`, minutes after passing standalone — i.e. at
    the one moment the suite is a gate rather than a report.
    **RULE: assert the hazard's threshold, not the comfortable margin
    you happened to measure.** A guard that encodes the sample instead
    of the claim is a flake with a good docstring, and it spends its
    credibility exactly when the suite is load-bearing. Before pinning
    an `==`, ask what value would falsify the CLAIM: here it is zero
    landed flushes, so `>= 1` is the assertion. Cheap check: run the
    new guard once under load.

37. **2026-08-27 — "both local copies deleted" was two of THREE, and the
    one that got away was the daemon.** #34(c) unified the walk over
    `book_events` into `simulator.bookreplay.stream_events` and recorded
    that the duplication is why the memory fix reached only one caller.
    The sweep covered `divergence` and `run_l2` — the two sites that
    LOOKED like the report it was fixing. `simulator/shadow.py` carried a
    third copy, in its boot seed, and kept it for two days across two
    memory rungs that both went through the unified walk instead.
    MEASURED on the live archive at shadow's 512 MiB engine limit, 72 h /
    23.4M rows, identical rows out: the copy peaks at **1826 MiB of
    spill**, the unified walk spills **nothing**, same wall clock. Under
    the 1 GiB service cgroup of EXP-1375 the same shape raised
    `OutOfMemoryException` at 24 h.
    **AND UNIFYING IT SURFACED TWO BUGS PRESENT IN NEITHER OTHER SITE**,
    the same way #34(c)'s merge did: the seed had no upper bound, so
    rows landing between the anchor read and the walk were applied by the
    seed AND again by the first poll; and the seed's floor, a gap's
    `ended_at`, is INCLUSIVE — the half-open walk drops the reconnect
    image that a seq_reset gap ends at, which is the row that re-seeds
    the book. `divergence` had inherited the second one by copying the
    call shape.
    **RULE: a de-duplication sweep is finished when a GUARD says so, not
    when the greps you thought of come back clean.** The three copies did
    not share a distinctive string — the daemon's was spelled as a
    hand-rolled `conn.execute`, which is what every DuckDB read looks
    like. Escalated to a test: `test_both_seed_sites_ask_for_an_inclusive
    _floor` enumerates the seed sites by AST, so a fourth one is a red
    suite rather than a discovery. Sweep by ROLE ("who seeds a book from
    the archive?"), then pin the answer.

38. **2026-08-27 — a "prepend" to the living status page split on the
    entry separator and OVERWROTE the entry it meant to push down.** The
    rung-12 write did `head, rest = s.split('\n\n---\n', 1)` and then
    wrote `new + '---' + rest`, discarding `head` — which was the whole
    rung-11 pass. Caught immediately by `git diff --stat` reading
    **50 insertions, 76 deletions** on what could only be an append, and
    restored from `eaaeb36`; nothing reached origin unrecoverably,
    because the log is in git and the check was run before moving on.
    **RULE: a write that can only ADD must be verified to have only
    added.** For an append-to-top, the deletion count is the whole test
    and it costs one command. More generally, splitting a document on a
    separator to insert BEFORE the first section leaves the first section
    in a variable you then have to remember to re-emit — prefer
    `open(p,'w').write(new + old)` on the untouched original, which has
    no way to lose anything, over a split/rejoin that has one.


39. **2026-08-27 — mutation-testing restored the source with `git
    checkout`, which deleted the UNCOMMITTED fix the mutants were
    testing. Twice, in one pass.** The loop was `sed -i <mutation>; run
    tests; git checkout <file>` — correct only if the file's committed
    state IS the state under test. It was not: the fix itself was still
    in the working tree, so the first restore silently reverted three
    edited source files to HEAD, and the loop went on producing
    plausible red/green output about code that no longer existed. The
    tell was the last line: a "clean" re-run that stayed RED. Then the
    identical mistake in the next mutation round, on `scripts/promote.sh`.
    **RULE: mutate against a snapshot you made, not against git.** `cp
    file /tmp/file.bak` before the loop and `cp /tmp/file.bak file` to
    restore — the backup is of what you are actually testing. If git is
    to be the restore point, COMMIT FIRST, and then git and the working
    tree agree by construction. The second-order lesson is that a
    verification loop is source-mutating code with no test of its own:
    check `git status --porcelain` when it finishes, and treat a
    surprising final "clean" result as evidence about the harness, not
    about the code.

40. **2026-08-27 — "not mentioned" was read as "forgotten", and the fix
    re-litigated a decision a test had already recorded.** `promote.sh`
    restarted two of the three `Type=simple` daemons; `hyxlab-simui`
    appeared in neither the restart list nor the output, so every
    promotion since its install left it running its original code while
    the script printed "none — no daemon's code moved". The first fix
    added it to the restart list. `tests/test_systemd_units.py` went red
    on the spot: simui's exclusion is DELIBERATE — it holds a live paper
    session that a restart drops — and the exclusion was written down in
    the one place that can enforce it. The real defect was narrower than
    it looked: the deliberate choice not to act had been implemented as
    silence, and silence is indistinguishable from an oversight for a
    daemon that is also `Restart=always` and therefore has no other path
    to new code. It now prints a NOTICE with the by-hand command.
    **RULE: when a guard reds on your fix, read the guard before
    changing it — it is the previous pass talking.** And the guard's own
    lesson: a decision NOT to do something must be emitted, not merely
    encoded, or the next reader re-discovers it as a bug. The
    replacement rule partitions the daemons into auto-restart and
    notify-only, so a daemon may be either — but not neither.

41. **2026-08-28 — a profiler's own footprint was published as the
    subject's, and became the ladder's next rung.** Rungs 12-15 bounded
    heap terms with `tracemalloc` and, from the same instrumented runs,
    quoted a PROCESS figure: "the Python heap is 83.7 MiB but the process
    is 1,025.9 MiB peak RSS — the DuckDB engine is where a replay's
    memory is." The gap was set up as the top of the queue. Re-measured
    (EXP-1381), the identical `run_l2` peaks at **409.0 MiB with
    tracemalloc off, 590.9 MiB at `start()` and 638.7 MiB at
    `start(25)`** — 293,568 snapshots and the same answer all three
    times. Between 44% and 56% of the "process" number was the
    instrument, and the residual attributes completely by phase with
    nothing left over for the mystery the rung was named after. The
    direction was right (DuckDB under-reports itself: closing the stream
    connection returned 189.4 MiB while `duckdb_memory()` claimed 55.5)
    and the magnitude was fiction. Type: `wrong-assumption` /
    `missing-verification`. **RULE: an instrument that is on is part of
    the measurement.** Two instruments in one script is normal — the
    error is letting one script's attribution mode set another's
    headline. Prevention: `hyxlab/memprobe.py` — `process_peak()` RAISES
    while `tracemalloc.is_tracing()` unless the caller writes
    `allow_tracing=True`, and the reading it returns keeps `rss` and
    `traced_peak` as separate fields so neither can be reported as the
    other (`tests/test_memprobe_discipline.py`, 7 mutants). Second-order:
    a number that has been quoted forward across three passes has been
    re-READ three times and never re-MEASURED. **Before building on an
    inherited figure, reproduce it** — this ladder's own rule for
    suspects ("measure first") was never applied to its own baselines.

42. **2026-08-29 — the fix for #32 decomposed a reading and left the
    COMPARISON BETWEEN readings in prose, so #32's own lesson repeated
    itself one axis over.** #32's finding was that `flagged_quoted: 0`
    had been read five times as a measurement while most survivors were
    never tested, and its stated root cause was that the 2026-08-02
    pass's hand decomposition "lives only in the prose of the pass that
    found it". The fix — `quoted_status` per bucket, `quoted_verdict`
    counts that partition the tier — makes ONE reading honest. It does
    not make two readings comparable, and the question a reader actually
    has after the second `confirmed: 0` is whether the silence is
    receding. Measured this pass on +15% settled data (1,592,941 ->
    1,835,987): survivors **22 -> 28**, tested **3 -> 8**, silent
    **19 -> 20**, tested share **0.1364 -> 0.2857**, and the tier's
    first ever `refuted_sign`. Every one of those numbers came from
    loading two JSON files by hand — i.e. the 08-02 failure, reproduced
    by the entry written to prevent it.
    Type: `wrong-statistic`, #32/#33's family; the escalation miss is
    **scope**, not site. #34's rule ("enumerate every other
    caller/field/tier the same lens applies to") was applied across
    SITES and not across TIME.
    **RULE: when a per-reading decomposition replaces a headline, ask
    what the reader compares it to. If the answer is "the last
    reading", the trajectory is part of the fix.**
    Prevention: `verdict_stability` carries both partitions'
    trajectories with the **population beside every count** — a count
    moves because statuses changed and because the population moved
    under them, and nothing in the count says which (#35) — and a prior
    that predates the field or carries a different status set is
    **absent from the trajectory rather than a zero in it**, since
    fabricating that zero manufactures the very run of zeros the field
    exists to break up. Seven mutants, all red, including both
    zero-fills and a third `*_verdict` published without registering it
    (AST-enumerated, #37's shape).
    **Honest limit**: two readings carry the field (26 of 27 priors are
    silent about it), so the trajectory is a slope through two points.
    It is a field that will accumulate, not a trend that has been
    established.


43. **2026-08-29 — a report's DEFAULT path had never once run, so its
    verdict was always read off the weakest partition it contained.**
    `simulator.shadow_diurnal` publishes one profile and shape verdict
    per shadow run. Its all-runs default raised `TypeError` from
    `set.intersection(*[])` whenever the ledger held a run with no whole
    hour — 13 of 51 do — so it had never completed since the module
    shipped on 08-23, and every one of the six archived readings was
    taken with `--run` on whatever run was live that day. **The live run
    is always the shortest run**, so all six printed UNDERPOWERED and
    six status passes carried "wait for more days" off them, while the
    ledger already held four fully powered runs (up to 11 whole days and
    55 day-pairs) that all read DOES NOT REPEAT.
    Type: `unexercised-path` crossed with #32's family. The tests
    covered `build_diurnal` on synthetic single-run ledgers and the
    operators always passed `--run`, so nothing ever built the report
    the way the module's own `--help` says it runs by default.
    **RULE: a report that publishes one verdict per member must publish
    the CENSUS over members too, and the census is what gets printed
    first. A per-member verdict shown alone is the same sentence for a
    member with no power and for a population that has answered the
    question — and the member the eye lands on is the newest one, which
    is systematically the weakest.**
    Corollary, learned the expensive way: **exercise the default
    invocation on the real artefact**, not just the parameterised one
    the caller happens to use. The crash and the nine unread days were
    the same bug.
    Prevention: `power_census`, printed before any per-run table;
    `profile_status`/`shape_status` published beside the prose so a
    tally never parses a sentence; unscorable members held OUT of the
    partition rather than counted as zero-draw members (#32); every
    count carrying the spans that produced it (#35); and the pooling
    rule stated in the field — SHAPE pools across runs, LEVEL does not.
    Nine mutants, all red.

44. **2026-09-02 -- a restart guard that was right every time still
    starved the thing it guarded, because it asked only whether the
    code moved and never how old the run was.** `promote.sh` restarts
    `hyxlab-shadow` iff a promoted file is in the daemon's static import
    closure (EXP-1276). Measured over 51 closed shadow runs: 19 ended
    within 3 min of a promote, EVERY one of those promotes had moved a
    closure file, and ALL 15 of the runs the diurnal census calls
    day-starved (`no_balanced_panel`, median span 23.4 h, needing ~10
    days) ended with their successor writing within 4 min. Not one ran
    out of data. The promote header had already re-costed a restart in
    DAYS OF SPAN (08-23) -- and then left the decision to a rule that
    could not see span.
    Type: `right-predicate-wrong-question`. The guard's predicate was
    never wrong; the cost it was written to protect was not an input to
    it. Cousin of #43: a verdict read off the freshest member is
    systematically the weakest one, and here the freshest run was also
    the one every promote reset.
    **RULE: a guard that exists to protect an accumulated asset must
    take the asset's current size as an input, not only the trigger.
    "Should I restart" has two operands -- what moved, and what dies --
    and a policy that reads one of them is a policy that will pay the
    other every time it fires.**
    Prevention: `young_run_guard` in `scripts/restart_decision.sh`
    defers a shadow restart while the live run is younger than
    `YOUNG_RUN_S` (3 d), printing the age and the override; an unknown
    age never defers (protect a measured span, not an assumed one). The
    ledger publishes `lifetime.succession` per run and
    `stopped_not_starved` in the census so the famine is counted, not
    inferred -- and names WHAT followed, never WHO stopped it, because
    the ledger holds no exit reason (#32). Eleven mutants, all red.

45. **2026-09-09 -- the fix for #29 rewrote the two checks above a third
    one that had the SAME defect in its purest form, and left it.** On
    2026-08-23 the latency check was retired for bounding an unbounded
    drift with a constant, and the comment written to explain it -- "a
    threshold cannot absorb an unbounded drift ... each gets the bound
    its own failure mode earns" -- sits THREE LINES above
    `check("stream disk under 20 GB", size_gb < 20.0)`. A file that only
    grows is the unbounded drift with no nuisance term to separate out;
    it needed no measurement to condemn, only to be read. It crossed at
    **20.31 GB** and QA has been red ever since, and a check that can
    never go green again is not a weak signal, it is a mask: the
    breadth-truncation failure CLEARED in the same 10:00Z run, and the
    digest said `hyxlab-qa FAILED` before and after. The prior pass had
    predicted GREEN off breadth's own query and was right about breadth
    and wrong about the run.
    Two further errors were folded into the same line. (a) It was named
    `disk` and watched **8% of the disk it named**: `collector.backup`
    keeps a 7-slot rotation of every archive ON THE SAME FILESYSTEM, so
    each byte the tape gains is paid for eight times -- 20.3 GB live of
    a 262 GB `data/`. Measured off the rotation's own slots 09-02 ->
    09-08: stream +353 MB/d, hyxlab +249 MB/d, shadow +0.2 MB/d = 0.60
    GB/d live, **4.82 GB/d of disk**, against 1.216 TB free = **252
    days**. Free space was never in question and 20 GB was never the
    number. (b) It sat INSIDE `qa_stream`, which returns early when the
    stream archive is unreachable -- so the disk reading vanished
    exactly on the days the box was in trouble.
    Type: `wrong-statistic`, the #25-27/#29 drift family, plus
    `scope-blind-to-its-own-name`.
    **RULE: a check on a quantity that only moves one way must be
    bounded as a HORIZON, not a level -- `free / burn`, where burn
    includes every copy the system makes of the thing being measured.
    A level check on a monotone series is one-way by construction: it
    is either not yet firing or permanently firing, and it is a
    measurement in neither state. And when a fix retires one instance
    of a defect, grep the file for the rest of them before committing
    -- the sibling was three lines away for seventeen days.**
    Prevention: `qa_disk_headroom` is a filesystem-only section called
    FIRST in `main()`, before anything that can be gated by a lock. It
    derives its file list from `backup.DBS` (a fourth archive cannot be
    missed), multiplies the measured live rate by `1 + ROTATION_SLOTS`
    only while `st_dev` says the backups share the disk they would
    exhaust -- off-box, the standing user item, the same archive has a
    different honest horizon -- and takes its growth history from the
    rotation's own slots, so it adds no state. A partial series is
    `UNPROJECTED`, never an optimistic sum, because summing only the
    archives that HAVE history understates the burn and understating it
    is the reassuring direction; the fallback still bounds (can the disk
    hold one more full copy?) rather than shrugging. Nine tests,
    including one that fails if any `check(...)` line in `qa.py` ever
    again names a fixed GB ceiling.

46. **2026-09-09 -- the standing divergence report defaulted to the run
    with the MOST fills, so re-running it could not see new evidence.**
    The instruction that opens every autonomous pass says "re-run the
    standing reports on newly accumulated data and chase drift", and
    `simulator.divergence` -- the report that sets the fill-model
    calibration haircut applied to every backtest number -- picked its
    subject with `SELECT run_id FROM shadow_fills GROUP BY 1 ORDER BY
    count(*) DESC LIMIT 1`. An argmax over a record that only grows
    moves only when a BIGGER member appears, and bigger members get
    rarer as the record grows: the same one-way construction as #45's
    level check on a monotone series, wearing a default's clothes.
    Measured: the report had pointed at `20260810T081931` (54,007
    fills, ended 08-20, already reported 1.0/1.0 on 08-25) for THREE
    WEEKS while eight later runs went unmeasured -- among them
    `20260829T191841`, 38,143 fills over 8.8 days, the second-largest
    run in the record, never reported. The pass before this one
    launched the report, watched it print run `20260810T081931`, and
    did not notice that the report it had queued as "new evidence" was
    a re-run of a month-old window.
    The top end was worse than stale. The live run is always
    `max(started_at)` (one daemon, one owner lock), so once a live run
    outgrew the record the argmax would have selected IT -- replaying a
    moving `end` against a stream archive being written at that same
    boundary. The default was stale until the day it became unsound.
    Type: `argmax-over-a-growing-record`; the #45 monotone family.
    **RULE: the subject of a standing report must be selected by
    RECENCY, not by rank. A report whose job is drift has to advance
    when the record advances, and any `ORDER BY <size> DESC LIMIT 1`
    over an unwindowed history is a default that pins itself to the
    past. Rank is legitimate only inside a rolling window -- checked:
    `prioritycheck` and `queuescore` both bound theirs with
    `recv_ts > since`, so they advance, and neither needed changing.**
    Prevention: `latest_complete_run` -- newest run that is FINISHED
    and produced fills. "Finished" is read off the table rather than a
    heartbeat or a new column: a strictly later run existing proves the
    daemon restarted past this one, which excludes the live run by
    construction. It conservatively skips the newest run when the
    daemon is stopped for good, and that asymmetry is deliberate --
    skipping a measurable run costs a `--run` flag, replaying a live
    one costs the measurement. Zero-fill runs are skipped: a fill
    comparison over zero fills is not a zero divergence, it is no
    measurement. Five tests, including one that asserts the selection
    ADVANCES when a newer run finishes -- the property the argmax
    lacked -- and one that refuses the live run even when it is the
    biggest.
    **FOLLOW-UP 2026-09-10 -- fixing the SELECT fixed one of the two
    defects.** The pass above ends with "the line `[divergence] run
    20260810T081931` scrolled past unread", and treated that as a
    reading failure. It was not. The report had no scheduler and no
    consumer: it ran when a human remembered, and wrote its result to a
    JSON file that NOTHING in the project read, so the only reader that
    could ever notice a haircut ceasing to be zero was whoever opened
    the file. A correct default still cannot be seen by anyone. Both
    halves are now machinery -- `hyxlab-divergence.timer` (daily 01:20Z,
    `--if-new`, a sub-second no-op unless the shadow daemon has
    restarted) produces the measurement, and `collector.qa`'s
    `divergence` section reads it 8h40m later. **RULE: a standing report
    is not standing until something OTHER than a person re-runs it, and
    a measurement with no consumer is not a measurement. When a pass
    finds a defect in what a report SAYS, ask in the same pass who reads
    what it says; the answer was "nobody" here and the fix looked
    complete without it.** The consumer is allowed to exist only because
    its subject is `latest_complete_run` and therefore advances: a run
    that becomes permanently unmeasurable stops being the subject at the
    next daemon restart, so this cannot become the kind of permanently
    red check #29 and #45 turned out to be. That property is asserted
    directly, not argued.

47. **2026-09-10 -- a promoted timer was installed, verified, drift-clean
    and INERT.** `hyxlab-divergence.timer` was added to
    `scripts/systemd/` and promoted. `systemd-analyze verify` passed,
    `test_systemd_units.py` passed, and `collector.health --drift-only`
    reported `23/23 loaded unit files match the repo`. `systemctl --user
    is-enabled hyxlab-divergence.timer` said **disabled**. The unit
    would never have fired, and the QA consumer shipped in the same pass
    would have gone red 36h later blaming a report nothing was
    scheduled to produce.
    No GATE could have caught it. `promote.sh`'s `install_units()` was
    `cp` + `daemon-reload`, and enablement is neither -- it is the
    `timers.target.wants` symlink that only `enable` writes. Every drift
    arm compares unit TEXT, and the text was perfect; this is invisible
    to a file comparison by construction, for the same reason the
    SHADOWED and DROP-IN arms exist. The digest is the near-miss and is
    recorded as one rather than claimed away: `collector.health`
    enumerates from `UNIT_DIR.glob`, so it DOES list an
    installed-but-disabled unit, and its NEVER-RAN arm would have said
    `timer active but never triggered` on the next pass. But it says
    exactly that for a correctly-enabled timer whose first fire has not
    come yet -- which this one now is -- so it cannot tell inert from
    pending, and the reader who saw that line would have had no reason
    to look. Late, ambiguous, and dependent on someone reading it: a
    near-miss, not a control. The gap had
    been latent since the fleet was built and was never exercised,
    because every existing timer was enabled BY HAND on the day it was
    first written, and no timer had been added since.
    Type: `installed-is-not-running`. **RULE: shipping a unit file is
    not deploying a unit. A promotion must leave the manager in the
    state the repo describes -- which for a timer means enabled, not
    merely present -- and the gate on that cannot be a text comparison,
    because the text is what was already right.**
    Prevention: `install_units()` now globs `scripts/systemd/hyxlab-*.timer`
    and runs `systemctl --user enable --now` over the discovered set
    (idempotent on an already-enabled, already-active timer, so it
    cannot disturb a running schedule or a `Persistent` catch-up).
    Timers ONLY: enabling a timer-triggered `.service` would also start
    it at boot, outside the schedule its timer exists to impose.
    `tests/test_promote_enables_timers.py` pins all of it lexically --
    including that the set is GLOBBED and not enumerated, since an
    enumeration cannot fail when a new timer appears, which is this same
    defect restated one level up. All three arms verified to fail
    against the pre-fix `promote.sh`.
    **CLOSED 2026-09-11** (was left OPEN here on purpose, so the shape got
    designed rather than bolted on). `health.judge_drift` now has an
    INERT arm, and the rule this entry guessed -- "timers yes,
    timer-backed services no" -- turned out to be a PROXY for one written
    in each unit file: `enable` only ever creates the symlinks an
    `[Install]` section names, so a unit without one cannot be enabled at
    all (`static`). Measured across all 23 vendored units, `[Install]`
    and `UnitFileState=enabled` agree exactly -- 14 and 14 -- and the
    file-based rule additionally covers the three DAEMONS the guessed
    rule omitted. `promote.sh` selects its enable set by the same rule
    (`--now` still timers-only), which is what makes INERT `REPAIRABLE`
    rather than an operator hand-off, and
    `tests/test_promote_enables_timers.py` executes promote's own
    selection code over the repo's files so the two cannot diverge.
    Arm ORDER is the subtlety: `UnitFileState` is read from the manager's
    cached view, so a unit that has just gained an `[Install]` and not
    been reloaded still reads `static` -- STALE-IN-MEMORY is judged first
    so a mid-promotion unit cannot read as a false INERT. Verified live
    on a probe outside the fleet's namespace (installed, reloaded, never
    enabled, removed): `disabled` -> INERT, `enable` -> OK.

48. **2026-09-10 -- the sweep had a graceful path for the failure it
    cannot recover from and none for the one it can.** The 06:10Z
    incremental sweep died at series ~600 of 3,656 with a bare
    `duckdb.IOException` out of `writer_burst`: a reader held
    `data/hyxlab.duckdb` past the 300s open budget, `open_retry`
    re-raised, and the traceback went straight through `run_sweep` and
    `main`. Exit 1, unit red, ~3,000 series untouched for a contention
    that cleared in minutes.
    Nothing was corrupt and nothing was permanently lost --
    `sweep_series` advances the watermark only in its final burst and
    every intermediate write is idempotent, both facts already written
    down in that docstring -- which is exactly what makes the crash
    indefensible. The same loop already handled VENUE degradation with
    care: count it, log a `sweep_log` row, break at
    `ABORT_CONSEC_ERRORS`, exit 75, resume from the watermarks
    tomorrow. That is the failure the sweep can do nothing about. The
    held-file failure, which clears on its own, got no handler at all.
    `hyxlab-collect` meets the identical condition every day and calls
    it a skip.
    The reason the gap survived is that the mitigation had a name and
    looked like a fix. `BURST_OPEN_RETRIES * BURST_OPEN_DELAY_S >= 300`
    is pinned by a test, and `writer_burst`'s own comment explains that
    the budget was WIDENED because "readers don't take the flock, so the
    open can still lose to one." Widening a budget does not bound a
    race; it only moves the point at which losing it becomes fatal. Two
    readers, or one slow one, and the 300s is spent.
    Type: `recoverable-failure-handled-worse-than-unrecoverable-one`.
    **RULE: when a loop has a graceful degradation path, check that it
    covers the CHEAPEST failure and not just the loudest. A retry budget
    is a bet on a deadline, never a guarantee; every budget needs an
    answer for what happens when it runs out, and for an idempotent,
    watermark-resumable unit of work that answer is "skip it," never
    "die."**
    Prevention: `run_sweep` catches `duckdb.Error` per series, counts
    `lock_skips`, prints the ticker, and continues; the venue breaker
    never sees it. `ABORT_CONSEC_LOCK_SKIPS = 5` is a deliberately
    shorter fuse than the venue's 25 because each skip has already spent
    the full 300s budget -- 5 unbroken skips is 25 minutes of solid
    contention, i.e. a held file rather than an overlap, and reusing 25
    would burn two hours before saying so. The venue branch's own
    `log_sweep` burst and `main`'s closing census burst are both guarded
    too: the first used to disarm the breaker, the second used to
    retitle a fully completed run as a failure.
    Carrying #46 forward rather than repeating it: a partial sweep now
    reports GREEN, so the skip count could not be left in the journal
    for a human to notice. A skip cannot log itself -- the burst it
    needs is the burst that just failed -- so the tickers are DEFERRED
    and replayed into the closing burst as `sweep_log` rows with status
    `busy`, which `doctor`'s existing by-status census reads. Deferred,
    not impossible, which is why this needed no
    `collect_skips.jsonl`-style sidecar of its own.
    `tests/test_hyxlab_sweep_busy.py` has ten arms; nine verified to
    fail against the pre-fix module (the tenth pins the pre-existing
    exit-75 contract the new abort rides on).
    **OPEN, found in the same journal and not chased:** the shadow
    daemon (PID 3806798) held `data/hyxstream.duckdb` across several
    minutes on 09-10, and `hyxlab-stream` logged repeated `flush FAILED
    ... rows held for retry` with the backlog climbing 974 -> 3,228.
    streamd degraded correctly and lost nothing, so this is a latency
    and memory-pressure question, not a data one -- but it is the same
    two-writers-one-file shape one archive over, and nothing currently
    measures how long that backlog gets.

49. **2026-09-10 -- the check that reads the last QA run could not be
    read itself.** `qa_prior_run` exists to name the one state nothing
    else in the project can see: a failure that healed between two
    10:00Z runs, leaving yesterday's FAIL in a journal nobody reads and
    today's run green. `_own_findings` strips that check's own result
    out of the record's `failures` list before persisting it, and that
    is CORRECT -- including it lets one unread failure re-arm the report
    of itself, every day, forever.
    `collector.health` reads the same list. So the digest -- the
    operator's only reader, and the module written specifically to close
    this loop -- could not name that check on any run. Worse, the run it
    fires on is by construction the run where every OTHER check is
    green, so the digest printed `FAILED hyxlab-qa.service` from the
    unit line and `clean` from the QA line, with no name between them: a
    red unit and a green verdict, adjacent, and nowhere to go.
    Measured, not inferred: the 09-10 10:00Z run journalled 6 FAILURES
    and recorded 5. The sixth was this one.
    Neither half was a careless decision. Each was right about ITS
    reader, and the defect is that the record has two readers asking
    different questions -- "did a name I reported go quiet?" and "what
    did the last run find?" -- while one list was being asked to answer
    both. That is why it survived review twice: whichever side you read,
    the reasoning on that side is sound.
    Type: `one-field-serving-two-readers-with-opposite-needs`.
    **RULE: when a record is written for a specific consumer and a
    SECOND consumer is later pointed at it, re-derive what each one
    needs from it separately. A field deliberately narrowed for reader A
    is not thereby correct for reader B, and the narrowing will look
    fully justified from inside reader A's rationale -- which is the
    only rationale written down. Add a field for the new question;
    never widen the old one, and never make the new reader infer.**
    Prevention: `qa_prior_run` returns its reason, `main` hands it to
    `_record_run`, and it is persisted in a THIRD field that no
    comparison reads -- so it cannot echo, and `failures`/`skipped` keep
    their meaning for every archived record. Absent or non-string reads
    as a pass, the conservative direction for the records already on
    disk (a digest silent about one historical run, never one inventing
    a finding for it). `judge_qa` withholds "clean" when it is set and
    prints the UNREAD line even alongside other failures, since it is
    independent of what the sections found and suppressing it would hide
    it on exactly the busy run nobody re-reads. Twelve of thirteen new
    arms verified to fail against the pre-fix modules; the thirteenth is
    the control pinning the field as additive. The class was swept:
    `_own_findings` is the only record-side filter in `qa.py`, and
    `STANDING_SKIPS` classifies rather than drops.


50. **2026-09-10 -- a rationale outlived the code path it was written
    about, and seven recoverable cycles were thrown away.**
    `acquire_writer_lock` has said since 2026-08-02 that "a dropped cycle
    is an unrecoverable hole in the 5-min tape; the collector cannot
    backfill a snapshot it never took," and `qa_collect_skips` repeats it.
    True as written: the `flock -n` wrapper it describes dropped the cycle
    BEFORE python started. EXP-957 then moved the fetch ahead of the lock
    -- for an unrelated reason, to stop holding the archive across ~29 s of
    HTTP -- and from that day the sentence was false of the only skip path
    left. A cycle that loses the wait now has its rows already in hand,
    complete and stamped at fetch time.
    Measured: on 09-10 between 07:08 and 07:36Z the daily sweep held
    `data/hyxlab.duckdb` and seven consecutive cycles each discarded 426
    Kalshi snapshots, 5,649 market infos and 35 NWS forecasts (~1.8 MB,
    EXP-957's own figure) for a contention that cleared in minutes. The
    holes were counted correctly by two instruments and healed by none.
    Type: `stale-rationale-surviving-the-refactor-that-falsified-it`.
    **RULE: when a change moves WHERE a failure can occur, re-read every
    docstring that explains WHY that failure is unavoidable. Those
    sentences are load-bearing -- they are what stops the next reader from
    fixing it -- and unlike code they do not break when the premise
    moves. A comment asserting an impossibility is a claim with a date on
    it; grep the claim, not just the caller.**
    Prevention: `collector/spool.py` buffers the fetched rows beside the
    archive and the next successful cycle drains them oldest-first inside
    the lock it already holds; `qa_collect_spool` decides whether recovery
    actually happened, including an inert-producer arm witnessed against
    the skip sidecar (a recovery mechanism nobody witnesses is #43/#46
    again). Both stale docstrings now carry the distinction rather than
    the obsolete half. Two of twenty-five arms verified against the
    pre-fix `collect.py`; one arm found a live bug in the codec while
    being written (`str(date | None)` contains the substring "datetime",
    so every `date` field was decoding to midnight).

51. **2026-09-10 -- the dev repo's `data/` IS production's, and a new
    sidecar leaked into it on its first suite run.** `hyxrestration-
    stable/data` is a symlink to `hyxrestration/data`, so a test that
    drives real code with the repo as its cwd does not litter a scratch
    tree; it appends to live telemetry that the QA checks then read as
    evidence. `tests/test_hyxlab_writer_lock.py` runs the real
    `collect.main()` against a held lock -- that is its purpose -- and
    wrote eight fabricated `spooled`/`drained` events plus two cycle
    payloads into exactly the file `qa_collect_spool` counts. Third
    instance: EXP-1333's 429 header sink was the first, each fixed by
    hand, each as one member.
    The instructive part is the guard that does NOT work. Snapshotting
    `data/` around every test and failing on a change was written first
    and is unsound at the root: the live collector writes those same
    files every five minutes from the other end of the symlink, and no
    stat separates our append from its append.
    Type: `shared-production-state-reachable-from-a-test-default`.
    **RULE: when a leak's detector would have to distinguish our writes
    from a live process's, move the invariant off the artifact and onto
    the PATH -- assert that no default can reach production, rather than
    that production did not change.**
    Prevention: `conftest.SIDECAR_CONSTANTS` redirects every cwd-rooted
    `data/` sidecar constant per test, and
    `tests/test_sidecar_redirect_coverage.py` DERIVES that set from the
    source by AST so the twelfth sidecar reddens on entry, with a
    staleness arm so a renamed constant cannot leave a dead entry
    protecting a name that no longer exists.


52. **2026-09-11 -- the same two-worktree symlink topology as #51, read
    from the other half, and production got the wrong answer.** #51 was
    "`hyxrestration-stable/data` IS `hyxrestration/data`, and a test did
    not know." This is "`hyxrestration-stable/reports` is NOT
    `hyxrestration/reports`, and the units did not know." `data`, `.env`
    and `.secrets` are symlinks between the two trees; `reports/` is a
    real directory in each. So a cwd-relative `reports/<x>` is shared
    state in the first three cases and per-checkout state in the fourth,
    and nothing in the path says which.
    It cost both halves, measured. A divergence report produced by hand
    in the dev tree on 09-09 was invisible to `hyxlab-qa` (WorkingDirectory
    = stable) on 09-10, which FAILED "run 20260829T191841 finished 67.5h
    ago, unmeasured; newest report on file is 20260810T081931" against a
    file that had been on disk for 13 hours. Then `hyxlab-divergence`
    fired for the first time at 09-11 01:20Z and its `--if-new` flag --
    whose unit comment says it "is what makes this daily unit
    affordable" -- found the stable tree empty and re-derived the report:
    29min 26s wall, 4.2G peak, output byte-identical to the 09-09 file
    apart from `generated_at`.
    The QA check even printed the trap as its remedy: "Repair: `python -m
    simulator.divergence` (~30 min)", which run in the dev tree (where an
    agent stands) costs half an hour and clears nothing.
    Type: `path-relative-to-a-cwd-that-two-deployments-do-not-share`.
    **RULE: a path is only "relative" if every process that reads it and
    every process that writes it stands in the same place. Two checkouts
    of one repo do not, so for anything DERIVED FROM the shared archive
    the root must be STATED -- not inferred from a neighbouring symlink,
    which points wherever the operator pointed it, and not from git
    worktree metadata, which a deployment need not have.** The inverse
    stays relative on purpose: `qa.STATE` is a log of what THIS checkout
    did, and fusing the two records is the same bug's mirror image. The
    question that sorts them is "derived from the shared archive, or a
    record of this checkout?" -- and it has to be asked per path, because
    both live under `reports/`.
    Prevention: `hyxlab/reportdir.py` (`HYXLAB_REPORTS_DIR`, stated in the
    unit file beside the absolute `WorkingDirectory` already stated
    there; unset = the old relative default, so by-hand use is
    unchanged), and `tests/test_shared_reports.py`, which walks each
    unit's ExecStart import graph and reddens on any relative `reports/`
    literal a unit can reach -- one documented per-tree record
    allowlisted, the allowlist itself checked for still matching, and the
    unit discovery asserted non-empty so the guard cannot pass by finding
    nothing. Three arms verified red against the exact pre-fix state
    (literal restored, Environment line dropped, the two units made to
    disagree).
    Corollary worth carrying: #51 and #52 are one topology, and the
    lesson is not "symlink more" or "symlink less" -- it is that **a
    tree where some children are shared and some are not cannot be
    reasoned about from a path**, so every cwd-relative default inside
    it is a claim that needs a reason written next to it.


53. **2026-09-11 -- the reader that exists to catch a silent heal read
    "no FAIL recorded" as "passed", and announced two unlooked-at checks
    as green.** `qa_prior_run` compares yesterday's failures against
    today's and reports any name that went quiet, because a defect that
    repairs itself between two 10:00Z runs is otherwise invisible. It
    derived "green today" from ABSENCE: `set(prior.failures) -
    today_failed`. A name is absent from today's failures for two
    opposite reasons -- it passed, or it never reached a verdict at all.
    Both were live in the SAME RUN, the 09-11 10:00Z one, which is where
    this was found: it reported five healed names and exactly two of
    them were false.
    `collector cycles are not skipped for the lock` FAILED on 09-10 (7
    skipped cycles) and on 09-11 printed `SKIP ... UNVERIFIED` -- no
    cycle waited out the lock, so nothing was measured. `batch units
    within measured run budget` FAILED on 09-10 naming the 09-10 07:45Z
    sweep abort, and on 09-11 printed `WATCH ... (already reported)` and
    returned: the abort had not gone away, the REPORT of it had been
    acknowledged. Neither is a repair, and the check called both green.
    The namespaces are why it could not self-catch. The record carries
    `skipped` (SECTION names, "collect-skips") and `failures` (CHECK
    names), so a skipped section's check name lands in a set the skip arm
    cannot see -- and in the WATCH case no section is skipped at all, so
    no section-level rule would have caught it either. The same file's
    exit path already states the principle it was violating: "A skipped
    section is NOT a passed one."
    Type: `absence-of-a-negative-read-as-a-positive`.
    **RULE: a claim about today can only be made about a check that RAN
    today. Never infer "passed" from "not in the failure list" -- track
    EXECUTION as its own evidence, at the one place a verdict is actually
    reached, so every present and future no-verdict path (skip, watch,
    early return) is covered without being enumerated.**
    Prevention: `qa._ran`, appended by `check()` itself and by nothing
    else, so a path that prints without a verdict cannot land in it;
    `healed_f` intersected with it (and `today_failed` folded in, since a
    name that failed today ran by construction, so the two inputs cannot
    disagree); the unrun names reported as a non-failing `not re-checked
    today` clause rather than dropped -- failing on them would fire every
    night forever on a healthy box, which is the same alarm-fatigue trap
    the healed-only rule exists to avoid, and how long a section may go
    unrun is already owned by its own `<section> checks completed within
    36h` line. Seven arms verified red against the exact pre-fix logic,
    including the two no-verdict paths driven through the real production
    functions rather than simulated.


54. **2026-09-12 -- the cleanup that exists so nothing is lost ran on no
    exit path production takes, and it had a passing test.**
    `collector.streamd.Daemon.run` ends with
    `self.store.flush()  # final drain -- never lose buffered events`,
    inside a `finally`. Python's default disposition for SIGTERM is the
    OS one: terminate immediately, no `finally`, no atexit. Nothing
    installed a handler and `hyxlab-stream.service` sets no `KillSignal`,
    so the drain was reachable only from Ctrl-C and from `--smoke` --
    i.e. from a developer's terminal and from the test suite, never from
    `systemctl restart`, which is the only way it is ever stopped.
    MEASURED, and the measurement is a count of zero: 14 days of journal
    hold **4 `starting (db=` lines and 0 `shutdown; stats` lines**. Every
    restart dropped the buffer -- a flush interval (~1,500 rows) normally,
    up to `SPILL_CAP` = 400,000 rows if a flush stall was in progress,
    which is the restart a wedged archive makes most likely. promote.sh
    restarts this daemon on every streamd change, so the passes that
    built the stall ledger were themselves paying the cost.
    Type: `cleanup-on-a-path-the-deployment-never-takes`.
    **RULE: a shutdown path is production code only if the signal that
    actually stops the process reaches it. Before writing anything into a
    `finally`, name the signal the supervisor sends -- and then check the
    journal for the line that path prints, because the absence of that
    line is the whole proof.** Generalises past SIGTERM: `atexit`, context
    managers and `__del__` are all skipped by SIGKILL, and a cgroup OOM
    kill skips every one of them.
    Two holes under it, both only reachable once the path ran at all: a
    FAILING final drain dropped the buffer rather than spilling it (the
    overflow path keeps `SPILL_CAP` rows in memory because a next flush is
    coming; at shutdown there is none), and the interrupted stall episode
    was never recorded, because `ok()` is unreachable exactly when the
    drain that would have ended the stall is the thing that failed.
    **A recovery that is only correct when the thing it recovers from did
    not happen is not a recovery.**
    The guard was `test_the_shutdown_drain_closes_an_open_episode`, which
    read `inspect.getsource(Daemon.run)` and asserted `self.stalls.ok(`
    appeared after `self.store.flush()`. It was green for the whole life
    of the defect. Same class as #53's hand-written section list and #48's
    text-reading unit checks: **a test that reads source text asserts that
    a line EXISTS, and the question here was always whether it RUNS.**
    Prevention: a loop signal handler for SIGTERM/SIGINT ending `run()`
    through its `finally`; `StreamStore.spill_all()`; `FlushStalls.
    interrupted()` writing an `open` record (a lower bound, forced past
    the heartbeat); and seven behavioural tests, verified red against the
    exact pre-fix code, plus two live runs of the real daemon on a scratch
    DB -- one clean SIGTERM (20,551 book_events + 2,147 trades persisted
    that the old code dropped) and one against a real read-only lock
    holder (7,094 rows handed to the sidecar, drained by the next boot).

55. **2026-09-12 -- the atlas quoted tier gated "tested" on ROWS and ran its
    test on DAYS, so `not_significant` included tests too small to reject.**
    The same gate-vs-draw defect 740b657 fixed in queuescore (orders counted,
    underlyings sampled), live one report over. `quoted_status` = silent iff
    quoted_n < 200, while the Wilson draws n = quoted_days: on 08-25, 2 of
    the 3 tested buckets had fewer days than the flagged gap needs (51 vs 69,
    54 vs 57), and the docstring decomposition read all three as "failing on
    the interval". Type: `wrong-statistic`, #32/#33 family.
    Root cause: a gate and a test were written in different passes, each
    correct at its own unit, and nothing asserted the units matched.
    Prevention: `quoted_days_to_detect` / `quoted_powered` at the full-sample
    gap (fixed before the quoted outcome), `quoted_verdict.tested_powered`,
    four mutants red. **RULE (#42's sweep rule applied to units): when a
    gate admits a test, name the unit the gate counts and the unit the test
    draws in the same pass; if they differ, publish power at the draw unit.**
    Not swept yet: base `flag_status` (n rows gate, row-Wilson -- same unit,
    likely clean) and the robust/day tiers, which inherit the row gate.

56. **2026-09-17 -- a verdict certified by a sibling in a sliding window
    was re-derived every day, and the witness always left the window first.**
    `qa_batch_run_budget` classed a breach as catch-up (FAIL once, then WATCH)
    only while the abort before it was inside the 7d journal read. An abort
    ENDS before the catch-up it certifies, so it always ages out first: at
    09-17 10:00Z the 09-10 07:45Z abort was gone, the 09-11 22:49Z catch-up
    was not, and QA went red on "stale budget" for a constant nobody could
    fix. It would have stayed red until ~09-18 22:49Z. The 09-13 status entry
    predicted WATCH "from 09-14 to 09-18" without checking the edge. Every
    catch-up hits this, because the ordering is structural. Type:
    `wrong-assumption` (window edge). Fix 9fc4b1b: the recorded
    `catchup:` key (minted only for certified runs) is the witness once the
    abort is unreadable; a live-case test and an unrecorded control.
    **RULE: when a classification depends on an EARLIER event in a
    lookback, persist the classification when it is made. Re-deriving it
    fails on the day the earlier event ages out, and that day always comes.**
    Same pass: Kalshi's Thursday maintenance (dead-air storms, hours 06-09Z)
    sent the first books `unsubscribed` ack on record, and the void-frame
    check had no entry for that control frame. Added as benign; the dead-air
    gap row still marks the capture it cost. (That entry said "since 08-13";
    see #57.)

57. **2026-09-17 -- "since 08-13" was a fact about how far back I
    looked, not about the world.** Classifying the `unsubscribed` ack
    (#56) I measured the maintenance storm over recent weeks and wrote
    it up as recurring "every Thursday since 08-13" -- a start date, in
    the wiki, presented as measured. Re-measured the same day over the
    whole 71-day stream retention: the storm is on ALL 11 Thursdays in
    the record, back to 07-09. 08-13 is where its SIZE jumps (~50 lost
    minutes on 07-09, ~450 on 08-27), which is why the recent weeks were
    the ones that got noticed. The claim was never wrong about any day it
    had seen; it was wrong about the days it had not, and it read as a
    causal event ("something changed on 08-13") that never happened.
    Type: `wrong-assumption` (sampling edge). No code fix -- the error was
    in a wiki claim, corrected in `data-pipeline.md`.
    **RULE: a recurrence found in a recent window has no start date until
    you run it against the WHOLE retention. The earliest occurrence in a
    partial sample is the sample's edge, not the phenomenon's onset --
    and if the edge coincides with a round "since <date>", that is the
    tell, not the evidence.** Found while budgeting `stream_gaps` volume
    the same pass, which is the sibling lesson: gaps were read by six
    consumers and spent as an EXCUSE by all six, so nothing measured the
    quantity itself. **A quantity that only ever excuses other checks
    needs a budget of its own, or capture can degrade without a single
    check getting louder.**

58. **2026-09-18 -- a CHANNEL's rate was used to size a BUFFER that holds
    three channels, and the counter-example was in the same file.**
    `StreamStore.PENDING_ALARM` (200k) and `SPILL_CAP` (400k) were both
    documented as spans of time -- "~30 min of firehose at the observed
    ~105 ev/s" and "2x the alarm (~1 h of firehose)". 105 ev/s is correct,
    and is the kalshi-TRADES channel figure quoted in `streamd`,
    `kalshi_ws` and venues.md. But `pending` counts events + trades +
    gaps, and the book channel fills the same buffer. Measured over 174h
    of `hyxstream.duckdb` (09-11..09-18): books median 96.1/s, trades
    136.0/s, **combined 249.0/s** (p90 320.1, busiest hour 433.4). Trades
    are not even the majority, so the channel most likely to be quoted
    alone is the one that is not most of the buffer. Both constants were
    therefore advertised at **2.4x** the span they cover: the alarm is
    ~13 min (~8 in the busiest hour), the cap ~27 min (~15), not ~1 h.
    Three independent instruments agree on the real rate -- the archive
    counts (249/s), the stall ledger's one long episode (145,176 rows in
    599.7s = 242/s) and the pre-ledger journal tail (the cap reached at
    1756s = 228/s).
    **The sharpest detail: the refutation was written into the same file,
    in the same commit.** `streamd._final_drain` justified spilling the
    whole buffer at shutdown with "not just the overflow above SPILL_CAP,
    **which a sub-hour stall never reaches**" -- while 540 lines above it
    the `STALL_LOG` comment recorded the measurement that refutes it:
    "three ~30 min, and TWO of those three reached SPILL_CAP". Both are
    sub-hour. The two comments were never read against each other because
    each was true-sounding on its own, and the arithmetic that connects
    them (400,000 / rate) was never performed with the right rate.
    The `_final_drain` conclusion was right for the OTHER reason stated
    beside it (at shutdown there is no next flush, so a row left in the
    buffer is a row lost), which is why the false premise cost nothing yet
    and survived unread. Second consequence, still live: the sidecar
    sizing note priced a 7 h poly-sweep wedge at ~430 MB; at the measured
    rate it is 6.3M rows and **~1.0 GB**, which is the number the
    torn-append/ENOSPC rewind path exists to survive.
    Type: `wrong-assumption` (unit mismatch -- a per-channel rate applied
    to a per-buffer quantity), propagated by copy to four reasoning sites.
    Memory was NOT the exposure and that was measured too, not assumed: a
    buffered row costs ~256 B resident (tracemalloc: 264 B/BookEvent,
    248 B/StreamTrade), so a buffer pinned at the cap is ~102 MB against
    the unit's 2G cap. The constants' VALUES are therefore left alone --
    only the claims about them were wrong.
    **RULE: before sizing a shared buffer in units of time, name every
    producer that appends to it and add their rates. A rate quoted with a
    channel's name on it is evidence about that channel only, and reusing
    it for the aggregate is a unit error that reads as a measurement.**
    Prevention: ESCALATED to test (`tests/test_hyxlab_stream.py`) --
    `BUFFER_ROWS_PER_S` is now a single declared constant carrying its
    measurement; one test pins that `pending` counts all three buffers and
    that the rate exceeds any single channel's, and another parses each
    constant's OWN comment and asserts the minutes it advertises still
    equal `constant / BUFFER_ROWS_PER_S`. Changing a constant, or the
    rate, without restating the span goes red. Verified red against the
    old rate: setting `BUFFER_ROWS_PER_S = 105` fails three tests.

61. **2026-09-18 -- a shutdown path was made REACHABLE and never TIMED,
    and the deadline it races was a default nothing in the repo had
    written down.** `collector.streamd._final_drain` exists so that "no
    buffered row dies with the process", and #54 (2026-09-12) fixed the
    half everyone looks at: SIGTERM now reaches it. Nobody then asked how
    LONG it takes, or what stops it. systemd SIGKILLs a unit
    `TimeoutStopSec` after SIGTERM, `hyxlab-stream.service` set none, so
    the deadline was systemd's 90s DEFAULT -- a load-bearing constant
    living outside the repo, sized by nobody, changeable by any host-wide
    config.
    **Both sides measured 2026-09-18, and they do not fit.** `flush()`
    sustains **7,100 rows/s** end to end (50k 7.05s, 200k 28.04s, 400k
    56.46s, 1M 140.66s -- linear within 0.7%), so 90s bought ~639,000
    rows. But `flush()` writes the buffer AND the whole sidecar in ONE
    transaction, and the sidecar is unbounded: the 7h poly-sweep wedge
    priced in its own comment is 6.3M rows, ~890s, **10x the deadline**
    (measured directly at 2M rows: 285.6s).
    **Losing the race is strictly worse than declining it, which is the
    non-obvious half.** A SIGKILL mid-drain is not a rollback-and-retry:
    DuckDB does roll the transaction back and the sidecar does survive
    (it is unlinked only after commit), but `flush()` has by then moved
    the in-memory buffers into LOCALS, and SIGKILL runs neither the
    `except BaseException` that puts them back nor the `spill_all` that
    would have saved them. Up to SPILL_CAP rows -- ~27 min of tape -- die
    with no gap row marking the hole, because the gap rows are in the same
    buffer. The drain's own failure mode is the loss it was written to
    prevent.
    **The cheap path was there the whole time and was only ever the
    fallback.** `spill_all` moved the same 400,000 rows in **1.11s**
    against `flush()`'s 56.46s (51x), is equally lossless, and the next
    boot drains the sidecar ahead of the buffer by design. The old drain
    reached it only from `except` -- i.e. only when the archive was
    UNREACHABLE. On the opposite path (archive reachable, wedge's worth of
    backlog queued behind it) it started the flush and lost.
    **Generalises: a rule of this repo is that a recovery claim gets
    tested, not assumed (#12). The corollary earned here is that a
    recovery claim on a SUPERVISED process has a WALL CLOCK, and the
    supervisor's timeout is part of the claim.** "It runs on SIGTERM" and
    "it finishes before SIGKILL" are two different assertions; #54 proved
    the first and was read as proving both. Before writing cleanup into a
    signal path, measure its throughput, name the supervisor's timeout,
    and check that the timeout is written down in YOUR repo rather than
    inherited from the manager's defaults.
    Fix: `StreamStore.FLUSH_ROWS_PER_S` and `SPILL_BYTES_PER_ROW` carrying
    their measurements; `drain_rows_estimate()` sizing the sidecar from a
    `stat()` (never the parse the drain is deciding whether it can
    afford); a `DRAIN_BUDGET_S` refusal that spills rather than starting a
    flush it cannot finish; and `TimeoutStopSec=180` pinned in the unit.
    `DRAIN_BUDGET_S` is 90s = 1.6x a full buffer (56.3s), so only a
    SIDECAR backlog can trip the refusal and an ordinary restart still
    flushes. `tests/test_drain_budget.py` pins both ratios and the
    refusal; verified red three ways (no refusal, unit without
    `TimeoutStopSec`, budget under a full buffer).

62. **2026-09-19 -- the shutdown drain and the periodic flush ran at the
    SAME TIME on one buffer, because cancelling an `asyncio.to_thread`
    task does not stop the thread.** `streamd.flusher()` calls
    `store.flush()` through `asyncio.to_thread`, and `run()`'s `finally`
    cancels that task before calling `_final_drain`. The cancel LOOKS like
    a stop and is not one: a task awaiting `to_thread` returns in 0.00s
    while the worker thread keeps running -- CPython joins those threads
    only at interpreter exit. So the last write of the process's life
    overlapped a write already in flight, on one `StreamStore`, one buffer
    and one sidecar, with no lock anywhere in the module. Every review of
    this file for three passes (#54 reachability, #61 timing) read the
    `finally` as sequential.
    **Two holes, both measured 2026-09-19, both silent.** (a) Both flushes
    parse the SAME sidecar before either unlinks it and insert it twice:
    400 sidecar rows in, **800 archived** -- the EXP-1372 duplicate-row
    failure mode, from inside ONE process, into tables with no key and no
    dedupe. (b) `spill_all` appends to the sidecar while a flush is
    mid-transaction, and that flush's post-commit `unlink` deletes the
    handoff: **60 rows gone from archive, sidecar and buffer alike**, and
    the gap rows that would have marked the hole were in the same lost
    batch. (b) is precisely #61's new DECLINE branch meeting the flusher,
    so the fix for one hole opened the path into another. A third,
    unmeasured: the buffer swap is three statements, so two flushers can
    split one recv-ordered batch across two transactions.
    **Generalises: an archive-integrity argument has to name its
    CONCURRENCY unit, not just its process.** `.claude/rules/ops.md`
    already forbids two daemons owning one DuckDB file (EXP-1372) and two
    bare attaches sharing a spill directory (EXP-1373) -- both about
    separate processes, both enforced by a lock ID or a temp path. Neither
    covers two THREADS of the one legitimate owner, and the daemon reached
    that state through an ordinary `asyncio` idiom on its most-reviewed
    path. When a module says "single writer", ask which writers the word
    counts: a process lock proves nothing about the threads inside it.
    Corollary on the shutdown side: cleanup that waits on a shared
    resource is spending the supervisor's stop budget (#61), so the wait
    needs a bound AND has to be charged against the same clock.
    Fix: one re-entrant `StreamStore._flush_lock` held across `flush`,
    `_spill_overflow`/`spill_all` and `drain_rows_estimate`, plus
    `StreamStore.exclusive(timeout)` -- a guard that the drain holds across
    its decision AND the write it leads to, yielding whether it was
    acquired rather than blocking forever. A drain that loses
    `DRAIN_LOCK_WAIT_S` (30s) declines with a CRITICAL line and the row
    count, because with a flush in flight every action is a hole; a drain
    that wins is charged the wait out of `DRAIN_BUDGET_S`, since SIGKILL
    runs from SIGTERM and not from when the lock came free. 90 - 30 = 60s
    still covers the 56.3s full buffer the drain is required to flush, so
    a contended restart is not silently downgraded to a sidecar handoff.
    `tests/test_flush_concurrency.py` pins the two repros and the
    composition; verified red four ways (both holes against the pre-fix
    store, the budget charge removed, `DRAIN_LOCK_WAIT_S = 40`).

88. **2026-09-25 -- the lock-holder instrument named the interpreter, and
    on this box every holder is the same interpreter.** The 09-25 QA run
    failed `streamd flush stalls stay inside the buffer`: 22 episodes in
    24 h, longest **3,057 s**, peak **400,154 rows** held in RAM, and one
    episode past `SPILL_CAP` that moved **387,856 rows** into the JSONL
    sidecar whose torn-append path is a known archive-hole class. Cause,
    now measured rather than inferred: `hyxlab-divergence` took a
    read-only attach on the live `hyxstream.duckdb` at 01:20:09Z and let
    go at 02:05:54Z -- **45 m 45 s** -- because `replay_run` holds the
    connection across the whole replay and not merely across its queries,
    and a read-only DuckDB handle takes a shared lock the writer cannot
    get past. Its OWN published `attach_wait` block for that run reads
    `attempts 1, waited_s 0.010, contended_n 0, budget_frac 0.0`: a
    flawless attach reading, emitted by the process that was at that
    moment wedging the capture daemon. Root cause of the BLINDNESS, which
    is the transferable half: `hyxlab.store.lock_holder` -- written
    precisely so a reader could name who held a file, and already used by
    `collector.qa`, `simulator.atlas` and the stall ledger -- returned
    DuckDB's first capture, the holder's EXECUTABLE. On this box that is
    `/usr/bin/python3.14` for the divergence replay, the shadow daemon,
    every sweep, `streamd` itself and every ad-hoc probe alike, so the
    string it produced was the SAME STRING for every holder there has
    ever been. `FlushStalls.last_error` even carries a comment saying
    "30 minutes without who held the lock is half the finding"; the
    finding was half-missing anyway, because the half it kept could not
    discriminate. The attribution was therefore made a pass later by
    ELIMINATION over which timers had fired in the window. It was right
    (the journal confirms PID 3026564 is `hyxlab-divergence`) and it was
    luck: the ledger's 250 episodes name at least three distinct long
    holders, and one of them is `hyxlab-shadow` -- a 24/7 daemon that no
    window-elimination can ever exclude, and the holder of 170 of those
    250 episodes. The name was in `/proc/<pid>/cgroup` the whole time,
    and ONLY while the holder lived: minutes later the directory is gone
    and the question is permanently unanswerable. An instrument whose
    input evaporates has one chance to read it, and this one spent that
    chance copying a string that was constant across its whole domain.
    Fix: `lock_holder` resolves the unit from the holder's cgroup (else
    its command line, else the old executable path), and VERIFIES the PID
    against the holder's open descriptors where the message also names
    the file -- a held flock is an open fd, which is the only thing that
    separates the real holder from a recycled PID; "could not look"
    returns None rather than a refutation, so thin evidence never
    discredits a true holder. Its VERDICT (None = dead PID = the archive
    is unreachable; not-None = a live writer = come back later) is
    deliberately byte-for-byte unchanged, so no caller's
    wait-vs-incident discriminator moves. `FlushStalls` resolves at the
    failed flush -- the only moment it can -- and records the DISTINCT
    holders as a list, because a holder changes mid-episode (measured:
    09-20 20:19Z was PID 2828640 at its 300 s heartbeat and 2830076 at
    its 600 s one), bounded so a record cannot grow with the stall's
    duration, guarded so a lookup that raises costs an episode its name
    and never the tape. The QA check names the holder on both arms.
    Rule: **an instrument that identifies a culprit must be checked
    against the population it has to DISCRIMINATE, not against one
    example. A field that is constant across every case it will ever see
    is not evidence, however precisely it is recorded -- and where its
    source is a live process, the only correct time to read it is at the
    collision.** 19 tests (`tests/test_lock_holder_attribution.py` plus
    the ledger/reader half in `tests/test_stream_stalls.py`), each
    red-verified by reverting its own target; one of them had to be
    rewritten after the revert showed it green, because the FAIL arm's
    holder text was being satisfied by the shape line's -- #85's shape,
    caught by #85's own method. Suite 1681 -> 1700. NOT fixed and named
    as the next item: the 45-minute hold itself. ~97 % of it is
    simulation with an idle connection (the repo's own measurement puts a
    2-day window's read at 13.6 s, so ~83 s of the 2,745), but a
    streaming `fetchmany` cursor cannot release the file it is reading,
    so shortening it means copying the window out first -- a design that
    needs its copy cost measured before it is built.

89. **2026-09-26 -- the 45-minute hold was 97 % idle connection, and the
    copy that replaces it costs 6.2 seconds.** #88 named
    `hyxlab-divergence` as the holder that wedged `collector.streamd` for
    3,057 s and pushed 387,856 rows into the torn-append sidecar, and
    left the hold itself unfixed on purpose: `replay_run` streams the
    whole window through one `fetchmany` cursor, a streaming cursor
    cannot release the file it reads, so shortening the hold means
    copying the window out -- and the copy's cost was unmeasured because
    measuring it meant holding the live archive, which is the thing being
    fixed. **That was a false blocker for eight days.** The repo writes a
    consistent 7-slot rotation of every archive nightly
    (`collector.backup`), so `data/backups/hyxstream.Fri.duckdb` is the
    same 26 GB file with no daemon behind it. The measurement was one
    script against a file that was already on disk.
    Measured 2026-09-26 over divergence's real 12.3-day window (floor
    09-12 01:40Z -> 09-24 08:38Z, **117,208,791 rows**): sliced copy-out
    **50 slices, 6.2 s, 0.89 GB on disk, 2.60 GB peak RSS**; parquet
    read-back of all 117.2 M rows **58.7 s**, against ~86 s for the same
    rows out of `book_events`. So the archive hold goes **2,745 s ->
    6.2 s, 440x**, and the replay gets FASTER, not slower. Verified at
    production scale rather than on the fixture: a real 14 h window,
    9,115,302 rows, `stream_events` and `export_events` +
    `stream_exported` produce the byte-identical stream (sha
    `6be489088a31b0fb` both ways) with the hold falling 20.0 s -> 0.5 s.
    Fix: `export_events` writes the walk to parquet slices and
    `stream_exported` reads them back; both share `_plan_walk` with
    `stream_events`, because THE ONE walk is a claim about the slice
    BOUNDS as much as the SQL and a second copy of that arithmetic is how
    the seed boundary drifted the first time. `replay_run` now reads
    floor, market ids, gap rows and the two exports inside the
    `connect_retry` block, releases the stream archive, and simulates
    outside it; the export lands in this process's own flock-owned
    `<db>.tmp/pid-<pid>` directory (`hyxlab.scratch`) and is deleted
    after -- it is not a cache, since a replay reading a stale export
    reads a window the archive no longer has.
    Rule, and it is the transferable half: **"measuring the fix requires
    perturbing production" is a claim about the INSTRUMENT, not about the
    question. Before deferring a measurement on that ground, name every
    copy of the subject that already exists -- a nightly backup, a
    sidecar, a journal, a replica -- because the reason the copy is there
    is usually that someone already solved this.**
    Second lesson, from the tests: the round-trip identity test PASSED
    with the export's `ORDER BY` deleted. The fixture appended frames
    chronologically, DuckDB scans in insertion order, so the rows came
    back sorted whether or not anything sorted them -- **a test whose
    subject is ORDER cannot be given data that is already in order**, the
    reachability shape of #85/#86 one more time. The fixture is now
    scrambled on purpose and the revert is red.
    Two guards moved, and the rename guard behaved exactly as built:
    `test_every_seed_site_asks_for_an_inclusive_floor` keys on the call
    NAME `stream_events`, which divergence no longer calls, and its
    `assert calls, "no longer calls the one walk"` line turned that into
    a red instead of a guard that silently checked nothing. It now sweeps
    both walk entry points, by the ROLE of `lo_inclusive` rather than by
    which function carries it. `stream_exported` also takes the repo's
    only read-WRITE attach that is not a daemon owning an archive -- it
    creates its reader inside the export directory -- and it is recorded
    LIBRARY, not OWNER, because the privacy of that path is chosen by the
    CALLER; the claim is therefore tested at the caller
    (`test_the_export_lives_in_this_process_private_scratch_and_is_dropped`)
    rather than asserted in the allowlist. 4 tests, each red-verified by
    reverting its own target (the release test proves the hold from
    OUTSIDE the process -- a subprocess takes `hyxstream.duckdb`
    read-write at the moment the simulation starts, which can only
    succeed if this process let go). Suite 1700 -> **1704**.

90. **2026-09-26 -- the nightly snapshot's lock was released by the copy
    it existed to protect, and the hold looked free only because of a
    filesystem property nobody had written down.** `collector.backup`
    holds a read-only DuckDB attachment across the copy, because DuckDB
    is one writer XOR many readers and the held reader is what makes the
    file on disk transactionally consistent. Its docstring said "writers
    tolerate the pause", and the journal agreed: 0.2 s for a 26 GB file,
    six nights of seven. **0.2 s is not a copy.** /home is btrfs and
    dest sits on the same filesystem, so `shutil.copyfile` reflinks.
    Measured on the real `hyxstream.Fri.duckdb`, 26,313,502,720 bytes:
    `cp --reflink=always` **0.199 s**, `cp --reflink=never` onto the same
    NVMe **20.5 s** (~1.29 GB/s) -- and a local NVMe is the FASTEST
    destination there is. The repo's own standing user item, "point
    `HYXLAB_BACKUP_DIR` at an off-box mount to make it a real backup", is
    precisely the change that deletes the reflink: 26 GB at a gigabit
    link's ~110 MB/s is ~240 s, with `hyxlab.duckdb` behind it another
    ~190 s, every night, `hyxlab-stream` excluded throughout. The cost of
    that is measured too, from #88: a 3,057 s reader hold left 400,154
    rows in streamd's buffer and pushed 387,856 to the spill sidecar. So
    the assumption was TRUE, true for a reason that was never stated, and
    the documented next step falsifies it.
    **And fixing the length surfaced that the hold was fiction past its
    own copy.** DuckDB takes a POSIX `fcntl` record lock, and POSIX drops
    EVERY record lock a process holds on a file the moment that process
    closes ANY descriptor on it -- not merely the descriptor the lock was
    taken through. `shutil.copyfile` opens the source and closes it.
    Measured 2026-09-26: holder attached read-only, an outside process is
    refused; the holder opens and closes a plain read fd on the same
    path; the outside process now takes the file read-write while the
    holder is still attached. The main snapshot survived only because
    that close is the LAST thing `copyfile` does -- the WAL copy that
    followed it ran unprotected, and any line added inside the hold in
    future would have too. This was not found by reading: the WAL test
    below went red on its first run, reporting the archive writable
    during the second copy, and the mechanism was then confirmed
    directly.
    Fix: two legs and a descriptor. Under the lock, `_copy_out` copies
    the archive to a STAGE file beside the SOURCE, on the source's own
    filesystem -- the cheapest copy available, and the floor on the hold
    no matter where dest points. It copies from a descriptor the caller
    opens once and closes only after the connection is gone, via
    `os.copy_file_range` (measured 26.3 GB in **0.119 s** on the real
    archive, reflink intact, fractionally faster than `copyfile`); it
    takes an fd and never a path, because a path argument is an
    invitation to open and close the file again. The lock is then
    released and `_transfer` moves the stage to dest unlocked, at
    whatever speed the destination has; where dest is on the same device
    that transfer is a rename, so the current setup pays exactly what it
    paid before. Each line now reports `hold` apart from `total`, with a
    warning past 30 s -- #88's lesson, that nothing in this repo measured
    a HOLD until one cost a capture day.
    Rule: **a lock held across an operation is only held if the operation
    cannot drop it, and on POSIX any `close()` on the file does. Prove a
    hold from outside the process at the moment that matters, and prove
    the release the same way -- both arms, because a test that only
    checks the release passes equally against code that never locked.**
    Corollary to #89's: the docstring's "writers tolerate the pause" was
    a measured fact with an unmeasured CAUSE, and an assumption whose
    cause is unknown cannot tell you which changes are safe.
    9 tests (`tests/test_backup_hold.py`), each red-verified by reverting
    its own target -- the release arm needed its mutation rewritten,
    because deferring `conn.close()` alone left the test green: closing
    the retained descriptor had already dropped the lock, #90 proving
    itself inside its own red-verification. Suite 1704 -> **1713**.
    Verified in production: 26,765 MB, **hold 0.101 s**, same-device
    rename, no stage debris, and the copy opens clean at 890,793,988
    `book_events` rows.
91. **2026-09-26 -- the attach ledger measured what getting IN cost us
    and never what HOLDING cost everyone else, so it called the worst
    lock event in this archive's history a perfect attach.**
    `hyxlab/store.py`'s `AttachWait` exists because a retry ladder's
    outcome is binary and a budget eroding toward its cliff is invisible
    until the day it goes over (#70, #72, #78). It records `attempts`,
    `waited_s`, `slept_s`, `open_s` and `budget_frac`. **Every one of
    those measures the harm a contended reader SUFFERS.** The 2026-09-25
    incident was entirely the other kind: `hyxlab-divergence` attached
    the live `hyxstream.duckdb` on its FIRST attempt in ~10 ms, spending
    **0.0 s of its 30 s budget**, and then held the file **45m45s**
    across the replay -- 22 `streamd` stall episodes, peak 400,154 rows
    in RAM, **387,856 rows** past `SPILL_CAP` into the torn-append JSONL
    sidecar. Every field the ledger had reported that attach as flawless,
    and was right to: the harm it DID had no field. An instrument built
    to make lock contention legible was structurally blind to it in the
    direction that actually damages the archive.
    **The blindness also cost the fix its direct confirmation.** #89's
    copy-out shortened the hold and was measured on a backup (2,745 s ->
    6.2 s), but production could only be confirmed a pass later and only
    INDIRECTLY: streamd's stall ledger stayed silent across the first run
    of the new closure (09-26 02:34-03:20Z, ZERO episodes) against
    3,002.8 s and 258,556 spilled rows for the OLD closure's 01:20Z run
    the same morning. That inference is sound only while the victim
    happens to be flushing into the window and only while the hold would
    exceed its flush period. It is a reading of the victim, and the
    holder is what changed. **When the only witness to a fix is the
    silence of whatever it used to hurt, the fix is not instrumented.**
    Fix: `AttachWait.held_s` plus `store.held_attach`, a context manager
    over `connect_retry`, adopted at both of `divergence`'s attaches.
    Three decisions carry the lesson. It times from when the connection
    EXISTS, not from the first query -- the 09-25 hold was **97 % idle
    connection**, and DuckDB's lock is taken by the open, so a
    first-query timer would have reported the 3 % and acquitted the
    report. It writes in `finally`, because a replay that dies at minute
    40 held the file for forty minutes. And it folds into
    `_AttachTotals` SEPARATELY from `add`, because the hold is known at
    CLOSE, by which time a busy run may already have trimmed the row out
    of the bounded sample -- #72's sample-vs-population trap arriving
    again one field later, in a ledger that had already been fixed for
    it once.
    Rule: **an instrument for a shared resource has to measure both
    directions -- what contention cost this caller, and what this caller
    cost the contenders. Only the first is visible from inside the
    caller, which is exactly why only the first ever gets built.** And
    its corollary, which is where the honesty lives: `held_s` is `None`
    and never 0.0 when unmeasured, and the report block publishes
    `held_unknown_n` beside `held_n`, because averaging the uninstrumented
    in as zero lets a 45-minute reader publish a flawless maximum -- the
    same defect one layer up.
    8 tests (`tests/test_attach_hold.py`), both mutations (drop the
    charge; default `held_s` to 0.0) each turning four of them red.
    Suite 1713 -> **1721**. First production `held_s` lands with the
    09-27 01:20Z scheduled divergence firing; note that QA's standing
    stall red clears that morning for an UNRELATED reason (the promote
    restarted streamd, which moves the ledger's `armed` epoch and drops
    the 01:20Z episode from the window by design) -- a green there is the
    epoch moving, not the fix being verified.


92. **2026-09-27 -- and the instrument #91 pointed at as the one that
    "measures the hold exactly and always did" cannot resolve the hold at
    all for 92% of its own records, because it learns of a hold only by
    sampling.**
    #91 ended by naming the victim's ledger, `data/stream_stalls.jsonl`,
    as the trustworthy half: `attach_wait` measured the wait, so the hold
    had to be read off streamd. The 2026-09-27 01:20Z divergence run --
    the first SCHEDULED firing of #89's copy-out, and the first with
    #91's `held_s` at both attaches -- let the two halves be compared for
    the first time, and they disagreed. **Holder: `held_s` 7.141 s on
    `hyxstream.duckdb` (`held_unknown_n` 0, against the 2,745 s
    baseline). Victim: `duration_s` 19.3 s.** Then the tell: `hyxlab-
    shadow`'s two unrelated burst attaches the same night, which hold the
    file for a fraction of a second, logged **19.2 s** and **19.8 s**.
    Three holds spanning two orders of magnitude, one number.
    **The mechanism is the sampling period, and it is the whole quantity
    at the short end.** `flusher()` is `sleep(FLUSH_SECS); flush()` with
    `FLUSH_SECS = 15.0`, and an episode runs from the failed attempt that
    opened it to the success that closed it. So `duration_s` is the hold
    ROUNDED UP to the next sampling point plus the closing flush's own
    duration -- neither term the hold. Measured over all 275 closed
    episodes in the live ledger: **254 (92%) have `fails == 1` and span
    18.56 s +/- 1.63 s** (min 6.8, max 24.9) -- a CONSTANT, and the fit
    across the whole ledger is `duration_s ~= 16.6 * fails + 2`
    (1/2/3 fails -> 18.6/42.6/50.8 s mean). The 7-day baseline in both
    docstrings, "101 episodes, **median 15 s**", was reporting
    `FLUSH_SECS`. The ledger fixed the journal's missing end time and its
    missing aggregate, which is what it was built for; nobody noticed it
    had not given a short hold a DURATION, and the field was named
    `duration_s` and documented "exact".
    **What it did NOT break, and why that is luck rather than design.**
    `qa_stream_stalls` votes on the SPILL, never the duration, so no
    verdict was ever wrong; `STREAM_STALL_REPORT_S` is 600 s, 40 sampling
    periods up, so the named-tail arm is safe too. The damage was
    confined to what the check PRINTS ("longest 19s") and to the repo's
    own reasoning about the fix -- #89/#91 both reasoned from episode
    durations at exactly the end where they are constant.
    Fix: `FlushStalls` takes its `period_s` (injected, never read off the
    module at write time -- a record's resolution is whatever the flusher
    ran at when the episode happened, so binding the constant would
    silently re-scale every archived record the day `FLUSH_SECS` is
    retuned) and writes `period_s` + `hold_lower_s` on every record.
    `hold_lower_s = max(0, (fails - 1) * period_s)`: `fails` attempts are
    spaced one period apart and the file was unwritable at the first and
    the last, so that span is proven and nothing shorter is. **For the
    92% it is 0.0, which is the finding and not a bug in the field.** QA
    gains `_hold_phrase`, prints "Ns span" and then either "hold >= Ns"
    or "hold <= that and unresolved below the 15s flush period", and
    treats an ABSENT bound as unknown rather than 0.0 -- #91's own
    discipline one ledger over, and here it cannot even be back-derived
    from `fails`, because the period to multiply by is exactly what the
    old records lack. 7 tests, five mutations each reddening only its own
    claim (drop the fields; `fails * period` instead of `fails - 1`; bind
    the module constant; silence on an unresolved hold; absent-as-0.0).
    Suite 1732 -> 1739.
    Rule: **an instrument that learns a quantity by SAMPLING has a
    resolution, and below it the number it reports is the sampling period
    wearing the quantity's name. Publish the period and the bound the
    samples actually prove, never a bare span -- and before trusting the
    victim's number over the holder's, ask how the victim found out.**
    Corollary, the one that made this cost two passes: a field called
    `duration_s` and documented "exact" invites every downstream reader
    to difference it. Name the span a span.

93. **2026-09-27 -- #92's sweep, first candidate, and it was the check
    that watches the collector: "largest gap 5.2 min" is what a writer
    that never missed a beat looks like, and the whole line was the
    timer.**
    #92 shipped a rule and left a sweep: which OTHER number in this repo
    is a sampling period wearing a quantity's name? Every detector with a
    poll interval is a candidate, and the strongest one is not a poll at
    all -- it is a detector that learns of an ABSENCE by the absence of a
    periodic event. `qa._check_continuity` (EXP-1359, the retrospective
    half built after the 2026-08-20 box outage went invisible) reports
    `_largest_gap`: the widest interval between consecutive cycles of a
    5-minute writer over 24h, printed as **"largest gap N min"** and
    compared against `COLLECTION_GAP_BUDGET_S`.
    **A gap is a SPAN between samples, and one full cadence of it is
    always the timer.** Cycles land every `c`; if the last good one is at
    `t0` and the next at `t1 = t0 + G`, the cycles due at
    `t0+c ... t1-c` are the ones that did not land, so the outage began
    before `t0+c` and ended after `t1-c` -- downtime is in
    `[max(0, G - 2c), G]`. **G = c (perfect health) and G = 2c (one
    skipped cycle) therefore prove ZERO downtime**, and the check's own
    calibration note said as much in its own numbers without anyone
    reading it that way: "p50 300.0s (the 5-min timer, exactly) ...
    p99.9 600.0s (one skipped cycle)". The 08-20 outage it was built for
    measured 4h19m and this instrument reported a **264.8 min** span --
    one cadence wide, and the wiki carried the 264.8 as the event's
    length. Measured against the 09-26 nightly backup, all three writers'
    worst 24h gap is **5.2 / 5.3 / 5.6 min**, i.e. one cadence: the old
    line invited the reading "five minutes down" for a day in which
    nothing was down at all.
    **What it did NOT break.** The verdict is on the span against a
    budget cut from spans (the p99.9, the 25.0 min benign worst case, the
    264.8 min event), and a span is the conservative side of the bound --
    it alarms early, never late. So no verdict was ever wrong. As in #92,
    the damage was what the check PRINTS and what the repo then reasoned
    from. The verdict deliberately stays on the span: moving it to the
    bound would loosen a standing alarm by two cadences on no
    measurement.
    Fix: `_check_continuity` takes `cadence_s` -- injected at all three
    call sites from `CYCLE_CADENCE_S`, required and not defaulted, for
    #92's reason turned forward: a line's resolution is whatever the
    writer's cadence actually is, so the FIFTH writer of this archive
    must name its own rather than inherit the first four's silently. The
    line now reads "largest gap N min **span** ... downtime >= M min" or
    "downtime <= that and **unresolved below the 5-min cadence**", and
    names the cadence the budget is read at. A proven-zero bound prints
    as unresolved, never as `0`, so a reader cannot mistake the floor for
    a measurement (#91's discipline, third instrument running). 5 tests
    (healthy cadence claims no downtime; one skipped cycle likewise;
    a real outage publishes `G - 2c`; the verdict stays on the span even
    where the bound alone would pass; the phrase and the bound scale with
    the ARGUMENT, not the module constant). Suite 1739 -> 1744.
    Rule: **#92's, unchanged and now recurrent in a second instrument
    within one pass -- so the rule is right and its reach was
    underestimated. A detector that learns of an absence by the absence
    of a periodic event has the same resolution as a poller: one full
    period of every span it reports is the period itself, and the two
    shortest spans it can ever print prove nothing at all.**

94. **2026-09-27 -- #91 wrote down its own limit, and the thing outside
    it had been holding the archive every 20 seconds for 77 hours. The
    field that was supposed to name that debt then turned out to count
    the wrong population, and only a DAEMON could ever have shown it.**
    #91 shipped `held_attach` and, to its credit, wrote the limit into
    `tests/test_hold_discipline.py` rather than leaving it to be
    rediscovered: *"this rule reaches only publishers.
    `simulator.shadow._read_new` attaches the same daemon-owned file
    every ~20s and holds it across the boot-time seed replay (measured
    2,084,503 rows at the 2026-07-31 promote), and it publishes no block
    at all, so no assertion here can see it."* Written down is not
    closed. The gap stayed open four passes while the deferral note was
    carried forward each time, and the harm was live the whole while:
    `hyxstream.duckdb` is the file `collector.streamd` OWNS, and shadow
    is the highest-frequency reader of it in the repo.
    **Fix: shadow gets somewhere to publish** -- `shadow_stream_holds`
    in the ledger it owns, plus the block on its 300s journal line --
    and `_read_new` takes `held_stream_conn`, the wrapper seam
    `charge_hold` was made public for. Rows CUMULATIVE since process
    start, because a max is the only home for the boot seed: that hold
    happens once and every later poll holds the file for milliseconds,
    so per-interval rows would bury it in one of ~4,300 a day.
    **THE REAL FINDING IS WHAT ADOPTION EXPOSED IN THE INSTRUMENT.**
    `held_unknown_n` was defined as `observed_n - held_n` and documented
    as "holds nobody measured" -- the honest half, the field that stops
    an uninstrumented 45-minute reader publishing a flawless maximum.
    But `connect_retry` records a row for an EXHAUSTED attach too, from
    the `except` on its last attempt, and that attach never opened the
    file: its hold is a MEASURED zero, not an unknown one. So the field
    was really counting "attaches with no hold", a union of two
    populations, and it was correct only because one of them was always
    empty -- every publisher was a batch report, and a batch report
    RAISES out of the run a refusal happens in and never reaches a
    block. Shadow is the first publisher that SURVIVES a refusal
    (`poll_once` swallows `duckdb.Error` and polls again in 20s, for the
    daemon's life), so its block would have accumulated a rising
    `held_unknown_n` that reads as instrumentation debt and is really
    contention -- the same number already reported one field to the
    left as `exhausted_n`.
    **Two smaller ones from the same seam.** `stream_conn` LEAKED the
    attach when the engine tuning raised: `connect_retry` has already
    opened the archive by then, so an escaping exception left a read
    attach with no reference left to close it -- held until the daemon
    exits, instead of the ~0.1s a poll needs. The harm this work exists
    to measure, leaked by the measurement's own setup. And the same
    leak is still present one level down, on `connect_retry`'s RETRY
    path (recorded as next-pass work, not fixed here): a post-connect
    tuning failure is caught by the same `try` that then sleeps and
    connects again, with the first connection open and unreferenced.
    **Deployed INERT, said plainly.** `promote.sh` deferred the shadow
    restart -- bound 14b asks the run for its own `panel_days_needed`
    and it had banked 2 of 10 at 77h up. This page's own status note had
    said the restart was "cheap from here" because the run had crossed
    72h; that is the wrong threshold, and the script's re-costing (twice
    written up, 2026-08-23 and 2026-09-18) already said so. So
    `shadow_stream_holds` is empty until shadow's next NATURAL restart
    and there is no reading yet.
    Rule: **a field whose definition unions two populations is correct
    only while one of them is empty, and the emptiness is usually a
    property of the CALLERS, not of the field. Before reusing an
    instrument in a new kind of caller, ask which of its terms the old
    callers made unreachable -- a batch report that dies on failure made
    "refused" and "unmeasured" the same set, and the first daemon to
    adopt it separates them.** Corollary, cheaper: **a limit written
    into a docstring is documentation, not a deadline.** #91's note was
    exact, correct, and carried for four passes while the thing it
    described ran in production.
    5 new tests (2 on the field's two arms, 3 on shadow's publication
    and the leak), each red-verified by reverting its own target; three
    test connection proxies now delegate what they do not override,
    because the measured seam releases through `conn.close`. Suite
    1744 -> 1751.

95. **2026-09-27 -- the block gained four fields, and the ONE publisher
    whose line is its whole artifact did not. The first `held_s_total`
    ever measured for the widest ladder in this repo was computed and
    dropped at a format string.**
    #91 built `held_attach` and #94 corrected `held_unknown_n`; both
    landed in `attach_wait_block`, and four of the five publishers
    picked the new fields up for nothing, because they SERIALISE the
    dict -- `atlas`, `divergence` and `run_l2` into JSON artifacts,
    `shadow` through `json.dumps` and a ledger row. The fifth,
    `collector.sweep`, writes no artifact at all: its one journal line
    was a hand-written f-string naming seven keys, written before the
    hold half existed and not touched when it arrived.
    So the **2026-09-27 06:10Z sweep** -- the first run of the 150 x
    2.0s burst ladder to measure its own hold on `hyxlab.duckdb`, the
    file the 5-minute collector writes, over 7,549 attaches -- computed
    `held_s_total`, `held_s_max`, `held_n` and `held_unknown_n`, and
    printed *"7549 attaches, 13 contended, worst sleep 2.0s of a 298s
    budget (0.0067 of it), 26.0s slept in total + 95.3s opening, 0
    exhausted"*. The number the 08-02 burst fix claimed to shrink is
    STILL unprinted, one pass after the instrument to print it shipped,
    and that run's copy is not recoverable: nothing else wrote it down.
    The ladder's own note had named this exact reading as the point of
    the work ("`held_s_total` in this run's `attach_wait` block is the
    sweep's total exclusion of the archive"), four lines above the
    `held_open` call that measures it.
    **Fix: one renderer, `hyxlab.store.attach_wait_line`**, used by both
    printing sites (sweep, atlas), with the completeness asserted by
    PERTURBATION rather than by reading the renderer's source -- bump
    each field of a real block by 100 and the rendered line must change.
    A source scan passes against a renderer that reads a field into a
    local and drops the local, which is one edit away from the defect
    itself. A second test walks every f-string in the repo and fails on
    any module that subscripts a block key into one, so the second
    renderer -- the one that misses the NEXT field -- cannot be written.
    Two smaller things fixed in passing: the line now names
    `waited_s_total` "elapsed" rather than letting it read as waiting
    (#78, which had been fixed in the numbers and not in the wording),
    and it prints the retained/dropped sample caveat (#72) when the rows
    were actually trimmed -- at 7,549 attaches they always are.
    Rule: **a field added to a shared structure reaches every publisher
    that SERIALISES it and no publisher that LISTS it, and the one that
    lists it is usually the one with no artifact to fall back on. Count
    the publishers by how they render, not by how many there are -- then
    give the hand-written ones a renderer that fails the suite when it
    falls behind the structure.** Corollary: **the three source-scraping
    tests that covered the sweep's line all stayed green through this,
    because they asserted on f-string literals in the source rather than
    on the rendered string. They were pinning the shape of the code that
    lost the field.** All three now assert against the output.
    3 tests red-verified by reverting their own target (the hold clause,
    the sample clause, `held_unknown_n`), plus the second-renderer scan
    red-verified by re-introducing a hand-written line in the sweep.

96. **2026-09-28 -- the four attaches this rule excused were excused by a
    property of the INSTRUMENT, not of the hold; and paying the debt off
    silently changed what every process-wide block MEANT.**
    `tests/test_hold_discipline.py` carried an enumeration named
    `test_the_unledgered_attaches_in_publishers_stay_named`: four sites
    taking `duck_connect` or a bare `Store(...)`, outside the
    measure-your-hold rule "by construction". The argument was true and
    was about the wrong thing -- a hold is charged to the attach ROW the
    open produced (`_LAST_ATTACH`), those two helpers produced no row, so
    `charge_hold` there would have credited the seconds to whatever
    unrelated attach happened to be last, and a WRONG reading is worse
    than a missing one. Every word of that describes the ledger. None of
    it describes the file locks, which are identical: the site the note
    itself called "the one that matters" is `ShadowRunner.
    _try_load_markets`, a read attach on `data/hyxlab.duckdb` -- the file
    the 5-minute collector writes -- held across a ~101k-row markets
    query every hour, for the daemon's whole life, charged to nobody.
    **Fix: the premise, not the enumeration.** `duck_connect` and `Store`
    record a one-attempt, no-budget row (`budget_frac` stays `None`, not
    0.0 -- a ladder of one has no budget to spend a share of),
    `held_duck`/`held_store` are their hold seams, all four sites take
    them, and the enumeration was DELETED rather than emptied: a list
    that can hold zero entries outlives the debt it was written for
    (#94's own closing note). `collector.sweep --doctor`'s hand-rolled
    5 x 2s loop became `held_open` while it was open.
    **AND THE COST, which is the reusable half.** A process-wide attach
    block used to mean "this process's retry ladders", and for a daemon
    whose only ladder ran against one file it silently meant "that
    file". `simulator.shadow` publishes exactly that reading under
    exactly that name -- `shadow_stream_holds`, what this daemon costs
    the archive a 24/7 writer owns. Ledgering the direct attach widened
    it to three files (shadow's own ledger, several writes per 20s poll;
    the hourly markets read) with the stream's hold diluted into them,
    and nothing about the table, the field names or the tests would have
    said so. The #94 shape one instrument over: a definition correct
    only while one population was empty, kept empty by the CALLERS.
    So the block gained a `db` scope backed by `_ATTACH_TOTALS_BY_DB`,
    untrimmed -- filtering the 256-deep sample rows instead would report
    the tail of a run under the run's name (#72) -- the line prints the
    scope, and shadow's two publishers (journal line, ledger row) both
    go through one `stream_holds_block`, because a scope added to one of
    two hand-written call sites is #95 again.
    Rule: **before deleting a carve-out, ask whether its argument is
    about the measurement or about the thing measured -- "we cannot
    attribute this" is a reason to fix attribution, never a reason to
    call the hold acceptable. And when you do pay it off, ask which
    existing readings were only correct because the debt kept a
    population empty.**
    11 tests; 7 mutations each reddening only its own claim.

97. **2026-09-28 -- the leak was fixed at the site where it was FOUND and
    left live in the helper that site calls, one level down; and the test
    that would have caught it passes in-process against code that
    releases nothing.**
    #94's pass fixed `simulator.shadow.stream_conn`: it attaches through
    `connect_retry` and then lowers `memory_limit`, so an exception from
    the tuning escaped with a read attach on a daemon-owned archive and
    no reference left to close it. The same pass NAMED the identical
    shape inside `connect_retry` itself -- `duckdb.connect` succeeds,
    `private_spill`/`cgroup_memory_limit`/`spill_cap` raise inside the
    same `try`, and the `except duckdb.Error` cannot tell that from a
    refused open, so it SLEEPS and connects again with the first
    connection open and unreferenced -- and deferred it as out of scope,
    for a pass. In fact there were four copies of the sequence
    (`duck_connect`, `connect_retry`, `Store.__init__`, and shadow's
    wrapper), three of them inside `hyxlab/store.py`, the module whose
    whole job is to be the one place this is got right. Sequenced once
    now, in `_open_tuned`, closing on `BaseException` (a cancellation
    between the open and the return leaks the lock just as thoroughly).
    **THE MEASUREMENT LESSON, and it cost two green mutations to find.**
    The first version of the leak test re-attached the file in-process
    and asserted it succeeded. It passed -- and it passed just as well
    with the fix reverted, because DuckDB serves a second same-process
    attach from the database instance it already has open, so an
    in-process probe cannot see a leaked connection at all. #90 already
    wrote this rule ("prove the hold AND the release from outside the
    process, both arms") about `collector.backup`; it had not been read
    across to the helper. The arms now: a subprocess writer probe, a
    vacuity guard proving a held attach IS refused from outside, and --
    for the ladder, where the leak has a DURATION -- a probe fired from
    inside the sleep, which is the only place the seconds actually are.
    The standalone case needs the traceback held (`pytest.raises(...) as
    excinfo`), because CPython's refcount closes the connection the
    instant the temporary traceback is dropped: without that the test is
    green against the leak, and with it the test is the production
    shape, where the caller up the stack holds the exception.
    Rule: **when a fix's finding says "the same shape exists one level
    down", the level down is part of the fix or it is a scheduled
    recurrence -- and a release test that never leaves the process is
    not a release test.**

98. **2026-09-28 -- the fade-window check's denominator was the cycles that
    RAN, so a slot the timer never fired in cancelled out of both terms
    and the largest capture hole in this archive was a clean night.**
    `qa_fade_window_capture` exists because `qa_collect_skips` is
    day-wide and its budget of 3 passes cleanly on a night that loses
    three consecutive 23:00-04:00Z cycles -- the window where the KXLOWT
    candidates live. Its hole count was `max(0, starts - completions)`,
    both counted from the collector's journal over the window. That term
    can only see a cycle that STARTED: if the timer did not fire at all
    -- box down, unit stopped or masked -- the slot is absent from both
    counts and the difference is zero. **MEASURED, not hypothetical.**
    One read-only query over `snapshots` for 08-19..08-21 returns
    exactly one gap: **21:30Z -> 01:55Z, 265.0 minutes**, i.e.
    23:00-01:55Z of the 08-20 fade window, **35 of its 60 slots**. The 25
    cycles that did run all completed, so the check printed `0 lost
    cycle(s)` for it. That same outage is #93's worked example, where the
    continuity check printed its true 4h19m as a 264.8-minute *span*
    against a 5-min cadence -- two instruments watching one event, and
    neither said what it was. The smaller half, carried three passes as
    the known defect, is the EDGE: a cycle straddling 23:00Z contributed
    a completion with no start and `max(0, ...)` clamped one REAL hole to
    zero, against a budget of one hole. Fixed by taking the expected
    count from an INJECTED cadence (60 slots), separating `missed` (never
    fired) from `holes` (ran, lost its data) because one number cannot be
    read as either, PAIRING activations to payload lines over a journal
    read one cadence wide of each edge, and reporting a window journald
    has rotated away as unresolved rather than as 60 losses. Note what
    was holding the edge arm up meanwhile: `collector.collect.LOCK_WAIT_S
    = 240.0` keeps a cycle under the 291s it would take to straddle --
    this check's correctness resting on a constant in another module,
    written down nowhere.
    Rule: **a detector whose EXPECTED population is inferred from the
    events that happened cannot see the events that did not happen. Take
    the denominator from the cadence, which is what was OWED, and say
    separately how many were owed, how many started, and how many
    finished -- a single difference of two observed counts is blind in
    exactly the direction the detector exists to look.**

99. **2026-09-28 -- `journalctl -o short-iso` prints `-- No entries --`
    on STDOUT, so a truthiness test on its output read an empty journal
    as content, and one QA attribution had been a constant for as long
    as anyone had looked.**
    Found while measuring #98. `read_fade_windows` set
    `sweep_in_window = bool(sweep_text.strip())` to attribute a capture
    hole to a poly sweep that overran into the window. The sentinel makes
    that True always: seven consecutive QA runs, 09-21..09-27, each
    printed `WATCH ... hyxlab-poly-sweep.service was still running inside
    7 window(s)` naming all seven dates, while `journalctl -o cat` over
    those same spans returns **zero lines**. **7 of 7 every single day is
    the signature of a constant, not of a sweep** -- and nobody had read
    the line, which is #91's lesson in a different costume. On a clean
    night it cost only noise; on the next real hole it would have
    appended `while the poly sweep was still running` to a hole the sweep
    had nothing to do with, and a false ATTRIBUTION is worse than a
    missing one. Note which way this one points: the check's own docstring
    is about absence never rendering as a clean pass (EXP-943/947/951/954)
    and here an ABSENCE rendered as PRESENCE, the same mistake mirrored.
    The existing test for that flag fed the fake a bare `"[poly]
    900/16371 | ..."` -- no timestamp, nothing journalctl ever emits --
    so it was green by mimicking exactly what the defect accepted. Fixed
    with one predicate, `_journal_records` (a line is a record only if it
    starts with a journal timestamp), used for every yes/no question
    asked of that output -- including the new retention probe added in
    #98, which the same sentinel would have made vacuous. Callers that
    COUNT markers were immune and were left alone.
    Rule: **a CLI's human output is not data. Before testing a
    subprocess's stdout for truthiness, ask what it prints when it found
    nothing -- and make the fixture that stands in for it emit what the
    real tool emits, or the test is pinned to the defect's own tolerance.**

100. **2026-09-28 -- the capture-gap budget filtered the daemon's own
    DEATH out of its population, so a 17-hour streamd outage was a clean
    day.** `qa._capture_gap_minutes` is the only reader of how MUCH the
    `stream_gaps` rows excuse: everywhere else in this repo a gap row is
    an excuse (it suppresses a seq hole, skips a market, bounds a replay
    window), so degrading capture made every downstream check quieter
    rather than louder, and this check exists to put a budget on the
    excuse channel. It read `venue='kalshi' AND channel IN
    ('books','trades')` -- and every one of those rows (`reconnect`,
    `seq_reset`, `dead_air`) is written by a LIVING daemon about one of
    its own connections. The row that says the daemon was DEAD is
    `StreamStore.mark_startup_gap`'s `daemon_start`, written at the next
    boot under `venue='*', channel='*'`, and the channel predicate
    dropped it. Replayed read-only over all 83 daily 10:00Z slots in the
    stream retention: **2026-07-21 reported `books 9.5 / trades 16.1
    min budgeted` and PASSED** across the 10:24Z 07-20 -> 03:23Z 07-21
    outage, 1,019.7 minutes of nothing, truly 1,029.6 / 1,036.2 -- 34x
    the budget. 2026-07-09 reported trades `0.0` against a true 409.5.
    **What hid it is the same fact that makes it the class exactly**: the
    outages the check DID catch -- 08-21 at 263.0, 09-22 at 37.9 -- were
    a daemon killed and restarted in a loop by a host OOM storm, which
    emits channel-scoped rows on the way down. So the detector saw
    precisely the deaths noisy enough to log themselves and missed the
    ones that died cleanly, which is #98's shape in a new domain: the
    evidence population was the events the dying process managed to
    emit. The rows were already known to mean all-channels -- the seq
    check twenty lines above excuses on `OR venue = '*'` and has since
    it was written; only this reader disagreed, in the same function,
    against the same table. Error type: wrong-assumption (population
    scoping), and a same-file inconsistency nothing compared.
    Fix: coverage-wide rows are in the read and fan out to every channel
    in `_GAP_CHANNELS`; `downtime` is reported as a third term beside
    budgeted and maintenance, because a degraded connection and a dead
    daemon are different repairs. Recalibrated rather than assumed: on
    the corrected population 5 of 83 windows fail and all five are
    incidents, the worst benign mature window is still 6.4 min (08-28,
    unchanged -- a healthy restart is seconds), so `CAPTURE_GAP_BUDGET_MIN
    = 30` is kept for the third time. 5 tests, each red-verified against
    its own mutant -- and the renderer test's FIRST mutant was a no-op
    (ruff had joined the f-strings, so the sed matched nothing and the
    test passed green against an unchanged file): a perturbation test is
    only evidence once you have watched the perturbation land.
    Suite 1779 -> **1784**.
    Rule: **when a check's subject is how much of something was LOST,
    enumerate the kinds of row that can record a loss before filtering,
    and ask which kind the failure itself prevents from being written.
    A predicate that selects on who wrote the row selects on who was
    alive to write it.** Corollary: when two readers of one table
    disagree about its scoping in the same file, one of them is wrong --
    that disagreement is a finding, not a style difference.

101. **2026-09-28 -- `held_s_max` and `held_s_total` were a max and a sum
    over DIFFERENT locks, so the report that starved streamd published
    the stream archive's hold under its own name.** A hold is an
    exclusion of ONE file, so a max and a sum over holds are quantities
    only while every hold is on the same file -- and nothing said so.
    The `db` scope that narrows a block shipped the pass before (#96)
    and reached exactly one of five publishers: `simulator.shadow`,
    whose artifact is named after a file. The other four called
    `attach_wait_block()` with no scope, which is not "no claim about a
    file" but a claim about all of them at once. **Measured, from the
    production artifact `reports/shadow_divergence/20260912T023431.json`:
    `held_s_max: 7.213, held_s_total: 7.398` over three attaches --
    `hyxshadow.duckdb` 0.083s, `hyxstream.duckdb` 7.213s,
    `hyxlab.duckdb` 0.102s.** The headline max IS the stream archive's
    hold wearing the report's top-level name, and the total adds seconds
    spent excluding three different writers, two of them 24/7 daemons.
    The module publishing it is `simulator.divergence` -- the module
    mistakes #91 is ABOUT, whose 45m45s hold on `hyxstream.duckdb` cost
    streamd 387,856 rows -- so the instrument built in answer to that
    incident reported that incident's own file unioned with two others.
    `simulator.run_l2` is the worse arm and said so in its own comment
    ("a metadata read, nested INSIDE the stream hold above ... both
    files"): the inner seconds are inside the outer ones, so its
    `held_s_total` double-counts and is longer than the wall clock it
    describes -- not a union but a number that is not a duration.
    **What hid it is that the top-level block is what an operator reads
    and the attribution lived only in the per-attach rows** -- which
    `collector.sweep` drops (`rows=False`, 7,294 of 7,550 trimmed), so
    there the unioned scalars are the ONLY numbers. Error type:
    wrong-assumption (aggregation over a non-additive population); the
    #94 shape again, a definition correct only while one population --
    publishers touching more than one file -- was assumed empty.
    Fix: the scalars are published when the quantity EXISTS (holds on a
    single file) and `None` when the holds span several, never a number
    summing different locks -- the same refusal `budget_frac` makes for
    a ladder with no budget, since 0.0 or a sum reads as "measured, and
    it was fine". `held_by_db` always carries the per-file reading, so
    all four publishers are fixed WITHOUT a call-site change and a new
    publisher cannot acquire the bug. The line names the file even with
    one (the sweep's line is its whole artifact, and "held 7550 for
    2959.0s" does not say what was excluded). 10 new tests plus a
    reworked perturbation that DESCENDS into the per-file mapping;
    red-verified against a mutant restoring the union, watched landing
    in the diff first (#100's lesson). The test that pinned the defect
    was `test_an_l2_replay_publishes_the_hold_it_took_on_both_files`:
    its name says two files and it asserted a single max.
    Suite 1784 -> **1794**.
    Rule: **before publishing a max or a sum, name the thing all its
    terms are about. A hold, a lock wait, a queue depth are per-RESOURCE;
    aggregating them across resources yields a number with a plausible
    unit and no referent.** Corollary: a scope parameter added for one
    publisher is not a fix until every publisher that could need it
    either passes it or cannot be hurt by omitting it -- default to the
    safe shape rather than to the shape that reads cleanly.

102. **2026-09-29 -- the daily QA run held the stream daemon's archive
    for 13m39s and had nowhere to say so.** Ladder item (6). The hold rule
    (#91) reaches PUBLISHERS, and `collector.qa` published no block, so the
    one reader that attaches all three live DuckDB files every day was
    outside it -- the same limit that hid `simulator.shadow._read_new` for 77
    hours (#94), one module later. Each section attached read-only and kept
    the connection for the whole section, and DuckDB's lock is taken by the
    OPEN: `hyxstream.duckdb` is `collector.streamd`'s file and
    `hyxlab.duckdb` is the 5-minute collector's, where a hold is a DROPPED
    capture cycle rather than a late report. The seconds were bounded only by
    the section's own length and nothing published them; they had been
    LEDGERED since `duck_connect` gained a row (#96) and counted as
    `held_unknown_n`, the field nothing reads.
    **Measured on the first instrumented run (dev tree, 2026-09-29 02:29Z):
    `held 3 across 3 files -- hyxlab.duckdb 1 for 1.1s (worst 1.1s);
    hyxshadow.duckdb 1 for 0.0s; hyxstream.duckdb 1 for 819.0s (worst
    819.0s), 0 unmeasured`.** 13m39s on a 24/7 writer's file, from a unit on
    a daily timer -- the second-longest hold in this record after #91's
    45m45s, and the only one that repeats on a schedule. The victim's side
    agrees independently: `data/stream_stalls.jsonl` opened an episode
    naming this process (`hyxlab-autoloop.service pid 3429971`), 12 failed
    flushes, `peak_pending` 158,408 rows buffered, `spilled` 0. Error type:
    missing instrument at a reader nobody classified as a report.
    Fix: `collector.qa._held_ro` -- `_connect_ro` plus `charge_hold` -- with
    all three sections through it, the checks moved into `_stream_checks` /
    `_archive_checks` so the `with` IS the hold's scope, `_record_ok` moved
    back outside the release (a sidecar write needs no lock), and ONE line
    from `main`'s `finally` so a section that raised still publishes what it
    held. `tests/test_hold_discipline.py` gains QA as a publisher plus the
    `_connect_ro`-only-from-`_held_ro` companion test, which is the same
    pairing `simulator.shadow.stream_conn` has. 7 new tests, red-verified
    against a mutant restoring the hand-written attach/close, watched
    landing before its colour was read (#100).
    Collateral, and the reusable half: `tests/test_qa_early_returns.py` read
    the new `return _archive_checks(...)` as a SILENT exit -- the emitter is
    inside the call, and `EMITTERS` was a literal. A section that must hold
    a file across its checks has to put them in a helper, so that shape will
    recur; the set is now DERIVED transitively by the same every-path rule
    (`_delegating_emitters`), with non-vacuity at both ends. Declaring the
    exit instead would have been a lie about forty printed lines.
    Suite 1794 -> **1804**.
    Rule: **a reader's hold is as long as the SECTION, not the query, and
    the rule that makes holds legible must reach every reader of a shared
    file -- not just the ones whose output happens to be called a report.**
    Corollary, open: the two arms DISAGREE in the direction #92 says is
    impossible. The victim samples every `FLUSH_SECS = 15` and so should
    over-report a hold, but its episode began 02:34:45 against a hold that
    started ~02:29:40 -- five minutes of successful flushes inside a hold the
    holder measured as continuous. One of the two readings is wrong about
    when the lock was taken, and that is the next experiment, not a footnote.

103. **2026-09-29 -- a flush that never opened the archive reported the
    archive as writable, so the victim's stall ledger closed an episode
    mid-hold.** #102's open corollary, answered. The two arms disagreed in
    the direction #92 said was impossible: `collector.qa` measured an 819.0s
    hold on `hyxstream.duckdb` and `data/stream_stalls.jsonl` recorded a
    592.5s episode that began about five minutes into it, where #92 had
    written down that the victim's span is the hold ROUNDED UP.
    MEASURED FIRST, both arms, from a second process (EXP-1390): a read-only
    attach refuses a read-write opener **21ms after the OPEN with no query
    ever issued**, and admits it **59ms after the CLOSE**, with the writer
    succeeding immediately before and immediately after as the vacuity
    guard. The premise under #91, #96 and #102 is sound and the HOLDER is
    right; the victim under-reports. (The probe had to be a subprocess:
    DuckDB serves a second same-process attach from the instance it already
    has open, #97.)
    THE MECHANISM, and it is a defect: `StreamStore.flush()` returns
    without attaching when the buffer is empty -- there is nothing to write
    far more often than one would guess -- and `streamd.flusher` called
    `stalls.ok()` on that return. A tick that never touched the file was
    read as a successful write, so it CLOSED an open episode, and refused to
    open one, while somebody else still held the lock. The instrument's
    "success" was a claim about the buffer, not about the resource.
    AND THE PUBLISHED RESOLUTION WAS A CONSTANT THE DAEMON DOES NOT OBEY.
    `hold_lower_s` was `(fails - 1) * period_s` with `period_s = FLUSH_SECS
    = 15.0`, but the loop sleeps 15s and THEN attempts, so a real spacing is
    that plus the attempt's own cost plus event-loop lag: measured over the
    21 failures of the 02:34:45Z episode, **15.2s to 93.0s apart, mean
    24.2s**, with one 93s hole between two consecutive failures inside one
    continuous stall. The derived bound read 300.0s against a measured
    483.1s -- safe, being a lower bound, and wrong by 183s of a 13-minute
    exclusion.
    Error type: an instrument inferred a resource's state from an operation
    that never reached the resource.
    Fix: `StreamStore.flush_outcome() -> FlushOutcome(rows, touched)`;
    `flush()` keeps returning the count for every other caller. `touched`
    means THE FILE WAS OPENED, and `rows == 0` cannot stand in for it -- a
    drain of an empty sidecar opens the file and writes nothing. The flusher
    closes an episode only on `touched`. `hold_lower_s` is now the MEASURED
    span from the first failed attempt to the last (two timestamps the
    ledger already holds, no constant), and `sample_gap_max_s` publishes the
    widest spacing the episode actually saw -- the resolution a reader may
    difference against. `period_s` stays, renamed in prose to NOMINAL, and
    `collector.qa._hold_phrase` prefers the measured gap, saying "nominal"
    only for the ~300 pre-2026-09-29 records that carry no measured one.
    8 new tests, each red-verified against a mutant watched landing in the
    diff before its colour was read (#100), including the probe against a
    never-attach mutant and against a same-process re-attach that must stay
    GREEN. Suite 1804 -> **1812**.
    Rule: **an instrument learns about a resource only from operations that
    REACH it. Before reading "the operation succeeded" as "the resource was
    healthy", enumerate the paths that return success without touching the
    resource -- they are usually the cheap early-out nobody thinks of as a
    code path. And a sampling period that is published as the instrument's
    resolution must be MEASURED, not read off the constant the loop sleeps:
    the loop sleeps it and then does work, so the observed period is always
    longer and sometimes 6x longer.**
    Corollary, and it corrects #92 rather than extending it: an episode's
    span is **not** an upper bound on the hold either. An episode begins at
    the first flush that HAD ROWS, however long after the lock was taken
    that is, and no field in the ledger bounds that gap. Only the holder
    measures a hold; the victim measures the part of it that cost something.

104. **2026-09-29 -- the number that went into the execution queue was
    bought by the ad-hoc run that measured it, and the rule it motivated
    was applied to one of the two places it belonged.** Two halves of one
    pass, and the second is the one with a fix in it.
    THE MEASUREMENT. #102 published "the daily QA run held
    `hyxstream.duckdb` 819.0s" and the queue carried it forward as
    "13m39s daily". It was the AD-HOC run's number -- the one whose own
    write-up records that it made a 1,804-test suite take 15.5 minutes --
    and the first TIMER measurement of the same, scoped, instrumented code
    is **47.1s** in a unit whose entire run was 49s wall. ~17x, load-bound,
    not query-bound. #102's closing sentence ("before running any standing
    report ad hoc against the live archives, know that you are buying that
    exclusion NOW rather than at its timer") is the complete explanation of
    #102's own headline figure, and nobody applied it to the figure.
    **A number produced by a run you provoked describes that run. Before
    it becomes a property of the system -- and especially before it becomes
    a work item -- wait for the scheduled one, and say which kind of run
    each published number came from.** An optimisation item was open for a
    day against a cost that does not exist; the cure was reading a journal
    line, not writing code.
    THE FIX. EXP-1390's rule is that only a flush which OPENED the file may
    end a stall episode. `streamd.flusher` was taught it in the same commit
    that discovered it; `Daemon._drain_locked` was not, and kept calling the
    count-only `flush()` and reporting `stalls.ok(now)` unconditionally --
    the worse of the two sites, because the drain runs while the daemon is
    dying, so its record is the LAST thing the ledger ever says about that
    episode and a `closed` written there is what every later reader
    differences forever. Latent, and only by an invariant nothing enforced:
    an episode opens only from a flush that RAISED, which cannot happen past
    the early return, so there were rows or a sidecar and the drain's own
    flush opens the file. That invariant is now an assertion at the real
    store, because `drain_rows_estimate` reads an unstattable sidecar as
    zero by design -- the arithmetic keeping the line unreachable is one
    suppressed `OSError` wide. **#97 again, and it is cheaper every time it
    is obeyed: when a rule is discovered at one call site, enumerate the
    other callers of the same primitive IN THAT PASS.** Three `_Store` test
    doubles modelled `flush()` as always-succeeds-always-touches and were
    green against the defect by construction: a fake that cannot express the
    early return cannot fail on it, so **a fix to a return type is not
    shipped until every double models the new return's cheap path.**
    THE ONE GOOD READING. The same 10:00Z QA run is the named holder of a
    stall episode, giving the first two-sided check in this archive:
    `hold_lower_s` 30.0 <= the holder's own 47.1 <= the span 48.9. The
    #92/#103 instruments agree with a holder that was independently
    measuring itself, in both directions.

105. **2026-10-05 -- the spool covered the lock this repo's writers take,
    not the lock that actually refused the cycle.** `collector.collect`
    skips and spools a fetched cycle when the `data/writer.lock` flock is
    held (exit 75, rows recovered next firing). But the flock excludes only
    this repo's WRITERS; a read-only DuckDB attach that never takes it (an
    ad-hoc session's probe -- here two `run-p<pid>` scopes, one 10m21s at
    4.3G) let the collector win the flock, exhaust `open_retry`'s 5-attempt
    ladder against DuckDB's own lock, and exit 1 holding the cycle in
    memory. Measured: 4 cycles dropped 2026-10-05 13:29-13:52Z, the only
    such failures in 30 days of journal; QA's skip check read "0 exit-75
    cycles" throughout, because a refusal at this layer was never a skip.
    Fixed in 4da862e: an exhausted attach takes the same `_skip_cycle`
    path (record, spool, exit 75), and re-raises after spooling when
    `store.lock_holder` names no LIVE holder -- a lock left behind is an
    incident, not contention. **A recovery path is keyed to the mechanism
    that failed, so ask which OTHER mechanism can refuse the same
    operation.** `collector.breadth` has the identical shape
    (`writer_burst` raising -> "cycle failed", exit 1) but no spool to
    route to, so its loss is unchanged; named, not fixed.

106. **2026-10-05 -- a boot catch-up spent the day's sweep on DNS, a second
    reboot erased the failure, and the digest called it CLEARED.** Both
    daily sweeps are `Persistent=true`; at the 09:01Z boot their catch-up
    fired before the resolver was up and died on `NameResolutionError` at
    the first request (neither retries -- `signals` and `tradepass`,
    started in the same second, survived only because they do). The timer
    stamp recorded the slot as TAKEN. An unclean crash-reboot at 09:17Z
    (`journalctl --list-boots`: three boots, the middle one 16 min long --
    the previous pass read `last -x` as one outage and missed it) then
    reset the user manager, which answers `Result=success` with EMPTY
    `ExecMain*` timestamps for a unit that has not run this boot. So the
    digest printed both sweeps OK and the failure section CLEARED for 11h,
    and the previous pass's status line called the sweep "RUNNING, 8.1h
    in" -- on a day it never ran. Cost: Kalshi resumes from its watermark
    (a day late, nothing lost); poly's 10-05 open-market snapshot is gone.
    Fixed in 7f62bf1: `collector.netwait` (bounded resolver gate,
    ExecStartPre on both sweeps, hosts pinned to the clients' base URLs by
    test) and `health.outlived_by_failure` -- a journal failure newer than
    every run the manager remembers (start, exit, last trigger) reads
    FAILED. **The manager's memory ends at its own restart and the
    journal's does not; a digest that reads only the manager reports
    "nothing happened" for exactly the window in which the box was least
    healthy.** This is #2 of the digest's own docstring (a default is
    not a measurement) reached across a boot.

107. **2026-10-06 -- tradepass's instance lock was released before its
    first fetch, and the discipline test that verifies it was green.**
    `collector.trades_backfill.main` took `instance_lock_or_reason(
    "trades_backfill")` into `lock`, then opened `data/writer.lock` for the
    schema burst as `with open(LOCK_FILE, "a") as lock:`. Rebinding the
    name dropped the instance lock's file object's last reference; CPython
    closed it and the flock went with it, milliseconds into a run whose
    worklist is unbounded (08-03: 15h06m). Probed from a subprocess
    mid-fetch: `ACQUIRED` x3 before the fix, `REFUSED` x3 after.
    `test_instance_lock_discipline` checked that a SELF job TAKES a lock
    and EXITS 75 when refused -- both true -- and nothing about whether it
    KEEPS it. Found by reading the module while costing today's
    2,739 sweep tape 429s (the 10-05 catch-up; normal is ~45/day), which
    tomorrow's tradepass will retry at ~2s/market under its 210-min
    deadline. Fixed in 74281fb (`wlock`), plus a SELF-wide AST check that
    no name bound by the lock helper is rebound in `main`; both red with
    the fix reverted. **A lock is a handle with a lifetime, and in Python
    the lifetime is the NAME's: a check that the acquire happened and the
    refusal exits says nothing about the hold.** Same family as #90
    (any `close()` drops a POSIX lock) one level up -- here the close was
    the garbage collector's.

108. **2026-10-06 -- QA's clock-offset ceiling sat ABOVE the offset at
    which kalshi stops authenticating, and a test pinned the near-miss as
    healthy.** The 08-23 split gave `box clock offset within tolerance` a
    60s ceiling, justified only by the SIM's cost of a fast clock (near-
    close discard, ~300s before it matters). It never asked what else the
    box clock signs. Kalshi WS auth is a signed timestamp, and an open
    connection never re-authenticates, so the cost appears only at the
    next RECONNECT. Measured: the offset was +29.9s through 10-04, with
    every reconnect authenticating. After the 10-05 reboot it was +41.3s
    (the step timesyncd applied), and both kalshi channels drew HTTP 401
    on every attempt from 09:01Z to 09:58Z while unsigned polymarket
    flowed. They connected within seconds of the user's
    `sudo timedatectl set-ntp true` at 09:58:13Z. That is 56 min of real
    kalshi loss, read correctly by the 10-06 capture-gap FAIL (121 min
    budgeted, 64.5 of it daemon downtime). Tolerance is bracketed in
    (29.9, 41.3]s, so the stream sat 0.1s or less from losing every
    kalshi reconnect, and `test_large_constant_offset_no_longer_trips_
    latency` asserted that +30s was FINE. Also: timesyncd had NEVER run
    on this box (no entries in the 09-04 -> 10-04 boot). The "NTP"
    user-gated item was closed by the user and recorded by nobody. Fixed
    in 5b02e97: ceiling 10s as a named constant, the +29.9s test
    inverted, and a test that the ceiling plus the measured 11.4s boot
    step stays under 29.9. Red-verified with the 60s mutant diffed in.
    (Restoring it read red once more: the restored file had the same
    size and the same mtime second, so the stale .pyc was reused. Delete
    the bytecode before reading a post-revert colour.) **A tolerance
    derived from ONE consumer's cost of a quantity is not a tolerance for
    the quantity. Enumerate everything that consumes it, here everything
    the clock SIGNS, and take the tightest.**

109. **2026-10-07 -- the maker bracket held the daemon-owned stream
    archive across its whole scoring loop and was never named as debt.**
    `simulator.queuescore.main` took a bare `connect_retry` on
    `hyxstream.duckdb` and scored every market through it, publishing no
    attach block. `tests/test_hold_discipline.py` binds "measure your
    holds" to modules that PUBLISH a block, and its docstring enumerates
    the unpaid non-publishers (`simui`/`backup`/`bookreplay`/
    `streamstore`). queuescore was in neither list, a standing report
    with 49 archived runs. First measured readings, 2026-10-07: **32.1s**
    (weather width-24, 1 contended attach, 4.0s slept) and **17.0s**
    (econ width-24), each a stretch of streamd flushes refused. Fixed in
    0491368 (`held_attach`, block built after the release, publisher set
    +1). The end-to-end test was red with the plain `connect_retry`
    mutant diffed in. **#102's rule reaches every CALLER of a shared
    resource. A debt list written from memory is a sample. Derive the
    list by grepping attaches of the file, not by recalling reports.**

110. **2026-10-07 -- "shares any series" spliced a weather reading onto
    an econ trajectory.** `independence_vs_prior` and
    `direction_stability` both promised in their docstrings to keep the
    weather and econ sequences apart. Both did it by calling two reports
    comparable when their compositions intersected. That held only while
    no run mixed families. The 10-07 default width-24 run's top-24 held
    `KXHIGHNY 891, KXHIGHMIA 375, KXCPIYOY 342`. Its stability block took
    the 09-16 ECON bracket as its prior reading and printed `significant
    -2` and `underlyings +8`, both movement manufactured out of a
    `--series` flag. The econ run 46s later named the weather run as its
    `prior_report`. Fixed in 0491368: `series_family` is the plurality
    family, which one strike cannot move and which every archived report
    can be classified by. The `*_vs_all` novelty union deliberately stays
    overlap-based, since an order scored by either family is not new
    evidence. Both regression tests were red against the old source. **A
    comparability rule written as set intersection is a rule about the
    population's CURRENT composition. Ask what it does to the first
    report that straddles two populations.**

111. **2026-10-07 -- #107's fix turned two tests into a timer-state
    probe.** `tests/test_tradepass_deadline.py` runs
    `trades_backfill.main` with the DB and writer lock redirected to
    `tmp_path`, but the instance lock lives under the RELATIVE `data/`.
    Before #107, production released that lock milliseconds into its run,
    so the test almost never met it. After 74281fb production holds it
    for the whole pass (up to 210 min), and the suite failed `SystemExit
    75` x2 whenever `hyxlab-tradepass` was mid-run. Red 3/3 at 08:30Z
    with HEAD stashed, so it was not today's change. Fixed in 83b0400 with
    `monkeypatch.chdir(tmp_path)`, the isolation
    `test_tradepass_instance_lock.py` already used. Green with production
    holding the lock. **Fixing a resource LEAK lengthens the hold, so ask
    which tests were only passing because of the leak.**

112. **2026-10-07 -- one 1 Hz market became a 1h53m stream outage,
    through two costs that scaled with something no one bounded.** Chain,
    measured end to end:
    (a) From streamd's 10-06 20:20Z restart, one Polymarket token pair
    (`33339…`/`10405…`) pushed a full ~80-level book snapshot every ~1s:
    35,453 frames in 10h, against <=112 for every other market. Poly snap
    rows went from ~8k/h to ~580k/h. (b) QA's poly delta-replay check
    joined `book_events` to intervals on `market_id` with a RANGE filter,
    and compared levels in a FULL OUTER JOIN with a non-equi
    `abs(price diff) < 1e-9` residual. Both are quadratic per market. The
    check had run ~30s on every day to 10-06 (1.7k-4.8k intervals); on
    10-07 it saw 99,658 intervals and took 62 min, 22h CPU and 12G,
    holding `hyxstream.duckdb` for 3750.4s (#102's instrument recorded it
    exactly). (c) streamd buffered to SPILL_CAP and spilled 1.69M rows
    to the sidecar. On release, the first good flush parsed the WHOLE
    sidecar, concatenated it with the 400k buffer and built one
    `executemany` list, at ~750 B/row resident (measured: 279 MB at 200k,
    730 MB at 800k). That came to ~1.6 GB under a 2G cap, so it was
    OOM-killed at 11:12:08Z, losing the buffer. (d) The sidecar survives
    a restart BY DESIGN, so every boot re-ran the same drain. That was
    189 kills ~29s apart until 13:05Z, capturing nothing on any channel.
    Fixes, both measured: the sidecar drains in committed chunks of
    `DRAIN_CHUNK_ROWS = 100_000` with a byte-offset checkpoint
    (`<sidecar>.done`, removed BEFORE the sidecar; a fresh sidecar removes
    an orphan). Peak at 1.7M sidecar rows is now 378 MB (was ~1.4 GB
    extrapolated), and a killed drain resumes instead of restarting. The
    replay check maps deltas to intervals by ASOF JOIN and compares levels
    on `round(price, 6)` equality. It took 10.4s on the live 26h window
    (110,028 intervals, 8.79M levels), held against the 3750s; on a 1-hour
    1 Hz fixture it runs in 0.04s vs 7.99s for the old form. The old SQL
    is kept verbatim as an oracle (`tests/test_poly_replay_asof.py`, 40
    randomized seeds plus a vacuity guard). One discovery while fixing:
    the rounded key added BESIDE the residual still took 24.5s, because
    the residual itself is the slow path. **A recovery path whose cost
    grows with the outage it recovers from converts a long outage into a
    permanent one, and a restart that re-reads the same durable input is
    a loop, not a recovery. Bound every replay of durable state by a
    constant, and checkpoint it so a kill makes progress. Second rule:
    a daily check's runtime is a property of the DATA's shape, not of the
    code; a per-market rate changing 300x is an input, not an anomaly.**
    Also stale now: `BUFFER_ROWS_PER_S = 250` (this wedge filled at ~560
    rows/s), so SPILL_CAP is ~12 min of firehose while the hot market
    stays subscribed, not ~27.

113. **2026-10-08 -- the fallback for a rate-limited fetch slept through
    its own budget, against the same limit.** The sweep's tape fetch has
    no 429 retry by design: "hyxlab-tradepass.timer's daily retro-pass is
    what actually catches it". From the 10-06 06:10Z sweep (the first after
    the 10-05 reboot), trade-tape 429s went from ~5/h to ~1,500/h, about 30%
    of tapes. That is measured in `data/rate_limit_headers.jsonl`, and it
    tracks the sweep's run hours exactly (it is not hylshi's family-books
    timer: 53.8% of the 429s fall inside its windows against 51.3%
    coverage). The external cause is NOT identified. The retro-pass slept
    a flat 30s on every 429 and then SKIPPED the market. So the 10-08 run
    spent ~167 of its 210-min deadline asleep (335 x 30s) and drained
    4,035 of 38,931, and the backlog went 259 -> 25,298 -> 38,931 in three
    days. QA saw it only as "109 stuck" because its clock starts at first
    observation. Probed: the limit is a short per-second bucket. Nine
    back-to-back requests pass, the 10th is refused, and 3s later six at
    2 rps pass. Fix (ba8000b): retry the SAME market after 2s, doubling to
    the old 30s cap, and reset the streak on a success. 429s are counted
    apart from markets that finally fail. **A fallback that shares the
    primary's scarce resource fails WITH the primary, so size its backoff
    from the resource's measured refill, never from a round number. A
    retry policy that skips the item it backed off on turns latency into
    backlog.** Also found: `test_the_downtime_term_reaches_the_rendered_
    detail_line` was red every Thursday ~07-15Z. It asserted a bare 360.0
    while QA rightly excused the maintenance overlap (462d09c).

114. **2026-10-08 -- an "external" rate-limit storm was answered with
    backoff, while 89% of the requests it refused asked questions the
    archive had already answered.** #113 called the 10-06 storm's cause
    unidentified and treated it as weather. The journal says the storm IS
    the sweep: 429s run ~1,500-2,000/h from 06:10Z until the sweep's done
    line, then drop to the ~40/h baseline. Breadth's 16:12Z exit 1 sat
    inside that window, too. The sweep's own load is unchanged (95-105
    markets/min and 60-70k markets/run, before and after), and rejections
    are uniform at ~33/min. So Kalshi's read limit fell below a rate that
    used to fit; nothing on our side moved. Backoff can only spend hours
    on that. Reading the archive (10-07 backup): 943,224 tapes whose
    hourly candles were all zero-volume AND reached the close held zero
    trades. Those candles are fetched one line earlier. The 186 zero-volume
    markets that DID trade printed only in the final partial hour after
    the last candle, so the rule needs the coverage clause. Fix (612de86):
    skip those tapes as `candle_empty`, counted as `tapes_skipped`.
    `candle_row` reads a missing `volume_fp` as 0.0, so the skip demands
    an explicit zero. **When a shared limit tightens, first cut the
    requests whose answer you already hold; backoff is for the rest. And
    a reader that defaults a missing field to zero cannot be the evidence
    for skipping work.**

115. **2026-10-09 -- an idempotency guard read the whole table on every
    call, and the cost was booked as rate limiting and memory pressure.**
    `Store.insert_new` dedups with `NOT EXISTS (SELECT 1 FROM <table> t
    WHERE <key>)`. That is fine for candles/snapshots (0.01-0.20s at
    14-22M rows), but `trades` reached 542.8M rows, 25x the next table.
    Measured on the 10-08 backup: one ~100-row `insert_trades` took 9-10s
    at EVERY memory limit (1GB through default) and peaked at 15.2G RSS
    under DuckDB's default limit. tradepass calls it once per market
    inside the writer flock. On 10-09, 900 of its 5,904 markets had
    trades: ~135 of the 210-minute deadline went to dedup, not HTTP. The
    "uncapped batch units fill whatever buffer they are handed" note (#87)
    and the 429 story (#113/#114) both sat on top of it. Fix (aad523d):
    `insert_new(scope=...)` restricts existing rows to the batch's own
    `market_id`s, with an explicit BETWEEN so zonemaps prune whatever the
    optimizer does with the IN. Only `insert_trades` passes it. That was
    checked over the full table in 16 hash partitions: 0 of 542.8M
    trade_ids sit under two markets, on either venue. Result: 0.06-0.11s
    and 1.69G peak per call. The test asserts on what the profiled INSERT's
    `trades` scan EMITS (10,000 -> <=50), not on SQL text. The mutant
    (scope dropped) was diffed and went red. **Before costing a slow unit
    by its external waits, time its writes at production row counts: a
    guard that is O(batch) in a test is O(table) in the archive, and
    tables do not grow at the same rate.**

116. **2026-10-10 -- a 429 ladder retried the MARKET when the refusal was
    a property of the market's LENGTH, so the retry could never succeed.**
    The 10-08 probe recorded the bucket in `trades_backfill.py`'s own
    comment: 9 back-to-back requests pass, the 10th is refused. But
    `kalshi.get_trades` paged a tape back-to-back, and both its callers'
    retries (tradepass's `ATTEMPTS_429` from ba8000b, the sweep's
    fall-through to tradepass) re-called it from page 0. So every tape of
    10+ pages (>=~9k prints) was refused at the same page on every attempt.
    The pacing was BETWEEN markets, the refusal was BETWEEN pages, and the
    pending queue is oldest-first, so those tapes led every run. Measured on
    the 10-09 22:30 backup: archived tapes of >=9k prints per sweep day were
    88-115 from 09-25 to 10-04, then 2 / 1 / 0 / 2 / 12 from 10-05 to 10-09.
    Those are exactly the most-traded markets. The 10-10 tradepass spent its
    first 100 minutes on 40 consecutive KXBTC15M tapes, each failing 5/5.
    One live probe of KXBTC15M-26OCT040345-45 found 27 pages / 26,879
    prints, refused at page 6 even at 1s pacing, and completed by
    re-requesting the same cursor. Fix (b6971c5): `get_trades` retries a
    429 at the refused page (`TAPE_PAGE_429_WAITS` = 2/4/8s, reset per
    page), so the pages already read are kept. This applies to all three
    callers (sweep, tradepass, reconcile). Only the 429 that exhausts the
    ladder counts as `rate_limit_unretried`. Tests use a fake with the
    measured bucket (27-page tape fetched once each). The mutant (ladder
    defaulted off) was diffed and went red. **Before retrying a refusal,
    ask whether the unit you retry is the unit that was refused: a whole-
    unit retry of a deterministic mid-unit failure replays the failure.**
    Retention (~64 days) has not yet passed the lost cohort, so it drains
    from the pending queue rather than being gone.
    **Corollary, measured within the hour:** the first fix made the tape
    succeed by paging until refused, and that took the bucket from the
    5-minute collector on the same host. Collect's fetch went from 25-50s
    to 80-170s of its 300s cadence (still 569/569 snaps, 0 errors). It had
    been fine only because the broken tradepass spent ~60% of its wall
    clock asleep. The pacing was per MARKET; it now reaches every page
    (`page_pause_s`: tradepass 1/rps, sweep `CANDLES_PAUSE_S`, edba964).
    **A fix that turns a failing consumer of a shared rate limit into a
    succeeding one raises its draw: re-read the neighbours' latency after
    shipping it, not just the fixed unit's success.**
    **Second corollary, same day, other shared resource:** succeeding on
    deep tapes also lengthened tradepass's WRITE bursts. `_flush` was bounded
    at 50 markets, which is a short burst for a median tape and >=2M rows
    for a head of ~27k-print KXBTC15M tapes. `insert_trades` lands ~10k
    rows/s, linear (measured on an archive reflink: 27k 2.9s, 270k 26.2s).
    The 09:08Z burst held the writer flock >=211s and collect skipped
    (exit 75, spooled, 0 rows lost). Fix (afbadc4): `FLUSH_ROWS` = 100k
    beside `FLUSH_MARKETS`. The mutant (row condition dropped) was diffed
    and went red. **Bound a lock-held burst in the unit its cost scales
    with (rows), never in a proxy count (markets) whose size the fix just
    changed.**

117. **2026-10-12 -- a backup published its WAL only when it had one, so
    a later clean snapshot kept an OLDER run's WAL.** `collector.backup`
    names outputs by weekday (`hyxlab.Mon.duckdb`) and overwrites them
    weekly. It wrote `<out>.wal` only when the source had a WAL and never
    removed one otherwise, so after a single unclean shutdown that WAL
    would sit beside every later Monday snapshot. DuckDB 1.5.2 replays a
    foreign WAL SILENTLY. Measured: a 5-row snapshot opened beside an
    older file's WAL read 1,005 rows and a table it never had. The bug was
    latent: no backup holds a WAL today, because every writer checkpoints
    on close. It was also the opposite of what the 10-11 08:40Z note had
    suspected (that comment was right; the live 406-byte WAL it saw
    belonged to the sweep's open session). Fix (d7475b8): unlink the old
    WAL before the file lands, publish the new one after it, and clear a
    killed run's `.tmp.wal`. Both mutants were diffed and went red.
    **When an artifact is a SET of files under a reused name, publishing
    it means making the whole set current. A member you only write when
    it exists is a member you never delete.**
118. **2026-10-12 -- a failure flag that clears only on the line the
    failure is supposed to precede leaks when that line never comes.**
    `qa.read_batch_runs` set `failed` on systemd's failure line and
    cleared it on the next `Consumed ... over ...` line, assuming every
    run writes one. The 10-05 09:01Z sweep exited 1 at boot before its
    cgroup did any work, so it wrote NO `Consumed` line. The flag rode
    on to the 10-06 run, a CLEAN 18.94h finish (its own done line says
    `'aborted': False`), and QA called it an abort for five runs (10-07
    to 10-11). On 10-12 the 10-05 line left the 7-day read, the flag
    stopped leaking, and the same run flipped to a stale-budget FAIL.
    Neither reading was right: it was a catch-up of the missed day
    (105,712 markets against 54,826 on 10-04). Fix: close a pending
    failure at each run boundary (`Starting`, `-- Boot`, end of read)
    as a zero-length abort, and read `BATCH_RUN_CONTEXT_DAYS = 2` behind
    the lookback, so the abort that certifies a catch-up is still in view
    (#98's wider-read rule; #56's record is the fallback). The context
    runs are witnesses only, never counted. All 7 new tests went red on
    the reverted file. Replayed on the real journal: 10-13 fails ONCE as
    a catch-up, then WATCH. Residue: the 10-07 13.64h run keeps the
    catch-up key it was given against the misread "abort", left on the
    record rather than revoked. **A state machine fed by a log needs a
    reset at the boundary of the thing it describes, not at the event
    it expects next. An expected event that can be missing makes it an
    assumption, and here the assumption broke on a reboot.**

119. **2026-10-14 -- a "safe decline" that chooses a bounded loss over a
    race is still a loss, and the bound is only as small as the window is
    short.** `streamd._final_drain`'s refused branch (#62) found a periodic
    flush holding `store.exclusive` and declined to touch the sidecar --
    correctly, since a `spill_all` there lands in the file the in-flight
    flush unlinks on commit -- and then let the buffer die with the
    process, reasoning that the rows "are in many cases the very ones that
    flush is writing". Measured 2026-10-14 03:06:25Z, the branch's first
    production firing: the host was powered off while a hylshi session in
    a Chromium scope held `hyxstream.duckdb`, the flush was stuck INSIDE
    that hold with the lock taken (44 failed attempts, `hold_lower_s`
    645.9), and the rows that arrived since its buffer swap were not "a
    few": `143520 row(s) left in memory` at ~494 rows/s, i.e. the whole
    hold's worth, 98% of `SPILL_CAP`, gone. The reasoning assumed the
    window between a flush's swap and its commit is one flush long; under
    an outside hold it is the hold long. Fix: the refused branch snapshots
    the buffer to a FRESH, uniquely named sidecar the in-flight flush
    cannot name (`StreamStore.spill_snapshot`, lock-free, untrimmed, so
    the flush's own restore path still works), and `run()` adopts every
    snapshot into the sidecar at boot before the flusher exists
    (`adopt_snapshots`). Duplicates possible, holes not; the #62 two-writer
    measurement re-run against the new file, both ways the flush can end
    (`tests/test_shutdown_snapshot.py`). Found beside it: the DECLINED and
    SKIPPED branches recorded `handoff` without advancing the ledger's
    `spilled` (only `observe` did), so QA's `spilled - handoff` read a
    design-working handoff as negative cap rows. **When a shared file is
    the thing two writers race on, the escape is a file only one of them
    can name -- not a refusal. And "bounded" needs the bound written down
    in the units the outage is measured in: a window measured in flushes
    is measured in holds the moment a hold contains the flush.**

120. **2026-10-14 -- a reader's window that starts at the event the records
    it exists to read are written beside can never contain them.**
    `qa.qa_stream_stalls` cut its episode list at the ledger's newest
    `armed` record (the daemon's start), so that journalled flush failures
    from before a promote restart could not indict the daemon running now
    -- a liveness argument, applied to the report. But a shutdown
    `handoff` is written at SIGTERM and the restart's `armed` lands
    seconds later, so every handoff this ledger has ever held sat before
    the epoch, and the check's "rescued, not lost" clause -- the whole
    reason `handoff` is a field -- had never printed in production. The
    test that covered it (`test_a_shutdown_handoff_is_reported_but_never_
    failed_on`) fed a ledger with no `armed` record at all, which is a
    shape production cannot produce. Measured 2026-10-14 10:00Z, the first
    QA after the 09:05Z promote restart: `2 episode(s) in 24h; longest
    57s` over a day that held the 02:48Z stall (hold >= 646s, 393,435 rows
    at 98% of SPILL_CAP, never closed: the poweroff) and the 03:33Z one
    (>= 600s, 95% of cap). Re-run with the fix: `37 episode(s) in 24h;
    longest 1090s ... 2 over 600s`. Fix: the epoch bounds the LIVENESS
    arm (journalled fails vs episodes since the daemon armed) and nothing
    else; what the archive lost is reported over the whole window,
    whichever incarnation lost it. **Before cutting a window at a
    boundary, list the record kinds written AT that boundary -- they are
    the ones the cut removes -- and make the fixture carry the boundary.**

121. **2026-10-14 -- the one counter that says reclaim had a COST was
    published by the stop script and read by nobody, so the ops rule's
    "reclaim, not kills" stood over a run whose sockets were clamped 441
    times.** `scripts/cgmem.sh` prints every key of `memory.events` at
    stop; `collector.health`'s live `CGMEM` line and the rule it renders
    read `max` and `oom_kill` only, and `max` reclaim events on a unit at
    its cap are worded as harmless page cache (ops.md, measured 08-27).
    This kernel's `memory.events` also carries `sock_throttled`: the
    number of times the kernel throttled the cgroup's SOCKETS because the
    cgroup was under memory pressure (transmit window clamped, receive
    and send buffers refused room to grow). The first daemon stop lines
    (the 03:06Z poweroff) read `hyxlab-stream sock_throttled=441` over
    its 10-10 .. 10-14 run (3d18h, 37,742 `max` events) and `0` over the
    next (03:09Z .. 09:05Z, 49,604 `max` events) -- so the `max` count
    does NOT predict it, and on the one unit whose entire job is to
    receive from two venues it is the cost the rule assumes away. The
    stop line could not place the 441 in time (during the 02:48Z hold
    that buffered 393,435 rows? a sidecar drain? four days of trickle?)
    because it is one cumulative total. Fix: `hyxlab.memcap` reads the
    counter from the leaf (`cgroup_sock_throttled`, None is unknown and
    never 0); `streamd.SockThrottleWatch` appends `sock_throttled=N (+d)`
    to every 5-min stats line and a `WARNING` line in the period the
    increment lands, beside the GAP lines it may have caused; the health
    line carries the cumulative field with "reclaim clamped its sockets"
    on a nonzero. Five mutants (suffix dropped, warning gated off, delta
    zeroed, health field dropped twice) red, each watched in the diff.
    Lesson, #95's one layer earlier: a field that reaches the journal
    only through a shell script's `awk` over a whole file is PUBLISHED
    but not READ -- enumerate the keys a kernel file can carry before
    deciding which two the rule is about, and ask of each "which of
    these says the mechanism I call harmless was not".

122. **2026-10-14 -- the autoloop's only bound was the supervisor's
    backstop, so every run under the never-stop mode ended as a FAILURE
    at an arbitrary point in a pass.** `scripts/autoloop.sh` ran
    `claude -p` with no budget of its own; the unit's `TimeoutStartSec=3h`
    was the only stop. That was invisible while a run was one pass
    (3-10 min on 10-13: 4m42, 9m51, 3m21, 6m00). The 10-11 working-mode
    directive ("never stop": arm a `ScheduleWakeup` before ending every
    turn) keeps ONE process alive across passes, so both 10-14 runs lived
    the full 3h and systemd SIGTERMed them: 08:15Z -> 11:15Z with the
    11:20Z status entry uncommitted (inherited by the 14:15Z run's `git
    pull`, unread), 14:15Z -> 17:15Z five minutes after the last commit
    (b835556 at 17:10Z) with the status entry stamped "17:25Z" -- a time
    the process never saw. The digest filed both as `RECENT
    hyxlab-autoloop.service 2x in 24h, CLEARED: timeout` and three passes
    read past the line as "the previous pass's own turn ending".
    Type: `wrong-assumption` (a bound inherited from the supervisor read
    as a design) + `unread-verdict` (the digest line named it twice a day).
    Fix: the launcher owns the budget -- `timeout --signal=TERM
    --kill-after=300 10200 claude ...` (170 + 5 min < 3h, pinned against
    the unit file by `tests/test_autoloop_budget.py`), exports
    `AUTOLOOP_DEADLINE` (epoch) so the pass can `date +%s` and decline to
    arm a wakeup it cannot finish, maps `timeout`'s 124 to exit 0 with the
    stop NAMED in the journal (the 6h timer is the armed next turn), and
    leaves 137 (TERM ignored, SIGKILLed) a failure, because that one is a
    finding. The prompt and CLAUDE.md say when to stop arming (under 30
    min left). Tests run the real script against a fake `claude` on PATH
    in a throwaway root: hang -> SIGTERM -> exit 0 with the deadline the
    child saw inside [start+budget, +2s]; child exit codes pass through;
    the flock skip is unchanged; three mutants (124 unmapped, budget over
    the backstop, export dropped) each red with the diff watched.
    Rule: **a supervisor's timeout is a backstop, not a budget. The
    process that knows where a clean stopping point is has to own the
    deadline, be told it, and file reaching it as the designed outcome --
    a bound you did not write is one the digest will call a failure, and
    a kill you did not schedule lands wherever it lands.** Corollary for
    the working mode: "never stop" is "never stop without arming the next
    turn", and a timer that fires in 6h IS the armed next turn once the
    budget is spent.

123. **2026-10-14 21:45Z -- the autoloop launcher was rewritten under its
    own running bash, and the run that shipped the budget fix died of
    the edit: `exit-code/2`, unit `failed`.** bash reads a script by
    BYTE OFFSET as it executes: before forking an external command it
    discards its read buffer and syncs the fd to the logical offset, and
    when the child returns it reads the next command from the file at
    that offset. The 20:15Z run edited `scripts/autoloop.sh` in place
    (same inode) to ship 76a860c, a 13-line-longer file, while its OWN
    launcher's bash was waiting on `claude -p`. When claude exited at
    21:45:31Z the bash resumed at the old file's offset inside the new
    file's comment block: `line 13: syntax error near unexpected token
    ')'`, exit 2, `Failed with result 'exit-code'`, 1h30m of work filed as
    a failure on the digest's RECENT line -- and the 21:50Z status entry
    said "this process ends clean" about a unit that had already failed.
    Confirmed live on 10-15 02:15Z: the running launcher's `/proc/<pid>/
    fd/255` pointed at `scripts/autoloop.sh`, so the fix itself had to be
    installed by RENAME (new inode; the fd then reads `(deleted)` and the
    old copy stays intact) or it would have killed this run the same way.
    Type: `wrong-assumption` (a shell script read as loaded-then-run, like
    a Python module) + `unread-verdict` (the digest line was new and the
    status page contradicted it).
    Fix: the launcher's body is one `main()` and the last line is
    `main "$@"; exit "$?"` -- bash parses a function whole before any of it
    runs, and `exit` on the call's own line keeps it from reading past.
    `tests/test_autoloop_budget.py::test_in_place_rewrite_during_the_run_
    does_not_break_the_launcher` replays the event: a fake claude
    overwrites the running copy IN PLACE with a valid launcher that has a
    long comment prepended, exits 0, and the launcher must still exit 0.
    Red on the old script and on an unwrapped mutant, both `rc=2` with the
    syntax error in stderr. The test's first form, sixty 71-byte comment
    lines, was itself a lesson: the unwrapped mutant PASSED it because its
    resume offset landed exactly on a line's `#` (2789 - 20 = 39 x 71), a
    1-in-71 accident that looked like a defeated mutant; the prepend is
    now ONE 8,000-byte comment line, so any offset inside it is an error.
    Rule: **a running shell script is read from disk as it runs, so
    editing it in place edits the process. Wrap the body in a function
    called on the last line, and replace a live script by rename, never
    by truncate-and-write -- and when a mutant passes, compute WHERE it
    landed before calling the test sound.**

124. **2026-10-15 21:25Z -- the weather width-24 maker bracket died of an
    unbounded correlated EXISTS, eight days after the same command held the
    archive 32s.** `queuescore.select_markets` picked top-N markets by
    print count in the window `AND EXISTS (SELECT 1 FROM book_events b
    WHERE b.market_id = t.market_id AND b.kind='delta')` -- no venue, no
    `recv_ts` bound. That is a scan of the WHOLE `book_events` table,
    correlated per candidate, and the table's growth is owned by nobody
    on this side: since 2026-10-06 one Polymarket token pair pushes a
    full ~80-level book every ~1s (#112, ~580k rows/h), so the table
    gains ~14M rows a day the weather bracket never reads. On 10-07 the
    unbounded form cost 32s; on 10-15 it spilled past the 16 GiB spill
    cap and raised `OutOfMemoryException` inside `select_markets`, the
    transient unit exited 1 at its 4G cap, and the other two brackets run
    in the same minutes cost `collector.streamd` a 105.5s stall episode
    (5 failed flushes, `hold_lower_s` 60, 58,523 rows pending, 0 spilled).
    The scoring loop one function down had always bounded its delta reads
    to `venue='kalshi' AND recv_ts > since`, so the selector was admitting
    markets the scorer could not score and paying the whole archive to do
    it. Fix: the EXISTS carries the same venue and window bound; the
    regression test seeds a market whose only delta pre-dates the window
    and was red against the old query, green against the new. Rule: a
    correlated subquery on an archive table is bounded by the same
    predicate as the read it gates, or its cost is the archive's growth
    rate, and the archive grows on another venue's schedule. The
    weather-vs-econ asymmetry was the tell -- econ held 60s (3.5x 10-07)
    and survived only because `--series` shrank the OUTER query.
    COROLLARY, measured 2026-10-16 02:16Z before the rule could be
    over-applied: the OTHER read in that path, `since = max(recv_ts) FROM
    book_events`, is cheap ONLY while it is unbounded. Bare, DuckDB folds
    it from the table's statistics -- 0.085s over 1,233,940,516 rows,
    EXPLAIN ANALYZE total 0.0000s; under `WHERE venue='kalshi'` the fold is
    lost and the column is scanned, 2.96s, 35x more, all of it a hold on
    streamd's file. "Bound every read" is a rule about correlated scans;
    a statistics-folded aggregate is the one shape it makes worse, and
    `tests/test_hyxlab_queuescore.py` now pins the bare form (red against
    the bounded mutant).

125. **2026-10-17 08:15Z -- a daily timer was placed ON the 5-minute
    collector's tick and paid for by the collector for 75 days.**
    `hyxlab-tradepass.timer` fired `06:35:00 UTC` since the 2026-08-03
    timezone fix; `hyxlab-collect.timer` fires `*:0/5`, so the pass's
    whole quiet-day life (0.8-1.6 min) ran inside one collector cycle,
    both spending the same Kalshi REST budget. Nobody measured it: the
    hold work (#96, #102, tradepass 10-17 02:22Z) was about the FILE, and
    the file reading on the first instrumented run was clean (`held 5 for
    6.5s`, collector `wait_s 0.0`). The collector's own cycle line carries
    `fetch_s`, and reading it by TICK rather than by day: six of six days
    10-12..10-17, the 06:35Z cycle drew 9-15 x 429 retries against 3-9 on
    06:30/06:40/06:45 and its fetch was the band's slowest every day
    (94.1/59.0/48.8/53.9/84.1/69.3s vs 18-49s) -- ~35s a day, and a p99
    collector cycle (117.8s over 1,724) was the pass's whole run. The
    structural tests all read the HOUR (`_utc_hour`: the pin test, the
    sweep -> tradepass -> QA order test, the fade-window test), so a
    collision in the SECONDS was invisible to every one of them. Fix:
    `06:37:00 UTC` + `AccuracySec=1s` (systemd's default 1-min coalescing
    would slide the start back onto the tick's tail), and
    `test_the_tradepass_starts_between_collector_cycles` pins the offset
    to the two measurements it rests on: >= the collector's p99 wall
    past the tick, and a quiet-day run ending before the next tick.
    Red-verified by mutating the timer back to `06:35:00`. Rule: **two
    timers that share a rate budget collide in the seconds, and a
    measurement of the shared FILE says nothing about the shared API --
    read the victim's cost by the tick the suspect fires on, not by the
    day.** Prediction to read on 10-18: the 06:35Z cycle's 429 count and
    fetch_s fall to the neighbours' band and 06:40Z stays flat.


126. **2026-10-17 14:48Z -- the digest's NEVER-RAN arm fired on a timer
    whose own line printed when it would run.** `collector.health.judge`
    returned `NEVER-RAN timer active but never triggered` (ATTENTION, so
    it outranks the ladder at every cold start) for any active timer
    with an empty `LastTriggerUSec`, without reading the
    `NextElapseUSecRealtime` it fetched two lines later. A freshly
    enabled unit is exactly that: `hyxlab-atlas.timer`, enabled 14:30Z
    for a Monday 02:48Z slot, would have been ATTENTION for 36h, and
    `hyxlab-divergence` sat there across three digests 2026-09-09..10
    (status 1176/1239/1304, each hand-read as "waiting for its first
    slot"). The arm was written for #47 -- a timer installed but never
    enabled -- which the TIMER-OFF arm above it already catches, so this
    arm's only remaining population was units the manager had scheduled.
    Fix: no trigger AND a next elapse still ahead reads `FIRST-DUE never
    triggered; first run due in 36.3h` (ok-class); a slot that has come
    and gone with no trigger stays NEVER-RAN; both arms tested, red
    against the old judge. Rule: **a verdict about an ABSENCE must read
    the field that says whether the absence is scheduled to end**, and a
    state that is correct on the day a unit ships but wrong for its
    whole first period is a false alarm with a period, not a verdict.
    Second: a new `Persistent=true` timer with NO stamp file does not
    fire at enable (measured: `LastTriggerUSec` empty after
    `enable --now`, next elapse Mon 10-20) -- the ops rule about a MOVED
    Persistent timer firing at `daemon-reload` is about a stamp that
    exists and an elapse that was missed since it.
127. **2026-10-19 21:00Z -- the unit scan that enforces "publish your
    holds" read each unit's OWN source for an attach name, and a hold
    taken through another module's wrapper has none in it.**
    `tests/test_hold_discipline.py::test_every_unit_that_attaches_a_live_
    archive_publishes_its_holds` (10-17) exists because two timer units
    had been found bare by a hand scan a fortnight late; it scans every
    unit's ExecStart module for a BARE or HELD helper name and demands an
    `attach_wait_block` or an exemption. `collector.breadth` -- one
    `writer_burst` on `hyxlab.duckdb`, the 5-minute collector's file,
    every 5 minutes, 288 a day since EXP-928 (ten weeks) -- imports the
    burst from `collector.sweep`, so its source contains neither name,
    the scan `continue`d, and the unit was never asked. Found from the
    victim's side: the 10-19 kalshi sweep's worst attach wait rose 2.0s
    -> 10.0s and the attribution needed a hold line from every periodic
    writer on the file; tradepass had one (8.4s at 06:37Z, the answer),
    breadth did not. Fix: `WRAPPERS = ("writer_burst",)` joins the scan's
    attacher names (red: names breadth alone), breadth resets the ledger
    per cycle and prints the db-scoped line from a `finally` (#102: a
    cycle that died still says what it held), and joins the publisher
    set. 2 tests, both red with breadth reverted. Rule: **a source scan
    for a helper NAME is blind to every call that reaches the helper
    through a wrapper in another module, and a wrapper is where a
    repo's "one place this is right" helpers go to live; enumerate the
    wrappers as attachers, or walk the import graph (as
    `tests/test_unit_memory_caps.py` does) -- never scan the leaf's text
    alone.** Second: the scan's blind spot was the one direction its
    docstring said it was written to close ("found by a hand scan ...
    this is that scan as an assertion"); an assertion that encodes a
    hand scan inherits the hand scan's method, and the method was the
    gap.

128. **2026-10-20 08:40Z -- the poly ETA priced a market with no prior at
    "the median prior", and 68% of the priors were SKIPS.**
    `collector.poly_sweep.eta_weighted` (10-18) costs an unpriced market
    at `sorted(prior.values())[n // 2]`; the 10-19 lever (f5c7ffb) made
    the sweep LOG a `wall_s` for every market it skips -- the microseconds
    of the skip branch -- so on the 10-20 backup 12,475 of 18,458 priors
    are ~1.8e-5 s and the median is a skip. A market without a prior is
    NEW to the enumeration, so no prior run set its result and today's
    run fetches it: 1,151 such markets on 10-20, priced at nothing,
    against a fetched median of 1.56 s x the x1.37 pace = ~40 min
    missing from a 478-min first line. The x1.37 itself is not drift:
    it is 1 / 0.73, the share of the loop the per-market wall covers
    (03:35Z entry), and it sat 1.35-1.40 across 24 lines while the 04:38Z
    entry predicted it would contract. #94's rule, one instrument over:
    a median over a UNIONED population is the median of the bigger kind,
    and the kind that is bigger was created by the previous pass's fix.
    Fix: the fallback is the median over priors NOT in today's skip set
    (`skipped_ids`, decided up front from the same predicate the loop
    uses), +1 test red-verified. First corrected line: the 10-21 04:15Z
    run. Rule: **when a fix adds a new KIND of row to a table, re-read
    every aggregate over that table -- a median, a mean, a count -- and
    ask which kind now dominates it.**

129. **2026-10-20 14:30Z -- the poly ETA charged a SKIPPED market its
    prior run's FETCH wall, and the pre-registered done time missed by
    50 min in the fast direction.** The 10-20 poly done line landed
    11:19:05Z (`elapsed_min` 419.9) against a band of 12:05-12:25Z
    pre-registered off `~125 min left` at 11,600 (10:04Z); 75 min was
    the truth. `eta_weighted` priced every remaining market at
    `prior.get(m, med)`, and a market that RESOLVED between the two runs
    was fetched by 10-19 (prior = a 1-30 s fetch wall) and skipped by
    10-20 (cost = microseconds): on the 10-20 backup 1,671 of today's
    skip set carry a fetch prior, median 5.27 s, 132 min unscaled, 1,055
    of them past index 11,600 (85 min x1.38 = the whole over-read). The
    same priors on the DONE side inflated the pace denominator, so the
    scale walked 1.44 -> 1.24 through the closed segment -- the 10:10Z
    pass read that fall as "the overhead share being the loop's", a
    story for a number that was an artifact. And the fix's first draft
    (skip = 0.0 alone) over-corrected to `~0 min left` from index 6,000
    in replay, because the 1,056 first-seen-closed markets (unpriced,
    88.8 min, 5.0 s each) were priced at the OPEN-dominated 1.56 s
    fetched median. #128 was this same table one day earlier: the skip
    lever (10-19) created a second KIND of row, and every pass since has
    found one more aggregate that unions the two kinds. Fix: a skipped
    market costs 0.0 on both sides; an unpriced closed market costs the
    median of yesterday's first-seen-closed fetches (skip members with
    prior > `SKIP_WALL_MAX_S`); +2 tests red-verified; replay on the
    backup within ~10 min of the journal through 11,600. Rule: **a
    per-item prior is valid only while the item runs the same BRANCH it
    ran when the prior was recorded; when a run decides branches up
    front, the ETA must price by today's branch, not yesterday's wall --
    and a pre-registration that misses in the GOOD direction is still a
    miss to be attributed before the instrument is trusted again.**

130. **2026-10-20 20:35Z -- a pre-registration band was tightened BELOW the
    instrument's documented error, and the drift it bracketed was
    attributed to the most visible counter instead of the model term
    that moved.** The kalshi sweep's 14:40Z pre-registration said
    `elapsed_min` 740-790 (band width ~7%); the 15:05Z pass read
    `~252 min left (x1.18)` at 3000 and tightened it to 760-790 / done
    18:50-19:15Z, plus `candles` ~275-295k and `slowest[0]` = "the
    ~3,000-market ladder from the 2400 -> 2500 leg". The run finished
    18:35:08Z at 744.4 min: the wide band held, the tightened one missed
    by 16 min, candles landed 311k, and `slowest[0]` was KXSOLE at 7,575
    markets -- `slowest` ranks by WALL and a 3k-market ladder at 0.48
    s/mkt cannot out-wall a 7.5k one. The ETA's own wiki entry says it
    replays within 5-14%; 14% of 213 min IS the 31-min over-read at
    3100, so a band narrower than that was never calibrated, and a
    trailing-window scale (the obvious "fix") would have read x1.45 at
    3100, worse. Second half: two passes attributed the day's +92 min to
    "a ladder series' candle tape catching up" because `candles` was the
    counter that jumped (264k vs 80k at 3100). Six done lines put
    elapsed on MARKETS at ~10.4 min per 1k with residuals within +-21
    min while candles ran 90k-322k uncorrelated (10-15: 322k candles in
    656 min; 10-18: 90k in 552); the by-class line already said so
    (ladders +7,665 markets at a flat 0.477 vs 0.473 s/mkt), and one
    0.010s `sweep_log` read named it: KXNASDAQ100U 0 -> 2,800 markets,
    KXINXU/KXDJI/two rate ladders 0 -> 250-420 each, the metals hourly
    ladders +330..+610 -- weekday settlements into a Tuesday run that a
    Monday run (covering Sunday) never sees. Fix: docs only -- (23) is
    pre-registered as the MODEL (`elapsed - (small + dense) =
    ladder_mkts x 0.47-0.48 s`), with the number as its consequence.
    Rule: **a pre-registration band is never narrower than the error
    band of the instrument it is read from, and a drift is attributed to
    the term of the model that moved -- read the decomposition line
    before the counter that jumped.** See [[prediction-thresholds-need-a-model]]:
    the arithmetic behind a threshold has to include the instrument's
    error, not just its reading.

131. **2026-10-21 09:25Z -- a skip predicate's premise ("a prior run
    FETCHED this market") was recorded by a row written BEFORE the fetch
    and kept when the fetch raised.** `collector.poly_sweep` appended the
    Gamma info row (which sets `markets.result` for a closed market) and
    the stats row (the tail oracle's evidence that a run fetched after the
    stop) ahead of the two paced fetches, and its except branch -- "a
    market that raised mid-way still owns the rows it put in the batch" --
    kept both. `Store.poly_resolved_complete` (10-19) then reads that
    result as "fetched to the close" and skips the market forever: prices
    are a ~60-day rolling window and the tail is capped at 3,000, so the
    hole is permanent for every market FIRST seen closed on an incident
    day. Found by reading the journal, not the archive: 87 CLOB `500
    Server Error` on prices-history from 09:04Z (10-18: 0, 10-19: 4,
    10-20: 0), 1-7 a minute, still landing as the loop crossed the open/
    closed boundary at 09:17Z; `prices_history` has no 5xx retry. Class:
    wrong-assumption (the skip was built on 10-19 against a clean
    journal, and the "owns its rows" comment two lines below the except
    was read as a feature). Fix: the except branch truncates `infos` and
    `stats` back to the market's entry (sweep-log and partial prices stay;
    +1 test, red-verified). Residual: the 10-21 run ran the old code, so
    its closed-segment markets that 500'd after 09:17Z are archived
    resolved and owe a targeted re-fetch -- repaired 14:21Z the same day:
    `collector.poly_unmark_errors` cleared `result` on the 322 of them
    (330 closed-segment errors on the done line; 306 first seen that
    day), so the 10-22 run on the fixed code fetches them. Rule: a
    predicate that reads "X happened" from a persisted row must be
    written by the code path AFTER X, and the except branch is a code
    path -- list what each row CLAIMS before deciding which survive an
    exception.

132. **2026-10-22 14:35Z -- a budget check whose breach line is one SCALAR
    calls every breach "stale budget", including the one it was told was
    coming.** The 10-22 04:15Z poly run closed at 486.3 min / 8h10m unit
    wall against `qa.BATCH_RUN_BUDGET_H` 8.0h (re-measured the day before
    from three skip-era lines, 420-463 min). The prior pass pre-registered
    the excess: the #131 repair put 322 closed markets back in the fetch
    path for one day, "+~30 min on the band". The done line proves it --
    `closed_fetched` 1,604 markets / 134.0 min (1,056 / 88.8 and 1,225 /
    112.2 on the two lines before; 5.0 s/market, so 322 x 5.0 s = 27 min),
    `open` 6,289 / 236.4 min on its +~7/day trend, `flush` 115.8 on its
    109-116 band -- 486 - 27 = 459, INSIDE the band. But `qa_batch_run_
    budget` reads only systemd's `Consumed ... over ...` line, so tomorrow's
    10:00Z QA would print `hyxlab-poly-sweep.timer ran 8.17h (budget 8h)`
    and nothing else: the two repairs that line names (re-measure the
    constant, or make the unit faster) are both WRONG for this breach, and
    the catch-up clause (`_catch_up_abort`) covers only a breach after an
    ABORT. Class: unobservable-cause (the decomposition existed, 30 lines
    above the `Consumed` line in the same journal, and the check that
    verdicts on the wall did not read it). Fix: `read_batch_runs` carries
    the `[poly] done:` JSON's `segments`/`flush_min` onto the run
    (`BatchRun.segments`, reset at every run boundary and every `Consumed`
    so a done line never rides on to the next run) and the breach line
    renders it (`[open 6,289 mkts 236.4 min; closed_fetched 1,604 mkts
    134.0 min; ...; flush 115.8 min]`, FAIL and WATCH forms; +7 tests on
    the verbatim 10-22 quartet, the FAIL-line one red-verified by a
    mutant). The constant stays 8.0h: it was measured on healthy lines and
    the 10-22 line is a healthy run plus a named one-off, so it FAILs
    until it ages out on 10-29 with its cause on the line -- raising the
    budget to fit it would bake the repair in (the catch-up docstring's
    rule, applied). Rule: a verdict on a scalar must carry the scalar's
    decomposition on the SAME line when the unit publishes one, because
    the repair a breach calls for depends on which term moved -- universe
    (open), backlog or repair (closed_fetched), archive contention
    (flush) -- and the reader of a FAIL months later has only the line.
    Fix-the-class, same pass (reports.md): the Kalshi sweep prints its
    done line as a dict REPR (`by_class` ladder/dense/small with `wall_s`),
    which the JSON parser silently read as nothing; both forms are read
    now (`_parse_done`, `ast.literal_eval` fallback, +2 tests), so the
    12.5h budget's breach renders `[ladder 33 series/64,175 mkts 495.5
    min; dense 1 series/96 mkts 47.7 min; small 3,997 series/4,418 mkts
    153.6 min]` on 10-20's verbatim line.

133. **2026-10-22 20:25Z -- a per-item parser that raises on one item's
    one null field costs the whole pull, and the checks on the table read
    the OTHER items as the pull being fine.** From 18:45Z NWS served AUS's
    running daytime period ("This Afternoon", 13:00 CDT) with
    `temperature: null`; `nws.get_daily_highs` did `int(period[
    "temperature"])`, the TypeError escaped the loop, and the collector's
    per-station except logged `[collect] nws AUS: TypeError ... NoneType`
    and moved on -- 19 consecutive ticks, 1.5h+, `forecasts` 35 -> 28 per
    tick, seven AUS days unpulled each time while six of them sat well-
    formed in the same response (verified live at 20:16Z: period 1 None,
    periods 3-13 86/87/83/81/78/80 F). Unrecoverable by design (NWS
    publishes only the CURRENT forecast). The digest read it as exit 0,
    and QA's two NWS checks (`nws forecasts fresh` / `continuous`,
    2026-09-04) read `max(fetched_at)` over ALL stations, so the four
    healthy stations kept them green: the 09-04 pair was written against
    "an NWS outage, a DNS failure or a station rename" -- ALL stations
    down -- and never asked whether ONE station could stop. Found only by
    reading the collector's error counter in the journal (`'errors': 1`
    on 19 of 99 ticks since 12:00Z). Class: per-item blast radius (one
    item's defect handled at the pull's granularity) + the #100 shape
    (a detector whose aggregate is satisfied by the survivors). Fix:
    `get_daily_highs` skips a daytime period whose temperature is null,
    keeps the rest, and prints `[nws] AUS: This Afternoon 2026-10-22
    temperature null, skipped` (+3 tests on the verbatim shape, red-
    verified); QA gains `nws stations each fresh (< 20 min old)` --
    per-station `max(fetched_at)` over the stations that pulled inside
    24h, every stale one named with its age (`STALE AUS 95 min`), the
    owed set aging a removed station out after a day rather than failing
    forever (+3 tests, the trip red-verified; the table-wide check's
    blindness is pinned in the same test). Rule: when a loop's items are
    independent and the store keeps them independently, handle a bad
    item at the ITEM -- a raise out of the loop converts one provider
    null into the loss of everything after it. And when a writer runs
    N independent sub-pulls under N excepts, the freshness check has N
    subjects: a table-wide `max()` is a check on the LUCKIEST sub-pull.
    Fix-the-class, same run (21:30Z): the cycle has THREE such loops
    (32 Kalshi series, 5 NWS stations, the Polymarket books), each
    printing `[collect] {source}: {Exc}: ...` from its except and nothing
    else, and the archive cannot tell a series with no open market from
    one whose fetch fails -- so the class is closed from the lines
    themselves: `qa.qa_collect_source_errors` (journal-only, section
    `collect-source-errors`) groups a day's lines by source and
    exception class and FAILs any source past `COLLECT_SOURCE_ERR_MAX_24H`
    = 5 cycles, naming each (`FAILING nws AUS 21 cycle(s) (TypeError),
    kalshi KXLOWTNYC 9 cycle(s) (HTTPError), ...` -- its first live read,
    both of the day's episodes and nothing else; benign band measured at
    ONE line per source per day over 10-14..10-22). Unreadable journal =
    SKIP, `-- No entries --` = zero (#99). +5 tests on verbatim lines.
    Archive witness, next run (10-23 02:40Z): `collect_cycles`, one row
    per (cycle, source) with `n_rows` and the exception class, written
    inside `write_cycle`'s transaction and spooled with the cycle; QA
    reads it under the archive hold and the journal scrape is the
    fallback for a window the table does not cover. The archive can now
    tell a quiet series (0 rows, no error) from a dead one. Note on the
    test: the obvious "same transaction" arm -- a failing snapshot write
    leaves no record -- stayed GREEN against a mutant that writes the
    record after COMMIT, because the except returns before reaching it;
    the arm that is red is the record itself failing and the snapshots
    rolling back. A transaction claim has two directions and only the
    one where the NEW statement fails exercises its membership (the
    perturbation rule above: watch the mutant land, then watch it fail).

146. **2026-10-28 20:45Z -- an intervention was pre-registered as 'the only
    test' of a cause while the ledgers already held the control on an axis
    the read did not use.** The 08:35Z (5b) read paired sibling grants to
    collector walks by the SECOND, found the sibling on 80 of 80 night
    windows at ~27 requests each, and concluded 'no overlap-free control in
    the data: the phase-shift experiment is the only test' -- queueing a
    `*:3/5` move of the collector, a capture-grid change across the
    tradepass/atlas/breadth offsets, the QA race story and ~10 pinned test
    sites. The HOUR axis was the control: the sibling's rate was a constant
    2,179-2,211 grants/h across every sweep-idle hour while the collector's
    clean rate swung 100% -> 67% and the sibling's own 429s 0 -> 10/h in
    step with ours. A constant cannot carry variance; the residual is
    exchange-side and paid by both tenants, and the shift was closed
    untaken. Classification: reasoning error -- the 'no control' claim was
    scoped to the axis that had been read and stated for the data. Rule:
    before pre-registering an INTERVENTION to test a cause, bin the
    suspect's rate and the victim's loss on every axis the ledgers carry
    (second, hour, day) and ask whether the suspect VARIES where the loss
    does; a suspect that is flat where the loss moves is refuted without a
    change. Instrument: `collector.health --kalshi429-hourly`.

147. **2026-10-29 08:17Z -- a standing report's hold on a daemon's file
    grew four-fold in a week because it read the archive once PER MARKET,
    and every one of those reads paid the whole window.** The econ maker
    bracket (`simulator.queuescore`) held `hyxstream.duckdb` -- the file
    `collector.streamd` flushes every 15s -- for 404s on 10-29 against
    101s on 10-22, 62.7s on 10-15 and 17s on 10-07 (victim: one ledger
    episode, 28 failed flushes, 87,947 pending, 0 spilled). The ~100s
    reading had been filed as "tracks the window's row volume", which was
    true and not the mechanism: `score_market` ran `WHERE market_id=? AND
    recv_ts > ?` over `book_events` for each of the 24 markets, and a
    DuckDB scan with that predicate costs the window's row volume whatever
    its selectivity -- measured the same morning from a transient unit,
    one market's `count(*)` 5.4s against all 23 markets grouped 7.8s. So
    N markets were N window scans, and the 10-23 book-coverage expansion
    (~20x events, #134) multiplied the per-scan price while the "cost"
    note kept pointing at the window. The replay itself, measured once it
    was timed apart, was 3.3s for all 24 markets. Two fixes were measured
    before one shipped: fetching every market's rows then releasing the
    file before the replay cut the hold to 48.9s but read 5,135 MB anon
    (2.45M Python tuples) with the unit at its 6G cap -- the #134 class,
    state proportional to the archive -- and was abandoned; streaming the
    one batched, market-ordered query through `fetchmany` and replaying
    each market as its group completes holds 54.5s, peaks at 3,016 MB
    anon under the 4G unit (DuckDB's half of the cap plus one market's
    rows), and reproduces the per-market read's orders exactly on the
    live archive (5,471 / 193 / 204 / 263 both ways) and on a fixture
    whose groups span chunk boundaries. Rule: **when a report's hold on
    a shared file is "proportional to the window", ask how many TIMES it
    reads the window -- a per-item read over a columnar table is a full
    scan per item, and the item count is the multiplier nobody prices.
    Then measure the two halves (scan vs compute) before choosing which
    side of the release the compute goes on: the memory to move it out
    can cost more than the seconds it buys.** The report now carries a
    `cost` block (`held_s`, `score_s`, rows, `rss_peak_mb`) and prints it
    through one renderer, perturbation-asserted (#95).

148. **2026-10-29 14:28Z -- the #147 fix applied one file over moved the
    hold from the scans into the compute, and the compute had the same
    shape one level down.** `simulator.prioritycheck` ran `check_market`'s
    two `WHERE market_id=?` reads per market -- 2N window scans on
    `hyxstream.duckdb`, the exact #147 shape, found by grepping the
    predicate the morning #147 was written. Streaming
    `queuescore.iter_market_rows` (one scan per table) was applied and
    measured from a transient unit: **held 224.8s, of which pairing
    206.7s** -- the scans were 18s; the per-print comprehension over the
    whole (side, price) level was O(prints x level) on eight KXBTC15M
    markets (540k prints, levels of 10^4-10^5 decrements), and had been
    cheap only while the top-8 by prints were weather markets (12k prints
    on 09-20). The victim recorded it: 16 failed flushes, 1.41M rows
    pending, 0 spilled. A `bisect` slice per print: held 24.8s, pairing
    3.5s, aggregates identical. Rule: **removing one multiplier is not a
    fix until the hold is re-measured and SPLIT (scan vs compute) -- the
    compute you kept inside the hold has its own complexity, and "a scan
    of a list per item" is the #147 shape whether the list is a DuckDB
    column or a Python level bucket. Carry an oracle: the old pairing is
    kept verbatim in the test as the brute-force reference, and the two
    agree on random tapes with both window edges pinned.** Also: a
    filter that matches a whole token (`split_part(market_id,'-',1)`)
    silently returns 0 markets for a prefix (`KXHIGH` vs `KXHIGHNY`); the
    help text now says which.

152. **2026-11-01 14:15Z -- the digest priced every tenant's DISK and no
    tenant's RAM, and a host-wide OOM storm that cost the stream 66 GAP
    lines had no line to land on.** The 14:15Z digest showed
    `hyxlab-stream` `sock_throttled 16217` (111 the day before) with GAP
    lines in six consecutive periods 12:07-12:43Z and one `+5823` at
    13:41Z, plus `hyxlab-collect` `exit-code/75` at 12:32Z. Every
    per-unit reading was clean: the stream's anon a flat 413-460 MB of a
    4G cap, `oom_kill 0` on every unit, the shadow and simui untouched.
    The kernel journal had the rest: 50 `Out of memory: Killed` lines in
    8 episodes 12:12-13:41Z, `global_oom`, victims grafana / argocd /
    prometheus / the sibling's `hylshi-family-books` / Chromium -- none a
    hyxlab unit -- and at 13:40:57Z a `python` at **anon-rss 20.1 GiB**
    under `app-org.chromium.Chromium-2810.scope`. `free -g` then read
    `shared 21` on a 60 GiB box: `/tmp` is a **tmpfs**, 22 GB used, and
    `du -sx` priced it -- 10.7 GB of the sibling's `scratchpad/qab`
    DuckDB bench + spill from 10-23, 8.0 GB in `/tmp/pytest-of-devs/
    pytest-2825` (two 3.97 GB `.autodev/JOURNAL.md` copies written by the
    sibling's `test_autodev_integrity` at 05:59Z), 1.9 GB more under
    `claude-1000/v2-277-tmp` -- 20.5 GiB of RAM held by nine-day-old
    temp files that every disk tool reports as disk. Costs to this repo,
    all measured: the stream's reconnect/seq_reset GAPs (46 in 12Z, 20 in
    13Z, 44 in 10Z) and `BrokenPipe`/`SSLError` transport retries; the
    poly sweep's `flush_min 101.8` vs a 53-62 band and `flush_lock_min
    11.3` vs 3-5, `held worst 377.2s` vs 70-81s, `psi_full_us` 168s vs
    21s on 10-31 -- its done line `elapsed_min 500.1` breaches the 8.0h
    budget (closed_fetched 2055 @ 161 min vs 1167-1376 @ 93-123, a weekly
    shape 10-25 also showed at 2004 @ 164, PLUS the storm's flush), so
    the 10:00Z QA will FAIL `batch units within measured run budget` on
    it for 7 days -- correct, the constant stands (#132 rule); and the
    collector's 12:25Z slot refused on a 177s poly hold, then its
    `ExecStopPost` (`cgmem.sh`) hung >90s under the pressure, systemd
    killed it, and the 12:30Z tick was swallowed -- 11 cycles in 12Z. The
    #146 disk rule ("a shared filesystem's burn is the sum over every
    tenant, and the tenants you did not think of are outside the
    workspace") had been applied to `/home` and never to memory, although
    a tmpfs makes them the same resource. Fix: `collector.health` prints
    `HOSTMEM` -- 24h kernel kills with episode count, hyxlab victims or
    `none a hyxlab unit`, the largest victim with its cgroup leaf,
    `MemAvailable`/`MemTotal`, `Shmem` with the mount table's tmpfs
    verdict and `/tmp`'s used/size, lifetime memory PSI; an unread
    journal prints `UNREAD`, never `0`. 9 tests (real 11-01 lines; the
    convict arm; unread arms; perturbation of every term, red-verified by
    a renderer mutant that was diffed before the test was read). The
    temp files are the sibling's and are NOT deleted here -- a USER item,
    named with paths. Rule: **a shared resource has tenants in every
    namespace that can hold it, and a tmpfs makes files a memory tenant:
    read `Shmem` and the kernel's kill record at host level before
    reading any unit's cap, and never park a large temporary in `/tmp` on
    a box where `/tmp` is RAM.** Addendum 15:15Z: the first follow-up read
    of the new line caught THIS repo doing it -- the 14:28Z full suite left
    1,527 MiB in `/tmp/pytest-of-devs/pytest-2848` (Shmem 21.4 -> 22.7 GiB),
    587 MiB of it the EXP-1373 shared-spill test, and pytest keeps three such
    runs. Fix: `tests/conftest.py` pins `tempfile.tempdir` + `TMPDIR` to
    `<repo>/.pytest-tmp` at import, `tmp_path_retention_policy = "failed"`,
    `tests/test_tmp_on_disk.py` (5; red with both pins removed, green with
    either -- both kept against a plugin that caches `gettempdir()` before
    conftest loads). A rule written about the neighbour applies to the
    author first.

151. **2026-11-01 08:15Z -- a timer spec that "pins no hour" was excused
    from the timezone rule, and it skipped the repeated hour at DST
    fall-back.** `tests/test_systemd_units.py` required a zone suffix only
    on hour-pinned `OnCalendar` specs, on the reasoning that `*:0/5` and
    `*:2/5` "fire at the same instants in every zone and need no suffix".
    A suffix-less spec is evaluated in the host's LOCAL zone
    (America/Chicago), and at 07:00:00Z today the clocks went 02:00 CDT ->
    01:00 CST, so the local hour 01:00-02:00 occurred twice. systemd takes
    a calendar timer's next elapse as the next wall-clock instant strictly
    after the last trigger's wall-clock instant, so every tick of the
    repeated hour was already past. Measured from the user manager's own
    journal (pid 758): `hyxlab-collect` `Starting` at 06:55:00Z (01:55
    CDT), next `Starting` 08:00:00Z (02:00 CST) -- **12 slots, one hour of
    `snapshots`, lost on a healthy box**, the collector's `fs_free_b`
    series blank 06:50 -> 08:01Z; `hyxlab-breadth` (`*:2/5`) lost the same
    12; the sibling's `hylshi-family-books` (`*:0/5`, no suffix) too, its
    grants 427 in 07Z against 2,2xx-2,8xx every other hour. Every timer on
    the box with a ` UTC` suffix kept its schedule (the sibling's
    `lake.nightly` fired at 07:00:00Z = 01:00 CST). The daemons were
    untouched (stream 16 stats lines in the 80 min, 0 GAP). The hourly 429
    instrument printed the hour as `collect --`, which is how it was seen.
    Fix: ` UTC` on both specs (`*:0/5 UTC`, `*:2/5 UTC`; same instants
    outside the transition, `systemd-analyze calendar` confirms the next
    elapse), the carve-out DELETED and replaced by
    `test_every_timer_pins_a_timezone` (every `OnCalendar`, hour-pinned or
    not; red against the old spec, verified by mutating the file). Not
    recoverable: the slots are top-of-book instants, and `Persistent=true`
    replayed nothing because systemd never considered them missed. The
    spring-forward side is benign (the skipped hour does not exist; the
    next tick is the first valid one). QA's `_check_continuity` will carry
    the 65-min span (true downtime 60 min, inside its `[G-2c, G]` bound,
    #93) for 24h -- that FAIL is correct and expected at the 10:00Z run.
    Rule: **a timer that must fire on wall-clock instants is pinned to a
    zone without DST, whatever its spec looks like -- "pins no hour" is a
    statement about the spec's text, not about the clock systemd reads it
    against. Enumerate the premise of every carve-out in a discipline test
    against the one calendar event that breaks it (here: a repeated
    hour); and read the hourly instruments for a WHOLE missing hour, not
    only for failures inside the hours that ran.** Suite 2351 green (+1).

150. **2026-10-30 02:40Z -- a streaming read measured with a query on
    the same connection, and the measurement ended the read.** The
    ladder item was to bound the priority-check probe's 4.35 GB anon
    peak before any unit runs it, so a probe ran `queuescore.
    iter_market_rows` on the live archive and sampled `duckdb_memory()`
    at every yield -- through the SAME connection the generator was
    streaming from. A DuckDB connection carries ONE pending result, and
    `conn.execute` replaces it: the generator's next `fetchmany` returned
    empty and it ended as if the window did -- exactly 12 x 65,536 =
    786,432 of 6.9M rows, six of eight markets yielded EMPTY against
    70-85k trades each, no error anywhere (`KXBTC15M-26OCT291245-45`
    read 52,487 book rows where the 20:16Z run had read 1,049,200). The
    probe's own bug, but the shape was production's: `iter_market_rows`
    and both `bookreplay` walkers handed the caller a generator whose
    completeness depended on the caller never touching the connection,
    and nothing said so. Fix: the scans run on `conn.cursor()`, closed in
    a `finally`; `tests/test_hyxlab_queuescore.py` issues a query between
    yields and asserts the stream equals the whole read (red on the old
    code at the equality). The measurement itself, from the valid part
    of the run: the peak is DuckDB's buffer pool caching the scanned
    blocks (`BASE_TABLE` 2.8-3.2 GB after `select_markets` alone,
    identical under an EXISTS or a GROUP BY selector -- the rewrite was
    measured and NOT shipped) plus the largest market's Python rows at
    ~0.5 KB/row (734k rows = 370 MB; 81 MB as negative deltas). The pool
    is bounded by `memory_limit` alone -- half the cap in a unit, 80% of
    host RAM ad hoc -- so the bound is the cap's, not the window's.
    Rule: **a result set belongs to the connection, not to the cursor
    variable; a generator that streams one runs it on its own cursor,
    and an instrument that samples mid-stream reads through a different
    connection than the one it is watching.** Suite 2342 green (+1; the shadow seed proxies now follow the walker's cursor, or a cursor would be the materialising path their guard misses).

149. **2026-10-29 14:59Z -- a fix whose failure path was designed to be
    quiet shipped inert, and the test that covered it had never put the
    process in the state production is always in.** `announced_opens`
    (the boot restore of the lifecycle-announced book queue) attached
    `hyxstream.duckdb` read-only from inside `collector.streamd`, whose
    flusher thread holds a read-WRITE connection on the same file; DuckDB
    serves every same-process attach from one instance and refuses a
    second CONFIGURATION while the first is open -- `Can't open a
    connection to same database file with a different configuration than
    existing connections`. The `except` logged `announced opens unreadable
    ... the walk is the backstop` and the boot went on with 0 restored:
    the 15:00Z KXBTC15M market reached the book set through the walk at
    15:04:49Z, exactly the 4m45s the change existed to remove. Three
    tests were green, because each opened the store alone. Read the
    boot's journal line on the FIRST restart -- that is what caught it 20
    minutes later -- and re-promoted with the owner's configuration:
    6,819 opens restored, 22 queued at once. Rule: **a "degrade and
    continue" branch needs the same two things as the happy path -- a
    test that drives it from the state the process is really in (here: a
    writer connection already open in-process), and a reading of its log
    line in production before the pass calls the fix shipped. And in-
    process DuckDB has a third discipline beside the file lock (#90) and
    the spill directory (EXP-1373): every attach a process makes to one
    file must share ONE configuration -- a daemon that writes reads
    read-write.** Where this bit: `tests/test_connect_discipline.py`
    had to be told twice -- first as a read-only OWNER site, then moved to
    `WRITE_ALLOWED` -- and the second registration is the honest one.

153. **2026-11-02 02:15Z -- a "conservative" invalidation that cannot be
    scoped is not conservative, it is blindness, and the instrument that
    should have shown it counted the daemon's heartbeat as samples.**
    Re-running `shadow_diurnal` on the 228h run `20261023T143153` (ladder
    1) read `sparse_hours 0` while 11-01 05Z-08Z held ONE distinct
    equity ts each under 174-380 rows: the shadow persists
    `equity_curve[-1]` on EVERY poll, re-inserting the previous point
    under its old `ts` when no event arrived, and `pts` counted rows
    (#92's shape: the poll cadence wearing the sample count's name).
    Counted honestly, 25 of 221 whole hours are sparse and five clock
    hours are absent outright. The journal then showed the cause: the
    shadow READ 140k-700k events/h through all of them and produced
    0-128 snapshots/h against a 5k-45k norm -- 28 blind hours, 12.3% of
    the run, every stretch opening on a stream GAP burst and closing on
    the next reconnect burst. `stream_gaps` writes one `books` row PER
    SHARD with a shared `started_at` (14 rows over 15:07:37-15:08:22Z at
    the 10-29 restart); the shadow reads them across several 20s polls
    and `replay_snapshots` called `replayer.invalidate()` -- every book
    -- for each one, so each poll's copy of the gap wiped the books the
    previous poll's reconnect images had just re-seeded, and only the
    shards whose images landed in the LAST poll survived. Before the
    10-23 20x expansion a burst fit one poll and this never bit. Fixed:
    `invalidate(before=started_at)` keeps a book whose image postdates
    the break (red-verified). The second half, FIXED 2026-11-02 08:15Z
    run: a single shard's reconnect (11-01 03:52Z, two rows) wiped the
    other 13 shards' books until THEIR shards reconnected (6h blind that
    night) because the gap row carried no shard, though the stream
    encodes it in `sid` (`shard * 1_000_000 + 1`, 14 live values). Now
    `stream_gaps.shard` (nullable; `ALTER TABLE ... ADD COLUMN IF NOT
    EXISTS` at store open, five-field sidecar lines drain as NULL) is
    stamped by every per-connection row (`reconnect`, `seq_reset`,
    `seq_gap`, `clock_step`) and `BookReplayer.invalidate(shard=)` wipes
    only the books whose image that sid prefix archived; a NULL row
    (`daemon_start`, trades, pre-11-02) still wipes every book. Only the
    shadow selects the column; `run_l2`/`divergence`/`queuescore`/simui
    keep the two-tuple read = the conservative channel-wide wipe. Cost of
    the chase: one
    ad-hoc `sid` census over 20 minutes of `book_events` was a full scan
    and held `hyxstream.duckdb` 60.4s (streamd: 5 refused flushes,
    318k rows pending, 0 spilled) -- an unindexed window on a 1.48B-row
    table is a scan whatever the window says. And the promote that
    shipped the fix OOM-killed the new run at boot in 12s under the 1G
    cap (the seed walks every book event since the last `books` gap --
    12.5h / 4.07M rows on this archive), with `Restart=always` set to
    re-run the same seed every 30s (#112's shape); bridged with a
    `--runtime MemoryMax=3G`, then pinned in the unit (anon 99 MB, file
    2.1 GB at the seed). Classification: design (global invalidation
    with per-market recovery), instrument (rows counted as samples),
    ops (a scan priced as a window; a cap sized before the 20x archive
    re-measured only when a restart finally reached it).

154. **2026-11-03 04:15Z, read 09:05Z -- a venue retired an API and the sweep
    filed the day as `errors: 0`: a fault class that is RECORDED but never
    COUNTED AGAINST THE OUTPUT is invisible exactly when it becomes total.**
    Polymarket retired Data API v1: HTTP 410 `{"error": "Data API v1 has
    been retired", "migration": ".../v2/"}` on every `/trades` request
    (v2 is `/v2/trades`, filter `condition=` -- `market=` is a 400 --
    cursor-only paging -- `offset=` is a 400 -- `limit` <= 1000, a
    `{data, pagination}` envelope, snake_case rows; probed live and read
    from `/v2/openapi.json`). The 04:15Z poly sweep's 7,871 tails all
    stopped at 0 prints, it archived 0 trades against 860,606 the day
    before, finished in 255 min against a 420-463 band (the trade leg WAS
    the missing ~160 min), and its done line said `errors: 0` -- by the #81
    decision, which made a tail stop a recorded absorber case rather than
    an error. That decision was measured on ~80 stops a day of 429/408 and
    is right for them; its remedy (the next sweep re-fetches the tail)
    cannot work when every stop IS the endpoint. QA was blind in the same
    direction: `poly prices fresh` reads a different endpoint and stayed
    green, and `qa_poly_tail_absorbed` excludes stops younger than its
    grace, after which a re-visit returning 0 prints against 0 archived
    would have read as absorbed (#98: the absorber's own detector cannot
    see an absorber-wide failure). The only witness was the band, from
    the side nobody alarms on: a run a third UNDER its wall budget. Fix:
    `trades_tail` speaks v2, the contract pinned by tests (path,
    `condition`, no `market`/`offset`, cursor until `has_more` is false,
    `data: null` is the end of the tape and not a stop, the 3,000-print
    cap now ours because v2 pages past v1's server cap); `poly_trade_row`
    reads both casings and renders an integral `size` as v1's JSON did,
    so the daily re-fetched overlap dedupes against 135M v1-keyed rows
    instead of landing twice; and QA gains `poly trade tail fresh (< 20h
    old)` (`POLY_TRADE_TAIL_FRESH_H`; a clean day reads 1.5-6h at 10:00Z
    because the open segment is fetched first, one dead run reads ~25.5h;
    red-verified at 25.5h, green at 6h). The first budget shipped was 36h
    on arithmetic that added a day -- the 10:03Z QA then PASSED the dead
    run at a measured 25.6h, a detector one cadence late, and the same
    pass tightened it: a staleness budget wider than the writer's cadence
    cannot see the first missed write.
    Smoke-tested live: 1,000 prints for one market, 0 stops, ids in the
    v1 rendering. Rule: **a recorded fault class needs a reading of its
    TOTAL against the run's output beside its count -- stops equal to the
    markets tailed, or zero trades from a run that fetched tails, is a dead
    endpoint whatever `errors` says -- and a run that beats its wall band by
    a third is as much a finding as one that breaches it: read the band
    from both sides.**
    Follow-up 2026-11-04: the status column `trades_tail` records "because
    the classes have different remedies" had NO READER -- the ledger held
    only 429/408 for 58 days and then 7,871 x 410 and nothing compared the
    two. `qa_poly_tail_stop_classes` now fails on any class outside the
    measured set and on a count past the measured band (1,000/day; worst
    clean day 446). An instrument that records a field "so the classes can
    be told apart" is unfinished until something tells them apart.

155. **2026-11-04 08:15Z -- the poly ETA weighted today's remainder by the
    DEAD run's walls: an instrument whose baseline is "the latest run" reads
    a failed run as a baseline, and the failure that produced it was in a
    ledger the instrument never opened.** `prior_market_wall` took each
    market's latest `poly_sweep_log` wall inside 30h -- on 11-04 that was
    the 11-03 run, whose 7,871 tails all stopped 410 (#154), so every wall
    was the prices leg alone: 243 min summed against 378-398 on 11-01/11-02,
    p90 1.26 s vs 4.6-5.0 s. The pace scale, meant to absorb a flat rate
    difference, opened at x3.41 and walked to x1.78 by 6,400, because the
    missing tail is not a flat share of the wall (the open, trade-heavy
    markets lose the most and run first), so the line read LOW the whole
    leg (`~256 min left` at 6,000 against `~475` at the window rate; the
    done line settles which). Nothing broke: the ETA is advisory. The
    shape is the finding: the sweep already RECORDS why 11-03 is not a
    prior (`poly_tail_stops.status`), QA had just learned to read that
    column (770d184), and the ETA loader stood one table over reading the
    walls as if every run were the same kind of run. Fix: `load_prior`
    walks the lookback back a day at a time past any day whose stop ledger
    carries a class outside the absorbed {429, 408} (the set now owned by
    the sweep, imported by QA -- one definition of "a clean run") and names
    the refusal on the line (`11-03 refused: 7871 x 410`); with no clean
    run in 7 days it falls back to the tagged mean rate. 4 tests, the
    refusal arm red-verified by a mutant that refuses nothing. Rule: **a
    baseline chosen by RECENCY inherits every failure mode of the run it
    picks; before weighting by "the previous run", ask what record says
    that run was the kind of run this one is, and read it -- the ledger
    that disqualifies a run usually exists already, written for a
    different reader.**

156. **2026-11-04 08:15Z run, read 09:05Z -- the archive's disk headroom was
    judged against OUR floor while the host's binding threshold was another
    tenant's, three times higher, and the host had been thrashing on it for
    two hours in no line of ours.** `/` is one btrfs for everything on this
    box: the archive, the reflinked backups, the siblings' lakes (hylshi
    family 122 GB modified in 30h), Steam (375 GB), and the kubelet's image
    store. The kubelet evicts pods on `ephemeral-storage` and runs image GC
    above `highThreshold=85`%; the filesystem crossed it at 07:16Z and by
    09:05Z the kubelet had logged 196 reclaim attempts, evicting and
    re-admitting argocd pods in a loop with cilium tearing endpoints down --
    and at 08:41-08:47Z every websocket the stream held (7 kalshi book
    shards, kalshi trades, polymarket) dropped with no close frame, 17 GAP
    lines, the first reconnect burst in 24h (correlation only: the loop ran
    on after the sockets settled, so the mechanism is unproven). QA's
    `archive disk headroom` read `free 381 GB` against a 90 GB floor and
    called it 5 days; the collector's 5-min `fs_free_b` fell 419 -> 289 GB
    over the 30h and nothing read it against 15% of the device (~285 GB).
    The RAM half of this rule was written three days earlier (#152, HOSTMEM:
    "the tenants you did not think of are the ones outside the workspace");
    it was applied to the memory and not carried back to the disk it came
    from. Fix: the digest's `HOSTFS` line -- free/size/used% from `statvfs`
    on the archive directory, the window's kubelet eviction attempts with
    the resource and first/last time, and the SIGNED distance to the
    kubelet's own threshold (`ABOVE the kubelet's threshold by 12 GB`);
    first reading 09:50Z `288 GB free of 1,999 GB (85.6% used) | 24h: 196
    kubelet eviction attempt(s) on ephemeral-storage, 11-04 07:16Z ->
    09:05Z; image GC: usage 86% vs high 85%`. 4 tests, the count
    red-verified by a mutant that records no reclaim. The lever is the
    USER's (what to delete on a shared disk is not an autonomous call):
    our own largest exclusive term is `raw_frames` at 169 GB / 14 days.
    Rule: **a headroom floor is the TIGHTEST tenant's threshold on the
    shared device, not the floor this project needs -- and when a host-wide
    rule is written for one resource (RAM, #152), apply it to every shared
    resource the same day, starting with the one the rule was first learned
    on.**
    Follow-up 2026-11-06 02:40Z / 03:30Z: the line carried a DISTANCE (GB
    to the threshold) and no TIME, and the user acts on the time. Now
    `host_fs_line` ends with a pace clause from the collector's own 5-min
    `fs_free_b=` field over 24h, read as HOURLY FLOORS with a 10% reset and
    median-of-three endpoints (the first cut's 1 GB reset is #161).

157. **2026-11-04 14:15Z -> 2026-11-05 02:15Z -- three consecutive autoloop
    runs were filed as launcher CRASHES (`RECENT hyxlab-autoloop.service 3x
    in 24h ... exit-code/1 x3`) while nothing in the repo had broken: the
    box's Claude OAuth session had lapsed.** Each run printed one line,
    `Failed to authenticate: OAuth session expired and could not be
    refreshed`, and exited 1 at the first `claude -p` call, 0.4 s of CPU;
    18 hours of the ladder (the 11-04 poly done line, the 10:00Z QA read,
    the kalshi done line) went unread and no status entry says why. The
    usage-limit refusal had been given exactly this treatment on 2026-10-24
    (sentinel in the kept output -> exit 75, the refusal named as a USER
    item), and the comment above that code said "nothing in this repo can
    fix a usage limit" -- true of a login too, and the working mode's own
    text names "a user-only credential" as the one thing a pass stops FOR
    and NAMES. Nobody asked what else `claude -p` can refuse with. Fix:
    `scripts/autoloop.sh` greps the kept output for the auth sentinel as
    well (`Failed to authenticate|OAuth session expired|Not logged in|run
    /login`) and exits 75 with `claude REFUSED (expired credential, a USER
    item: re-authenticate claude on this box -- no pass can; the timer is
    the retry)`; `tests/test_autoloop_budget.py` drives the real script
    against a fake claude that prints the venue's line; shipped by RENAME
    while PID 1099938 (this run's own launcher) held the old inode (#123).
    Classification: `incomplete-generalisation` -- a refusal class was
    handled by its first instance rather than by its SHAPE (child exits 1
    with a one-line reason the repo cannot act on). Rule: **when a child's
    exit status is overloaded (1 = any failure), enumerate the REASONS it
    prints for the ones that are not yours to fix, and file each as the
    user item it is -- the digest's RECENT line reads `exit-code/75` as a
    skip and `exit-code/1` as a crash, and a crash is what the next pass
    will spend its budget chasing.** Corollary: an expired credential
    cannot be detected by the pass it blocks; only the launcher sees it,
    and only the journal/digest carries it to the user.

158. **2026-11-05 09:56Z -- this pass held `hyxstream.duckdb` for 88.2 s
    from an ad-hoc read-only attach and cost `collector.streamd` a 78.2 s
    stall (6 failed flushes, 16,311 rows pending, 0 spilled, 0 lost).**
    The attach was the right helper (`store.held_attach`, ledgered, hold
    measured at the holder) and three of its four queries were bounded
    reads of the new EXP-2007 tables (~0.2 s); the fourth was a
    `max(recv_ts)` + filtered `count(*)` over `book_events` -- 6.86 BILLION
    rows, no partition, no limit -- added to "see that books still land".
    The stream's own stats line already carried that answer
    (`kalshi_books_events` rising), and the heartbeat table I had just
    opened was BUILT to carry it (`alive` TRUE on 147 of 240 book-minutes).
    QA's 10:00Z `streamd flush stalls` check named the holder exactly
    (`held by hyxlab-autoloop.service pid 1922676, hold >= 62s`), and the
    holder's own reading (88.2 s) is the longer one, as #92/#103 say it
    must be. Classification: `unbounded-adhoc-read` -- the #102 rule
    ("know that you are buying that exclusion now") was followed for the
    attach and forgotten for the query inside it; the cost of an attach is
    the cost of its LONGEST query, and a full-table aggregate on the live
    stream archive is never cheap. Rule: **an ad-hoc read of the live
    stream archive carries a bounded predicate on `recv_ts` (or reads a
    table that is small by construction) -- never `count(*)`/`max()` over
    `book_events`/`stream_trades`/`stream_ticker`; and when the question is
    "is data landing", read the daemon's stats line or the heartbeat table,
    which exist so that nobody has to attach.** Also: DuckDB's `now()` is
    the box's LOCAL clock (CST) against naive-UTC `recv_ts`, so the
    `now() - interval 15 minute` count returned 6 hours of rows (90.7M) --
    a second reason the number was worthless.

159. **2026-11-05 14:40Z -- QA's headroom model called `data/raw_frames` a
    PLATEAU one day early, and the writer's first production prune had no
    journal line to land in.** `qa._raw_frames_growth` returned 0 growth at
    `held >= RAW_RETAIN_DAYS` (14), but `RawFrameWriter.prune` removes a
    day directory only when `name < cutoff` with `cutoff = today - 14 d`:
    the directory dated exactly 14 days ago STANDS until the next day, so a
    full window is 15 directories (14 closed + the running day). Read live
    on 11-05 with 14 held: the 10:00Z line said `0.00 raw_frames (14 of 14
    days held, plateau)` while the 11-06 day (~15-17 GB, the per-day band
    12-19 GB over 10-24..11-04) still had to land before the first prune on
    11-07 -- on a disk the same line dated 3 days from full. And the prune
    itself was unobservable: the writer counts `errors`/`last_error`/
    `pruned` on its own thread and never raises, and `streamd` never called
    `raw.stats()` -- neither stats publisher carried a raw field, so a
    15 GB `rmtree` that failed (or succeeded) would have printed nothing
    (the #54 rule: the line's absence is the only proof there is, and
    there was no line to be absent). Classification: `model-boundary-off-
    by-one` + `uninstrumented-cleanup`. Fix: `rawframes.held_day_dirs`
    names the plateau (retain + 1), the QA model plateaus there and the
    label says `N of 15 day dirs held`; `Daemon.report_stats()` merges the
    writer's counters (+ `raw_last_error`) into both stats publishers.
    Regression tests red against both reverts; the prune walked on the
    live calendar (11-06 keeps 10-23, 11-07 removes it). Rule: **a model
    of a retention window reads the pruner's comparison, not its constant
    -- an exclusive cutoff holds N+1; and a cleanup that counts its own
    errors is instrumented only when a publisher renders the count.**
160. **2026-11-05 20:45Z -- QA's headroom burn would have netted the user's
    +339 GB deletion into twelve days of samples and printed 30 GB/day
    against a ~70 GB/day burn on both sides of the step.** `qa._fs_burn` is
    the MAX rate over every day-old sample in a 14-day window -- built so a
    step UP in the burn shows from its first day (#139 era). The mirror
    step, a rise in FREE space, has the opposite effect under the same max:
    every sample older than the deletion carries `(then_free - free) / age`
    with the deletion subtracted, and the max among them is the oldest,
    most-diluted one. Simulated on the real series for the 11-06 10:00Z run
    at 565 GB free: `29.7 GB/day over 12.0d`, horizon 19 d; the pre-step
    line read 70.18 and the post-step pace is the same tenants. Verdict
    unaffected (FAIL either way), the printed burn 2.3x optimistic for a day
    -- and the one day the line reads first after a USER cleared the disk is
    the day it is read. Two more in the same lens: (a) the live reading is
    appended to the series AFTER the rate is taken, so a reset keyed on the
    series alone cannot see a rise that landed since the last sample -- the
    first implementation here missed exactly the 11-06 case, caught by
    simulating that run against the real file before shipping; (b) `age <
    1.0` dropped the youngest sample when the run started seconds before
    yesterday's did (the 11-03 line read its live pace `over 2.0d` with a
    day-old sample present). Classification: `asymmetric-step-handling` +
    `instrument-blind-to-its-own-latest-reading`. Fix: samples before the
    youngest rise above `DISK_RISE_RESET_FRAC` (10% of the earlier point;
    the 11-02->03 image GC's +6.7% stays noise) do not vote, with the live
    reading as the series' youngest point; the line says `series reset by
    a +N GB rise Xd ago`; a day old is a day old to within 5 min of timer
    jitter. Mutants red on all five tests. Rule: **a max over a window
    assumes the quantity is monotone inside it; name the step in the
    OTHER direction and restart the window there -- and a rate taken
    against a series that is written after the read must include the
    reading as the series' last point.** Class swept the same pass (reports.md
    rule), the other window readers in `qa.py`: `_rotation_growth` is
    first-vs-last over slot sizes of archives nothing deletes from (no
    `DELETE`/vacuum in streamstore/store, slots 122 -> 201 GB monotone
    10-30..11-05) and is printed beside the measurement, never over it;
    the sweep-shrink tripwire's prior-10d max is the baseline a one-day
    enumeration spike only RAISES (the conservative side, absorbed by the
    0.75 ratio by design); the batch budget's per-unit max wall is the
    verdict's worst case by intent and a step DOWN is re-measured as a new
    band (ops.md). One instance, three reasoned.

161. **2026-11-06 02:40Z -- the HOSTFS pace clause shipped against ONE
    favourable window.** The first cut reset the pace at any hourly floor
    rising by more than 1 GB ("a floor cannot be raised by a temporary, so a
    rise is a freeing") and was read once, on the 02:15Z line, where it said
    `burn 56.6 GB/day over 6.4h since a +30 GB rise, threshold in 4.9 d` --
    a plausible number, promoted and pushed. Replayed over the previous 72h
    at three-hourly checkpoints, the same rule read `unresolved` at 18 of 24
    (post-reset spans of 0-3.3h), because the disk is FREED 2-25 GB several
    times a day -- 22 floor rises above 1 GB in 96h: kubelet image GC under
    its eviction loop, backup slots rotating, spills -- and each one
    restarted the clock. Those frees recur, so they belong in the NET burn
    the horizon needs; only a deletion (QA's 10% rule, #160) should reset.
    With that rule the replay resolves at 20 of 24 and reads 47-99 GB/day
    around QA's daily ~70 -- and its blind side is now written on the line
    (a sub-10% deletion inside the span reads as a small/negative net for
    ~12h, so the clause carries the largest in-span floor rise). The 1 GB
    choice was the #93/#160 lesson applied too eagerly: a rise IS not a
    burn, but neither is every rise a reset. Rule: **a new instrument is
    read against the window it will LIVE in before its first number is
    published -- replay it over the last 72h at the cadence the digest is
    read at, and count how often it says nothing. One reading that looks
    right is the instrument's own favourable sample.**

162. **2026-11-06 08:30Z -- the HOSTFS pace clause read the hour's MINIMUM
    as the churn-free reading; the churn is dips, so the minimum WAS the
    churn.** The premise was right and written down twice ("a temporary file
    can only LOWER a free-space reading") and the conclusion drawn from it
    was inverted: if temporaries only lower the reading, the sample with the
    FEWEST temporaries is the hour's MAXIMUM, and the minimum is the moment
    the most of them existed. The design pictured the churn as momentary
    RISES (the test fixture ADDED 35 GB to samples and asserted the floor
    stood), because the raw series "rises 1-35 GB between consecutive
    samples" -- true, and every one of those rises is the END of a dip.
    Measured 2026-11-06 over the same 96h / 1,151 samples: in the sweep
    hours free space goes 15-30 GB down and back inside 5-15 min (05:21
    569.9 -> 05:30 551.8 -> 05:40 564.9 GB; 07:06 562.0 -> 07:30 535.8 ->
    07:35 552.8 -> 07:45 532.6 -> 07:55 548.4), the same hours the day before
    (07:00 252.1 -> 07:10 242.8 -> 07:40 237.5 -> 08:06 242.5), no sample
    above the trend between its neighbours; intra-hour max-min is 14-28 GB
    at 01, 02, 05, 07, 08, 09Z and ~2 GB (one hour of burn) at 19-23Z.
    Hour-to-hour, minima moved with sd 10.6 GB and maxima 4.9; the 07Z
    minimum sat 41 GB under its neighbours' and the maximum 2.3; of the "22
    floor rises above 1 GB in 96h" that #161 counted as recurring frees, the
    ceilings show 5. Over a full 24h span the two agree within ~5 GB/day
    (both endpoints sit in the same hour-of-day, so the churn cancels), which
    is why the first-day readings looked right; at the short post-reset
    spans the clause exists for, the minima read 132 and 103 GB/day where
    the maxima read 85 and 70 around QA's ~70. A second wart surfaced in the
    rewrite: the endpoint took the median of the three TIMES and the median
    of the three VALUES separately, so with a low middle hour it paired one
    hour's value with another's instant and the span was off by an hour --
    the endpoint is now the median ELEMENT. Fixed in `collector.health`
    (`hourly_ceilings`; ops rule rewritten). The dips themselves are not
    attributed: nothing of ours (`*.duckdb.tmp` 12 KB, no file >300 MB
    written in 40 min under /home) -- a 15-min sampler of the sibling's lake
    and research dirs and /tmp was flat; the writer is in a root-only tree
    (kubelet images / container layers) or gone before `find` runs. Rule:
    **when a statistic is chosen to suppress churn, name the SIGN of the
    churn from the raw series first -- a dozen of its jumps, by eye -- and
    then say which extreme the churn can reach. A true premise ("can only
    lower") has two conclusions; the fixture that adds where the world
    subtracts is green against the wrong one.**

163. **2026-11-06 15:15Z -- the HOSTFS line took the kubelet's threshold
    from the kubelet's JOURNAL, and the kubelet logs the threshold only
    while it is ABOVE it.** `parse_kubelet` read `highThreshold=85` off the
    latest `image_gc_manager` line in the 24h window, and that line exists
    only while usage is over the high threshold; the 11-05 14:11-14:21Z GC
    lines aged out of the window at ~14:25Z today and the pace clause fell
    through to its other branch: the 15:15Z digest read `kubelet quiet (0
    eviction attempts) | pace: net burn 29 GB/day ..., full in 18.5 d` with
    the threshold -- 85% of the device, 234 GB away -- 8.1 days out. The
    instrument built for #156 ("the host's binding limit was in no line of
    ours") lost that limit exactly on the days it exists to count down, and
    kept it only while the host was already evicting: the #100 shape (a
    detector that selects on who was alive to write the row) on a config
    constant. The threshold is CONFIGURATION, not an event:
    `imageGCHighThresholdPercent` / `imageGCLowThresholdPercent` in
    `/var/lib/kubelet/config.yaml` (world-readable here; this box's file
    sets neither, so the kubelet's documented defaults 85 / 80 apply, which
    is what every logged line said). Fixed in `collector.health`:
    `read_kubelet_config` carries the configured pair into
    `KubeletPressure`, the line reads the logged threshold when the window
    has one and the configured one otherwise (`image GC: high 85% configured
    (no GC line in 24h) -- below the kubelet's threshold by 234 GB`), and
    makes no claim when there is neither; the live line now reads
    `threshold in 8.1 d`. Rule: **a limit read off a log line is known only
    while the thing is logging, and a threshold is logged only on the wrong
    side of it. Read a limit from where it is SET; let the log confirm it.**

164. **2026-11-06 20:30Z -- the raw-frames term of QA's disk model called a
    full retention window a PLATEAU, and the prune it was counting on
    frees nothing on this host.** `qa._raw_frames_growth` returned 0.0
    once `held_day_dirs(14)` = 15 directories stood, reasoning that from
    then on every day the writer adds is paid by the day the prune
    unlinks; the 10:00Z QA line read `0.00 raw_frames (15 of 15 day dirs
    held, plateau)` and summed the rotation model to 14.33 GB/day. The
    filesystem's own hourly ceilings fell 55-66 GB/day across the same
    day, and the stream archive's slot-to-slot growth (13.4 GB/day) plus
    `hyxlab.duckdb` (0.35) left ~45 unexplained. The sibling's own
    `tools/disk_ledger.py` names the mechanism in its docstring, and
    `stat` confirms it: every raw file is HARD-LINKED into the hylshi
    lake's archive (`st_nlink` 2 on 48 of 48 files in `2026-10-23`, the
    day the 11-07 first prune drops; nominal 429 GB for a 218 GB tree),
    so `unlink` drops a link count and 0 bytes. Raw frames are a
    ~17 GB/day permanent burn (until the lake's own retention), the
    model's largest term, printed as zero. The rest of the host's burn by
    the ledger's mtime bytes for the complete day 11-05: lake canonical
    8.1, partitions 4.9, rfq 4.7, worktrees 3.5, the sibling's backups
    4.7, Steam 2.0 -- ~62 GB/day in all, matching the ceilings. Fix:
    `_raw_frames_growth` stats the OLDEST held day (the prune's next
    victim) and keeps the newest complete day's bytes as the rate while
    any of its files is linked elsewhere, returning the linked count so
    the label says `oldest day hard-linked x48, the prune frees nothing`;
    2 tests red-verified by a mutant that drops the clause. Rule: **a
    retention plateau is a claim that the delete FREES the bytes, and
    `unlink` only ever promises to drop a name. Before modelling a
    rotation as net zero, `stat` the file the rotation will drop and read
    `st_nlink` -- a second link is another tenant's copy, charged to
    nobody.** Corollary to #139's reflink rule from the other side: there
    a shared extent made a full-size copy nearly free; here a shared
    inode makes a delete nearly free, and both are invisible to `du`
    and `stat -c %s`. The ops bullet on #159's 15-directory plateau is
    amended rather than replaced: the count is right and the plateau is
    not.

165. **2026-11-07 02:40Z -- QA's disk-headroom horizon counted days to a
    FULL disk for 13 days after the kubelet proved the disk fails at 85%
    used.** #156 (11-04) found the host's binding limit -- the kubelet's
    image-GC high threshold, ~300 GB free on this 2 TB device, evictions
    above it -- and built the digest's `HOSTFS` line to read it; #163
    (11-06) made that line read the threshold from the kubelet's config.
    QA's `archive disk headroom`, the DAILY record and the check that
    `#156` itself quoted as reading `free 381 GB` and 5 days while the
    kubelet evicted, was left computing `days = free / burn` to zero
    bytes free: this morning's line read `38 d to full` against a disk
    the kubelet will start evicting on in ~7 d at QA's own-tenant burn.
    The FAIL verdict hid it -- the check was already red on the 90-day
    floor, so the wrong horizon cost nothing visible -- which is the
    #104 shape: a defect under a standing failure is invisible until the
    failure clears. Fix: `qa_disk_headroom` takes `kubelet_cfg`, reads
    the configured high threshold through `health.read_kubelet_config`
    (the digest's source; a local import, since `health` imports `qa`),
    and the horizon is the nearer of days-to-full and
    days-to-threshold, both printed (`16 d to full, 7 d to the kubelet's
    85% threshold (209 GB above)`, live dry run 02:35Z); the not-filling
    arm fails when usage is already PAST the threshold (the kubelet
    evicts on the level); no readable config prints `no kubelet config
    (horizon to full only)`, never a silent 85; one `_kubelet_clause`
    renderer for both arms (#95). 5 tests; the two verdict branches
    red-verified by mutant, each landing checked with `cmp`. Rule: **when
    an instrument learns the binding limit of a shared resource, every
    reader of that resource that publishes a horizon must be re-bounded
    to it the same pass -- the digest's new line and the daily record's
    old `to full` are two readers, and the record is the one a reader
    months later sees.** Mirror of #156's own rule ("the tightest tenant")
    applied to the second reader it named and did not fix.

188. **2026-11-08 04:50Z -> 2026-11-13 02:40Z -- the raw-frame files this lab
    writes were being rewritten in place by another tenant for five days,
    and every byte comparison in the digest read the rewrite as traffic.**
    The sibling's `hylshi-raw-frames-recompress-d1` (EXP-2248, hourly timer,
    `zstd -19 --long=27`, "replacing every hard-link name with one verified
    inode") re-compresses each CLOSED day of `data/raw_frames` -- our
    directory, not only the lake's copy -- keeping the name and the mtime,
    so `ls`, `stat` and our own `st_nlink` reading all look untouched.
    Found only because the free-space series had sat at 324-327 GB for 15 h
    against a ~30 GB/day burn and the journal was grepped for whoever was
    freeing it. By 02:32Z it had rewritten 10-24..11-08 (16 days; e.g.
    11-08 22.3 -> 9.9 GB, 11-07 23.9 -> 10.7; ticker -71%, books -47%,
    trades -32% per file), ~3 days per day, catching up to its designed
    D+1. Nothing in this repo's wiki, rules or code mentioned it. Cost to
    our readings: the `RAWFRAMES` line compares bytes across days, and the
    02:15Z digest printed `same hours 7 d ago 0.9 GB: total +124% (books
    +77%, ticker +234%, trades +42%)` -- 11-06 had been halved; the 7-day
    median was one rewritten day from naming a false STEP on every channel
    every day from here on. And the flat disk the last two runs recorded as
    good news is this job working through a backlog: ~35 GB more to free on
    11-09..11-12, then the burn resumes. Our own reader is unaffected
    (stdlib zstd decodes a 2^27 window by default: 398 MB of trades in
    0.3 s, 156 MB RSS, checked). Fix: `health.zstd_window_log` reads six
    bytes of each file's frame header; a file declaring window >= 2^27
    (`RAW_REWRITTEN_WLOG`; the writer's level 9 declares 2^21-2^22, pinned
    by a test that runs the writer's own level) is `rewritten`, a rewritten
    day is left out of the baseline median and counted on the line, and a
    rewritten newest day or reference hour says NOT COMPARABLE instead of
    a percentage. 4 tests, 3 red against a mutant whose landing was checked
    with `cmp`. Second half, 02:52Z, because that fix alone decays: at the
    job's designed D+1 the newest complete day is itself part-rewritten
    and the line would mostly say NOT COMPARABLE. `collector.rawsizes`:
    the 5-minute collector appends each closed hour file's size to
    `data/raw_frames_sizes.jsonl` the first time it sees it as the writer
    left it (a stat and six bytes per unledgered file, after the cycle
    line, outside every lock, never fatal), and the digest counts a
    rewritten file at its ledgered size -- only a file rewritten before it
    was ever ledgered is still named. Seeded by hand the same hour: 404
    files still as written (11-09..11-13, the tail of 11-08), and 948
    already-rewritten files of 10-30..11-08 from the job's own journal
    lines (`A -> B bytes`), each accepted only where B equals the file's
    size now. All 15 held days read comparable; the line that said `same
    hours 7 d ago: total +124% (ticker +234%)` says `+0% (books -1%,
    ticker +2%, trades -4%)`. 7 tests, 4 red against three mutants, landing
    checked with `cmp`. QA's headroom `raw_frames` term (03:07Z) reads the
    newest complete day from the same ledger -- as written, the
    conservative side, where bytes on disk mid-rewrite would read anywhere
    down to half -- and prints the MEASURED at-rest share beside it
    (`_raw_frames_at_rest`: x0.48 over 948 rewritten files); the rate is
    deliberately not discounted, since the discount is another tenant's
    job continuing to run. Rule:
    **bytes on disk measure the wire only while nobody rewrites the file,
    and a file under a path you own is not thereby a file only you write --
    a hard link is a second owner with a pen. Before differencing file
    sizes over time, ask what else may have changed them, and read it from
    the FILE (a header, a checksum), never from its timestamps: a careful
    rewriter preserves those. And a resource that stops burning for no
    reason you know is a finding to chase the same day, not a line to
    record as flat.** (The previous run's four reads said `flat` four
    times.)

187. **2026-11-11 -> 2026-11-13 02:32Z -- the largest tenant on the shared
    disk was listed at half its size, by the enumeration command the ops
    rule prescribes.** The #175 candidate list carried `hylshi-lake 201 GB
    nominal ... not priced`, and this pass's first read said 230G. The lake
    is 406 GB on disk. One `du` invocation counts a hard-linked inode ONCE,
    under whichever argument reaches it first: `du -sx -BG /home/devs/*
    /home/devs/.local/share/*` walks `workspace/` (and so this repo's
    `data/raw_frames`) before the lake, and the lake's second link to those
    files is then free. Measured 02:30Z in one call: `data/raw_frames` 155G,
    `hylshi-lake/raw/raw_frames` 41G; with `-l` (count links every time)
    155G and 194G. The opposite instrument errs the other way:
    `btrfs filesystem du` reports a hard-linked file as EXCLUSIVE under
    both names (one inode owns the extent -- `raw_frames/2026-11-10` reads
    21.2 GB exclusive in this repo AND in the lake), so this repo's
    185 GB "exclusive" contains 164 GB that deleting our name alone would
    not free. Reflinks and hard links are different sharing, and each tool
    sees only one of them. What the tree actually holds
    (`find -printf '%n %s'`): 21 day dirs since 10-23, 208 GB, 164.0 GB
    co-held with our 15-day window (`st_nlink` 2), 44.0 GB the seven days
    our prune already unlinked -- kept on purpose by the sibling's hourly
    `ops/lake/raw_frames_link.sh`. Rule: **a size is a claim about what a
    deletion frees, and that depends on who else names the bytes. Enumerate
    tenants with `du -l` (every tenant at its own full size), then price a
    deletion by link kind: `btrfs filesystem du` exclusive for reflinks,
    `find -links 1` for hard links -- and never read a multi-argument `du`
    row as a tenant's size.** Two smaller slips in the same pass, both
    caught: the status entry was stamped 02:50Z from an estimate at 02:18Z
    and `tests/test_status_stamp.py` refused the promote (the gate working
    as built); and four sizes were copied from `du -BM` under a GB label,
    corrected in the entry. No code moved for this one: QA's raw term
    already reads `st_nlink` (#164) and prices only the backups by
    exclusive bytes.

186. **2026-07 -> 2026-11-12 20:32Z -- the shadow dropped any coverage gap
    whose row landed a poll ahead of the next event.** `replay_snapshots`
    applied a gap only when an event at or after its start flowed through
    the SAME call; `ShadowRunner._read_new` reads gap rows by an
    `ended_at` cursor and advances it past every row it read. So a gap
    row read with an empty batch (or one whose events all predate the
    gap's start) was read once, applied never, and the next poll's delta
    replayed onto the pre-gap book -- a top of book that never existed,
    stepped through the sim. Reproduced on synthetic archives: the same
    gap and delta give 0 snapshots in one poll and `[0, 1]` when the gap
    row is flushed one poll earlier. `simui.session._due_gaps` had the
    contract written down ("gaps stay pending until that happens") and
    kept its own pending list; the shadow, the only 24/7 caller, did not.
    Found while checking whether the poll period (#169's named lever,
    20 s -> 60 s) is an outcome parameter: it was, through this path --
    where the batch is cut decided whether a gap was honoured. Fix:
    `replay_snapshots` applies every unreached gap when its events run
    out (`invalidate(before=start)` spares images newer than the start,
    so this equals applying it ahead of the next batch's first event and
    a re-offering caller wipes nothing twice); one-shot callers
    (divergence, run_l2, queuescore) are unchanged by construction. 2
    tests (`tests/test_hyxlab_bookreplay.py`, `tests/test_hyxlab_shadow.py`),
    both red against a mutant whose landing was checked with `cmp`.
    **Production exposure is NOT measured and is probably small:** it
    needs a book-gap row with no universe event at or after its
    `started_at` in the same poll, then a delta before a fresh image.
    The run's gap table (one read-only look, `stream_gaps` only, 2.2 s
    hold on `hyxstream.duckdb`) holds 513 `seq_reset`, 354 `reconnect`
    and 10 `daemon_start` book rows since 11-03 and no `dead_air`; a
    per-shard row normally shares its flush with other shards' events,
    and a reconnect re-images its markets. Not counted against the
    archive (it would take a bounded `book_events` scan per gap row).
    Live at the shadow's NEXT restart: promote deferred it (panel 8 of 10
    days). Rule: **a function that consumes two streams and applies one
    only when the other advances has a contract every incremental caller
    must know -- and the caller that tails forever is the one that
    cannot re-offer. Before moving a daemon's batching parameter, prove
    the output is invariant to where the batch is cut; test the cut with
    the second stream's row on the far side of it.**

185. **2026-09-26 -> 2026-11-12 15:50Z -- the sweep's hold instrument
    published a worst hold nobody could place.** The done-side
    `attach_wait` line has carried `held N on hyxlab.duckdb ... worst X s`
    since #91/#95; over 11-05..11-11 the worst ran 64-73 s, with 106.8 s
    on 11-10 and 103.5 s on 11-12 -- and this pass first wrote that the
    11-12 figure was "the skip-untraded final burst" (50k `trades_swept`
    marks in one burst), then found 11-10's 106.8 s, a day BEFORE that
    code existed. A maximum over ~8,500 bursts with no timestamp is a
    number a reader can only guess a cause for, and the guess goes to
    whatever shipped last. Fix: `writer_burst` prints `[burst] long write
    burst: held hyxlab.duckdb 103.5s` when a burst holds past
    `LONG_BURST_S` (30 s, half the routine worst), from a `finally`, so the
    journal's own stamp and the series lines around it name the burst --
    for every `writer_burst` user (sweep, tradepass, breadth, backfills).
    One mutant red-verified (2 tests), landing checked with `cmp`. Not
    done: no reading yet; the first is the 11-13 06:10Z sweep. Rule: **an
    extreme published without the WHEN is an alarm with no address; when
    an instrument reports a maximum, it also emits the event at the moment
    it happens, or the first explanation offered for it will be the most
    recent change.** (#91's own rule, "measure at the holder", one step
    further: the holder must also say when.)

184. **2026-11-01 -> 2026-11-12 14:35Z -- the digest's `HOSTMEM` line said
    `0 kernel OOM kills` over a kernel journal holding 36 kills in the
    same 24 h.** All 36 were `Memory cgroup out of memory: Killed process`
    -- a cgroup at its own `memory.max`, here the sibling's
    `hylshi-{slot,loop}-testbomb-*` scopes at ~250 MiB each (deliberate, by
    the name) -- and `_KILLED_RE` anchors on the global sentence, `Out of
    memory: Killed process`, capital O. Excluding them from the HOST count
    is the line's design (#152: who did the host sacrifice); printing the
    count of one sentence under the name of the whole kernel is not, and a
    pass that greps the journal by hand (this one, `grep -ci oom`: 105)
    meets a digest that contradicts the journal. It hid nothing of ours
    today -- a hyxlab unit killed at its cap already shows as `OOM-KILLED`
    / `result=oom-kill` -- which is why it survived 11 days. Fix:
    `parse_kernel_oom(text, cap=True)` returns the other population, and
    the line appends `(+36 kill(s) at a cgroup's own memory.max, none a
    hyxlab unit; largest python 255 MiB anon in hylshi-slot-testbomb-
    ....scope)` -- nothing when there are none, the global half byte-for-
    byte unchanged (asserted). One mutant red-verified (3 tests), landing
    checked with `cmp`. Rule: **a count is named after the population its
    parser admits, not the one its source holds; when a regex selects one
    of two sentences a tool emits for one event, the line says which, or
    reports the other.**

183. **2026-11-12 14:15Z -- the first skip-untraded run's truncation was
    blamed on the wrong cap, in the journal and in `sweep_log`, and the
    line the prior pass told this one to read was never printed.** #179
    gave KXHYPE/KXHYPED two caps: the fetch budget (2,000 markets a request
    is spent on) and `UNTRADED_LIST_MAX` (50,000 listed). On its first
    production run both series stopped at the SECOND -- KXHYPE 50,390
    listed, 49,882 untraded, 508 fetched; KXHYPED 50,400 / 49,272 / 1,128
    -- and both `sweep_log` notes read `budget 2000 markets reached`, and
    both journal lines `TRUNCATED at 508 markets (per-series budget)`: the
    note's format string predates the second cap and `markets_truncated`
    is the OR of the two. A reader of the journal alone sees a series cut
    at a quarter of its budget, which is the shape of a bug. And the
    status page's NEXT asked for the journal's `N of M untraded by listing`
    lines, which exist only in the `sweep_log` note: confirming the ship
    took a read attach of `hyxlab.duckdb` while the sweep was writing it.
    The run itself was right (read-only, this pass): KXHYPE's watermark moved
    10-13 06:00Z -> 10-20 16:00Z and KXHYPED's 10-12 04:00Z -> 10-19 14:00Z,
    7.4 days of close-time each against ~10 h a run before; every one of
    the 508 + 1,128 fetched markets carries candles and an `ok` tape
    (2,821 and 17,097 trades), every skipped one is `listing_untraded`.
    Fix: the note names the cap that cut (`listing cap 50000 markets
    reached` unless the fetch budget did), a skip-untraded series prints
    its note to the journal, and the dispatcher's line says `fetched
    (per-series budget or listing cap)`. Red-verified by one mutant,
    landing checked with `cmp`. Rule: **when a stop condition becomes the
    OR of two limits, every sentence that names the reason has to be
    re-derived the same pass; and a ship's confirming read belongs in the
    journal line the ship prints, or the confirmation costs a hold on the
    file it is about.**

182. **2026-11-01 -> 2026-11-12 08:15Z -- QA's Kalshi maintenance window
    was a constant in UTC hours for a closure the venue publishes in US
    Eastern time, and the digest raised the closure as `DEAD-AIR` every
    Thursday.** `collector/qa.py` excused Thursday 06-10Z: the RECORD's
    bounds over 11 summer Thursdays, written 09-17. On 10-15 a pass read
    the venue's own schedule (`exchange/schedule`: Thursday sessions
    00:00-03:00 and 05:00-24:00 ET), wrote into data-pipeline.md that
    "after DST ends (2026-11-01) the closure sits at 08:00-10:00Z" with
    the reopen bleed outside the excuse, named 11-05 as the first
    Thursday to read -- and left the constant. That is #97's rule ("the
    same shape one level down is part of the fix, not a note") with a
    calendar on it: a prediction with a date and no code is a note that
    fires on a pass that has not read it. 11-05's pass re-derived the
    halt from three transports and recorded "the 06-10Z window has been
    OUTRUN" (again as a watch item); 11-12's did the same from the new
    STREAMFLOW line, which printed `DEAD-AIR 2 round(s) ... (4%, 4%)`
    fifteen minutes into a scheduled closure. The journal shows the storm
    moving with the zone: 10-29 (EDT) kalshi GAP lines in hours 07-08Z
    only; 11-05 (EST) in 08-09Z, reopen bleed in hour 10, none in 06. So
    since 11-01 the excuse covered an hour of OPEN market (a real 06-07Z
    Thursday outage would have been excused whole) and stopped at the
    instant the venue reopens. It cost no false verdict -- the 11-06 QA
    read `trades 0.6 min budgeted` -- which is luck in the size of one
    reopen, not a property of the window. Fix: the window is the
    published closure in `America/New_York` (03:00-05:00 local) plus an
    hour each side, which IS 06-10Z under EDT (the 71-slot calibration is
    untouched) and 07-11Z under EST (`qa.kalshi_closure_windows`); the
    digest judges every dead episode and dead tick against it and prints
    `VENUE-CLOSED ... -- inside Kalshi's Thursday closure 08:00-10:00Z
    (venue shut, QA excuses 07-11Z)`, keeping `DEAD-AIR` and the minutes
    outside for an episode that only overlaps. Red-verified by two
    mutants, landing checked with `cmp`: a fixed UTC-4 zone (3 tests
    red) and an overlap-is-enough excuse (2 red). Suite 2564 -> 2572.
    Not done: the closure hours themselves are still constants here, not
    read from `exchange/schedule` -- a venue that MOVES its closure is a
    different failure and would show as `DEAD-AIR` outside the window.
    Rule: **a window that excuses someone else's schedule is anchored to
    THEIR clock; bounds measured from the record are that schedule seen
    through one season. And a dated prediction about our own code is a
    work item for that date -- ship the change or a test that goes red on
    the day, never a sentence.**

181. **2026-11-10 -> 2026-11-12 02:26Z -- six status entries in three days
    were stamped with a time the clock had not reached, each fixed by its
    own `docs: correct ... timestamp` commit (2a81b7a, 021e65b, d7294d7,
    6562900, 7a4aff2, ea46d3e -- and ea46d3e's own "corrected" 02:27Z was
    written at 02:25:40Z, caught by this guard's ordering assertion on its
    first full-suite run).** Same slip every time: the entry's
    `Updated:` stamp was written from an ESTIMATE of how long the pass had
    run, never from `date -u`, and the estimate runs long (11-12: stamped
    02:45Z with a "02:35Z" measurement inside it, at 02:25Z by the clock;
    11-11: 03:40Z for 03:32Z). It matters beyond tidiness: later passes
    read a stamp against a unit's run time ("QA 10:00Z, entry 10:15Z") as
    proof of what the entry had seen, and #154 was a wrong-by-a-day age
    for the same reason -- arithmetic on a time nobody read. Five
    corrections were made by hand before this became a guard, which is
    the gotcha -> rule -> hook ladder skipped twice. Now
    `tests/test_status_stamp.py`: no `Updated:` stamp on the status page
    may be later than the clock (1 min slack), the newest entry is first,
    and a vacuity guard pins the header format; it runs at the stop gate
    of the pass that wrote the entry. Red-verified by a future-stamp
    mutant on the real page (landing checked with `cmp`). Rule: **a
    timestamp in a record is a reading -- take it from `date -u` in the
    same command that writes it, as every other number in an entry is
    taken from its instrument.**

180. **2026-11-11 20:52Z -- `promote.sh --defer=hyxlab-stream,hyxlab-shadow`
    restarted the stream it had been told to leave alone.** The #179
    promote moved `hyxlab/store.py` (one new method only the sweep
    calls), which is in the stream daemon's closure, so the pass deferred
    both daemons -- by bare name. The deferral compares full unit names
    (`",$DEFER," == *",$u,"*` against `hyxlab-stream.service`), so neither
    name matched, nothing said so, and the stream was restarted at
    20:52:38Z, its second restart of the day (the shadow was deferred
    only because the young-run guard adds it by its full name). Cost,
    measured: a clean stop (`final counts` printed, `raw_dropped 0`) and
    a 1 s start, then the boot `seq_reset` rows on every shard as
    designed -- a reconnect gap that bought nothing. The parser already
    refused unknown FLAGS before anything ran (EXP-2305); a flag whose
    VALUE names nothing was the same silent no-op one level in. Fix:
    a bare name gains `.service`, and a name with no unit file in
    `scripts/systemd/` exits 2 ahead of the suite and every systemctl
    call. Rule: **an option that selects by name must fail on a name
    that selects nothing; "accepted and ignored" is the worst of the
    three outcomes, and validating the flag is not validating its
    value.** 2 tests in `tests/test_promote_usage.py`, the refusal one
    red against the old script.

179. **2026-09-20 -> 2026-11-11 20:50Z -- KXHYPE and KXHYPED fell 14 h
    further behind every day for 52 days (704 h and 730 h on 11-11) while
    the fix that was being scheduled, a budget raise, could not have
    recovered them; and the reading the choice was gated on was
    contaminated by another series' catch-up.** Two errors of the same
    kind. (a) The 21:00Z/21:25Z 11-10 entries priced three options by
    their DAILY cost (raise to 8,000: +65 min/day; skip-untraded: -45;
    exclude: -50) and wrote the rule "raise if the 11-11/11-12 walls
    return to the 645-739 band, else skip". The raise was never priced by
    its time to RECOVER: 8,000 fetched against ~6,770 listed a day closes
    a 704 h backlog at ~3-4 h/day, about half a year, inside which the
    data arrives a month late. Only the skip recovers the backlog at all
    (dry run on the live listing 20:20Z: 50,390 KXHYPE markets = 7.4 days
    of close-time paged in 32.2 s, 508 of them traded; KXHYPED 50,400 /
    1,128 -- five runs to current). (b) The 16:00Z entry read the 11-11
    wall heading to ~785 min as "ABOVE the band, pointing at the skip".
    The done line was 750.4 min, and `sweep_log` shows KXETH and KXETHD
    each fetched 10,540 markets against a routine ~6,900 because their
    frontiers were still closing the 11-09 DNS deferral (lag 14.0 h ->
    1.7 h, 14.5 h -> 2.1 h): ~7,280 extra markets x 0.455 s = ~55 min, so
    the like-for-like wall is ~695, inside the band. The rule as written
    would have picked the right option for the wrong reason on one
    reading and the wrong option on the corrected one. Decided on the
    arithmetic instead and shipped: `sweep.SKIP_UNTRADED_SERIES`
    (KXHYPE, KXHYPED) skips the candlesticks request and the tape when
    the listing carries an EXPLICIT zero `volume_fp` (probed 11-10: 60 of
    60 such markets trade-free), pages up to `UNTRADED_LIST_MAX` 50,000
    listed markets, counts the 2,000 budget in FETCHED markets, cuts only
    on a close-instant boundary so the watermark stays honest, and skips
    nothing when no market in the listing has positive volume (a venue
    sending 0.00 for everything proves nothing). The market row is still
    upserted and `trades_swept` says `listing_untraded`, which is also
    what keeps the 06:35Z tradepass from requesting 100k empty tapes.
    Given up on purpose: the quote-only hourly candle of an untraded
    strike (~62 two-sided a week on KXHYPE). NOT fleet-wide (three hylshi
    scans select on quotes alone). **A defect the rehearsal caught before
    it shipped:** the final burst marked `trades_swept` one statement per
    row; measured on a reflinked copy of the 11-11 backup (6.7M markets,
    6.5M marks), 50,400 marks row by row = ~353 s inside the writer hold
    on the 5-minute collector's file, against 0.32 s set-based
    (`Store.mark_trades_swept_many`); the 50,400-row `upsert_markets`
    beside it is 16.6 s, under the run's routine 67 s worst hold, and
    falls to ~2 s once caught up. Rule: **price a backlog option by its
    time to clear the backlog, not only by its daily cost -- an option
    that never catches up is not an option; and before a wall-clock
    reading votes in a decision rule, subtract what `sweep_log` says was
    a transient (a series fetching more than its routine count is one).**
    13 tests (`tests/test_sweep_untraded_skip.py`), six mutants each
    asserted to land and each red. Suite 2549 -> 2562.
    **Premise re-measured at scale 2026-11-12 02:24Z, before the first
    production run (the 60-of-60 probe was the whole evidence for a rule
    that skips ~99k requests a run):** the settled listing for both
    series over closes 10-01 00:00Z .. 11-11 03:00Z (557,340 markets, 443 s
    of public reads at 0.5 s pacing, 8 x 429 retried) against the 11-11
    03:30Z backup. The harmful direction -- listing says zero, the market
    traded -- is EMPTY: of 5,521 listed markets with an archived tape
    (KXHYPE 1,910, KXHYPED 3,611) every one carries a positive `volume_fp`,
    and it equals the tape's summed `qty` on all 5,521 (0 mismatches at
    1e-6). The other direction: 150,296 explicit-zero markets the sweep or
    tradepass had already marked (147,464 `candle_empty`, 2,832 `empty`
    with the tape actually fetched) hold 0 trades. `volume_fp` missing on 0
    of 557,340. Positive-volume markets not yet tape-swept, i.e. what the
    catch-up runs will fetch through 11-11 03:00Z: KXHYPE 1,353, KXHYPED
    4,429. The listing's own final volume is therefore an exact statement
    of the tape for these series, including the final partial hour the
    hourly candles miss (#179's sibling proof, `tape_provably_empty`,
    needed a coverage clause for that; the listing does not).

178. **2026-10-23 -> 2026-11-11 14:35Z -- `book_events` was archived in
    ARRIVAL order, interleaved across 18 books connections, at ~20 B/row
    where the same rows grouped by connection take ~14.** #177's rule ("no
    lever of ours is a claim about every constant of the writer") had been
    applied to the raw frames and not to the DuckDB archive, the lab's
    largest live term (293 GB, ~10-13 GB/day, never pruned). Measured on a
    real slice (13:00-13:10Z 11-11; 2,870,280 book rows, 356,581 ticker,
    67,571 trades; one 1.39 s ledgered read hold, no stall entry), rebuilt
    on /home in production-shaped batches and priced in USED blocks:
    leave-one-out puts the bytes in `qty` 4.3, `sid` 2.7, `seq` 2.7,
    `market_id` 2.5, `src_ts` 2.2, `price` 2.1 B/row -- two of the top
    three are a connection id and its counter, incompressible only because
    the shards interleave row by row and a flush is about one row group
    (122,880 rows), the unit DuckDB picks compression over. Stable-sorting
    each flush by `sid`: 19.5-19.9 -> 13.1-14.0 B/row, -29% at 72k-row
    flushes, -34% at 122,880 and 180k; replayed through the real
    `StreamStore` in 40 fifteen-second flushes, 21.28 -> 14.61 B/row
    (-31%) with an identical row-set hash and the sort costing 11 ms per
    180k rows. REFUTED on the same slice: by market (-14%), by sid then
    market (-17%), any order for `stream_ticker` at its real ~9k-row flush
    (-6%; 0% at 5k; the -39% at 122,880 is a batch size it never has) and
    `stream_trades` (0%). Fix (`hyxlab.streamstore._book_order`, called in
    `_insert`): a NEW list sorted on the connection alone, so no row moves
    relative to its own connection's rows and the buffer a failed flush
    restores is untouched; every reader already orders by `recv_ts, seq`.
    Worth ~6.5 B x ~425M book rows/day = ~2.8 GB/day, forward only. **Two
    probe artifacts caught before they became findings:** (a) a
    single-column file prices every column at a whole 256 KiB block per row
    group (2.29 B/row for a constant `venue`) -- price a column by leaving
    it OUT of the full table; (b) batches over one row group read 37 B/row
    by FILE size because DuckDB's optimistic writes leave free blocks that
    a one-checkpoint scratch file never reuses (409 total / 206 used) -- the
    live file has 27 free blocks of 1,117,605, so that "doubling" does not
    exist in production. Rule: **an append-only columnar archive is
    compressed in the ORDER rows arrive, and arrival order from N
    multiplexed connections is the worst order for every per-connection
    column; price a scratch database in used blocks, never bytes on disk,
    and test a sort at the batch size the table really flushes at.** 3
    tests (`tests/test_stream_book_order.py`), the grouping one red against
    a mutant whose landing was checked.


177. **2026-10-20 -> 2026-11-11 08:45Z -- the raw-frame writer compressed
    at zstd level 3 for 22 days, a level chosen for its speed against a
    wire it outruns 280-fold, while raw frames were the largest term of
    the disk burn (~17-21 GB/day, hard-linked into the lake so the prune
    frees none of it, #164) and four passes filed that term as having no
    lever of ours.** The 03:32Z write ledger said "the only term of ours
    with a lever is raw frames (scope of what is written raw, or the lake
    not retaining it), and both ends are the user's/sibling's decision"
    -- it enumerated WHAT is written and WHO keeps it and never HOW. The
    module's own comment had the number that should have prompted it:
    "level 3 runs at hundreds of MB/s against an input of ~1-3 MB/s".
    Measured on the busiest hour of 11-10 per channel (315 MB of each
    file's own text, a block flush every 5 s of wire as the writer does;
    the level-3 arm reproduces the on-disk ratio, x13.8 vs x14.0 books):
    books 7.23% of raw at level 3 -> 5.05% at 9 (211 MB/s on one core),
    ticker 12.05% -> 8.10%, trades 11.11% -> 9.35%; level 12 adds under
    0.2 points at half the speed, level 19 runs at 3.4 MB/s against a
    3.48 MB/s wire and cannot be used. The block flush costs nothing
    (flush vs no-flush identical to two decimals). The compressor
    releases the GIL: a spinning main thread kept 0.97 of its unloaded
    rate beside either level. On 11-10's 21.2 GB that is ~14.7 GB, ~6.5
    GB/day off a net burn of 31-41. Fix: `rawframes.ZSTD_LEVEL = 9` with
    the table beside it; same container, default window, so every reader
    (the sibling's included) decodes it unchanged, and an hour file that
    straddles the restart is two frames at two levels. CONFIRMED in
    production 10:14Z on 09Z, the first whole hour (share of raw vs
    11-10's 09Z): books 6.82% -> 4.74%, ticker 8.09% -> 5.50%, trades
    10.03% -> 8.24%; the hour 619 MB -> 412 MB on near-equal raw, with
    07Z (level 3 both days) at 6.87% / 6.87% as the control;
    `raw_dropped 0`, `raw_errors 0`. Rule: **"no lever"
    on a cost is a claim about every parameter of the writer, not just
    its scope and its retention -- before handing a burn to the user,
    read the writer's constants and ask which were set before the cost
    mattered. A default justified by headroom ("far more than the writer
    needs") is headroom nobody has spent.**

176. **2026-11-09 -> 2026-11-11 08:20Z -- the digest's STREAMFLOW head
    printed `last tick 104,951 rows` for `StreamFlow.median_tick`, the
    24h MEDIAN of the per-round last-tick samples, under a label that
    reads as the newest tick.** Found 11-11 04:27Z: the clause sat at the
    same digits across three reads 52 min apart while the journal's
    newest stats line said `last flush 178101 rows`. Nothing was wrong
    with the number -- it is the denominator of the `last tick dead
    (under 10% of the tick median)` clause two fields to the right, and
    that clause names it correctly -- but a reader checking "is data
    landing now" got a day-old statistic that cannot move. Fix
    (`collector.health.stream_flow_line`): the head says `median last
    tick`. The pinned rendered string in `tests/test_health_streamflow.py`
    was changed first and watched fail against the old renderer. Rule:
    **a label on an aggregate carries the aggregation; a field name that
    says `median_` in the dataclass and loses the word at the format
    string has been renamed by the renderer.** Same family as #92 ("name
    a span a span").

175. **2026-11-07 -> 2026-11-11 02:35Z -- the urgent disk user item named
    `~/scratch/backupcap` (135 GB) and `~/scratch/polycap` (47 GB) as "the
    one pair you can approve without losing anything live", for four days
    and through a dozen passes that re-dated the threshold around it;
    both are reflinked probe copies of `hyxlab.duckdb` and all of
    `~/scratch` holds 0.2 GB exclusive of 195.2 GB nominal.** The 182 GB
    was `du`. #139 had already measured this exact mechanism on this
    exact file (`stat`/`du` report a reflinked copy at full size; only
    `btrfs filesystem du -s --raw` prices a slot) and the ops rule says
    so -- it was applied to the model's COST side (backups x8) and never
    to the list of things to DELETE, where the same error points the
    other way: it promises the user headroom that does not exist, on the
    item whose whole content is a date. Had the user approved it, the
    kubelet threshold would have moved by minutes. Re-priced by exclusive
    bytes: hylshi-research 184.8 GB, Steam 103.1, hylshi-worktree-backups
    84.6, hyzero 63.0, `~/.cache` 37.5, workspace/hylshi 24.5, hytest 7.7.
    Rule: **a deletion candidate is priced in EXCLUSIVE bytes or it is
    not a candidate -- on a reflink filesystem the copies we made
    ourselves are the likeliest to be free to keep and worthless to
    delete. A recommendation carried forward is re-measured when the
    deadline it serves is re-dated; re-dating the clock around an
    unchecked remedy is half a read.**

174. **2026-11-11 02:20Z -- the shared disk was 1.9 d from the kubelet's
    threshold and ~10 d from full, the status page had carried the user
    item for nine days, and no pass had watched one of this lab's writers
    meet a full filesystem: every ENOSPC test in the suite (five files)
    raises `OSError(28)` from a PATCHED call, which proves the handler of
    the call that was patched.** Rehearsed on a real one -- `unshare -Urm`,
    a 24-64 MB tmpfs, the store's own flush filling it, the archive read
    back from a second process after every step (DuckDB 1.5.2). **Result:
    the design holds; nothing is lost and nothing corrupts.** (a)
    `StreamStore`: the first write to fail is the staged CSV in
    `_insert_frame`, before DuckDB is asked for anything; the batch goes
    back to the buffer front, the overflow spill fails too and leaves an
    empty sidecar, the archive holds exactly the flushes that returned
    (620,000 of 620,000, distinct), a restart boots, and when space
    returns one flush lands the backlog once (800k / 640k rows across
    runs, count == distinct == appended). (b) The CSV is an accidental
    RESERVATION: it is unlinked before `COMMIT`, and at ~133 B/row it is
    larger than the WAL the commit then writes (~84 B/row), so the store's
    commit cannot itself meet ENOSPC unless another tenant takes the space
    in that window; when the commit lands but the checkpoint cannot, DuckDB
    keeps the WAL (1.68 -> 13.48 MB over eight flushes), stays readable,
    and folds it in at the first checkpoint that fits. (c) DuckDB's own
    path (the collector/sweep shape, plain INSERTs): `TransactionException:
    Failed to commit: Could not write file "...wal": No space left on
    device` (or `"...duckdb"` for a 400k-row batch written straight to the
    file), atomic -- 880,000 of 880,000 committed rows readable from
    outside while full, and writable again after the free. **What the
    rehearsal found wrong was a test, not the store:** at ZERO free a
    failed append lands no bytes, so the sidecar-rewind in `_spill_locked`
    is invisible -- a mutant with the `truncate` removed stayed green until
    the scenario left 300 kB of room, where it leaves a 299,008-byte torn
    tail. **What no code can fix:** on a full disk the sidecar and the
    shutdown snapshot fail with everything else (`spill_all` and
    `spill_snapshot` both raise ENOSPC, buffer untrimmed, no part-written
    snapshot), so the buffer is the only copy and it grows without bound:
    441 B per buffered `BookEvent` (tracemalloc, 300k rows) x ~6.6k
    events/s = ~2.9 MB/s against `MemoryMax=4G` with ~350 MB in use is
    **~21 minutes to a cgroup kill, repeated every restart** -- a full disk
    costs the stream everything it receives, in 21-minute lives, and the
    journal says so from the first tick (`flush FAILED (OSError: [Errno
    28] ...)`, `CRITICAL` past `PENDING_ALARM`). Not rehearsed: btrfs
    itself (delayed allocation can report ENOSPC at fsync rather than at
    write, and metadata exhaustion arrives before `statvfs` reads zero);
    the tmpfs proves the code paths, not the filesystem. Pinned:
    `tests/test_stream_enospc.py` (one test, 3.9 s, skips where an
    unprivileged mount namespace is unavailable; vacuity guard = four
    `OSError 28` in a row). Rule: **a failure the calendar has already
    scheduled gets rehearsed on the real resource before its date, and a
    mocked errno is a test of one call site -- a full filesystem fails
    whichever write comes FIRST, and here that was a write no ENOSPC test
    named. And a rewind/cleanup test needs the failure to land PART-WAY:
    at the boundary where nothing is written, cleanup that never ran is
    green.** (#12's "recovery claims get tested, not assumed", applied to
    the resource instead of the exception.)

173. **2026-09-20 -> 2026-11-10, read 11-10 20:25Z from `sweep_log` -- KXHYPE
    and KXHYPED truncated at the per-series budget on EVERY kalshi sweep for
    52 days, and "resumes next run" was true every day while the frontier
    fell 29 days behind.** `sweep_series` stops at the first accepted
    window past `MAX_MARKETS_PER_SERIES` (2,000 -> ~2,740-3,000 delivered),
    logs `truncated`, prints `TRUNCATED ... resumes next run`. The two
    hourly HYPE ladders list ~300 markets/hour (3,000 per 10 h of
    close-time, 31 of 31 runs 10-10..11-10; 4,840 per 21 h on the thin
    days), i.e. ~7.2k/day against ~2.9k delivered: each run covers 10 h
    per 24 h elapsed, the lag (`swept_at - max_close`) grew +14.1 h/day
    in a straight line from 12.7 h (KXHYPE, 09-20) to **690 h and 717 h**,
    and at `PURGE_HORIZON_DAYS` (60 d, ~53 and ~51 days out: early
    January) the resume floor clamps forward and ~58% of every day is lost
    for good. This is EXP-1275 exactly -- found and fixed in August for six
    series BY NAME (`SERIES_MAX_MARKETS`), with the sentence "resume cannot
    outrun density" in the comment -- and the fix was a list, so a series
    Kalshi listed a month later walked into the same hole with nothing to
    notice: the done line says `truncated: 2` (the same 2 every day reads as
    a constant, not a rate), the 10-15 wall-attribution entry recorded
    "KXHYPED/KXHYPE 22.2/19.4 [min] truncated at budget" as a cost line,
    `sweep ran in last 36h` counts `ok` rows, and the status page first
    called them "CHRONIC" on 11-10 only because three OTHER series
    truncated that day. Fix (instrument only, this pass):
    `qa.qa_sweep_frontier` -- per series, FAIL when the newest 3 runs in
    7 d all truncated, the lag GREW across the streak and stands over 48 h;
    it prints each series' lag, h/day and days to the purge horizon (or
    `PINNED`), and lists truncated-but-closing series beside it (11-10:
    KXETH/KXETHD 14 h, KXSOLD 2 h after one run = the #172 catch-up, not a
    failure). Repair passes (watermark untouched) are not readings. First
    live reading: `2 series falling behind ... KXHYPE 690h behind, +14.1
    h/day over 7 truncated run(s), reaches the 60 d purge horizon in 53 d;
    KXHYPED 717h ... 51 d`. **The budget itself is NOT changed here and
    the check will FAIL daily until it is decided** (status page, queue
    item): keep-up needs ~8,000 each = +10k markets/day = +84 min of wall
    (8.4 min/k) on runs already at 645-739 min of a 750 budget, and the
    sibling's own screens mark the family `CLOSED (crypto; EXP-930)`; the
    alternative is excluding it by name (-50 min/day). Nothing is lost
    before ~2027-01-01 either way. Rule: **a fix that is a list of names
    fixes the members and leaves the class; ship the detector for the
    class in the same pass (#"fix the class"), because the next member
    arrives without a commit. And a counter that prints the same nonzero
    value every day is a RATE someone has not integrated: ask what
    accumulates.** Suite 2535 -> **2544**; the growth condition red-verified
    by a diffed mutant.

172. **2026-11-09 10:18-10:31Z, read 11-10 14:15Z from the running kalshi
    sweep -- both daily sweeps WALKED THROUGH a ~13-min router/DNS drop.**
    Each client's transport ladder is seconds long (kalshi 2 s / 4 s), so a
    unit of work failed fast and the loop took the next one into the same
    dead network: the kalshi sweep burned 21 series in 5m19s (KXETH after
    2,601 s of fetching; KXETHD untouched; 14,307 markets deferred), the
    poly sweep 83 markets (`ConnectionError` 76, `SSLError` 5, `ReadTimeout`
    2), each losing its prices and trade tail for the day. The 11-09 entry
    priced the kalshi side as "a DEFERRAL, +40-50 min, still inside 12.5h";
    measured on 11-10: KXETH and KXETHD each TRUNCATED at their 10,580
    budget (two extra `truncated`, a second catch-up day owed), series 2000
    reached at 14:03Z against 12:06-12:32Z on 11-04/05/06 (~1.5h behind), so
    the run is headed for ~13.5h against the 12.5h budget and a QA
    batch-budget FAIL on 11-11 that is this incident. 13 minutes of outage
    cost a day and a half of recovery because nothing between the request
    ladder (seconds) and the run (hours) could wait. Fix
    (`collector.netwait.OutagePause`, both sweeps): on a transport error
    (`ConnectionError`/`Timeout`, never an `HTTPError` -- the venue
    answered) probe the hosts with a TCP handshake on 443 (the drop's first
    four minutes were connect timeouts with the name still resolving, so
    the boot gate's resolver probe is not enough; no HTTP, nothing the
    venue rate-limits); only if one is UNREACHABLE wait, 15 min per pause
    and 45 min per run, then re-run that series/market ONCE. Anything else
    re-raises unchanged, and a spent run budget returns the loop to failing
    fast so the `ABORT_CONSEC_ERRORS` breaker is still reachable on a
    day-long outage. The poly retry first drops the rows the interrupted
    market put in the batch. Both done lines carry `net_pauses: {n, healed,
    recovered, waited_s}`. Rule: **a retry ladder has a timescale, and a
    failure longer than the innermost ladder falls through to whichever
    loop is next -- which "handles" it by consuming its work list. For each
    nested loop ask what the longest outage it can outlast is; if the answer
    jumps from seconds to "tomorrow's run", a bounded wait is missing in
    between.** And a deferral's price is not the refetch alone: check it
    against the per-unit budget it must fit through (14,000 > 10,580).
    Suite 2525 -> **2535**; both sweep arms red-verified by diffed mutants
    (retry removed; batch trim removed).

171. **2026-11-10 06:11Z on, read 08:20Z -- the running 04:15Z poly sweep
    logged 291 `HTTPError ... 500 Server Error` on CLOB `prices-history` in
    two hours (52 / 172 / 63 in 06Z / 07Z / 08Z-to-:15, ~17% of the markets
    walked; 0 on 11-05/07/08/09, 25 on 11-06, 87 on 10-21), each one a
    market that lost the day's prices AND its trade tail, because the raise
    leaves `_fetch_market` before `trades_tail`.** `prices_history` was
    `get` + `raise_for_status`, no ladder, and `poly_sweep`'s except-branch
    comment had said so since the 10-21 fix (#131: "`prices_history` has no
    5xx retry") -- a limit written into a comment and carried three weeks,
    the #-rule "a limit written into a docstring is documentation, not a
    deadline" applied to nobody. Measured before fixing: 238 of the 291
    prefixes resolve in `markets` (one 0.25 s read-only attach), so 53 were
    markets the archive had never seen and still has not; a live probe of 8
    of the failed markets (64 requests, sweep's own parameters) drew 3 more
    500s, body `{"error":"pg: connection pool timeout"}`, and the NEXT
    request for the same token answered 200 with the full history every
    time -- load shedding, transient at the scale of one request. Fix:
    `polymarket.PRICES_5XX_BACKOFF_S = (1, 3, None)`, a per-request ladder
    for 5xx only (a 400 is the over-30d span and raises at once), counted
    as `prices_5xx` (inside `http_retries.total`, a spent allowance) and
    `prices_5xx_exhausted` (outside it, a dropped market); 3 tests in
    `tests/test_hyxlab_poly.py`, two red-verified by a diff-checked mutant
    (`< 500` -> `< 600`). The loss itself was already bounded by #131's
    branch (failed markets keep no info/stats row, watermarks re-read
    prices tomorrow, the tail re-reads from the newest print) -- what the
    ladder buys is the day, and the first-seen-closed market whose 7-day
    closed lookback is the only window it will ever be offered in. Rule:
    **when a code comment names the absence of a retry as the cause of an
    incident, the incident's next occurrence is scheduled; before adding
    the ladder, probe whether the fault is transient at the ladder's
    timescale (one request here) -- a ladder against a deterministic 500
    is pacing spent for nothing.** Class: carried note (#-family of #96's
    hold-discipline docstring).

170. **2026-11-09 10:19-10:27Z, read 11-10 02:30Z -- `hyxlab-breadth --once`
    died THREE times with a `requests.ConnectionError` traceback and exit 1
    (`Failed to start`, filed by the digest's RECENT line as `exit-code/1
    x3`, the crash class) while the venue was unreachable in the router
    outage (#168), where `collector.collect` filed the same outage as
    `errors=N`, exit 0, and `scripts/autoloop.sh` files every refusal it
    cannot act on as exit 75 with the owner named.** The 2026-10-07 fix
    gave breadth an exit 75 for a LIVE lock holder and left the kalshi
    transport ladder's exhausted re-raise (by design: "a persistent outage
    must still fail the unit") to fall through to `raise` -- so the unit
    failed, correctly, with the WRONG label. Breadth's universe is one
    request chain (`fetch_universe`'s walk), so an unreachable venue leaves
    nothing to write and nothing to isolate per series; the collector's
    per-series `except` is why the same error reads as a cycle with errors
    there. Fix: `kalshi.TRANSPORT_ERRORS` (public alias of the ladder's own
    tuple -- one definition, the ladder re-raises it and breadth classifies
    it), `collector.breadth` `--once` prints `skipped: venue unreachable
    (<type>): <msg>` and exits 75 on it, everything else still raises; 4
    tests in `tests/test_hyxlab_breadth.py`, the two branch tests
    red-verified by a `sed` mutant whose landing was checked by `diff`
    (2 lines). Rule: **an exit code is a CLASSIFICATION the digest reads
    back, so the question for every path that re-raises "by design" is
    not whether the unit should fail but which class the failure is in --
    environmental refusals (lock held, venue unreachable, auth expired,
    usage limit) are 75 with the owner named, and a traceback is for a
    defect in the code that ran.** Sibling of #157 (autoloop's sentinels)
    and of the 2026-10-07 lock-holder branch, one fault class over.

169. **2026-11-09 20:40Z -- `hyxlab-shadow`'s per-poll read hold on
    `hyxstream.duckdb` climbed 0.085 s (10-20) -> 0.43-0.48 s (11-08/09),
    5x, and the stream's `flush FAILED` lines (its 15 s flush refused by
    the shadow's 20 s poll, 2 s retry, nothing spilled) went 22/day
    (10-01..10-23) -> 140-180/day (since 11-01), while no digest line
    named either and the status page had filed the collisions as a
    "plateau at 150/day".** The shadow PUBLISHES the hold on every 300 s
    line (`stream_holds` `held_n`/`held_s_total`, cumulative) -- the
    reading was in the journal for 17 days and differenced by nobody;
    the stall ledger closes each episode at `fails 1, 3.3 s` and so looks
    clean per event. Measured from a subprocess through `held_attach`
    (read-only, the shadow's own `memory_limit`/`threads`): the attach is
    a flat ~0.02 s (`open_s_total` / n, unchanged since 10-29); the poll
    query over 40 s of rows is 0.43-0.48 s for 117-158k rows with the scan
    pruned to exactly those rows; a count-only over 40 s vs 160 s is
    0.287 s vs 0.256 s (a CONSTANT) while the fetch grows ~0.8 us/row --
    so the hold is ~0.27 s of per-attach scan setup over a 9.02B-row table
    growing ~100M rows/day (the 10-23 coverage expansion, 20x) plus the
    rows. The climb is the ARCHIVE's size; it does not stop. Collision
    arithmetic: 5,760 flushes/day x hold/20 s -> 22/day at 0.076 s,
    ~130/day at 0.45 s, matching both eras. Fix: digest `SHADOWHOLD`
    line (`collector.health.parse_shadow_hold`, `tests/test_health_
    shadowhold.py`, 5 tests incl. a #95 perturbation test): hold/poll and
    duty over the last 6h, the same at the 7d window's start with the
    ratio (`CLIMB` at x1.25) and ms/poll/day, and the stream's 24h
    `flush FAILED` count split by holder PID (shadow vs other). First
    reading: `0.458 s/poll over 1,015 polls (2.2% duty) | 0.275 s/poll at
    11-02 20:22Z, x1.67 = CLIMB (+26 ms/poll/day) | flush FAILED 24h: 166
    (shadow 164, other 2)`. NOT changed: the poll period (a shadow-run
    parameter; 60 s would cut the duty ~2.6x by amortising the constant)
    or the archive layout -- named as the levers. Rule: **a daemon that
    publishes its own hold on a shared file has handed the digest a
    series, and a series nobody differences is a reading nobody took;
    the per-event instrument (stall ledger: `fails 1`) cannot see a
    climb that is only visible across weeks. Difference every cumulative
    hold counter against its own past before calling its collisions a
    plateau.** Twin of #167's `budget_frac` rule, one file over.
    **Mechanism read 2026-11-11 02:30Z (17 capped read probes, 8 s of hold
    in total):** "scan setup" is DuckDB's lazy load of the table's
    row-group metadata, once per attach -- `EXPLAIN` of the filtered count
    alone costs 0.55 s and the execute after it 0.037 s; a second execute
    on the same connection 0.036 s; `SELECT ... LIMIT 0` binds in 0.000 s;
    with `statistics_propagation` disabled the plan is free and the first
    scan pays instead (real poll body 0.39 s either way, 5 alternating
    trials); a poll whose cursor is past the newest archived row returns
    in 0.001 s (2 of 5 base trials) because the table-level stats prune it
    before any row group is loaded; `close()` adds ~0.12 s. A `rowid >`
    cursor is worse (1.04 s for zero rows). So no setting or predicate
    removes it: the cost is 78.6k row groups x ~5 us and follows the row
    count. The levers stand as named.

168. **2026-11-09 10:33Z -- the DNS-outage entry wrote "its established
    shards keep flowing" about the stream daemon, and the 14:15Z pass's
    first fix then over-claimed the other way: "dead air 5.2..15.2 min"
    from a field that was never a span.** The outage was not a resolver
    failure but the router dropping twice (~10:12-10:25:44Z and
    10:27:15-~10:29:40Z, plus a 2-shard blip at 10:44Z): every
    established WS socket black-holed with no close frame until its
    keepalive ping timed out (`sent 1011 keepalive ping timeout` on all
    20 kalshi shards, lifecycle, ticker, trades and poly-books at
    10:23:31Z and again 10:27:15-27Z), and three shards then met
    `CERTIFICATE_VERIFY_FAILED: self-signed certificate` at 10:24:56Z
    (the router's captive page answering for the API host -- a reboot,
    not a dead forwarder). The 10:33Z pass read the GAP lines (last at
    10:07Z) and stopped; the daemon's own stats lines, in the journal
    since 10:24:05Z, said otherwise. Then the first STREAMFLOW cut read
    the line's `(flushed N this round)` as the round's total and found
    `20, 20` against a ~106k median -- but `out.rows` there is the LAST
    15 s FLUSH TICK before the line, an instant; the stats dict's
    cumulative received counters, differenced, say the two rounds
    received 62% and 25% of the 24h median (1.98M events/round), and
    the stall ledger shows the 84,398 held rows at 10:22:44Z landed 3.2 s
    later. Measured cost, from instruments that are not GAP lines: 78
    GAP lines across the two rounds; the 10Z raw-frame hour 13-21% under
    its neighbours (books 283.9 vs 327.8 MB, ticker 101.4 vs 120.8,
    trades 9.4 vs 11.9), consistent with ~5 min dead in two pieces; the
    poly sweep 82 `ConnectionError`/`SSLError` markets 10:18-10:29Z (0-3
    on every other day this week); the collector's 10:15Z cycle burned
    10 min of transport retries, found the writer lock held with a 0 s
    budget left and dropped its partial 509 snapshots (exit 75), so the
    10:20Z slot never fired (snapshots 10:10:38 -> 10:26:39Z, 16 min).
    Fix: the digest's `STREAMFLOW` line (`collector.health.
    parse_stream_flow`/`stream_flow_line`, `tests/test_health_streamflow.
    py`, 10 tests incl. perturbation and a counter-reset round): per
    round the RECEIVED events (counter deltas over `STREAMFLOW_RECV_KEYS`,
    a restart's falling counter yields no round), the median, rounds
    under 10% as dead-air episodes with #93's two bounds, rounds under
    50% as LOW with the channel split, and the last-tick count published
    separately as an INSTANT; streamd's label renamed `(last flush N
    rows)` with the parser accepting both for the day the journal holds
    the old one. First live reading: `279 rounds, median 1,977,089
    events received/round, last tick 107,759 rows ... | no round under
    10% | LOW 1 round(s) under 50%: 11-09 10:29Z 25% (books 433k, ticker
    30k, trades 7,624, poly 19k; GAP lines 39 in round, 39 next) | last
    tick dead ... at 2 instant(s): 10:24:05Z 20 rows, 10:29:15Z 20 rows`.
    Rule: **a daemon's liveness is what it RECEIVED, not what it logged
    about its connections -- GAP lines are written by a socket that has
    noticed it is dead, and a black-holed socket notices nothing until
    its keepalive expires (here ~40 s after the last pong, ~4 min after
    the first lost frames by the counters). And before differencing or
    thresholding a field, find the assignment that writes it: `this
    round` named a tick. #92 said name a span a span; the corollary is
    that a reader must check the name against the code before trusting
    it, because the misnomer survives every grep.** The 10Z hour is the
    measured loss; nothing recovers it (the sidecar holds rows the daemon
    received, and it received none). Addendum, 15:50Z the same day: the
    LOW tier's first bar was 50% of the 24h MEDIAN, and by evening the
    digest named a routine Monday's 09:01Z round LOW (48%, 0 GAP lines)
    -- the stream is diurnal, hourly minima 138% at 00Z down to 48% at
    09Z, so a global bar fires on every quiet morning. The bar is now
    the LOWER of the median received over the 6 rounds before and the 6
    after (itself excluded; the lower side so a sharp step does not name
    the first round past its edge): the outage round reads 35% of its
    neighbours, 09:01Z reads ~87% and is gone. The DEAD tier stays on
    the day's median on purpose -- a long dead stretch must not lower
    its own bar. A threshold on a diurnal series is a threshold on the
    hour it was tuned in.

167. **2026-11-08 04:40Z -- `hyxlab-signals` died with exit 1 at its
    read-only watermark open: `open_retry`'s 58 s ladder (30 x 2 s) was
    exhausted against the poly sweep's write burst on `hyxlab.duckdb`,
    and the day's ALFRED + GDELT pull was never fetched.** The timer is
    documented as overlapping the sweep ("04:40 UTC ... overlaps poly
    sweep which starts 04:15") and the sweep's own done lines put its
    WORST hold at 69-81 s on every routine day since the coverage
    expansion (78.8 / 377.2 / 69.2 / 9.3 / 78.5 / 69.9 / 72.4 / 80.8 s,
    10-31..11-07) -- so the unit's budget was below its counterpart's
    measured hold for two weeks, and the signals ledger watched it
    close: contended on 9 of the 13 runs 10-26..11-07, waits 6 / 10 /
    18 / 18 / 24 / 28 / 36 / 44 / 52 s, `budget_frac` up to 0.90 on
    10-31, then 1.0 on 11-08. The write burst already sits inside
    `data/writer.lock`, the flock the collector, both sweeps, tradepass
    and migrate serialize on; the watermark READ did not, on the
    reasoning that readers do not take the flock -- true for QA and the
    sims, which are not in the writer club and have their own budgets,
    and wrong for a unit that holds the file read-write thirty seconds
    later anyway. A reader OUTSIDE the flock races the burst on a
    budget; a reader INSIDE it is queued behind the burst and waits
    exactly as long as the holder holds, with no number to guess. The
    04:40Z collector cycle paid the same hold as a 78 s wall (27 s at
    04:45Z) and survived only because its flock wait is 240 s. Fix:
    both signals opens inside the flock, released before any HTTP (H1
    unchanged); `test_main_reads_the_watermark_inside_the_writer_flock`
    probes the lock from a second descriptor at each `held_open` and
    asserts refused/refused, then free after `main` -- red against the
    old module. Rule: **a retry ladder is a guess about how long someone
    else holds, and the ladder's own ledger says when the guess is
    going stale (`budget_frac` climbing run over run). When the holder
    is a process this repo already serializes with, queue on its lock
    instead of guessing; when it is not, size the budget from the
    holder's measured worst hold, which the holder's done line prints
    every day.** The lost day costs nothing durable: GDELT resumes from
    the stored watermark and ALFRED diffs against stored values, so the
    unit was started by hand after the promote (the digest's FAILED line
    clears on that run).

166. **2026-11-08 02:15Z -- the HOSTFS pace clause read `net burn 22
    GB/day ... threshold in 8.4 d` over a day whose gross fall was ~62-73
    GB/day, because a 59 GB cleanup arrived in three steps each under the
    10% reset.** #162 chose the reset on a SINGLE hourly-ceiling rise above
    `DISK_RISE_RESET_FRAC` of the previous one and accepted that a smaller
    deletion nets into the burn (the +30 GB of 11-05 19Z, named via the
    `largest in-span ceiling rise` clause). Between 00:15Z and 01:30Z a
    sibling's autodev deleted its agent worktrees (`workspace/hylshi/
    .claude/worktrees` 67 -> 8 GB; the three windows' only directory
    mtimes are those worktrees) as +19.9, +21.3 and +7.4 GB on the 5-min
    series -- 48.6 GB, 10.8% of free, in 70 minutes -- and no single
    ceiling rose by 10%, so the span kept its 23h and the horizon moved
    from 2.3 d to 8.4 d while the raw series between steps fell at the
    same 0.3-0.5 GB per 5 min as before. The clause's `largest in-span
    rise +24 GB` was true and said nothing about the sum. Fix (`collector.
    health`): `FsPace.freed_b` sums the in-span ceiling rises at or above
    `FS_PACE_RISE_FLOOR_B` (1 GB; below is jitter), `gross_b_per_day` adds
    them back over the span, and the clause prints both horizons --
    `net burn 22 GB/day ... threshold in 8.4 d; in-span ceiling rises +38
    GB (largest +24 GB), gross burn 62 GB/day -> threshold in 3.0 d` (live
    02:35Z) -- the net assuming the frees recur, the gross assuming they
    do not, matching the sibling's own mtime ledger at ~62 GB/day. A
    ceiling reads a free net of that hour's burn, so the gross is a lower
    bound (test fixture: 15 GB freed reads +12.5). Not a reset tuning:
    lowering the fraction trades this miss for #162's false resets, and
    summing steps against the same 10% would have missed this one by 1.5
    GB. Rule: **a threshold that classifies ONE event cannot classify a
    sequence of them; when the reader's decision (recurring churn vs
    one-off cleanup) is not knowable from the series, publish the number
    under each hypothesis rather than letting a heuristic pick the
    story.** 4 assertions added, each landing checked by hand against
    the live line.

189. **2026-11-04 -> 2026-11-13 08:20Z -- the free-space dips this log called
    "churn" for nine days are one sibling job's DuckDB spill, and they, not
    the level, are what evicts pods.** #162 measured the dips (15-30 GB gone
    and back inside 5-15 min in the sweep hours), chose hourly ceilings to
    see past them, and never asked whose they were; every pass since read
    the LEVEL against the kubelet's line. On 11-13 the digest said `below
    the kubelet's threshold by 11 GB` beside `36 kubelet eviction
    attempt(s)`, and the two were both true: the 5-min series since 11-09
    shows the same two dips every day -- 05:25-05:35Z (7-25 GB) and
    07:20-07:35Z (17-43 GB), then more until ~10:40Z on the days the job
    runs long -- and the 07:30Z sample (297.0 GB) is 3 GB past the 299.9 GB
    line, with `argocd-repo-server` evicted at 07:22:23Z. Clock match:
    `hylshi-partition-nightly` runs 05:20-05:38..05:41Z (5 of 5 days, 3G
    peak == its DuckDB limit), `hylshi-lake-nightly` starts 07:00Z and the
    last dip of 11-10 and 11-12 returns within 5 min of its exit (10:11Z ->
    +22.5 GB at 10:15Z; 10:36Z -> +6.8 GB at 10:40Z). Proven live for the
    second: at 08:17-08:22Z, 24 samples 10 s apart, free ran 296.7-304.8 GB
    while `~/.local/share/hylshi-lake/.spill/tier3/s-<pid>-*/
    duckdb_temp_storage_*.tmp` (held open by the `lake.nightly` pid) ran
    5.9-11.2 GB, and free + spill stayed 307.9-311.9; our own three `.tmp`
    spill directories read 0.00 GB throughout. The 05:25Z job's spill
    (`<root>/<store>/.spill`, `tools/partition_nightly.py:374`) is matched
    by clock only -- it was not running. Not ours to edit; the levers are
    the sibling's (spill bound / `max_temp_directory_size`, or run the two
    jobs' big sorts on fewer days at once) or headroom. Also not ours, and
    cleared as a suspect in the same pass: `.pytest-tmp/pytest-110` reads
    16.4 GB in `du` -- zero-filled fixture files, which `compress=zstd`
    stores as almost nothing (the 02:38Z write moved the series < 3 GB), and
    pytest's keep-3 rotation drops it on the next suite run. Fix:
    `health.fs_floor_text` -- the `HOSTFS` line carries the window's lowest
    5-min sample, its instant, how far it sat under its own hour's ceiling,
    and `PAST the threshold by N GB` / `N GB short of the threshold`. The
    kubelet samples every ~10 s against our 5 min, so the floor is an upper
    bound: short proves nothing, PAST proves the crossing. 1 test, red
    against two mutants, both landings checked with `cmp`. **Rule: a
    threshold on a shared resource is crossed by the MINIMUM, so an
    instrument that smooths transients away to price the trend (ceilings,
    medians) must publish the floor it discarded beside the limit; and
    "churn" is a tenant with a name -- when a transient recurs at a clock
    time, list the units that start before it and match its END.**

190. **2026-11-04 -> 2026-11-13 14:55Z -- the digest counted the kubelet's
    eviction ATTEMPTS for nine days and never printed what one led to.**
    `HOSTFS` reads `"Eviction manager: attempting to reclaim"`, which the
    kubelet logs every ~10 s for as long as pressure lasts: a duration in
    passes, wearing the word "eviction". The outcome lines sit beside it in
    the same journal read and were dropped by the regex. Read 2026-11-13
    14:52Z over 24h: 579 attempts = **214 pods evicted** (170 distinct
    names; `prometheus-...-0` 17 times, `alertmanager-...-0` 16,
    `argocd-application-controller-0` 16 -- StatefulSet pods come back
    under the same name and are evicted again), **353 passes "unable to
    evict any pods from the node"** (only critical pods left: pressure the
    kubelet can no longer answer, 61% of the passes), 5 relieved by image
    GC alone, 7 evictions that timed out. Status entries from 11-04 on
    carried "36 eviction attempts", "50", "83", "489" as the size of the
    problem; the reader could not tell 83 passes that image GC answered
    from 83 pods killed. This is the `memory.events` `max` rule (#121: a
    count of reclaim events says nothing about what they cost) one resource
    over, and it was written down eight weeks before this line was built.
    Fix: `health.parse_kubelet` keeps the four outcomes,
    `kubelet_outcome_text` prints them after the attempt span (`= 214
    pod(s) evicted (170 distinct name(s)), 353 pass(es) with no evictable
    pod left, 5 relieved without evicting, 7 failed eviction(s)`). 1 test
    with one real journal line per outcome kind, each term perturbed; red
    against the mutant that drops the clause, landing checked by diff.
    **Rule: a log line that says an actor STARTED trying is a clock, not a
    cost; before counting it, read the next five lines the same actor
    prints and count the ones that say what happened.**

191. **2026-10-29 -> 2026-11-13 20:29Z -- a standing report's memory fix
    was sized on the term that had just been fixed, and the 4G unit it
    ran in was 1 GB from the kernel the day it shipped.** The 10-29 fix
    for the econ maker bracket (#147) streamed one market's rows at a
    time and predicted `rss_peak_mb` under 3,500 for the next weekly
    run. That run was due ~11-05, was not run until 11-13, and was
    OOM-killed at `MemoryMax=4G` 91 s into the market-ordered `ORDER BY`
    -- before one market was yielded -- having held `hyxstream.duckdb`
    142 s (streamd: one episode, 11 failed flushes, 957,199 rows
    pending, 0 spilled) for no report. Three live runs the same evening
    placed the memory: with the sort moved off the archive (unsorted
    parquet `COPY` inside the hold, sort and replay on a private copy
    after the release) the hold still ended at anon 3,957 MB and fell to
    114 MB when the archive connection closed -- so the peak was never
    the sort's or Python's, it was the SCAN's: `memory_limit` (2.0 GiB,
    half the cap) plus ~2.0 GB the limit does not count (a bare filtered
    `count(*)` over the same window read 2,953 MB). `SET threads = 4`
    was killed again; `SET memory_limit = '1GiB'` moved the peak by
    exactly the difference, to 3,022 MB, with the hold unchanged at
    122-123 s. The 10-29 reading of 3,016 MB was this same sum with a
    smaller window, and its "DuckDB's half of the cap plus one market's
    rows" was right about the first term and wrong about the second.
    Fix: `bookreplay.copy_out` / `scratch_rows` (the hold is the
    selection and two unsorted scans), `queuescore.ARCHIVE_POOL` 1 GiB
    with the spill bound re-derived, and the cost block's `rss_hold_mb`
    (anon at the end of the hold) so the next reading splits the peak
    by phase without an experiment. The six holds this cost the stream
    (142 + 42 + 139 + 122 + ~140 + 123 s, 20:26-20:44Z, every one named
    in `stream_stalls.jsonl`, 0 spilled, no GAP line) are the price of
    not having that split on 10-29. The twin, `simulator.prioritycheck`
    (same sort inside its hold, 24h window, last run 10-29), took the
    same path the next pass through shared helpers
    (`queuescore.archive_pool` / `copy_to_scratch`) -- unit-tested, NOT
    yet run on the live archive. **Rule: a memory
    prediction names its terms and which of them the cap sets; a peak
    that sits at `limit + constant` under every design tried is the
    limit's, and the lever is the limit. And a dated "next weekly run"
    that nothing schedules is a sentence -- this one waited 15 days.**

192. **2026-11-02 -> 2026-11-14 01:56Z -- a tuple grew a column and the
    one consumer that only runs when there is something to classify kept
    unpacking two.** 9bc927a (11-02) made every replay-feeding gap read
    select `shard`, and `replay_run(return_gaps=True)` hands those rows
    on to `compare`, whose `_cause` did `for g0, g1 in gaps`. The loop is
    reached only by a leftover fill that is not within 60 s of a window
    edge, in a run that has a book gap: the 18 h run 20261102T082927 was
    re-derived three times on the new code and reproduced byte for byte,
    so the path read as exercised. The first run with a gap was the
    11-day 20261103T022100 (ended by the 11-13 23:33Z host reboot), and
    the 01:20Z report died on `ValueError: too many values to unpack`
    36 min 34 s in, AFTER the replay, at the last step (47 min CPU, 8G
    page-cache peak). The existing test fed `compare` two-tuples it
    wrote itself, never what `replay_run` returns. Fix (5bbba25):
    `_cause` takes both shapes; a row naming a shard is counted as
    `gap_shard`, apart from `gap`, because the classifier does not know
    which connection carried the fill's market; +2 tests (three-column
    rows through `compare`, red-verified against the old source; the
    SELECT keeps its third column). The sweep for the class found the
    twin in `simulator.simui.session`: the frame's `in_gap` unpacked
    two as well, and was saved from crashing only because
    `load_session` (a 07-07 line) cut the shard off the rows 9bc927a
    had just taught it to select -- so the UI still wiped an event's
    books on every connection's reconnect, the 11-01 blindness that
    commit was written to end. Both fixed, +2 tests red-verified.
    Second cost, self-inflicted the same
    pass: the promote restarted the 2.9 h-old shadow run, which made IT
    the newest finished run with fills, so the nightly unit (and QA's
    freshness check, same selector) moved their subject off the 11-day
    run without a word -- it was re-run by hand with `--run`. **Rule:
    when a row shape changes, grep every unpack of it, not every
    reader that iterates it; and a test of a consumer feeds it what
    the producer emits (build the fixture through the producer or pin
    the producer's shape beside it). Before restarting the shadow with
    a report owed on the run that just ended, run the report first:
    `latest_complete_run` forgets a run the moment a newer one
    finishes.**

193. **2026-11-13 23:37Z -> 2026-11-14 02:41Z -- the digest counted what the
    kubelet's eviction manager DID and had no word for it being unable to
    do anything.** The host was powered off and on at 23:33Z; the
    control plane did not come back (nothing listening on 6443, `node
    "hyz" not found`), and from 23:37:16Z the eviction manager logged
    `failed to get summary stats` every 10 s -- 1,109 passes by 02:41Z --
    instead of an attempt. `HOSTFS` read `786 pod(s) evicted ... 07:22Z ->
    23:19Z` with the disk 23 GB PAST the threshold: a last-eviction time
    three hours old, which reads as the pressure having ended, and in 21
    more hours would have read `kubelet quiet (0 eviction attempts)`. The
    disk had in fact moved the other way (300 -> 277 GB free; 24 GB of it
    a Steam install at 23:47Z). #98's shape again: a count of events
    cannot tell "nothing happened" from "the counter could not run". Fix:
    `parse_kubelet` keeps the blind passes, the line says `eviction
    manager BLIND since <first after the last attempt>: N pass(es) could
    not read node stats (last HH:MMZ)`, a window with blind passes and no
    attempt is no longer called `quiet`, and blind passes an attempt
    followed are only counted; +1 test on the journal's own line,
    perturbed, red-verified. The cluster is the USER's to restart.
    **Rule: before printing a tenant's silence as its verdict, find the
    line that tenant logs when it cannot look, and read it in the same
    pass as the events.**

194. **2026-10-23 -> 2026-11-14 -- "the newest finished run" as a report's
    default subject skips exactly the runs worth measuring.** #192's
    self-inflicted half (a restart moved the nightly divergence unit off
    the 11-day run before it was reported) was treated as one slip; the
    ledger says it is the selector's normal behaviour. Read 2026-11-14
    against `reports/shadow_divergence/`: run 20261014T030956 (61,812
    fills, 9.5 days) and run 20261023T143153 (29,278 fills, 9.4 days --
    the run with the 28 blind hours of #153's gap wipes) were NEVER
    reported. Each ended at a promote that was followed within the day by
    a second restart (a 23-minute run on 10-23; 0-fill and 6-hour runs on
    11-02), and by the 01:20Z timer the short successor was the newest
    finished run with fills. QA's freshness check shares the selector by
    design (so an unrepairable past cannot pin it), which means it went
    green on the 55-fill run and nothing owed the long one. A long run
    ends at a promote, and promotes come in pairs. Fix: on a day the
    newest run is already reported by this code, the unit measures ONE
    finished run it walked past (`hyxlab.shadowruns.complete_runs`,
    `divergence.next_backlog_run`: newest first, floor 20261014, never
    under `--run`), behind a `.backlog-attempt` marker written before the
    replay and removed after the report lands -- a backlog run that dies
    fails the unit once and is not retried. QA's subject is unchanged.
    +3 tests on the live ledger's shape. **Rule: a selector that takes the
    newest of a population measures the population only if nothing can
    enter it faster than the reader's cadence; when it can, the reader
    owes a backlog, and the backlog needs a bound that is not "forever"
    (one per quiet day, one attempt each).**

195. **2026-11-14 -- the digest read a unit's last RUN off the manager and
    the timer, and a host crash makes both wrong, in opposite directions.**
    The box hard-crashed at ~04:25Z (`last -x`: `crash`; no shutdown
    lines) and booted at 04:26:55Z. At 08:15Z the digest printed
    `FAILED hyxlab-divergence.service ... the manager remembers no run
    since` for a 01:56Z failure the unit had FINISHED three times after
    (02:30Z, 03:57Z, 04:14Z -- hand starts, so the timer stamp never
    moved and `outlived_by_failure` had only the forgetful manager to
    ask), and `OK hyxlab-poly-sweep.service last ran 4.0h ago` for a
    sweep the crash killed 7 minutes in: the persisted `LastTriggerUSec`
    said the 04:15Z slot was taken, the dead run left no failure record
    (the manager that writes one died with it), and the next slot was
    24 h away. A false alarm and a silent lost day from one cause. Class:
    #126/10-05's "the manager forgets on restart", reaching the two
    cases that fix did not enumerate (failure-then-success-then-reboot,
    and start-then-reboot). Fix: `collector.health.read_unit_jobs` reads
    the journal's start/close records per invocation
    (`USER_INVOCATION_ID`, `_BOOT_ID`); a finish after the failure clears
    it, and an OK row whose last start has no close in a boot that is
    over prints `CUT` (ATTENTION). Replayed over the real journal as of
    08:15Z: exactly one CUT, the poly sweep. +6 tests on that night's
    records, three mutants killed. The sweep was restarted by hand at
    08:16Z. **Rule: after a reboot, "did it run" has three witnesses --
    manager, timer stamp, journal -- and only the journal survives the
    crash AND saw the end; a stamp that records a START is not evidence
    of a FINISH.**

196. **2026-11-14 -- every shadow start since the stream began writing
    per-shard gap rows (2026-11-02) seeded most of its books as UNKNOWN,
    and the divergence report agreed with it because it seeded the same
    way.** The seed window was "since the last book gap"
    (`max(ended_at)` over `stream_gaps`), true to its comment while every
    gap row was channel-wide: after one, every book had been re-imaged.
    With one row per SHARD the newest row is one connection's reconnect,
    and the seed replays only DELTAS for the other nineteen, which an
    unseeded book rightly refuses -- so a market's book stays unknown
    until its own connection happens to reconnect, hours later or never.
    Found by restarting the shadow for an unrelated change (the 60 s
    poll): `seeded books from 452312 archived events (0 top states)`,
    floor = shard 17's 13:00Z reconnect. Measured on the run before it
    (20261114T042655, booted with the stream, floor = the LAST shard's
    seq_reset so only 3 of 20 shards' images were inside the window):
    snapshots/h 4.3k, 4.2k, 11k, 4.2k, 5k, 16k, 28k, 23k, 39k across ten
    hours while events/h FELL -- each step a burst of shard reconnects
    in `stream_gaps` (08:49-08:52Z, 10:12-10:48Z); shards 5, 6, 14, 15
    and 18 never reconnected. The 2 h run 20261114T023033 made 4 fills
    against ~120/h. Nothing alarmed: the divergence replay took the same
    floor, was blind on the same books and matched (4/4, 0.9875), and
    #153's fix (do not wipe OTHER shards' books on a shard's row) had
    made the live poll right while leaving the seed's premise as it was.
    The line that said so, `0 top states`, had printed on 11-03 and
    11-13 and was read as a boot racing the stream. The 11-day run
    20261103T022100 priced it: 2.7% snapshots per event and 554 fills in
    its first 6 h, a steady 8-13% and 1,000-2,000 fills per 6 h after --
    a long run is blind for its first 6-12 h, a short one for its life. Fix:
    `bookreplay.seed_floor` -- the EARLIEST of each shard's last break
    at or before the anchor (bounded below by the last channel-wide row,
    which still wipes everything), with every book gap row after it
    replayed INSIDE the seed so a later break wipes its own shard and the
    re-image restores it; capped at `SEED_MAX_LOOKBACK_H` = 24 h (the
    walk holds the daemon's archive at ~290k rows/s), the shards past
    the cap NAMED on the seed line rather than silently unknown. The
    shadow records the floor (`shadow_runs.seed_floor`, written with the
    anchor) and the divergence replay seeds from the RECORDED floor: a
    run from before has NULL and is replayed as it ran, blind, not as it
    should have run. `run_l2` takes the helper too. Tests: six on the
    helper, one end-to-end shadow test (red on the old code: `1 top
    states` of 2), one divergence test holding both arms. The digest
    got the absolute reading the rule below asks for: `SHADOWSEED`
    (seed events -> top states, shards, capped shards, snapshots per
    event in the first and the newest hour; `BLIND` / `BLIND-START` /
    `CAPPED`), replayed over the real journal at five instants: all four
    blind starts flagged, the fixed run `ok`. The first cut waited for a
    second hour to compare and so passed the 2 h run that made 14
    snapshots from 292,416 events; it now has an absolute floor too. **Rule: when a
    table's rows change SCOPE (channel-wide -> per shard), every reader
    that aggregates them is a different claim than it was, and the one
    that takes a `max` is now about one member. Fix the writer and the
    obvious reader and then grep for the aggregate. And an agreement
    between a system and the replay built to check it is evidence only
    about what they do DIFFERENTLY: a shared premise passes through a
    match rate untouched -- read an absolute yield (snapshots per event,
    top states per seed) beside it.**


197. **2026-11-14 -- a directory-wide formatter run restarted the stream
    daemon, and the status entry had already said no daemon's code would
    move.** Class: unverified-prediction / tool-scope; site: the pass
    itself (`ruff format -q hyxlab simulator`, then `git add -A hyxlab
    simulator ...`), surfaced by `scripts/promote.sh`. The second pass of
    the 20:15Z run added a helper to `hyxlab/shadowruns.py` (in no
    daemon's closure) and formatted the two DIRECTORIES it had edited
    rather than the files. Two kernel files last touched before a style
    change were still unformatted, and ruff rewrapped them:
    `hyxlab/importclosure.py` and `hyxlab/lockid.py`, three lines each,
    no token changed. `git add -A` staged them unread, the commit message
    named one file, and the status entry -- written BEFORE the promote --
    said "no daemon's code moved". `lockid.py` is in `collector.streamd`'s
    and `simulator.shadow`'s closures, so the 21:15Z promote correctly
    restarted `hyxlab-stream` (stop 21:15:50Z, clean drain, start
    21:16:04Z; its 16.8 h run ended, and the eighteen book connections
    came back in 30 s batches, so each shard's books were dark until its
    own reconnect) and deferred the shadow as "runs OLD code". The restart
    decision was right; its input was not what the pass believed it had
    committed. The promote output that named the file (`executes changed
    file(s): hyxlab/lockid.py`) was cut off by the `tail -n 16` the pass
    read it through. Fix: the one remaining unformatted tracked file was
    formatted (`scripts/daemon_imports.py`, in no closure) and
    `tests/test_lint_scope.py::test_no_tracked_file_is_waiting_for_the_formatter`
    holds `ruff format --check .` at zero, so a formatter run can only
    move what its author edited. **Rule: before a promote, read
    `git diff --name-only stable main` and run `daemon_imports.py
    intersect` on it for each daemon root -- the prediction "nothing
    restarts" is that command's output, never a memory of what was
    edited. Format the files you changed, not their directories; stage by
    name; and read a promote's output from the top, where it says what
    moved.**

198. **2026-11-14 22:01Z -- an autoloop pass's ad-hoc archive read took
    46.4 GiB and the kernel's global OOM killer ended the run.** The fifth
    pass of the 20:15Z run was armed with "do NOT attach the stream archive
    again unless a line shows a real fault", attached it anyway (21:59:56Z)
    and asked for two ten-minute windows of `book_events` as ONE predicate:
    `(recv_ts in window A) OR (recv_ts in window B)`. The fourth pass's
    read of the same half hour, one conjunctive range, held the file 0.9 s.
    This one ran 85 s to `anon-rss:48628816kB`; the kubelet invoked the
    global OOM killer, the python was killed, and the unit's default
    `OOMPolicy=stop` SIGTERMed claude mid-pass (`result=oom-kill`, 46.8G
    peak). Cost to the stream: one 84.8 s stall episode, 504,279 rows
    pending at peak, 0 spilled, drained at 22:01:31Z; no other process was
    killed. Two causes, each sufficient to matter. (a) **The unit was
    uncapped**, so `hyxlab.memcap` left DuckDB at 80% of host RAM (48 GiB
    on a box with ~46 GiB available) -- #87's QA failure again, in the one
    unit `tests/test_unit_memory_caps.py` excused, on a docstring that
    said "its 45.2G peak is Claude, not a query". Nobody had measured
    that; the import walk cannot see a shell script, and the carve-out's
    argument was about the walk, not about what runs in the cgroup (the
    #96 shape). (b) **An OR of two ranges on the sort column is not a
    bound.** Measured 2026-11-15 on a synthetic 400M-row table sorted by
    `recv_ts`, DuckDB 1.5.2, 4 threads, fresh read-only attach each: one
    range 0.010 s / 4 MB of buffer pool; the OR of two such ranges 0.329 s
    / 176 MB; an unprunable predicate (full scan) 0.516 s / 275 MB; the
    same two ranges as `UNION ALL` of two single-range selects 0.019 s /
    6 MB. The zone maps prune a conjunction and do not prune a
    disjunction. NOT measured: the killed query's plan on the real archive
    (it is not being re-run). Fix: `hyxlab-autoloop.service` declares
    `MemoryMax=20G` (memcap hands DuckDB 10 GiB), `OOMPolicy=continue` (a
    kill at the cap is one command's exit 137, not the run) and the
    `cgmem.sh` stop reporter; `test_autoloop_is_capped_and_survives_a_kill_at_its_cap`
    holds both, red-verified by deleting the cap line. **Rule: two windows
    are two queries (or a `UNION ALL`), never an `OR`; and a unit is
    "not a DuckDB unit" only if nothing that runs in its cgroup opens one
    -- the entrypoint's import graph is one way to reach a database, a
    heredoc is another.**
    A second finding came from proving the cap. The full suite inside a
    `MemoryMax=20G` scope (2654 passed; `max 0`, `oom_kill 0`, peak 15.0G,
    page cache) failed ONE test,
    `test_the_default_limit_is_host_ram_and_not_the_cgroup_cap`, whose
    docstring said it would redden "the day DuckDB reads `memory.max`
    itself". DuckDB 1.5.2 does: its default in a 20G scope is 16.0 GiB,
    in a 2G scope 1.5 GiB -- 80% of the CAP. The test had only ever run
    uncapped, where both readings agree. `memcap` keeps its reason (it
    pins 50% of the cap, not 80%); its docstring's "believing it had 48.2
    GiB" under a 2G cap is a 2026-08-26 reading not re-measured here and
    left unedited (the module is in every daemon's closure, #197); the
    test now states the base for both states. On this DuckDB the 48 GiB
    default belongs only to an UNCAPPED process -- which is what QA was
    on 09-25 and what this unit was until today.
    Re-measured the same day in a transient SERVICE, not a scope
    (`systemd-run --user --wait --pipe -p MemoryMax=2G`): default
    `memory_limit` 1.5 GiB. DuckDB has been pinned at 1.5.2 since
    2026-07-07, before the 08-26 reading, so "a 2G service believes it
    has 48.2 GiB" was most likely read in an uncapped login shell and
    attributed to the unit; the 08-26 kill is still explained (1.5 GiB of
    pool plus the host process against a 2G cap) and the 50% share is
    still the fix. QUEUED, not done: correct the two docstrings
    (`hyxlab/memcap.py`, `store.cgroup_memory_limit`) in the next promote
    that restarts the daemons for a real reason -- a docstring is not one.

199. **2026-11-15 10:03Z -- QA was cgroup-OOM-killed inside the check that
    #142 had "bounded", because the bound was a width in HOURS.** The seq
    check walked `SEQ_SLICE_HOURS = 2` slices, commented "~24M rows at the
    expansion's measured rate". Counted on the killed run's own snapshot:
    the thirteen slices of its 26 h window held 20-95M rows, 80-95M each
    from 11-14 18Z to 11-15 04Z (a Saturday evening), ~700M in all. The
    11-08 run passed with its evening slices at 65-78M; this one died at
    `anon-rss:12540776kB` against the 12G cap (DuckDB limit 6G), three
    minutes in, and every check after it -- the whole daily record -- went
    unread. A bound on the work has to be in the unit the memory follows,
    and a time slice's rows follow the venue's traffic: the average the
    constant was sized on is not the slice that kills. Fix: 0.5 h, measured
    on the same snapshot at a 6G limit -- 192 s for the window, anon peak
    6.97 GB; the deployed width is in the oracle test's parameters.
    Promoted 10:15Z and QA re-run by hand. Two things the kill exposed and
    this pass did not fix: (a) a killed QA leaves its 340 GB-nominal
    reflink snapshot in `data/qa-snapshot` until the next run empties it
    (615 MB exclusive after ten minutes, growing with every block the live
    file rewrites, on a disk past the kubelet's line); (b)
    `tests/test_hyxlab_qa.py` stamps `NOW` at import, so a suite slowed
    past ~15 min by host I/O pressure (the sibling's lake nightly, PSI io
    full 36%) fails 15 freshness tests on its own clock and blocks the
    promote -- it cost this pass one promote attempt. **Rule: size a slice
    on the busiest hour's rows, say so next to the constant, and name the
    row count at which it must be re-measured.**

215. **2026-11-19 08:40Z -- the Kalshi sweep opened every run by holding
    the collector's archive 57-138 s to refresh a 16,611-row table, and
    the line that said so was read past for at least a week as "the
    sweep's long bursts".** `[burst] long write burst: held hyxlab.duckdb
    93.7s [by statement: other 93.5, close 0.2; cpu 28.8s main thread,
    61.8s process]` at 06:11:34Z on 11-19 (56.7 / 101.1 / 94.1 / 138.0 /
    88.4 / 98.5 s on 11-13..11-18), with the 06:10Z collector cycle
    landing at 06:11:49Z instead of :24. #212/#213 hunted the 45-80 s
    bursts that were the pandas bind tax and predicted `long write burst`
    lines "gone"; this one survived the fix unchanged because it never
    was that. `Store.upsert_series` ran `executemany("INSERT OR REPLACE
    INTO series VALUES ...")`: one autocommitted transaction per row
    against the primary key. Replayed on a reflink copy of the Thu slot
    with the STABLE interpreter in a 6G unit: 138.7 s (cpu 66.7 s) as
    shipped, 24.2 s inside one explicit transaction, 1.44 s staged into a
    temp table and merged by one `INSERT OR REPLACE ... SELECT` (stage
    1.42, merge 0.02); the fixed code on the same copy, 16,612 rows in
    1.50 s. `_prior_run` in the same burst is 0.04 s. Fix: the staged
    merge, a repeated key keeping its last row as before (one statement
    may not replace a row twice -- mutant red), empty input a no-op.
    1 test, 2 mutants red, each asserted to land. Promoted with
    `hyxlab-stream`/`hyxlab-shadow` deferred: `hyxlab/store.py` is in
    both import graphs and neither calls `upsert_series`. FIRST READING
    OWED: the 11-20 06:10Z sweep prints no `long write burst` line before
    its `listings:` line (the tail prints only past the threshold, so the
    proof is the absence plus `listings:` landing ~06:10:05Z, not
    06:11:3xZ). Rule: **when a fix predicts a class of line "gone", read
    the survivors by their `[by statement: ...]` part before the count --
    a line of the same name at the same clock time every day with a
    different part is a different defect. And `executemany` of a keyed
    upsert is a transaction per row: stage, then merge in one statement**
    (`upsert_markets` already did).

216. **2026-11-20 02:15Z -- the box was off the internet for 11.7 minutes
    and came back on a different path, and the digest printed the effects
    with no cause.** `r8169 ... enp7s0: Link is Down` at 01:59:35Z;
    NetworkManager `CONNECTED_LOCAL` 01:59:41Z -> `CONNECTED_GLOBAL`
    02:11:23Z, when the user joined a WiFi network by hand (`nmtui`). Every
    stream shard sat in `gaierror` backoff (stats lines 02:02Z and 02:07Z:
    0 rows), the 02:00Z and 02:05Z collector cycles were all-error, two
    breadth runs exited 75. The 02:15Z digest read `DEAD-AIR ... 02:07Z,
    GAP lines 49` and `RECENT hyxlab-breadth 2x CLEARED` -- two symptoms
    in two unit rows, and no line for the uplink, the same shape as #152
    (RAM) and #156 (disk): a shared resource with no unit has no row. And
    nothing said the default route had moved from the wired NIC to
    `wlp6s0`, a standing change under every receive-lag reading taken
    after it (status item (b) compares 00-04Z lag across exactly this
    night). Replayed over the journal's 54 days before shipping (#161):
    12 not-online spans, 6 of them reboots (one the 10-05 381-minute
    power-off) -- so a span holding a boot boundary is tagged, not counted
    as an uplink loss -- and one outage nobody had recorded: 11-09
    10:17-10:29Z, 8.1 + 2.4 min, 242 `gaierror`/ping-timeout lines in the
    stream journal. Fix: the digest's `HOSTNET` line -- NetworkManager's
    not-`CONNECTED_GLOBAL` spans in 24h (a window that opens or closes
    inside one prints a bound), the kernel's link-downs per interface with
    where the last event left it, and the default route's interface and
    kind from `/proc/net/route` + `/sys/class/net/<if>/wireless`.
    `tests/test_health_hostnet.py` (+13, fixtures are the journal's own
    lines; 5 mutants red, each asserted to land). Second lesson, small:
    `test_the_digest_opens_no_database` scanned the SOURCE for the
    substring `connect` and went red on NetworkManager's state name in a
    string; it now walks the AST for a connect-named call or import (a
    planted `connect_retry` call turns it red).


217. **2026-11-20 08:20Z -- with the disk 58 GB from full, the two claims
    the user item rests on ("`~/scratch/backupcap`/`polycap` free nothing",
    #175; "the backup slots are 4.4 GB exclusive") were both readings of
    `btrfs filesystem du -s`'s `Exclusive` column, which cannot make
    them.** An extent mapped by two files INSIDE the directory and by
    nothing outside it is `Set shared`, not `Exclusive`, and a delete of
    the directory frees it: `backupcap` prints `Exclusive 0.03 GB, Set
    shared 59.1 GB` (it holds three reflinks of one 25 GB file and two of
    one 34 GB file), which reads as zero OR 59 GB freed -- #175 took the
    first column and called it the price. `Exclusive` is a LOWER bound.
    Measured the other side by FIEMAP (`scripts/extprice.py`: each file's
    physical extents minus every extent a named other path maps, an UPPER
    bound since an unnamed sharer still pins): backupcap 0.05 GB (+0.24 GB
    logical compressed), polycap 0.03 GB, the 21 slot files 5.86 GB against
    btrfs's 4.71 -- the 1.15 GB between is extents two slots share with
    each other and the live file has already rewritten. So both claims
    HOLD, now bracketed from both sides, and nothing this lab owns moves
    the date. No cost this time; the cost would have been the mirror of
    #175 on the day a set of old slots held tens of GB only among
    themselves and the page said 4. Rule: **a directory's deletion price
    has two bounds -- btrfs `Exclusive` from below, extents no named
    sharer maps from above -- and a candidate is priced when they agree.
    `Set shared` is not a price.**

218. **2026-11-20 08:27Z -- every full suite run stamped the dev tree's real
    QA record: `reports/qa/sections.json` read `collect-skips.last_ok` at
    the suite's own wall clock, found only because the file's mtime sat
    next to a report listing.** `collector.qa.STATE` is cwd-relative on
    purpose (each checkout keeps its own record), so it is not a `data/`
    sidecar and conftest's `_redirect_sidecars` -- whose coverage test
    derives its set from sidecar constants -- never reached it; the eleven
    `qa_collect_skips` tests in `tests/test_hyxlab_writer_lock.py` call the
    check without patching it, and the one arm that is a real pass writes.
    Production is untouched (the stable worktree has its own record), but a
    by-hand `python -m collector.qa` from the dev tree would have printed
    "last verified" from a test, and the same shape forged telemetry twice
    before (the 429 sink, the 09-10 spool leak). Fixed as the class:
    conftest's autouse `_redirect_qa_state` points `qa.STATE` into
    `tmp_path` for every test, `QA_STATE_SHIPPED` keeps the shipped value
    for the tests whose subject is the constant, and
    `tests/test_qa_state_isolation.py` drives the writing arm with a
    vacuity guard (red with the redirect removed, mutant watched landing).
    The dev record's `collect-skips.last_ok` is a test's stamp of unknown
    age and was left as found. Rule: **a guard derived from one naming
    convention ("sidecar constants under `data/`") covers that convention;
    state that is cwd-relative for a different reason needs its own line --
    after a full suite, `git status` is not the check (the file is
    ignored), `find <repo> -newer <suite start> -not -path './.pytest-tmp/*'`
    is.**

219. **2026-11-20 14:20Z -- the disk item carried `hylshi-worktree-backups
    84.6 GB` as one line of a candidate list for a week, and the line hid
    a retention whose premise had failed.** Opened by file class with the
    disk 50 GB from full: 14 `db-*` and 14 `plain-*` day directories
    (rotating on the sibling's `--keep 14`, ~1 GB a day) and 93
    `source-YYYY-MM-DD.tar.gz` files, 08-20..11-20, 109.4 GB -- 106.8 GB
    of it in the 79 older than the newest 14. Plain files, `st_nlink` 1,
    `btrfs filesystem du` Exclusive == Total on each, so both of #217's
    bounds agree by construction. The sibling's `tools/backup_snapshot.py`
    keeps them on `--keep-source`, default 120, a horizon its own
    docstring sizes at "~20MB/day"; the archives ran 1.35-8.61 GB a day
    from 10-08 to ~11-06 and are 0.14 GB again now, so the bulge sits
    until February. Every pass since 11-13 re-priced the directory as a
    lump (84.6 -> 121.7 GB exclusive) and wrote "the user's call what
    goes" -- true, and it left the user to find that the lump is one
    setting. Not ours to delete or to edit; sent to the sibling's own
    session and written at the top of the user item. Rule: **a deletion
    candidate that is somebody's ROTATION is priced per file class
    against the retention its owner wrote down, not as a directory: the
    useful finding is the class whose count exceeds its stated keep, or
    whose per-day size left the figure the keep was sized on.**

283. **2026-12-05 21:10Z -- two daily writers of `data/hyxlab.duckdb`
     had no disk floor: `hyxlab-tradepass` (06:35Z) and `hyxlab-signals`
     (04:40Z)** (class: #96's carve-out by another road -- a guard
     installed where the failure was SEEN reaches the callers that
     failed that day, and the population it owes is defined by the
     resource). `hyxlab.diskfloor` refuses a write burst under 1 GiB free
     before it attaches, because a checkpoint cut off by ENOSPC tore the
     file on 11-30 (#257). It went in on 12-01 where the day's failures
     were: `sweep.writer_burst`, the poly flush, the collector, the
     stream, the shadow, then breadth. `collector.trades_backfill` and
     `collector.signals` take `data/writer.lock` by hand and attach
     through `held_open` -- three read-write attaches a run and one --
     so neither passes through any of those, and neither had met the
     floor: the crossings of 12-01 and 12-02 were 15:30Z-18:25Z and
     these fire at 04:40Z and 06:35Z. Found on 12-05 with the disk at
     10 GB and falling 1.4 GB an hour, by asking of each unit that fires
     overnight what it does at the floor and grepping
     `refuse_below_floor` by module against the units' `ExecStart`. The
     rule sentence in ops.md said "the by-hand tools ... still
     traceback", which was read for four days as the whole remainder;
     a traceback would at least have been a refusal, and these two did
     not refuse. Fix: the floor is asked inside the flock before each
     read-write attach (and, in signals, before the first request);
     `cli` (the unit's entry; `main` stays the body) files a refusal as `[tradepass] SKIPPED: archive disk FULL`
     / `[signals] SKIPPED: ...`, exit 75. Nothing is lost by stopping --
     a market is marked only in the flush that lands its prints, and the
     signals watermark is read from the archive. 9 tests, 11 of 11
     landed mutants; `tests/test_batch_writers_disk_floor.py` derives
     the unit modules from `scripts/systemd/*.service` and fails any
     that holds a read-write `held_open` / `open_retry` and never calls
     the floor. Rule: **when a guard for a shared resource is installed
     in response to an incident, enumerate the resource's writers from
     the units and assert the guard on each -- the callers that failed
     that day are a sample, and the ones on another clock hour are the
     ones the sample cannot contain.**

282. **2026-12-05 15:00Z -- the Kalshi sweep's watermark assumes markets
     settle in the order they close, and steps over the ones that do
     not** (class: EXP-931's range loss, by a door that fix left open --
     a resume point taken from the rows a FILTERED listing returned is a
     claim that nothing below it can still pass the filter). The sweep
     lists one series at a time with `status=settled`, by close time from
     the series' watermark, and sets the watermark to the newest close it
     saw. On 2026-12-04 the 71 markets of `KXSILVERH-26DEC0401` closed at
     06:00Z and settled at 15:26:29Z, 9.4 h later; the sweep reached the
     series at 14:47Z, took the settled markets closing up to 14:00Z and
     moved the watermark there. The 12-05 run asked from 14:00:01Z. The
     archive's KXSILVERH markets by close hour for 12-04 read 00..05 and
     07..21: the 06Z hour was never listed. A series with no watermark
     has the same hole
     at its `--days 2` floor (`KXMISOINDM`: closed 12-01 04:59Z, settled
     12-04 17:16Z, the next sweep's floor 12-03 09:29Z, logged `no
     settled markets`). The sweep's own record cannot see it: `errors
     0`, the row `ok`, the watermark advancing. `collector.reconcile`
     sees the half that TRADED -- its census is the trade wire against
     the archive, after a two-day grace and inside a request budget (508
     in scope at 12-05 10:05Z, 75 processed a run) -- and I wrote "nothing
     could see it" into this entry before reading that module's first
     paragraph; corrected before the commit. The half that never traded
     is on no wire: 58 of the first run's 74, quote candles only, gone at
     the venue's purge with no witness. Found by accident of method -- a
     probe for
     a cheaper enumeration (one all-series listing instead of 4,860
     per-series ones) was compared against the archive in BOTH
     directions, and the direction nobody needed for the cost question
     (listed and not archived) had 566 rows in one hour; sorting those
     into by-design (excluded categories), owed-tomorrow (an errored
     series) and unexplained left the unexplained. The witness is the
     venue's own: `/markets` filters on settlement time across all
     series (`min_settled_ts`/`max_settled_ts`; probed, every row's
     `settlement_ts` inside the 10 minutes asked). `python -m
     collector.settled_audit` walks what settled in a window (~4 requests
     an hour), and a market of a swept series that was settled before the
     series' newest sweep, has no `trades_swept` row, was never listed
     and sits at or below the watermark (or the series has none) is one
     the sweep will not ask for again; `--commit` hands each close time
     to the sweep's own below-watermark repair. First run, 34 h to 15:09Z:
     133,968 markets settled, **74 never listed in 2 series, 16 of them
     traded**; repaired at 15:11Z (71 + 7 markets, 1,966 candles, the
     watermarks untouched, the archive held 0.39 s). 16 tests, 18 of 18
     landed mutants. NOT done: the audit is by hand -- it is not yet a
     step of the daily sweep or a QA check, and the days before 12-04 are
     being read as this is written (status.md). **Done 12-05 20:5xZ:**
     the standing sweep's last step since the 12-06 run
     (`sweep.SETTLED_AUDIT_STEP`, `settled_audit.run_step`: window from
     the start of the last audited run, repair, read-back, its own
     ledger) and QA's `kalshi late settlers audited and repaired` on the
     done line's `settled_audit.status`. The first cut of the step
     counted a missed market that closed past the repair's 60-day floor
     as unrepairable (`beyond_horizon`) because `sweep_series` clamps a
     repair's floor to the purge horizon; its own live rehearsal read
     1,414 of 1,414 missed markets into that class, and two probe
     requests showed the venue serving them (closed 08-03, settled
     12-03, listed by close time, candle and all). The clamp encoded
     "old close = purged" and the audit's markets are exactly the ones
     for which that is false; the repair now passes `purge_clamp=False`.
     **A class named "cannot be repaired" is a claim about the venue:
     ask the venue once before shipping the class.** Same evening, the
     rule itself: `find_missed` filed a market that settled after its
     series' newest sweep as `settled_after_sweep` ("tomorrow's") before
     it looked at the watermark -- but under a watermark no later sweep
     asks for it, so it was already a hole, found a day late by the next
     audit's window and not at all when the series errored or was
     skipped on that next run (the audit measures against the stale
     sweep again, and the window after that starts too late). Under a
     watermark a settled market with no row is now missed whenever it
     settled; the settle-time test is kept for series with no watermark.
     Rehearsed live over 14 h: 53,658 settled, 34,512 above a watermark,
     153 `settled_after_sweep` (no-watermark series), 0 missed. Rule: **a watermark over
     a listing that filters on a state (`settled`) is sound only if rows
     enter that state in watermark order; when the venue offers the
     state's own timestamp, enumerate by that and keep the watermark for
     cost only. And when comparing a new enumeration to an old one,
     classify BOTH difference sets to zero -- the half that does not
     bear on the question you came with is where the old one's holes
     are.**
281. **2026-12-05 14:45Z -- `first ENOSPC in 0.6 d at the window's
     largest dip (10 GB)` for a day, and the 10 GB was a rise** (class:
     #214 again, one threshold down -- a fix that borrowed another
     clause's constant instead of stating its own definition). #214
     taught `health.sample_dips` that a sample taken before a cleanup, in
     the cleanup's clock hour, is not a dip; it decided "cleanup" with
     the PACE's reset rule, a rise past max(10%, 50 GB). That rule's
     50 GB floor is from #204 and answers a different question (may
     older samples vote on the burn; a sibling's spill lifting must not
     reset it). On 12-05 00:50:40Z -> 00:55:29Z free space rose 26.03 ->
     35.93 GB (unattributed, not ours); 9.9 GB is under the floor, so the
     eleven samples of the 00Z hour before it were each "a dip" of up to
     10.0 GB under a ceiling taken after them. The largest fall-and-
     return in those 24 h was 1.5 GB. From 00:55Z the digest's ENOSPC
     date stood ~10 h early (at ~1 GB/h), on the one day the date was
     the line's point: five status entries quoted `first ENOSPC in
     0.7-0.8 d ... (10 GB)`, the standing user item among them, and the
     ops rule says to quote exactly that clause. Found by tabulating the
     raw 5-min series to look for the dip and finding none. Fix: a dip
     returns only to a level it had been at -- when the hour's ceiling
     was taken after the sample, the sample is measured against the
     LOWER of that ceiling and the level before it (previous hour's
     ceiling, this hour's earlier samples). No threshold. Replayed on
     the live series: `first ENOSPC in 0.9 d at the window's largest dip
     (3 GB)` (the 3 GB is burn since the previous hour's ceiling, the
     early side, kept). Tests from the night's 38 real samples with a
     naive-reading vacuity guard, a fall-and-return of the same size,
     one straddling the hour, a two-hour spill charged once at its
     onset; 7 of 7 landed mutants (an eighth was equivalent and the dead
     `max(0, ...)` it exposed is gone). Blind side, written in the
     docstring: a spill whose onset is before the read's first sample
     reads as no dip when it lifts. Rule: **when a fix needs to tell two
     shapes apart, write the definition of the shape ("a level that comes
     back comes back to where it was") and test that; a threshold taken
     from a neighbouring clause carries the neighbour's reasons, and its
     blind band is wherever those reasons do not apply. And before
     quoting an instrument's most alarming clause for a day, open the
     series under it once.**
280. **2026-12-05 09:00Z -- the poly sweep's flush trigger counted
     enumerated markets through two changes that emptied what a market
     carries** (class: #277's "name the unit the cost is charged in",
     on our own side of the wire -- and a prediction made against a
     comment that already refuted it). `FLUSH_MARKETS = 100` was priced
     on 10-25 (#138) when every enumerated market brought a full tail,
     ~74k prints a batch; its own comment says the trades dedup costs
     one read of every Polymarket `trade_id` "per FLUSH, not per row".
     Then the resolved skip (10-19, already live) left the closed
     segment fetching about 9 markets in 100, and the since-walk
     (12-05) cut an open batch to ~17k prints -- and the trigger still
     fired every 100 enumerated markets. The 12-05 run: `197 attaches`,
     138 of the bursts for 1,284 fetched closed markets among 13,770,
     flush `trades` 34.7 min for 1.95M fetched prints against 34.5 for
     5.13M the day before, 2,505.9 s held on the collector's file. The
     02:52Z entry had registered Q4, "flush `trades` 20-30 min: the
     dedup is mostly a per-flush scan, so it falls less than the rows
     do" -- a hedge toward the right mechanism that still predicted a
     fall the mechanism does not allow; the flush count had not moved.
     Fix (`poly_sweep.flush_due`): a batch is due at 100,000 staged
     price + trade rows or 1,000 enumerated markets. Measured first on
     the Sat slot: the anti-join at 500 markets / 415k staged rows 3.3 s
     and at 1,000 / 778k 3.3 s. Found only because the prediction was
     written down with a number. Rule: **a batch trigger counted in a
     unit is a claim about what one unit carries; re-read it in the
     change that empties the unit. And when predicting a cost, find the
     sentence in the code that already says what it scales with.**
     Also this pass: the promote's gate stopped on
     `test_every_sidecar_constant_is_redirected` (the new backfill
     tool's `LEDGER`), the second gate stop in two days from a
     repo-scanning test my by-eye pre-check did not run -- the
     pre-check is now the scanners plus the module-named files, by
     command (ops.md).
279. **2026-12-05 03:00Z -- the tail's 3,000-print cap outlived the
     server that imposed it, as a default argument** (class: a limit
     inherited from a retired constraint -- #154's migration kept the
     number and wrote down that it was now ours, which is the moment a
     constraint becomes a choice and nobody chose). v1's data-api served
     the last 3,000 prints of a market and no more. v2 (2026-11-03) pages
     past it, and `trades_tail` kept `max_offset=3000` with the docstring
     "v2 pages past it, so the cap is now this function's". For a month
     the cap dropped prints the venue was serving, on exactly the fetch
     that cannot be repeated: a market's closing run, after which
     `poly_resolved_complete` skips it for good. Measured on two backup
     slots and 24 requests: of 238 markets that closed between the 12-02
     and 12-03 runs, four added exactly 3,000 prints and the venue holds
     109, 1,021, 19 and 1,335 more from after the 12-02 run's start --
     2,484 in one day (two controls under the cap: 0 and 0). Found by
     asking #278's late-print question of the closed segment and reading
     `max(added per market) = 3000` in the answer: a maximum sitting on a
     round constant. Fix, built and rehearsed, OFF until the open
     segment's first run is read (`poly_sweep.CLOSED_WALK`): a closing
     market is walked since its last fetch as well as tailed and the two
     are joined; `walk_extra` on the done line counts what the tail alone
     would have dropped. Rehearsed on 65 closed markets: 0 rows lost, 728
     gained in one capped market, that market's prints since the cutoff
     equal to the venue's 3,020 (the tail alone: 3,000). And the reach is
     wider than closing days or the month since v2: of 24 markets sampled
     from the 6,584 that hold 3,000+ archived prints, 21 tapes ended
     inside 50 pages at the venue and 19 of those are longer than the
     archive's copy (median x1.17, max x10.7; 3 more still paging at
     50,000), back to 2025-06 -- the venue now serves what v1 refused, so
     the v1-era samples can be completed too. A first-seen market at the
     cap gets a walk of its own under `FIRST_SEEN_PAGES` (0 = off;
     rehearsed at 50 on 65 markets: 92,532 prints -> 754,669, three
     markets equal to the venue's whole tape). Nothing is lost for good,
     so what is behind is a backfill, queued behind the disk
     (`CLOSED_WALK` on and the backfill tool built 12-05 09Z,
     `collector/poly_tape_backfill.py`; the run itself still waits on
     the disk). Rule: **when a migration
     removes the reason for a limit, the limit is deleted or re-derived
     in the same change; "now ours" is a decision that needs a number.
     And read an aggregate's MAXIMUM against the constants in the code
     that produced it: a max equal to a cap is the cap binding.**
278. **2026-12-05 02:40Z -- the poly sweep fetched every open market's
     whole trade tail every day to insert the ~3% of it that was new**
     (class: #277's, asked of the other sweep -- and an ABSORBER read as
     a reason, where it was only a use). `poly_sweep._fetch_market` read
     each tail `from offset 0` since v1; the 12-04 done line's open
     segment is 4,390,886 prints fetched in ~11,700 requests and 191.4
     min, and a 150-market sample put a market's prints newer than 24 h
     at median 1, mean 22. Two sentences kept it there. `TAIL_PAGE`'s
     comment: "kept at v1's 500 so a tail costs the same request count
     the sweep's 420-463 min band was measured on" -- a budget preserving
     the cost it was fitted to, in so many words. And the client's
     ledger: "the daily re-sweep is the absorber" of the ~80 tails a run
     that stop early -- true, measured (#81), and it made the full
     refetch look load-bearing for 5,700 markets when it is load-bearing
     for the tens that stopped. Fix (`collector/poly_sweep.py` `TailPlan`,
     `collector/venues/polymarket_tail.py`): an open market a prior run
     fetched is walked since that run's START less an hour, 20 markets
     to one merged request; a market owing a tail, never fetched or
     archived resolved keeps the full tail, as does the closed segment;
     every market takes the full tail one day in seven, and that day it
     is walked as well and the two are compared (`audit_missed`). The
     premise was measured before the build, on two backup slots: of
     98,542 prints the 12-03 run added to 5,307 open markets, none was
     older than the 12-02 run's start. Proved by a two-arm rehearsal on
     214 markets: 453 requests against 83, `trades` identical (176,249
     rows each, 0 in either alone). 22 tests, 27 of 27 landed mutants.
     Rule: **when a redundant pass is defended by what it absorbs, count
     the absorbed -- then give the absorbed their own path and the rest
     the cheap one. And a cutoff is a claim about how late the source
     can be: measure the lateness on two snapshots before building on
     it.** Caught before the promote, not after: the walk was first
     written into `collector/venues/polymarket.py`, which the stream
     daemon imports -- `scripts/daemon_imports.py intersect` named it and
     the promote would have restarted a 59 h stream run for a function
     only the sweep calls. It moved to its own module. A venue-client
     change for a batch unit goes where the daemons do not import.
277. **2026-12-04 20:20Z -- the sweep's `0.50 s per market` was a fact
    about OUR request shape, and five months of budgets treated it as a
    fact about the venue** (class: #90's unmeasured cause, on a cost --
    a rate fitted at r 0.89-0.99 stops being questioned exactly because
    it fits). `sweep_series` made one candlesticks request per settled
    market from its first version (2026-07). The 10-15 wall model
    (`97 + 8.4 min per 1k markets`), the 12.5 h run budget, the six
    ladders' 8,000-market raises (EXP-1275), KXMVE's exclusion, the
    KXHYPE/KXHYPED untraded skip that gives up quote-only candles
    (#179: "+65 min/day" to keep them) and every post-outage catch-up
    estimate were all priced in that unit, and data-pipeline.md
    said in so many words that the response to a breach "is a per-market
    cost or a category decision, never a budget bump" -- then nobody
    looked for the per-market cost. Kalshi serves
    `GET /markets/candlesticks`: up to 100 markets and 10,000 candles a
    request, the same candle objects, at the rate-limit charge of ONE
    request (`x-ratelimit-cost: 50` of 600 for 1, 10 and 100 tickers
    alike; the per-market request costs the same 50). The repo has no
    record of when the endpoint appeared -- venues.md's API section is
    headed "verified 2026-07-06/07" and was never re-verified -- so how
    long this was available is unknown. On 12-04 the sweep spent 77,559
    of 83,385 candle requests, 576 of 783 min, on 35 ladder series whose
    hourly events list 100-300 strikes with one open and one close: 3
    requests each instead of 300. Found on a day the run was 13.06 h
    against 12.5 for the third day running, by asking what the unit of
    the cost was instead of how many units the catch-up had left.
    Fix: `collector/venues/kalshi_batch.py` (a new module, so the
    stream daemon's import closure is untouched) and
    `sweep.BATCH_CANDLES`: markets with IDENTICAL `(open_ts, close_ts)`
    share a request, so each batch sends exactly the parameters the
    per-market request would have; a lone market, a window too long to
    share, a refused batch and any market a batch did not answer for go
    through the old request, and the done line's `candle_batches`
    counts all three. Proved by a two-arm live rehearsal into scratch
    archives -- six series, 3,941 markets: `candles` 108,224 rows,
    `trades` 77,492, `markets` and `trades_swept` 3,941 each, zero rows
    in either arm alone; 1,718 s of wall per-market against 202 s
    batched, 46 batch requests serving 3,930 markets with 0 sent back,
    and all 13 of the rehearsal's 429 retries in the per-market arm --
    26 tests and 25 of 25 diffed mutants. Rule: **a per-unit cost that is the product of our
    own request shape is a lever, not a law. Before a measured rate
    becomes a budget -- and before giving up data to it -- name the
    UNIT the venue charges in and re-read the venue's endpoint list for
    a call that changes it; a "verified <date>" heading on an API
    section is the date its absences stopped being true.** The same
    probe found the bucket itself on every successful response
    (`x-ratelimit-limit/-cost/-remaining/-reset`), which the 429-header
    ledger (#146 era: "not one carried a limit header") was never going
    to see because it logs refusals only.
276. **2026-12-04 14:27Z -- the rule for moving a Persistent timer
    carried a second half nobody had measured, and it is wrong** (class:
    #126's own rule, half measured -- a clause added to a measured rule
    inherits the measurement's authority and none of its evidence).
    `ops.md` and `promote.sh` said: move a Persistent timer "only to a
    time not yet passed today, or promote before the old time fires".
    The first half was the 2026-10-17 tradepass firing read backwards;
    the second was reasoning about "today". systemd has no today: at
    reload it takes the next elapse of the NEW spec after the timer's
    LAST TRIGGER, and fires if that is past. Found while planning
    QA's move 10:00Z -> 17:10Z (#275's lever), where "promote before
    the old time fires" was the plan for any run but this one. Measured
    with a throwaway `Persistent=true` timer and `/usr/bin/true` in
    `$XDG_RUNTIME_DIR/systemd/user`, the stamp file set by `touch -d`,
    the service's starts read from the journal: (X) last trigger
    yesterday at the old time, new time one hour LATER and still two
    hours ahead today -- FIRED at `daemon-reload` (yesterday's new time
    is after the last trigger and past); (Y) last trigger today, new
    time ahead -- no fire; (W) new time 5 s past and after the last
    trigger -- fired, the 10-17 case; (Z) the same move as W behind
    `stop` timer, `touch` stamp, `daemon-reload`, `start` -- no fire;
    (Z0) Z without the touch -- fired. So the old rule's second half
    would have fired the 12 h Kalshi sweep or QA at promote on any
    later move made "safely" before the day's run; X also shows the
    first half is safe only once today's old time has fired. The
    probe's own first reading of Z was wrong too: it compared the
    service's `ExecMainStartTimestamp` before and after, and stopping
    the timer let the manager drop the unit, so the field went EMPTY
    and "changed" read as "fired" -- the journal's `Starting` lines are
    the witness (four starts, none at Z). Today's promote is arm Y.
    Rule (`ops.md`, rewritten): **a rule's clause is measured or it is
    marked as reasoning; before moving a Persistent timer read its
    `LastTriggerUSec` and compute the new spec's first elapse after
    THAT, and when it is past, stop the timer and touch its stamp
    first.** Escalated to a hook the same run: `promote.sh` runs
    `scripts/timer_move_check.py` after the suite and before the
    fast-forward (and before the install in `--units-only`), which
    asks `systemd-analyze calendar --base-time=<last trigger>` for
    each Persistent timer whose OnCalendar differs from the installed
    copy and refuses with exit 3 when the answer is past, printing the
    stop-and-touch sequence and the `--fire-moved-timers` override. A
    stopped timer is read from its stamp file (arm Z0). Replayed on
    today's move it prints `first elapse after it 12-04 17:10:00Z,
    still ahead`; on a hypothetical sweep move 06:10Z -> 12:00Z made
    at 15:20Z it prints `WILL FIRE hyxlab-sweep.service at once`.
275. **2026-12-04 10:15Z -- #270 charged to our QA run a cost the
    sibling's daily reconcile shares, and starts** (class: #187 and
    #146 -- attribute after enumerating every tenant of the minutes,
    not after finding the first one that fits). #270 read the stream's
    held seconds per 300 s period at x1.3-2.3 "inside QA's eleven
    minutes on eight days of eight" and STREAMHOLD has said `a measured
    daily cost of that run` since. `hylshi-archive-reconcile.service`
    starts 09:50:42-09:52:53Z every day and runs 13-22 minutes (12G
    memory peak, ~58 min of CPU, a 31-42 s hold of `writer.lock` near
    its end), so it is under way when QA starts at 10:00Z and the two
    were never apart in #270's sample. Read over the nine days of
    11-22..12-04 with all three journals present, each period placed
    by its overlap with the two units' own start and stop lines: the
    ONE period that lies under the reconcile and before QA holds
    x1.13-2.00 the morning's baseline (median x1.32; 33.0-59.4 s
    against 26.7-38.8; worst flush 2.7-10.2 s), nine days of nine
    above it; the periods under QA hold x1.42-2.44 (median x1.76),
    lowest on the three days QA outlived the reconcile by 20+ minutes
    (11-24 x1.42, 12-02 x1.55, 11-29 x1.73). Flushes of 14 s or more
    appear only where both run (11-22 14.6, 11-25 18.7, 12-03 22.6,
    12-04 14.7 s). So neither is the whole of it, the long flushes are
    the stack, and "no lever" was said about one tenant of two: QA's
    timer is ours to move. NOT taken this pass (a timer move has a
    reload hazard and 10:20Z has the sibling's dip): registered as the
    next run's candidate -- QA at a time the reconcile is not running,
    judged on worst flush in QA's window over 5 days against 14-23 s.
    Rule (`ops.md`): **before writing "a daily cost of X" on a row,
    list every unit of every project whose start line falls within 15
    minutes of X's on the days sampled; a tenant that always
    accompanies X is not controlled for by any number of days.**
    **Follow-up, 2026-12-04 14:15Z run -- both halves taken.** (1) The
    reader itself was the blind spot: `_RUN_CONSUMED_RE` matched
    `hyxlab-` unit names only, so no flush could ever be placed
    against the reconcile. It now reads every user unit's completed
    runs under the same two filters (an hour at most, six runs at
    most) and prints a run that is not ours in its own clause, with
    how many of those flushes a run of ours covers too; replayed over
    80 h, all four long flushes (12-01 25.8 s; 12-03 22.6, 16.7 s
    under QA, and 12-03 16.0 s at 10:34Z, which no batch run covers)
    read as before and the three under QA are ALSO under the
    reconcile. A run shorter than the hold is no address (the wider
    read brings in 0.7 s transient units). That wider read carried
    its own defect for 42 minutes (14:59Z-15:41Z, no long flush in
    them): the cadence filter counted runs by unit NAME, and a
    transient unit's name holds an id -- 474 `hylshi-slot-<id>.scope`
    and ~20 `run-p<pid>-i<id>.service` in one 30 h read, each "a unit
    that ran once". Found by reading the new population before
    trusting the old filter on it (#94's question: which term did the
    old callers make unreachable -- here, names that never repeat);
    the count is now over the family, ids collapsed. (2) `hyxlab-qa.timer`
    moved 10:00Z -> 17:10Z, the quietest daytime half-hours of the
    stream's own hold (worst flush 3.4 / 4.4 s over eight clean days
    against 25.8 s in the 10:00 half-hour), after every hour-anchored
    budget in `collector.qa` was re-read at the new hour. The read is
    pre-registered in status.md (12-04): baseline at 10:00Z over ten
    days, worst flush inside QA's run median 12.9 s, 15 s or more on
    3 of 10; KEEP at no day of 15 s and a median of 8 s or less over
    the first five runs, NO GAIN at two days of 15 s or a median of
    12.9 s or more.

274. **2026-12-04 08:45Z -- the digest called every request on the
    sibling's governor `family-books` for 37 days, 14 hours of them
    after that collector had stopped** (class: #94 -- a field that
    unions populations and is right only while one of them is the
    whole; and #144/#145, a tenant enumerated by NAME). `KALSHI429`
    has printed `sibling family-books N x 429 of M requests` since
    10-28, from a trace read as counts of `slot` and `429` records.
    Each record also carries `caller`, and the governor is shared by
    every sibling job that calls Kalshi: over the 40 h to 12-04 08:45Z
    the trace holds TWELVE callers -- `family_book_collector` 45,201
    grants / 210 x 429, `trade_history_backfill` 8,271 / 1,
    `coinrace_capture` 7,664 / 33, `lip_book_recorder` 5,311 / 0 and
    eight more. Caught writing this run's first status entry: the
    hourly table read `sibling 1667 / 2094 / 2067 req` at 05-07Z with
    free space at 48-52 GB, under the 60 GB floor that ops.md says
    stops the sibling's collector -- and `hylshi-family-books.service`
    WAS failing at every tick; the grants were a backfill that started
    05:15Z at ~1,400 an hour. So the 12-03 entries' `sibling at ~580/h`
    was two other jobs (coinrace + lip book), not the collector slowed,
    and ops.md's `a sibling -- in --kalshi429-hourly under 60 GB is
    the collector refusing` was true only in hours when nothing else of
    the sibling's ran. The #146 reading survives and is cleaner for it:
    12-03 22Z..12-04 04Z is zero grants from ANY caller and our
    collector took 3, 0, 1, 1, 6, 2, 2 x 429 in those seven hours. Fix:
    `parse_sibling_callers` keys the trace by `caller` (a record with
    none is `(no caller)`), the totals are its sum, and the row prints
    `sibling N x 429 of M requests (by caller: A n req / k x 429, B
    ..., C ..., +K more caller(s) ...)` -- the label `family-books` is
    gone. Live: `sibling 164 x 429 of 39800 requests (by caller:
    family_book_collector 20,099 req / 118 x 429, trade_history_backfill
    7,397 req / 1 x 429, coinrace_capture 5,002 req / 24 x 429, +9 more
    caller(s) 7,302 req / 21 x 429)`. 2 tests; 13 of 13 diffed mutants
    killed, baseline asserted green inside the loop. NOT done: the
    hourly and pairs views still print the sibling as one number
    (DONE 2026-12-04 15:05Z: `--kalshi429-hourly` prints each sibling
    hour's top two callers as req/429s and sums the rest;
    `--kalshi429-pairs` names the job behind the nearest sibling 429
    and counts the window's by job. First live read: 12-04 06Z..14Z,
    `trade_history_backfill` 1,246-1,549 of ~2,100 req an hour and
    `coinrace_capture` ~355, the collector dead throughout, our own
    collector at 17-40 x 429 an hour under both sweeps as on the days
    it ran -- #146 again). Rule
    (`ops.md`): **a ledger written by a SHARED component is every
    client's, and the name of the client you met first is not its
    name. Before labelling a foreign log, list the distinct values of
    whatever field identifies the writer.**

273. **2026-12-04 08:50Z -- the stream daemon's device writes were
    priced against two denominators and never against the drive**
    (class: #139's mirror question and #156's tightest tenant -- a rate
    on a shared resource read against everything except the limit it
    spends). On 12-02 a pass measured the daemon writing ~630 GB/day
    for an archive growing ~10 (x66), set it against the host's IO
    stall ("not it") and against the device's total ("about a third of
    everything written to the NVMe since boot, 2,588 GB in 40.3 h"),
    put the first ratio on the digest's `ARCHBURN` row and stopped. A
    total of 1.5 TB/day was on the page for two days and nobody asked
    what the device is rated to take. Read 12-04 from the kernel's
    counters, 3.43 d after boot: **5.74 TB written, 1.68 TB/day, 612
    TB/year, on a Samsung 990 EVO Plus 2TB rated for 1,200 TB over a
    5-year warranty -- 2.0 years from new at this rate, x2.6 the pace
    that spends the rating in the warranty's term.** The root cgroup's
    `io.stat` equals `/proc/diskstats` to the byte and splits it:
    `user.slice` 64.2%, `system.slice` 0.3%, and **35.6% charged to no
    cgroup** -- the kernel's own writeback, which on this box is btrfs
    metadata (profile DUP, so every tree block is written twice) and
    log commits; 48% in a 90 s live sample. Of `user.slice`'s 1,076
    GB/day the stream daemon is 671 (62%); the next two live writers
    are the sibling's `hylshi-rfq-recorder` (287 GB/day over 68 h) and
    an interactive session's children (296 by the counter, under 150
    once the 509 GB its `cp` sent to the NAS is taken out -- an
    inference: `write_bytes` is charged at page dirtying whatever backs
    the page, and the copy was not isolated). So the largest single term of this drive's wear is one
    daemon of ours rewriting metadata, it grows ~12 GB/day per day with
    `book_events`, and the only thing the repo had said about it was
    that it was not the IO stall. What is NOT known: the wear to date
    (`smartctl -a` needs root; no udisks on the box), and how much of
    the 36% follows the daemon's 5,760 fsynced checkpoints a day: a
    600 s sample at 1 s shows no excess within three seconds of 35
    flushes (so not the fsync path) and bounds the commit-time share at
    13-40% of those bytes depending on the bin, which is not a reading
    -- a 17 s writer is a constant to a 30 s commit. The head split
    (12-10) is the intervention; the proposal carries the prediction.
    Fix: the digest prints **`HOSTWEAR`**
    under `ARCHBURN` -- device and model, since-boot TB and TB/year,
    the rated endurance for the model and the years this rate spends it
    in (`OVER THE WARRANTY'S PACE xN`), the split by top-level cgroup
    with the unattributed remainder named, and the stream daemon's rate
    against `user.slice`'s (two counters, two spans, said). The device
    is resolved from the mount table, not `st_dev` (btrfs reports an
    anonymous device), and climbed from the partition to the whole
    disk, because no cgroup line exists for a partition. 10 tests; 18
    of 18 diffed mutants killed, the eighteenth only after the fixture
    gained an NFS export whose last path component is a disk's name.
    Rule (`ops.md`): **a write rate has a budget even when the disk has
    room -- the device's rated endurance -- and a ratio against your
    own output (x66) cannot see it. When an instrument first prints a
    total for a shared resource, write down the resource's limit beside
    it the same day, or the total is a number nobody can be alarmed
    by.**

272. **2026-12-04 02:39Z -- the unfiltered maker bracket had been
    unrunnable for an unknown number of days, and the first reading of a
    new population was filed under another one's name** (class: #124 and
    #110, each one population further on -- a query and a classifier both
    written against "every population seen so far"). The standing
    width-24 bracket, re-run on the 12-03 slot as a ladder-(1) drift
    check, died in 20 s: `OutOfMemoryException: failed to pin block`
    at the 1 GiB archive pool, inside `queuescore.select_markets`. Its
    one statement joined the tape to the book (`stream_trades ... WHERE
    EXISTS (SELECT 1 FROM book_events ...)`), and the 336 h window now
    holds 222.6M Kalshi prints over **19,614,985 distinct markets** --
    the parlay tickers, each a market of its own -- which a semi-join
    has to hold one side of. #124 had bounded that EXISTS in TIME; the
    side that grew was the number of KEYS. The `--series` form filters
    the tape first and never noticed, which is why the 11-25 pair ran.
    Fix: rank the tape (`GROUP BY ... LIMIT`, 11.8 s), then probe the
    book for the ranked candidates only (`market_id IN (...)`, 33.6 s
    for 200), doubling the page while it comes back short; never a join.
    Same selected set, ties now broken on the id. Then the run worked
    and exposed the second half: the default top-24 is game markets now,
    and `series_family` -- #110's fix -- answered `weather` or else
    `econ`. The sports reading took thirteen econ brackets as its
    trajectory and the econ run that followed printed `significant -4,
    underlyings -10` against it: movement manufactured out of a missing
    flag, #110's sentence exactly. Fix: `econ` and `sports` are named by
    their own series, the remainder is `other`, the weather majority
    test is untouched and every archived report keeps its family (30
    weather, 22 econ); the two spliced reports were set aside and re-run
    (`20261204T025902.json`, `20261204T030109.json`). 3 tests; 8 of 8
    and 9 of 9 mutants killed -- the second set only after its first run
    was thrown away: the new test was itself red on a wrong field name,
    so `-x` "killed" all seven on a baseline that never passed. Assert
    the baseline green inside the mutant loop. Rule (`reports.md`): **a
    classifier whose last branch is `else` has a population it has not
    met; name every family by what it IS, give the remainder its own
    name, and when a standing report's subject is "the top N by X",
    re-read WHO is in the top N before reading what the report says
    about them.**

271. **2026-12-03 20:35Z -- QA was one morning from filing a two-day
    outage's second day as a budget gone stale, and the test file that
    guards that check had judged the Kalshi sweep against the wrong budget
    since 08-14** (class: #256's own, one run further on -- a catch-up
    arm that assumes ONE run burns a backlog off; and a test fixture that
    restores a literal). `qa_batch_run_budget` excuses an over-budget run
    whose prior run aborted (#118) or that started a missed slot late
    (#256), on the stated premise that "the backlog was already burned off
    by the run being reported". The sweep's per-series budgets make that
    false: a series too far behind is cut (`TRUNCATED ... resumes next
    run`). After the 11-30 and 12-01 aborts the 12-02 run walked 94,593
    markets in 15.82 h and left 7 series truncated; the 12-03 run, on its
    own slot behind a run that exited 0, truncated five of the same series
    again and ran ~14.9 h. `sweep_log` read at 20:18Z: every one of those
    frontiers is closing -- KXETHD 38.8 -> 32.2 h behind, KXSOLD and KXSOLE
    50.3 -> 38.0/38.2, KXPLATINUMH 30.4 -> 27.4, KXNASDAQ100U 42.0 -> 41.4
    (one daily batch a run with one more waiting; it clears at the weekend)
    -- so `kalshi sweep frontiers keep up` passes, correctly, and the
    budget check had no arm for it: replayed for the 12-04 10:00Z run it
    printed the 12-03 run with no clause, a stale-budget FAIL for seven
    days. Fix: `_catch_up_carried` -- the run before the breach exited 0,
    is ITSELF a certified catch-up, left a backlog, and this run left
    LESS. The backlog is `sweep_log`'s: the frontier lag of each series a
    run cut, summed (`run_backlog`; read inside QA's existing archive
    hold, 0.12 s, and handed to the journal-side check; None is unread,
    never 0). **The first cut of this fix, shipped 20:44Z as b0832cd,
    measured the wrong thing and lasted forty minutes:** it compared
    MARKETS WALKED off the two done lines, and while several series sit
    at their budget every run walks the same budget-shaped total (12-02
    94,593; 12-03 heading for ~91k with the same seven series cut), so
    "walked fewer" was a coin flip for the 12-04 run on day-to-day noise
    of +-5k. The hours owed are what fall: 294.8 h on 12-02, 177.1 h over
    the five series reached by 20:48Z on 12-03. And a budget the listings
    outgrew is the opposite reading -- its frontiers recede, the hours
    grow -- so the bound no longer needs an argument about walks. 19 of
    19 mutants killed; replayed on the real journal and the live log the
    12-03 run prints `catch-up carried over: the run ending 12-02 21:58Z
    was itself a catch-up and left 7 truncated series 295 h behind between
    them; this one left ...`, FAIL once, WATCH after, where the old code
    printed no clause and FAIL on three readings of three. No earlier run
    in the 9-day read changes label.
    **And the test that printed the budget found this:**
    `test_the_2026_08_03_sweep_breaches_the_budget_it_was_written_against`
    set the constant to 8.0 and put it back in a `finally` as the literal
    10.5 -- the budget of the day the test was written. The constant moved
    to 12.5 on 08-14 (b287785), so for 111 days every test after it in the
    process ran with the Kalshi sweep's budget at 10.5, and
    `test_a_budget_breach_keeps_failing_even_once_reported` used a 12.0 h
    run as its breach: green only under the leak, a PASS against the real
    constant. Both fixed (`monkeypatch.setitem`; the wall is the constant
    plus 1.5 h) and a test compares the live dict with the module's own
    source after them. Rule: **an excuse written for one run of a
    recovery has to say what ends the recovery -- and when a budget cuts
    the work, it is not this run. Measure "recovering" in the quantity
    the budget does NOT shape: a count the cap itself sets is flat for
    as long as the cap binds. A test that changes a module constant
    restores the OBJECT it found (`monkeypatch`), never a value it
    remembers: a remembered value is right until the constant is
    re-measured, which is the day the test starts lying about it.**

270. **2026-12-03 10:08:46Z -- the stream's flush held its archive 22.6 s
    inside QA's run, and its hold has roughly doubled there on every day
    read** (class: #139's mirror again -- a mechanism priced for what it
    saves its user and never for what it costs the neighbours; and #169's
    -- a published series nobody binned by the suspect's clock). Since
    #141 QA reads a reflink SNAPSHOT of the stream archive and holds the
    live file under 3 s, and "QA costs the stream nothing" became the
    premise. The stats line's `flush_hold` says otherwise, over the eight
    QA runs 11-24..12-03 (11-28 and 11-30 have no journal): held seconds
    per 300 s period **x1.32-2.28 inside QA's eleven minutes on eight days
    of eight** (37-80 s against 28-35 in the forty minutes before),
    flushes per period 17.9 -> 14.0-17.3, worst single flush 4.6-25.8 s,
    15 s or more on three of the eight. The other long holds since 12-02
    12Z have the same shape: 03:34Z 12.9 s (the backup reading every block
    of its copy), 08:50Z/08:55Z 8.7/13.7 s (the previous pass's head-split
    rehearsals on reflink copies, written up as "no daemon touched"),
    10:34Z 16.0 s (unplaced: the poly sweep held `writer.lock`
    from 10:33:58Z for a burst under its 60 s print floor, and the
    sibling's recompress job had ended 10:31:42Z). Nothing is lost: the rows wait in the daemon's buffer and the
    shadow's poll waits one flush. **What was separated, with a probe**
    (1 MiB overwritten in place + `fsync` every 0.25 s on the same
    filesystem; baseline p50 8-9 ms, worst 0.145 s over 130 s;
    `~/scratch/tmp/rfl/`, 14:20-14:34Z, copies of `hyxstream.Thu.duckdb`,
    484.7 GiB in 1,068,127 extents, all deleted): a reflink CLONE is
    2.5-2.7 s of wall and then 0.5-2.4 s of fsyncs each stalled half a
    second or more (five of five: 2.0, 1.9, 2.4, 0.5, 0.8); a plain
    `unlink` of the copy 7.0 s of them once (2.8 + 3.5 + 0.6) and none the
    second time; deleting it in STEPS is worse, not gentler -- 17.7 s
    stalled at 8 GiB a step with a 0.25 s pause (one `truncate` alone
    blocked 9.2 s), 6.1 s at 1 GiB, 7.3 s at 32 GiB. The live stream over
    those fourteen minutes of five clones and five deletes: worst flush
    3.0, 6.4, 3.0 s in the three periods. So the copy and its deletion are
    a few seconds on one flush, and QA's twenty are its RUN -- two hours
    of CPU in eleven minutes over a scan its 12G cap keeps re-reading from
    the device -- not separated further. **And the first write-up of this
    entry stopped one pairing short** (corrected the same run, before
    anything was built on it): placed against the sweeps' own `long
    flush:` lines, the two longest QA-window flushes of the week (12-01
    25.8 s, 12-03 22.6 s) each ALSO overlap a poly-sweep write burst on
    `hyxlab.duckdb` of 141.6 s and 94.2 s -- the two longest of its 14
    since 11-24 -- and 11-27's 24.1 s and 30.2 s flushes overlap two more
    with no QA running. A burst alone is not it (11-25 08:21Z/08:24Z, 65
    and 73 s on a quiet morning: the stream's worst flush 1.9 -> 3.4 s);
    whether QA slows both writers or the two together make the twenty
    seconds is not separable from the journal. The x1.3-2.3 inside QA's
    window stands on its own: five of the eight days have no long burst
    there. The digest row prints both overlaps and claims neither as the
    cause. A plain sequential read is not it either: `hyxlab.blockscan`
    over a 485 GiB copy (436 s, 1.19 GB/s, 15:10-15:18Z the same day)
    moved the stream's held seconds 32.2 -> 40.6 a period, worst flush
    3.0 s. **Levers.** IO priority is not
    available to a user unit on this box: the user manager is delegated
    `cpu memory pids` (no `io`), and the NVMe scheduler is `[none]`, so
    neither `IOWeight` nor an idle IO class does anything -- delegating
    `io` is root's. Stepwise deletion: refuted above. NOT measured: QA at
    fewer DuckDB threads (it would also lengthen the snapshot's life,
    which pins what the live file rewrites meanwhile -- ~0.45 GB a minute
    -- on a disk with 61 GB free). Instrumented instead: the digest's
    STREAMHOLD row now says which long flushes overlap a completed batch
    run of ours no longer than an hour, from systemd's own `Consumed ...
    wall clock time` lines (first reading `2 of them overlap ...
    (hyxlab-qa.service 12-03 10:00Z-10:11Z x2 ...); 1 overlap(s) none --
    chase those`), and which overlap a sweep's long write burst (`1 of
    them overlap a sweep's long write burst on the same device ([poly]
    94 s ending 12-03 10:09:02Z: not sufficient alone, #270)`); 4 tests,
    21 of 22 mutants killed -- three only after boundary cases were
    added, the survivor equivalent (the order of two alternatives that
    cannot both match). **Rule: "it reads a copy" answers who holds the
    LOCK, never who shares the DEVICE -- when a batch reader is moved off
    a daemon's file, bin the daemon's own per-period series by the
    reader's clock time across a week of runs before writing that the
    reader costs it nothing. And a reflink copy is free in bytes, not in
    time: a rehearsal that makes six of them has stalled six flushes. And
    when one interval explains a victim's worst moments, pair the same
    moments against every OTHER writer's own long-hold lines before
    naming it: the second overlap was one grep away.**

269. **2026-12-03 03:53:55Z and 09:26:28Z -- two autoloop runs in a row
    were ended between a tool call and its result, and the digest filed
    both as a crash of the launcher** (class: #122's own, one level in --
    a supervisor's bound the supervised process cannot read; and #157's --
    a `claude -p` exit 1 with a sentence nobody kept). `scripts/autoloop.sh`
    has run `claude -p --max-turns 120` since the day it was written
    (74a786d, 07-12). #122 gave the pass its WALL deadline
    (`AUTOLOOP_DEADLINE`) and the prompt a rule for stopping inside it;
    the turn cap stayed a number private to the launcher, and under the
    never-stop mode a run that does a second and third pass reaches it
    first. Measured from the session transcripts: both runs carry exactly
    120 distinct assistant message ids, the last with `stop_reason:
    tool_use` and its result written 40 ms before the exit; 99 and 71
    minutes into a 170-minute budget (deadlines 05:05Z and 11:05Z). The
    08:15Z run was planning a scratch smoke run of code it had already
    promoted; its last commit was 32 s old, so nothing uncommitted was
    lost -- by luck, the same luck #122 names. `claude -p` prints `Error:
    Reached max turns (N)` and exits 1 (reproduced with N=1 from a scratch
    directory); the digest's RECENT line read `exit-code/1` and quoted the
    launcher's opening `budget ... deadline` line, and the 08:15Z run's
    own cold start read the 03:53Z one as `CLEARED` and moved on. The kept output (`data/autoloop.last.out`) is truncated at the next
    start, so by the time a pass could read it it was this pass's. **The
    line was in the journal all along, where no unit-scoped read finds
    it:** `Error: Reached max turns (120)` at 03:53:55Z and 09:26:28Z,
    identifier `autoloop.sh`, `_TRANSPORT=stdout`, written by the
    launcher's `tee` (a child) as the unit emptied -- and carrying no
    `_SYSTEMD_USER_UNIT`, no `_SYSTEMD_CGROUP`, no `_COMM`: journald
    reads those from `/proc/<pid>` and the writer was gone. So
    `journalctl --user-unit=hyxlab-autoloop.service` returns the run
    without its last words, and so does the digest's last-line reader
    (it follows the main PID). This pass's own cold start read "claude
    printed nothing" off that filter before the transcripts said
    otherwise. The launcher's naming line is an `echo` from the main
    process, which the unit filter has always returned (the 11-27
    `REFUSED` lines) -- and since 15:35Z the launcher says claude's last
    line itself on ANY non-zero exit it has no sentinel for (`[autoloop]
    claude exited N; its last line: ...`), so the next unnamed sentence
    cannot hide the same way.
    Fixed (923663c): the cap is exported (`AUTOLOOP_MAX_TURNS`);
    `scripts/autoloop_turns.py` counts what the run has spent from its
    own transcript (the same count that reads 120 on both cut runs; a
    message with five parallel tool calls is one turn, a sub-agent's
    messages are not the run's); the prompt names the second budget and
    a 15-turn floor; and the launcher names a run that reaches the cap as
    cut mid-work, keeping its exit 1 -- that one is a failure. The cap
    itself is NOT raised: it bounds what a run spends on an account whose
    weekly limit was reached on 11-27, and that is the user's number. 16
    tests, 9 mutants killed (export dropped, sentinel changed, cap not
    passed, cut exits 0, sidechain counted, entries counted for ids, the
    floor moved, an unset cap read as none, the oldest transcript read).
    **Rule: every bound a supervisor enforces on a pass is either one the
    pass can READ and stop inside, or a backstop set beyond one it can --
    and "CLEARED" on a unit whose two newest runs both exited non-zero
    is a pattern to open, not a state to accept: read how each run's
    transcript ENDS (`stop_reason: tool_use` is a cut) before the next
    start overwrites the evidence.**

268. **2026-12-03 09:10Z -- a new test module passed the full suite, was
    committed on that green, and failed the next run** (class: #98's
    mirror in the test tree -- a guard whose SUBJECT SET is read from what
    is already committed cannot see the file a commit is about to add).
    `tests/test_clock_stamp_discipline.py` scanned `git ls-files tests/*.py`
    for a wall clock read at import. On the `stream-head-split` branch a
    new `tests/test_stream_head_split_upkeep.py` carried `DAY =
    datetime.now(UTC).strftime(...)` at module level; the branch suite ran
    3332 green with the file untracked, the commit (adc38e3) was pushed on
    it, and the next full run failed `test_no_test_module_stamps_the_clock_
    at_import` on exactly that line. Nothing shipped on it (the branch is
    unmerged) and the stamp itself was the smaller defect (a sealed-table
    name compared against a day read on the other side of UTC midnight);
    the larger one is that the gate a new file has to pass was the one
    gate that could not see new files. Fixed on main: the scan takes
    `git ls-files --cached --others --exclude-standard`, pinned by a test
    that builds a repository with one tracked, one untracked and one
    ignored module (red against the old command); the upkeep test reads
    the sealed day from the catalog. The other `ls-files` readers in
    `tests/` (lint scope, shell lint, the digest's unit drift) were read
    and left: their subjects are what will SHIP, and an untracked file
    does not. **Rule: a guard over "every file of kind K" is run when a
    new K is about to be committed, so its file set is the working tree's
    (minus ignored), never the index's -- and when a suite goes red only
    AFTER a commit that it passed before, ask which test reads git.**

267. **2026-12-03 04:19:15Z -- one read timeout on one page of the poly
    sweep's enumeration spent the day's slot** (class: #172's own -- a fault
    class a LOOP was taught to survive, with the code in front of the loop
    left outside on the argument that it is short; and #97, "the same shape
    one level over", carried in a comment instead of fixed). The wired
    port lost carrier 04:18:44Z -> 04:43:56Z (`r8169 ... enp7s0: Link is
    Down` / `Up`, 25 min 12 s, one episode) with the box wired-only since
    12-02 21:29:50Z, so there was no second leg. The poly sweep had started
    on its 04:15:00Z slot and was 3 min 44 s into the Gamma keyset walk --
    which takes 4 min 08-14 s on every one of the last five runs, so the
    drop landed in its last ~25 s. The request in flight timed out at
    04:19:15Z, `requests.exceptions.ReadTimeout` went through
    `iter_markets_by_volume` (whose 5/15/45 s ladder is keyed on the BODY
    of an answer and catches no exception) and out of `main`: exit 1, 1.5 s
    of CPU, no market fetched, and the timer stamp says the slot was taken.
    Nothing reran it until the 08:15Z pass read the digest's FAILED row and
    started the unit by hand (08:16:08Z, 19,466 markets enumerated by
    08:20:21Z) -- four hours later, and only because a pass happened to be
    due. `OutagePause` (#172, 11-10) exists for exactly this event and was
    wired to the per-market loop with the comment `Gamma is enumeration
    only`; thirty seconds later the same outage would have cost one market
    (pause 1 gives up at 15 min, the next market's pause heals at 25). The
    kalshi sweep has the same shape and worse odds per request: its whole
    series list is ONE `sess.get` with no ladder, in front of a 12-hour
    run, and it too built its pause after the request it most needed it
    for. Fixed (`netwait.OutagePause.run_required`): a call the run cannot
    proceed without may spend the whole remaining run budget in one pause
    (2,700 s; the loop's 900 s per-pause cap would have given up on this
    outage, and giving up early buys nothing where there is no next unit),
    is retried after every pause that heals up to `REQUIRED_PAUSES` = 3,
    and retries a transport error with the venue REACHABLE on 5 s / 15 s --
    both arms bounded by count, because a probe that flaps heals every
    pause having waited nothing and the run budget never moves. The poly
    sweep wraps each keyset PAGE (`poly_sweep._EnumerationSession`, probing
    Gamma's host, which the loop's pause does not name), so the walk
    resumes on the cursor it lost; the kalshi sweep wraps its series list.
    Both in the sweeps, not the clients: `collector/venues/*.py` are in the
    stream daemon's import closure and this ships with no restart.
    Rehearsed on the real Gamma walk with the third request raising and
    the probe down for 25 s: 300 markets, the same condition ids in the
    same order as a clean walk, the failed cursor requested twice. 13
    tests, 24 mutants, 24 killed (2 only after a test was added: the CLOSED
    walk was not driven through the pause by any test, and an outage met
    with no run budget left was indistinguishable from a hiccup). Found on
    the way: `OutagePause` took `time.sleep` as a default ARGUMENT, bound
    at import, so the 11-10 sweep test that stubs `netwait.time.sleep` had
    slept 20 real seconds past its own stub on every suite run since; it
    is resolved per call now, as the probe always was. NOT covered, by
    choice: an `HTTPError` on either enumeration (the venue answered; the
    kalshi series list still dies on one 502), and an outage past 45 min,
    which fails the unit loudly as before. **Rule: when a loop is taught
    to survive a fault, walk BACKWARDS from the loop to the process's
    first request and ask the same question of every call on the way -- the
    calls with no next unit to move on to are the ones a failure costs the
    whole run, and "it is only N minutes of the run" is the daily
    probability, not a reason. A required call wants the opposite bounds
    from a looped one: wait longer, give up later, retry the hiccup.**

266. **2026-12-02 10:00Z -- QA printed PASS for `streamd flush stalls stay
    inside the buffer` over the day the buffer died 26 times** (class: #100
    again -- a detector of LOSS that reads only what a living daemon wrote
    -- and a verdict keyed on one way of losing rows when a later change
    opened a second). The check failed on `spilled > 0`: rows moved to the
    sidecar at `SPILL_CAP`, on the written premise that "a stall inside
    the buffer loses nothing". That holds only while the daemon OUTLIVES
    the stall. Under the disk floor (#257, shipped 12-01) a flush is
    refused before the write and the buffer is deliberately not spilled,
    so `spilled` stayed 0 while the buffer grew to the 4G cgroup cap and
    the kernel killed the daemon: 26 kills 12-01 15:46Z..12-02 01:06Z. A
    killed process writes no `closed` record and no handoff; the ledger
    holds each episode's 300 s heartbeats (plain `open` records, 5.15M to
    7.68M rows held at the last one) and then the next boot's `armed`.
    The 12-02 run read that as `88 episode(s) in 24h; ... peak 7684431
    rows held, 26 never recorded an end, 26 over 600s` -- PASS -- with the
    26 deaths in a subordinate clause. The loss was on the page elsewhere
    as minutes (`kalshi capture gaps`: 578.1 min of daemon downtime), which
    is why nobody was misled about the outage; the check about the BUFFER
    was simply wrong about it, and would be as wrong for one kill on an
    ordinary day. How it was found: the 12-01 run had FAILED this check
    (one cap spill, 45,700 rows, at the 11-30 23:26Z stall), so today's
    green tripped `prior QA run was read` -- "FAILED ... and is green
    today -- nothing read it" -- and reading it is what showed the green
    was false. Fixed (`qa.stall_died_open`, `qa.stall_arm_times`): an
    episode whose longest record is a plain `open` (no `interrupted`, so
    the SIGTERM drain did not write it) and that has a daemon start after
    it is a buffer that reached neither the archive, the sidecar nor a
    snapshot; the check FAILS and names the count and the rows held at
    each last heartbeat as a lower bound. Replayed on the real ledger at
    12-02 10:00Z: `26 episode(s) ended in the daemon's DEATH with no
    handoff: at least 173813056 buffered row(s) died with it ...
    2026-12-01T15:29Z..2026-12-02T00:55Z`; at 12-01 10:00Z it adds the
    11-30 23:26Z episode the host's reset ended (3.58M rows) to that
    day's cap spill. The bare `N never recorded an end` is now three
    counts that partition it (daemon dead inside it / a shutdown that
    wrote its handoff / no restart after it). Seven tests, all red against
    the old check. Resolution, stated in the helper: the first heartbeat
    is 300 s into an episode, so a kill inside a stall's first 300 s
    leaves no episode -- at most 300 s of rows, and still counted as
    minutes by the capture-gap check. **Rule: when a change makes a writer
    HOLD what it used to move (the floor: refuse, do not spill), every
    check whose verdict was "nothing moved" has to be re-read the same
    pass -- holding is only safe for as long as the holder lives. And a
    record that says a process died cannot be written by that process:
    look for it as an absence followed by a restart mark.**

265. **2026-12-01 18:01:18Z -> 12-02 08:15Z -- the wired leg lost its IPv4
    routes to an address conflict with the box's OWN WiFi interface, the box
    ran WiFi-only for 14 h beside a healthy 1 Gb/s cable, and two passes
    read it as "back on wired"** (class: a controller's DECISION LOG read as
    the state it controls; and two digest rows -- HOSTNET `0 offline
    episode(s)`, STREAMPING `19 minute(s) with 10 or more connections at
    once` -- each true and nothing joining them). The chain, measured
    12-02 08:15-08:25Z: both legs sit on one /24 with `arp_ignore=0`, so
    each interface answers ARP for the other's address; NetworkManager's
    address-conflict probe on `enp7s0` was answered by `wlp6s0` (`device
    (enp7s0): conflict detected for IP address 192.168.1.64 with host
    DC:56:7B:84:35:87` at 18:01:18Z, again at the 22:05:14Z renewal; the
    same thing in the other direction cost the WiFi leg its address at
    05:22Z, 17:03Z and 17:45Z -- its address went .195 -> .201 -> .102).
    From 18:01Z `enp7s0` kept its address, its link and a gateway that
    answers `ping -I enp7s0` in 0.4 ms, and held NO IPv4 route (`ip route
    show table all`: IPv6 rows only; `nmcli`: `IP4.GATEWAY --`,
    connectivity `limited`). The collector's `net=` field, which is the
    kernel's default route at each cycle, reads `wlp6s0` at all 173
    samples 12-01 18:00Z..12-02 08:20Z and single-sample blips before it.
    The cost is the stream's: a socket keeps the address it connected
    from, so once its connections were on the WiFi address every DHCP
    timeout after a roam (`wlp6s0: activated -> failed (reason
    'ip-config-unavailable')`) was all 18 Kalshi connections -- 16 of 16
    such lines 18:02Z..07:59Z within -15..+11 s of 17-31 `keepalive ping
    timeout` lines, ~70 s of dead path each (45 s of DHCP timer + 16-32 s
    to the last `connected`), 18.7 min in 14 h and a full books resnapshot
    after each; the 17 losses before 18:02Z, the stream then on the wired
    address, cost none. What was read instead: NM's `policy: set 'Wired
    connection 2' (enp7s0) as default for IPv4 routing and DNS`, 5-10 an
    hour, from which the 02:15Z entry wrote "route back on wired `enp7s0`
    at 01:39:10Z". `ip -ts monitor route` across one of them (08:19:58Z)
    shows what that line moves: the WiFi default route's metric, 600 ->
    20600 (the connectivity probe's penalty) and back 27 s later, with no
    route on `enp7s0` before, during or after. It names NM's best DEVICE.
    A first cut of the fix this pass was built on the same line (time on
    each leg from one `policy: set` to the next: `enp7s0 11.6 h (53%)`)
    and was withdrawn before it shipped when the capture contradicted it.
    Fixed in the digest: `HOSTNET` now carries `N lost DHCP lease(s) ended
    a connection (...), M within 30 s of a minute in which 10 or more
    stream connections timed out`, `N address conflict(s) by
    NetworkManager's probe, M answered by this box's OWN other interface`,
    and a standing half that says since when (`at each of the last 173
    collector sample(s), since 12-01 18:00Z (enp7s0 before it)`) and names
    the idle leg (`while enp7s0 has a link up and NO IPv4 route at all`).
    `tests/test_health_hostnet.py`, five mutants watched landing, a test
    that the `policy:` line moves nothing. The repair is the USER's (host
    network state): `nmcli device reapply enp7s0` puts the routes back;
    it stays fixed only if the two legs stop answering for each other
    (`net.ipv4.conf.all.arp_ignore=1` + `arp_announce=2`, or WiFi off
    while the cable is in). It ended by itself: the 12-02 10:06:14Z
    renewal drew no conflict and both wired routes returned (`net=` reads
    `enp7s0` from the 10:10Z sample), 16 h 5 min and 25 paired lease
    losses after it began; the stream's sockets stay on the WiFi address
    until their next reconnect. **Rule: a line a controller logs when it
    DECIDES is not a reading of what the kernel DID -- take the state from
    whoever holds it (`/proc/net/route`, the collector's `net=`, `ip
    monitor`), and before building an instrument on a log line, capture
    the thing it claims to move across one occurrence. And when two rows
    of one digest each describe half of an event, the missing instrument
    is the join.**

264. **2026-12-02 01:06:18Z -- the flush that ended the full-disk outage was
    the flush that killed the stream: one transaction for the whole
    outage's buffer, +1.06 GB of anon on top of a buffer already near the
    4G cap** (class: #112 again -- a recovery path whose cost grows with
    the outage it recovers from -- on the one path #112's fix did not
    reach; the sidecar drain was chunked on 2026-10-07, the in-memory
    buffer never was, because until the disk floor (#257) a buffer past
    `SPILL_CAP` went to the sidecar and could not be large). Under the
    floor nothing spills by design, so the buffer grows to the cap and
    the cgroup kills the daemon every 12-25 min (27 kills 12-01 15:46Z ..
    12-02 01:06Z; priced in #174 and the 12-01 status entries). The disk
    came back between 01:05:36Z (`0.77 GB free`, 6,138,143 rows held)
    and 01:06:06Z; the next flush passed the floor, staged 964.6 MB of
    CSV (7 files, removed by the next boot's sweep) and was killed at
    01:06:18Z -- BELOW the 6.9-7.5M rows the three kills before it
    reached, with the archive writable. ~6.3M rows, eleven minutes,
    lost at the moment they could land; the status entries had filed
    every kill under "the buffer dies under the floor" and nobody asked
    what the first flush AFTER the floor costs. MEASURED on the stable
    venv (`~/scratch/tmp/flushmem/bench.py`, book events, anon RSS above
    the buffer's own 2,038 MB at 6.3M rows): one transaction +241 MB at
    1.0M rows, +1,453 MB at 6.3M; of that ~390 MB was `_stage_frame`
    building every row tuple before writing one and 1,020 MB DuckDB's
    `read_csv` load of an uncommitted 6.3M-row insert. Converting in
    50,000-row blocks alone left +1,064 MB -- the first cut fixed the
    smaller half, and only splitting the peak at `_load_staged` said so.
    Fixed: a batch past `StreamStore.FLUSH_CHUNK_ROWS` (500,000; an
    ordinary flush is ~105k and still one transaction staged before the
    open) lands in committed chunks inside one hold, each deleted from
    the flush's lists in place so a failure restores only what did not
    commit: +146 MB at 6.3M rows, 20.5 s against 18.6 s, and anon back to
    84 MB after it (2,051 MB before: the freed buffer now returns).
    `tests/test_stream_flush_chunks.py`, 4 of 5 red on the old source.
    **Rule: when a refusal makes a buffer grow (a floor, a lock, a
    decline), the path to rehearse is the first SUCCESS after it, at the
    size the refusal let the buffer reach -- and when a fix removes less
    than the measurement promised, split the peak by phase before
    shipping the half that was easy to see.**

263. **2026-12-01 17:30Z -> 20:25Z -- the collector's cycle spool dropped 36
    complete fetched cycles at a 24-file cap while holding 54 MB of text
    that gzips to 2.5 MB** (class: a cap written as a COUNT for a resource
    that is spent in BYTES, with the bytes never measured against the
    encoding). `spool.MAX_FILES = 24` was sized on 2026-09-10 as "2 h
    (~43 MB)" for lock contention, which clears in minutes. The first
    incident that lasts hours is a full disk: from 15:29Z every cycle was
    refused by the floor and spooled, the cap was reached at 17:25Z, and
    from 17:30Z each new cycle threw the oldest away (36 `dropped`, `spool
    full` events, 17:30:22Z..20:25:23Z) -- the 5-min tape's cycles of
    15:30Z..18:25Z are gone. The 16:13Z status entry read the cap, predicted the drops
    to the half hour and filed them under the user's disk. Measured on
    one of the files: 2,328,988 B of JSON -> 105,531 B at gzip level 6 in
    0.01 s (22x; xz 69,432 B in 0.15 s). Fixed (a277ec2, promoted
    ~20:25Z, no daemon restart): payloads are `cycle-*.json.gz`, the cap
    is 288 files (24 h) AND 52 MiB, plain files still drain and are
    gzipped in place on the next spool with their mtime kept (QA's stale
    check ages by it); QA lists pending cycles through `spool.spooled`.
    Rehearsed on a reflink copy of the live spool (55,893,157 ->
    2,532,226 B, 25 of 25 drain in order, 161,376 rows) and read in
    production at 20:30:23Z: 25 files, 2,637,529 B, no `dropped` line.
    **Rule: when a bounded buffer starts dropping, price its payload
    against a compressor before calling the bound the disk's -- a cap is
    a byte budget, so state it in bytes and measure what a byte buys.
    And a prediction of our own data loss ("the tape starts losing cycles
    at ~17:30Z") is a work item for that pass, not a line for the user.**

262. **2026-12-01 15:31Z -- the disk floor's refusal was written to "ride
    every existing full-disk path unchanged" and two of those paths could
    not catch it; the suite that should have said so was reading the
    host's disk** (class: a new exception type introduced under handlers
    typed for the old one; and a test pin that a test can undo). The floor
    (#257) raises `DiskFloorRefused`, an `OSError`, with ENOSPC's text so
    `sweep.is_disk_full` matches it. But the Kalshi sweep's loop is
    `except duckdb.Error`, and the text test sits INSIDE that handler: on
    the first sustained crossing (15:29Z) the 06:10Z sweep died with a
    traceback at 15:31:00Z, exit 1, 9 h 21 min in -- not the designed
    `SKIPPED: archive disk FULL`, 25-min wait, `ABORT` -- and
    `hyxlab-breadth` (`writer_burst` too) exited 1 with a traceback every
    five minutes, 8 times by 16:07Z, where the collector exits 75. The
    poly sweep, the collector, the stream and the shadow, each of which
    got an end-to-end test with the floor refusing, all printed their
    designed lines; the two that got only `writer_burst raises` did not.
    Nothing was lost (watermarks move only in a series' final burst), the
    cost is two units filed as crashes and a sweep that would have died
    the same way in the 12:03Z two-minute dip had a flush landed in it.
    Then the fix could not be promoted: 15 tests failed in promote's gate.
    `tests/conftest.py` pinned the floor's reading with `monkeypatch`, a
    dozen stream tests call `monkeypatch.undo()` (wholesale), and two more
    run a real child process -- so the suite had been reading the host all
    along and went red the hour the disk went under 1 GiB, shutting the
    gate exactly when the full-disk fixes needed it. Fixed: both loops
    catch the refusal by name (breadth exits 75 `skipped: archive disk
    FULL`), with loop-level tests that are red without it; the pin is set
    and restored by hand; the child scripts zero `DISK_FLOOR_B`. Not
    fixed, by-hand tools only: `backfill`, `reconcile`,
    `poly_tail_backfill`, `poly_result_repair`, `poly_unmark_errors` still
    traceback on the refusal. **Rule: a new exception that is meant to
    ride an existing handler is tested THROUGH that handler, at the loop
    that owns it, once per caller -- matching the old error's text is not
    matching its type. And a suite-wide pin on host state is set outside
    `monkeypatch`, then proved by running the suite's undo-calling tests
    with the host state made bad on purpose.**

261. **2026-11-30 08:35Z -> 2026-12-01 14:20Z -- "the host went down at
    07:54:48Z" was the journal's last line, and the host was up for at
    least five more hours** (class: an instrument's last reading taken as
    its subject's last moment -- #235's rule, read backwards). Four status
    entries, mistakes #258 and the 12-01 QA's reading carry `host down
    07:54:48Z -> 22:05:03Z` (850 min). The evidence was one fact: no
    journal has a line after 07:54:48Z. But the disk had been at zero
    since 06:18Z, and a journald that cannot write stops recording
    without the box stopping. What the box kept writing says so: the
    stream left a zero-byte staged `data/.book_events-*.csv` each time
    the cgroup killed it mid-staging -- 18 of them 06:49:07Z ..
    12:51:12Z, 18.9-26.5 min apart (the 4G cap's fill time), 15 after the
    journal's last line, and the two files dated after the reboot (23:41:36Z,
    23:58:34Z) sit on the two kills the journal did record; the sibling's hourly alert job left zero-byte
    temp files at 10:20Z, 11:12Z and 12:12Z and its backup a directory at
    12:02:50Z; and the archive's own head, quoted in the 02:30Z entry
    without anyone setting it beside the journal, was 08:22:30Z. Nothing
    is dated between 12:51:12Z and the 22:04:55Z boot, and the kill due
    ~13:12Z and the alert due 13:12Z left nothing: the host went down in
    12:51Z-13:12Z, so it was down at most 9 h 14 min, not 14 h 10 min,
    and for 4 h 57 min of the "outage" it was up at zero disk with the
    stream dying every 21 minutes unrecorded (15 kills no digest
    counted). The CAPTURE loss is the same either way (nothing could
    land), which is why QA's 875.6 min of daemon downtime stands. Found
    only because the orphaned staged files were listed with UTC mtimes
    for an unrelated cleanup. **Rule: the end of a journal is the end of
    the JOURNAL. Before writing when a host went down, read a second
    witness that does not write through journald -- file mtimes under
    `data/` and the neighbours' state directories (`TZ=UTC find -newermt
    <last line> ! -newermt <boot>`), the archive's head -- and when the
    disk was full at the last line, assume the journal died first.**

260. **2026-12-01 10:00Z -- QA called a poly sweep the host powered off
    under a completed enumeration** (class: a fix that reached the
    recorded half of a failure and not the half the failure itself
    prevents from being recorded -- #100's shape, in #255's own fix).
    `poly swept universe not shrinking` printed `last completed sweep
    2026-11-30 04:15Z enumerated 2907 markets vs prior-10d peak 19359`.
    That run was 3.66 h and 4,000 of 19,268 markets in at its last
    journal record, 07:54:48Z, and never closed: the host died under it
    (later than that record, #261). #255 (11-29) had taught the check to leave out a
    run the unit aborted, taking the aborted runs from `read_batch_runs`
    -- which builds a run from systemd's failure result and `Consumed`
    line. A run the HOST dies under gets neither: the manager that would
    write them died too, and the journal shows a `Starting`, the run's own
    lines, then the next boot's `-- Boot` marker. That parsed as no run at
    all, so the same partial stats group #255 was written about voted
    again two days later, and the batch-budget check's abort list was one
    short. Fixed in the parser, where both readers get it: a boot marker
    reached with a start still open is an abort ending at the run's last
    record (`qa._reset_cut`; on the live journal it now returns `11-30
    07:54Z after 3.66h` beside the 11-28 abort). Only the boot marker
    counts -- a start followed by a start with nothing between can be a
    journal line dropped on a full disk, and stays no run. The digest has
    read this case since 11-14 (`CUT`, #195) from the job records; QA's
    parser was never given it. **Rule: when a fix keys on a record the
    supervisor writes about a death, ask what writes that record when the
    supervisor is what died -- and look for the reader that already
    answers it (here the digest's `CUT`) before calling the class
    closed.**

259. **2026-12-01 08:32Z -- a promote read through `| head -80` stopped
    before its restart step and said nothing** (class: a reader that can
    close the pipe of the script it is reading). `scripts/promote.sh
    ... 2>&1 | head -80`: the suite's 44 progress lines used most of the
    80, `head` exited at the third line of `== restart daemons whose
    code moved ==`, and the script's next `echo` took SIGPIPE. `stable`
    was fast-forwarded to d8089a1, the units verified, and
    `hyxlab-stream` kept running the old flush with no line saying so --
    the state promote's own ABORT text calls the expensive one. Found
    because the next read was the unit's `ActiveEnterTimestamp`, not
    the promote's output; the restart was then run by hand (08:32:41Z,
    stop 13 s, 10 books shards connected by 08:32:58Z). #197 already
    said "never through a `tail`"; `tail` only hides lines, `head` kills
    the writer. **Rule: run promote.sh with its output to a FILE (or
    unpiped) and read the file; after any promote, read each daemon's
    `ActiveEnterTimestamp` against the promote's clock before writing
    that it restarted.**

258. **2026-12-01 02:18Z -- every `journalctl --user` read in the digest and
    in QA was empty for a box that was logging every second** (class: a
    read pinned to one FILE of a store, where the question was about the
    store). `journalctl --user` reads `user-<uid>*.journal`, and journald
    splits a user's lines into that file only while the persistent
    journal is open. The host booted 2026-11-30 22:05:03Z on the disk at
    zero: `systemd-journald: Failed to open system journal: No space left
    on device`. It recorded on into the runtime journal under `/run`
    (volatile, one `system.journal`, no per-user split), and stayed there
    after the user freed 13 GB at ~00:00Z. Every user unit's output was
    in the journal; twelve call sites (`collector.health` x7,
    `collector.qa` x2, three tools) asked the one file that had stopped
    at 07:54:48Z. The 02:15Z digest printed the stream's witness as
    `JOURNAL SILENT ... 07:54:47Z -> 02:15:04Z (1100.3 min)` on a daemon
    with 88 stats lines in that span, `25 unit failures in the last 24h`
    for 71, the stream's kills as 3 for 5, SHADOWHOLD `unit down, or the
    journal rotated`, KALSHI429 32 for 61, and no line at all for the
    second full-disk episode (22:05Z-23:59:49Z: collector 5 x exit 1,
    breadth 11, shadow 28 restarts, ENOSPC 567 lines not 329). **Cost:
    one digest read wrong at the top of a run, caught in its first ten
    minutes because the ENOSPC row's witness clause contradicted the
    stream's own `up since 2.3h`; the 10:00Z QA would have read 26 h of
    silence as its evidence.** Fixed: `hyxlab.journalscope.user_scope`
    builds the same match without the file restriction (`-u X` ->
    `--user-unit=X`, a unit-less read -> `_UID=<uid>`); seven argv shapes
    compared against the `--user` form on 11-29 08:00Z..11-30 07:30Z,
    where both can read: byte-identical, 0 to 17,913 lines.
    `tests/test_journal_scope.py` forbids `"--user"` in a journalctl argv
    and enumerates the four reads that are about a SYSTEM source by
    function name; red against a diffed mutant. NOT fixed, and not a
    pass's to fix: the journal since 22:05Z is in RAM (51 MB of a 1.2 G
    cap) and dies with the next reboot until root runs `journalctl
    --flush` (or journald restarts with room). **Rule: when a tool offers
    a flag that names WHERE to look, ask what decides that a record lands
    there, and whether the failure you are instrumenting is one of the
    things that moves it. And a witness that says "silent" about a unit
    the manager says is up is a finding about the witness.**

257. **2026-11-30 06:18Z -- "a full disk leaves the archive readable and
    atomic" was rehearsed on tmpfs and is false on btrfs** (class: a
    rehearsal on a stand-in for the resource whose failure mode was the
    subject). A DuckDB checkpoint rewrites a whole 256 KiB metadata block
    to fill its free 4,088-byte sub-blocks; the 06:18:27Z one on
    `data/hyxlab.duckdb` ran out of disk mid-block and left block 37167
    with the checksum page of one version and sub-blocks 39/42 of
    another. All 62 in-use sub-blocks were byte-identical to the 03:30Z
    slot, and the failed checksum still made `trades`, `candles`,
    `snapshots`, `poly_prices`, `breadth_snapshots` and
    `poly_market_stats` unreadable and every writer fail (the Kalshi
    sweep's five `archive busy` skips were this error). **Cost: no row;
    2 h of a run, and every writer of the archive failing until the 8
    bytes were rewritten at 08:31:03Z under `data/writer.lock`** -- after
    the same 8 bytes on a reflink clone and a full read of all 20 tables
    (0 errors, `trades` 1,042,278,707). `scripts/blockscan.py` is the raw
    scan (no attach, 42.8 GB in 29-43 s). The second zero (11-30
    22:05Z-23:59Z, with a reboot inside it) tore nothing: all three
    archives scan 0 mismatches at 02:17-02:23Z 12-01 (`hyxstream`
    1,915,457 blocks in 372 s). Fixed 12-01: `hyxlab.diskfloor` refuses a
    write burst under 1 GiB free BEFORE the attach, as an
    `OSError(ENOSPC)` every existing full-disk reader already keys on
    (`sweep.writer_burst`: the Kalshi sweep, breadth, reconcile, backfill
    and the repair tools; `poly_sweep._flush`), and the poly sweep, which
    had no stop and enumerated 3.6 h past 1,358 refused flushes, now
    waits for 2 GB as the Kalshi sweep does and exits 75 when it does not
    come back (`disk_full_stop`). 11 tests, three diffed mutants red.
    Paid 12-01 08:15Z run: the 5-minute collector refuses after its
    fetch and before the flock (cycle spooled, exit 75, a `SKIPPED:
    archive disk FULL` line that still carries `fs_free_b=`,
    `io_full_us=` and `net=`), and `StreamStore.flush_outcome` refuses
    before it stages or attaches (rows stay in the buffer, nothing is
    spilled onto the full disk). The stream's refusal saves the FILE,
    not the rows: its buffer still dies at the cgroup cap. And the
    backup: `collector.backup`
    copied whatever the live file was over the same weekday's slot, so a
    tear nobody noticed would have replaced every good copy of itself
    inside a week with a clean journal line each night. It now scans the
    STAGED copy after the hold is released (`hyxlab.blockscan`, moved
    from `scripts/`; ~30 s for `hyxlab`, ~6 min for `hyxstream`, no lock
    held) and on any mismatch prints `NOT PUBLISHED`, leaves the slot as
    it was and fails the unit. 9 tests: the scan's two numbers and
    location are the ones DuckDB prints for the same block; the guard red
    against a diffed mutant. **Rule: a
    failure rehearsed on a different filesystem is a rehearsal of that
    filesystem; and "atomic" is a claim about one write, never about a
    block rewritten in place. Free a full disk in one large step: every
    megabyte dribbled back is a write started at the edge.**

256. **2026-11-29 15:09Z -- a sweep that ran long because the host was off
    at its slot was filed as a stale budget for a week** (class: a
    certification written for one cause of a backlog, where the backlog
    has two). `batch units within measured run budget` excuses a breach
    as a catch-up only when the run before it ABORTED
    (`_catch_up_abort`); its own docstring says why the excuse exists --
    a one-off backlog is not evidence about the constant, and "a
    permanent FAIL would be a week of red with nothing to do about it".
    A host that is off at the timer leaves the same backlog and no
    failed run: `Persistent=` fires the slot at boot and the run walks
    everything that closed since the last one. Read from the Kalshi
    sweep's own done lines: on-slot days 11-25..11-27 walked
    52,619-63,713 ladder markets in 391-479 min; the run started 11-23
    17:40Z, 59.5 h after the one before it, walked 86,558 in 686 min
    (15.51 h wall against 12.5), and the run started 11-28 18:58Z after
    the 12 h 53 min poweroff, 36.8 h on, walked 72,587 in 551 min
    (13.11 h) -- 0.45-0.48 s a market on every one of those days. Both
    printed as bare breaches, the first on six consecutive QA runs.
    **Cost: a standing red line that said "re-measure the constant" about
    a constant that was right, on the days the real failures needed the
    room.** Fixed: `_catch_up_missed_slot` certifies a breach whose start
    is 30 h or more after the prior run's START (1.25 x the daily
    cadence; the widest on-schedule start-to-start in the window is
    26.8 h); like the abort class it FAILS once, named, then decays to a
    WATCH. No predecessor in the read, no certificate. Replayed on the
    journal: both Kalshi breaches certified with their gaps, the poly
    11-29 run still certified by its abort, the poly 11-22 8.05 h run
    still a stale budget. 3 tests, the certificate red against a diffed
    mutant. **Rule: an excuse keyed on an EVENT (a failed run) misses the
    same condition arriving without the event; key it on the quantity
    the event was standing in for -- here, how much calendar the run
    had to cover.**

255. **2026-11-29 10:36Z -- QA read a sweep the poweroff cut as a collapse
    of the Polymarket universe** (class: a detector that takes "old
    enough" for "finished"). `poly swept universe not shrinking` groups
    `poly_market_stats` by the run's start stamp and calls a group
    COMPLETED once it is 20 h old (`RUN_SETTLE_H`, written for the run
    still walking at QA time). The stats rows land in the walk's
    mid-series flushes, so a run that never finished leaves a group as
    large as it got: the 11-28 04:15Z run was TERMed by the host
    poweroff 1 h 50 min in with 2,400 of its 19,359 enumerated markets
    flushed, and the 11-29 QA printed `FAIL ... last completed sweep
    2026-11-28 04:15Z enumerated 2400 markets vs prior-10d peak 19198`
    -- a venue universe at 12% that never existed, on a day with six
    true red lines beside it. The same run was already named an abort
    by `batch units within measured run budget` twenty lines down, from
    the journal; the archive itself carries no completion marker.
    **Cost: one false red in one QA run, caught on the first read; no
    data.** Fixed: `qa.poly_cut_runs` reads the poly sweep's aborted
    runs from its journal BEFORE the archive hold, and a stats group
    stamped inside one votes on neither side of the ratio and is named
    on the line (`1 cut run(s) left out ... 11-28 04:15Z 2400 markets,
    unit aborted 1.84h in`). Every run aborting empties the window and
    lands in the existing escalating SKIP branch, so the exclusion
    cannot silence a sweep that never ends; an unreadable journal
    excludes nothing. Replayed on `hyxlab.Sun.duckdb` with the real
    journal: 9 groups, 1 cut, verdict on 11-27's 19,198 against a peak
    of 18,966. 3 tests, the exclusion red against a diffed mutant.
    **Rule: a settle time separates "in flight" from "stopped", never
    "stopped" from "finished" -- a check that says `completed` needs a
    witness of completion, and when a neighbouring check already holds
    one, two checks disagreeing about the same run is the finding.**

254. **2026-11-28 20:15Z -- the first autoloop run after a reboot could not
    find `claude`** (class: an environment a unit inherits from a session
    that may not exist yet). `scripts/autoloop.sh` called `claude` by bare
    name, and the lingering user manager's PATH carries `~/.local/bin`
    only once a login session has imported its environment into it. The
    host was powered off 11-28 06:05:31Z (logind: `The system will power
    off now!` -- deliberate and clean, the stream's final drain ran) and
    booted 18:58:51Z with nobody logged in;
    the 20:15Z timer fired into systemd's default PATH and `timeout`
    printed `failed to run command 'claude': No such file or directory`,
    exit 127; the first login was 20:54:24Z and the 02:15Z run found it.
    No earlier boot shows the line -- on each the user logged in before
    the next 6 h slot, which is the only reason this was the first.
    **Cost: one pass of six hours, on the day of a 12 h 53 min host
    poweroff, when the pass was the reader of the recovery.** Fixed: the
    launcher resolves the binary itself (PATH, then
    `$HOME/.local/bin/claude`) and names a missing one in its own line.
    2 tests run the real script under systemd's default PATH with a
    throwaway HOME; both red against the old launcher. **Rule: a unit
    that must run unattended after a boot names every executable outside
    `/usr/bin` by a path it resolves itself -- "it works now" from a shell,
    or from a manager a login has already touched, proves nothing about
    the manager a reboot starts.**

253. **2026-11-27 21:40Z -- a Polymarket market the venue resolved 50/50 was
    archived as a NO** (class: a two-valued reading of a three-valued
    fact -- the else-arm of a threshold swallowing the case nobody
    listed). `gamma_market_info` set `result = "yes" if prices[0] > 0.5
    else "no"` for every closed market with two outcome prices, since
    2026-07-08. A market the venue voids (a cancelled match, a tie)
    closes at `["0.5", "0.5"]`, and 0.5 is not above 0.5. Measured on the
    venue's API the day it was found: 5 of the 500 most recently closed
    markets, all `umaResolutionStatus: resolved`, all esports/sports; 0
    with any other non-terminal pair. The archive holds 107,217
    Polymarket `no` and 86,024 `yes` rows and does not store the outcome
    prices, so how many of the `no` rows are voids is NOT measured from
    it (1% of that sample would be ~1,900; the swept universe is not the
    venue's universe). Found sideways: a cross-venue outcome comparison
    turned up one Polymarket result that disagreed with Kalshi's, the API
    showed that one was the venue's own (an abandoned duplicate listing
    resolved YES in May), and reading the derivation to rule it out
    showed the arm that was wrong. **Cost so far: none read** -- every
    consumer of a settlement today is Kalshi-side (atlas, QA, the
    backtests), and no Polymarket pair is in the watchlist; the first
    Polymarket-side scorer would have paid NO holders in full on a
    market that paid both sides half. Fixed: `gamma_result` -- terminal
    prices (>= 0.99 against <= 0.01) settle yes/no; anything else the
    venue marked resolved, or an exact 0.5/0.5, is `void`; a closed row
    with non-terminal prices and no resolution is left `''` for the next
    sweep. `void` is settled for the sweep's resolved-skip (`result <>
    ''`) and absent for every scorer (`result IN ('yes','no')`), the same
    contract Kalshi's `scalar` already has. 4 tests, 6 mutants red, each
    asserted to land. **Not repaired: the rows already archived** --
    re-reading ~107k closed markets from the venue by condition id is a
    separate, rate-budgeted job (backlog). **Rule: when a venue field is
    turned into a verdict by a threshold, enumerate the values the venue
    can put there before writing the comparison, and give the ones that
    are not a verdict their own name -- a default arm is a decision made
    on behalf of every case you did not think of.**
    **Archived rows repaired 2026-11-29 08:51Z**
    (`collector.poly_result_repair`): Gamma serves closed markets by
    condition id only with `closed=true` (without it, 0 rows for 20 ids),
    100 ids a request in 0.18 s and a 414 at 120, so the 194,647 rows
    filed `yes`/`no` were re-read in 2,596 requests over 30 min with no
    lock held. Measured: 884 `no` rows are venue voids (0.82% of
    107,973), 0 flipped sides, 0 undecided, 0 wrong `yes` rows, 2 not
    served. The 1% guess above (~1,900) was double the truth. Written in
    one 0.2 s burst, guarded on the row still carrying the result that
    was read; the change list is kept as the undo record.

252. **2026-11-27 20:36Z -- the test suite wrote 91.6 GB a run to the disk
    the stream flushes to, 86.3 GB of it zeros nobody read** (class: a
    tenant of a shared resource that was never enumerated because it is
    ours and "only tests" -- the #187/#152 rule, enumerate every tenant
    before attributing, reaching the one tenant every pass starts by
    hand). The 08:15Z pass had the total (`87 GB of writes in 21 min`
    beside a 40% IO `full` hour and three stream flushes of 16-30 s) and
    wrote a scheduling note -- run the suite once, not before ~09Z --
    without asking which tests wrote it. Measured this pass with a
    throwaway pytest plugin differencing `/proc/self/io` per test (it
    counts reaped children): 3,081 tests, 91.6 GB `write_bytes` in 473 s;
    `tests/test_health_rawframes.py` 86.3 GB in 12 tests, one test 34.1 GB
    (the #95 perturbation: 27 files rewritten at +1 GB each, then written
    back); the next file 1.27 GB, the largest honest test 0.74 GB (the
    EXP-1373 shared spill). The fixtures built GB-scale hour files as
    `b"\0" * n` for a reader that takes `st_size` from `stat` and reads
    six header bytes. In the file since 2026-11-09 (1542dcf), ~18 days at
    several suite runs a day. **Cost, measured and bounded:** alone in a
    quiet hour (20:17-20:34Z, both runs) the stream's flush hold did not
    move (1.6-1.8 s/flush across the periods of both the 91.6 GB and the
    5.2 GB run), and the old file by itself cost the host 0.5 s of IO
    `full` stall against 5 ms for the new one. So the bytes are cheap
    alone and were one of two tenants in the 08Z hour, unseparated from
    the sibling's spill there; the standing cost was 86 GB of NVMe writes
    and ~30 s per run, on a disk 1.2 d from ENOSPC. Peak footprint was
    never the risk (free space moved 0.3 GB across the run: files are
    rewritten in place and deleted). Fixed: the fixtures size files with
    `truncate` (a hole; same `st_size`, same header bytes) -- the file
    12 tests 86.3 GB / 35 s -> 3.9 MB / 2 s, the suite 91.6 -> 5.2 GB,
    473 -> 445 s; every asserted string unchanged. Guard:
    `tests/conftest.py` `_write_budget`, autouse, fails any test whose
    `write_bytes` delta passes 2 GiB (~2.7x the largest honest writer);
    `tests/test_write_budget.py` pins that the counter sees real bytes
    and not a hole. Mutants, each asserted to land: fixture back to
    zeros -> 8 tests ERROR on the budget; the perturbation's bump made a
    no-op -> its test FAILS (the sparse bump still moves the line).
    **Rule: when a pass measures a total on a shared resource and the
    tenant is our own, split it by unit of work before writing a
    scheduling rule around it -- a "run it less, run it later" note is
    what an unattributed number produces. And a fixture that needs a
    SIZE asks the filesystem for a size, not for the bytes.**

251. **2026-11-27 08:20Z -- the weather series' settlement truth had no
    writer for 144 days, and two tests said so in a sentence instead of
    failing** (class: a declared exemption standing in for the work it
    describes -- "a limit written into a docstring is documentation, not
    a deadline", reaching a carve-out that was itself the enumerated,
    asserted kind). `observations` -- the NWS climate-report daily high
    each KXHIGH* series settles on -- was written once, by the hand-run
    `collector.backfill` on 2026-07-06 (1,827 rows, 5 stations x 365 d).
    The 5-min collector went on archiving the same five stations'
    forecasts (1.41M rows by 11-27) with nothing to score one against.
    On 2026-09-04 both QA coverage derivations met the table and each
    recorded it truthfully: `UNREAD` / `WITNESS` -- "NO LIVE WRITER ... a
    freshness check would fail forever about a table nothing is supposed
    to be filling". That is a correct reason not to add a CHECK and no
    reason not to add the WRITER; the entry made the hole legible and
    permanent in the same line, and `data-pipeline.md` repeated it
    twice. Found only when a pass opened the strategy queue's item 3
    (WeatherNWS v2, per-city bias/sigma) and asked what it would be fit
    on: nothing after July. **Cost: none permanent, measured** -- IEM
    keeps the report archive, and all five stations served 143 of 143
    missing days (07-07..11-26) on 2026-11-27 08:20Z. It was luck of the
    source, not of the design: the forecasts beside it are the table the
    wiki calls unrecoverable. Fixed: `collector.signals` (daily 04:40Z)
    pulls the highs per station from that station's newest stored day,
    re-reads a trailing 7 days so a corrected report replaces its row,
    and stops at today - 2 (the final report for local day D is issued
    ~06:30Z on D+1 -- KNYC's for 11-26 was `202611270630` -- so at 04:40Z
    the newest row can be the afternoon's preliminary reading); a failing
    station is named on the `[signals] cli highs` line and never fails
    the ALFRED/GDELT pull. QA: `observed highs each fresh (<= 3 d old)`,
    per station, owed set = the pull's station map (a station with no row
    prints `never`). Both exemptions DELETED, `STAMP["observations"]` is
    `obs_date`. 12 tests; 7 mutants red, each asserted to land. **Rule:
    when a coverage test forces you to write down why a table, unit or
    site needs no watcher, read the reason back as a question -- "nothing
    fills it" asks whether something should. An exemption whose reason
    is an absence (no writer, no reader, no owner) is a backlog item
    with a test protecting it; file it where the queue is read, with the
    consumer that will need it named, and re-ask it whenever a queue
    item first touches the table.**

250. **2026-11-26 20:32Z -- two hours of per-connection stream stalls on the
    wired route had no row that said what they WERE, and the first counter
    picked for one measured a dead peer** (class: an instrument named for a
    quantity and fed a counter that sums two populations, #94's shape; caught
    by a quiet baseline before the ship). 16:30-18:22Z: 45 keepalive
    timeouts on 20 connections of both venues (`kalshi-ticker` 17),
    `rx_lag` p99 3-30 s with the median at 0.02-0.04 s, `rx_gap` never past
    3.76 s, `loop_lag` under 0.5 s, no link event. HOSTNET filed the four
    NetworkManager blips inside it as probe noise -- correctly: tabulated
    over 72 h, 34 of 38 such episodes (each one a default-route flip to
    WiFi and back, 3-51 s) carried 0 timeouts, and the four that carried
    any sit inside this window with timeouts before and after them too. So
    every row said what the loss was not, and "the path was lossy" stayed
    an inference from who timed out. The collector's 5-min line now carries
    `net=<iface>/<rx b>/<tx b>/<OutSegs>/<RetransSegs>/<TCPSynRetrans>/
    <InSegs>/<TCPOFOQueue>` and the digest's `HOSTTCP` row differences it by
    clock hour. The first cut shipped `RetransSegs / OutSegs` alone; a
    45 s read of every kernel TCP counter on the quiet path showed 104 of
    104 resends were SYN retries (`TCPSynRetrans`) to `192.168.1.50:6443`,
    the kubelet dialling a control plane that is down (#193) -- ~140 a
    minute, 666,889 of the boot's 674,390 resends. Folded in, the row would
    have been that constant. So SYN retries ride apart, and the inbound
    side (out-of-order arrivals over segments received; 0.87% quiet) is
    carried because the daemons here receive. No bar: the one lossy window
    predates the field. The cause of the window itself is NOT established
    (upstream of this box, or a neighbour on the LAN; this host's own
    traffic is unmeasured for it). That the two shares answer to loss at
    all was then rehearsed in a private network namespace (`unshare -Urn`,
    netem loss on lo, 210 MB, 3 runs a rate): 0 / 0 at no loss, medians
    0.12 / 0.06% at 0.1% loss, 1.15 / 0.37% at 0.5%, 3.56 / 1.92% at 2%,
    6.76 / 4.25% at 5% -- detectors, not gauges (single runs differ x8).
    9 tests, 7 mutants red. **Rule: before a
    host-wide counter is named for one cause, difference EVERY sibling
    counter over a quiet minute and see which one is moving it.**

249. **2026-11-26 15:08Z -- a run boundary was a 2 h pause, so a restart or a
    chain inside it was priced as one run and the ETA sat still for six
    hours** (class: the fix for a symptom left the definition that produced
    it; #248 resized the run and kept the split). `sweep._prior_run` split
    `sweep_log` only at a gap over `ETA_RUN_GAP_S`. A chained catch-up
    (#240, 0 s pause) or a hand restart after an abort (11-26, 40 min) is
    then ONE run: `prior_series_wall` zips consecutive rows, so every
    repeated series keeps the LAST pass's wall and the restart's first
    series is charged the whole pause. Today's prior was the 11-24 chain's
    second pass (09:11 -> 15:57Z, 6.8 h, a re-walk hours after a 15.5 h
    catch-up): the progress line read `~146 min left` at 09:04Z, `~251` at
    11:04Z and `~243` at 15:00Z, its scale climbing x0.38 -> x1.49, and the
    08:58Z status entry forecast a close at 16-17Z from it (true ~19Z).
    #248 moves tomorrow's pick to the newest run -- which is today's abort
    plus restart, the same shape with a 40 min pause on series one. Fixed:
    a series coming round again starts a new run (a run sweeps each series
    once: 3,600 and 4,601 rows, 0 repeats on 11-22 and 11-25; the chain's
    first repeat is row 4,513, 5 s after the last series). Replayed on the
    Thursday slot the pick is unchanged (the 11-25 run, 11.29 h of walls).
    2 tests, both red without the split. Advisory only. **Rule: when a fix
    changes how a thing is MEASURED, re-read how it is DELIMITED -- a size
    in the right unit over the wrong span is still the wrong run; and a
    forecast copied from an estimate inherits the estimate's prior.**

248. **2026-11-26 09:05Z -- "the largest run" was measured in rows, and two
    runs chained back to back made the next complete run look like an abort**
    (class: a completeness test in a unit that double-counts under a state
    another fix created). `sweep._prior_run` (#135) splits `sweep_log` at a
    2 h gap and takes the latest run at least 80% of the largest. On
    11-23/24 the disk-full catch-up overran its slot and the next run began
    the second it finished (#240), so the split saw ONE run: 9,031 rows over
    4,518 series, 11-23 17:41Z -> 11-24 15:57Z. The row floor became 7,225,
    the complete 11-25 run (4,601 series) fell under it, and three starts
    (11-25 06:10Z, 11-26 06:10Z and 08:56Z) printed `vs 4518 swept last run
    (ended 11-24 15:57Z)`: today's `+273 new` was about 190, and the ETA was
    priced on a catch-up day's walls. It would have healed when the chain
    left the 78 h lookback (11-27 21:57Z) and returned with the next chain.
    Fixed: a run's size is its DISTINCT series. Replayed on the Thursday
    slot the pick is the 11-25 run (4,601 rows, 06:10 -> 17:27Z). 1 test,
    red without the fix. Advisory only -- no capture was affected. Found by
    reading the first line of a restarted unit instead of its last. **Rule:
    a "largest / complete" comparison names the thing that makes a run
    complete (series covered), never a row count that a retry, a chain or a
    re-walk inflates.**

247. **2026-11-26 08:16Z -- a breaker whose premise is a duration counted
    events, and half a minute of HTTP 500s deferred 81% of a sweep** (class:
    a threshold calibrated on one incident's SHAPE, expressed in a unit that
    shrinks when the unit of work gets faster). `ABORT_CONSEC_ERRORS = 25`
    was written for the 2026-08-06 outage (2,569 consecutive series errors,
    an hour-long storm) with the comment "a long unbroken error run is a
    venue-side outage". A failing series fails fast -- ~1.2 s each in the
    small class -- so 25 of them is ~30 s. At 08:16Z, inside Kalshi's
    Thursday maintenance window (08-10Z EST), `/markets` answered 500 in a
    burst: the sweep went from 12 errors at its 08:16:18Z progress line to
    `ABORT after 25 consecutive series errors at KXBTCEVENT` at 08:16:33Z,
    900 of 4,791 series and 126.4 min in, ~449 min of work left, exit 75.
    The venue was answering 200 again minutes later; the 5-min collector and
    breadth saw the 500s recur in ones and twos until 08:32Z and nothing
    after. The three previous post-fall-back Thursdays (11-05, 11-12, 11-19)
    ran through the same window with 0-1 errors, so this is the venue's
    burst, not the closure itself. Fixed: the abort also needs the unbroken
    run to have lasted `ABORT_CONSEC_MIN_S` (900 s), and from the 5th
    consecutive error the loop waits 30 s before the next series, so a blip
    is ridden out at one series' first request per 30 s and a sustained
    outage still aborts after 5 fast + ~30 paced failures (35 attempts,
    against the 2,569 the fuse exists to stop). The done line carries
    `error_pace_s`. The series that fail inside a ridden-out burst are
    still deferred to the next run, as any organic error is. 2 new tests, 1
    rewritten (fake clock); the mutant without the duration floor is red on
    two. Today's sweep was restarted by hand after the promote (#195 rule:
    its next slot was 21 h away against ~7.5 h of work). **Rule: when a
    fuse's comment says "long", "sustained" or "persistent", its condition
    must contain a clock. A count stands in for a duration only while the
    per-event time is fixed, and the fast path of a failure is the one
    nobody measured.**

246. **2026-11-26 08:50Z -- the watch called an event `pending` for six days
    after its own listing said the registration would exclude it** (class:
    a forecast left to the reader's calendar when the archive already holds
    the deciding fact). #245's rule ended "check the calendar". The archive
    is the calendar: Kalshi listed the 11-25 claims pair on 11-19 16:15Z /
    16:30Z with a WEDNESDAY close, and the anchor gate is a pure date test
    -- `D - offset - 7d` must be an observation date, and all 3,124 ICSA /
    3,123 CCSA observation dates archived are Saturdays -- so the loss was
    decided, and readable, six days before it happened. The watch (live
    since 11-24) printed `1 pending (2026-11-25)` and dated the read as if
    the event would count; a pass then predicted 17 / 6. Fixed:
    `run_econ_claims.doomed_by_anchor` marks an unsettled event whose
    anchor date is not a Saturday, `watch_summary` keeps it pending but out
    of `opens`, and the line says `1 of them ALREADY LOST to the
    registration, no rescue (2026-11-25 closes on a Wednesday, so the
    registered anchor date 2026-11-13 is a Friday ...)`. Replayed on the
    11-21 slot it prints exactly that for both pairs; on today's slot the
    12-03 events (Thursday) print as plain pending. The unit still exits 0
    on a forecast -- it fails for 8 days from the loss itself, as before.
    Count-only as before: a date test on the listing, no price, no outcome.
    2 tests, two mutants diffed and red. Christmas and New Year 2026: 12-24
    and 12-31 are both Thursdays and neither is a federal holiday, so no
    shift is scheduled by the calendar; a DOL schedule change would show in
    the listing ~6 days ahead, and the watch now reads it. **Rule: when a
    rule says "check X before predicting", ask whether the instrument that
    makes the prediction already holds X -- a gate that is a pure function
    of data already archived belongs in the instrument's own line, at the
    moment the data arrives, not in the reader's memory.**

245. **2026-11-26 03:52Z -- a sample loss was predicted away by checking the
    one cause the watch's own line named** (class: an instrument's advice
    hard-codes one cause, and the reader verifies that cause and calls the
    event safe). The 11-25 12:45Z closing read confirmed the collector ran
    clean cycles through the claims decision window and predicted the next
    econwatch line as ICSA 17 / CCSA 6. It read ICSA 16 / CCSA 5 with both
    11-25 events LOST: `anchor obs 2026-11-14 != 2026-11-13` (CCSA
    `2026-11-07 != 2026-11-06`). The release moved to Wednesday for
    Thanksgiving; the registered anchor date is exactly `D - offset - 7d`,
    which from a Wednesday close is a Friday, and the prior print's week
    ends on the Saturday. The collector captured the window; the
    REGISTRATION excludes the event, and it stays excluded (no rescue: an
    anchor rule relaxed after seeing which event it admits is a parameter
    chosen on the data). The LOST line still ended `find what kept the
    5-min collector out of [close-60min, close-50min]`, because that was
    the only loss the line's author had seen. Fixed (eeeb74c):
    `run_econ_claims.loss_advice` branches on the reason -- only `no
    snapshot in decision window` is sent to the collector; an anchor
    mismatch on a non-Thursday close says holiday-shifted release, lost by
    the registration. The read slips a week on both pairs (ICSA
    ~2027-02-04, CCSA ~2027-04-22). **Rule: a scorable event has several
    gates (settled, quoted in the window, anchor date, history); before
    predicting a count, walk every gate for the coming event, not the one
    that failed last time. Any week whose release is not a Thursday fails
    the anchor gate by construction -- check the calendar (next candidates:
    the Christmas and New Year weeks).**

244. **2026-11-25 15:30Z -- every dev-tree suite run took production's
    reconcile instance lock and overwrote its holder record** (class: a
    path bound as a function DEFAULT, the third binding form after the
    module constant (#218's guard) and the by-value import (#232)).
    `hyxlab.lockid.instance_lock_path(job, data_dir=DATA_DIR)` evaluates
    `"data"` at def time, and `test_sidecar_redirect_coverage` exempted
    locks on the claim that "every site that opens it already resolves the
    path at call time" -- true of `LOCK_FILE`, false here.
    `test_deferred_work_keeps_the_run_incomplete` and
    `test_max_markets_tail_is_unreached_work_not_a_finished_run` drive
    `rec.main` past its guard with the repo as cwd, so each of the >=41
    dev-tree full runs in the seven days to 11-25 (39 promotes plus the
    passes' own) flocked `data/reconcile.instance.lock` -- the lock
    hylshi-archive-reconcile takes through the stable symlink, daily
    09:50-10:08Z -- and left `{"cmd": ".venv/bin/python -m pytest tests/
    -q ..."}` as its last holder. Found by the sibling's audit-hook census
    of all 195 files (EDG-314). No harm measured: the job's four phases
    exited 0/2 on all seven days and its log has never held a refusal, and
    it cannot be DOUBLED by this (nothing unlinks or replaces the lock
    file, so the flock stays on one inode) -- but a test holding the flock
    in the millisecond the job reaches `instance_lock_or_reason` would
    have made that phase exit 75 and the job fail. The exemption's own
    reason ("a test that took the production lock would stall the job, not
    corrupt a record") was the reason to redirect, not to exempt. Fixed:
    conftest `_redirect_instance_locks` repoints the default (and an
    explicit `"data"`) into `tmp_path`, an explicit `data_dir` still wins,
    and no exclusion test needed the real path (every one passes tmp_path
    or chdirs, #111); `_lock_audit_hook` + `_no_lock_write_under_checkout_data`
    fail any test that opens, removes or renames a `*.lock`/`*.lock.holder`
    under the checkout's `data/` (in-process only: a subprocess or DuckDB's
    C++ I/O is invisible to it); tests/test_instance_lock_isolation.py drives
    both, with a stand-in-root arm so the detector is shown to fire. Red
    with the redirect removed: the two reconcile tests fail at teardown
    naming the lock. Rule: **a redirect list is complete only for the
    binding forms it reads; a default argument is a constant the AST walk
    of module attributes never sees. And an exemption justified by "the
    harm would only be a stall" exempts the one resource a live job uses
    to decide whether to run.**

243. **2026-11-25 14:15Z -- the autoloop launcher's `git pull --rebase`
    rewrote commits `stable` already stood on** (class: a convenience
    default whose precondition -- "local history is linear and nothing
    else points at it" -- was true for every run until another session
    used the repo, #94's shape). `scripts/autoloop.sh` opened every run
    with `git pull --rebase --quiet origin main || true`. With main only
    AHEAD of origin and linear, that is a no-op. At 10:31Z a second
    session merged `edg-153-feed` and `edg-164-shadow-poll` into main as
    two MERGE commits, committed the stream unit change (069a4ae),
    promoted it (stream restarted 11:05Z) and did not push. At 14:15:00Z
    the launcher's rebase replayed those six commits as four linear ones
    (3f56c37): same tree (`b5f79775` both), different hashes. `stable`
    was no longer an ancestor of `main`, so the next
    `scripts/promote.sh` could only fail at `merge --ff-only main`; the
    in-flight `edg-296-flush-staging` branch was left based on commits
    main no longer had; and `|| true` plus `--quiet` printed nothing.
    Found on cold-start only because the stable worktree's head hash
    differed from main's under the same subject line. Reproduced in a
    scratch repo: one unpushed merge, origin an ancestor -- `--rebase`
    rewrites, `--rebase=merges` and `--ff-only` do not; with origin one
    commit ahead as well, `--rebase=merges` rewrites the local commits
    (merges kept, hashes changed) and `--ff-only` refuses. Only
    `--ff-only` never rewrites a commit a promote may have published
    locally. Fix: main moved back to 069a4ae (`reset --soft`, identical
    tree, nothing lost; the rewritten four are in the reflog), pushed;
    the launcher pulls `--ff-only` and prints `origin/main did not
    fast-forward ... the pass reconciles` instead of swallowing it; two
    tests run the REAL launcher in a throwaway root holding an unpushed
    merge (ahead-only: head unchanged; diverged: head unchanged, line
    printed, the pass still runs), both red against the old line.
    Rule: **a branch another ref has been fast-forwarded to is
    published, whether or not it was pushed -- nothing automatic may
    rewrite it. And a ship is not done until `git status -sb` shows no
    `[ahead N]`: the unpushed promote is what armed this.**

242. **2026-11-25 02:20Z -- HOSTNET printed seven outages the stream
    received straight through, and handed them to STREAMFLOW as excuses**
    (class: a proxy's state read as the resource's, #103's shape -- "the
    probe failed" read as "the path was down"). The row's premise, written
    11-20 on the day a cable really died, was `anything short of
    CONNECTED_GLOBAL is a span the capture units could not have used`. On
    the wired route since 11-23 that is false: seven `CONNECTED_SITE`
    episodes of 3-51 s (11-24 12:31, 15:16, 17:22, 19:17, 23:18, 23:53Z,
    11-25 00:29Z; `7 offline episode(s), 2.2 min`) with the stream's
    `rx_gap` -- the longest stretch with no frame on ANY connection -- at
    0.28-0.81 s in every period across them and no reconnect, timeout or
    GAP line inside any. NetworkManager moves that state when its
    connectivity PROBE (one HTTP fetch of a check URL) fails. The real
    path losses in this journal are a different state, `CONNECTED_LOCAL`
    (all 15 of 11-20/21). The 21:58Z pass read this by hand and left it as
    a sentence; meanwhile `net_dead_spans` fed all seven to STREAMFLOW,
    which would have annotated a thin round or dead tick near one as
    `uplink had no path` -- an excuse channel fed by a false positive.
    Fix (health only): `episode_alive_gap` -- a closed, non-reboot episode
    (read from its leading roam when it has one) whose every second lies
    inside chained `rx_gap` periods with the longest silence under both
    2 s (the daemon's own counting bar) and the episode's length prints
    `stream received throughout, longest silence N s`, the total says
    `N of them (M min) ... NetworkManager's connectivity probe, not the
    path`, and such an episode is no longer a no-path span. No covering
    period (daemon down, restart hole, pre-#226 code) = no claim, the line
    as NM wrote it. `parse_stream_rx` now carries the periods; the digest
    reads the stream journal once for HOSTNET, STREAMFLOW and STREAMRX.
    NOT covered: the opposite error -- the 11-24 19:51:40Z 11 s gateway
    blink sits in no NM episode at all; STREAMRX is the instrument for
    that. And the negative arm is fixture-only: every real path-loss
    episode in the journal predates `rx_gap` (11-21 15:29Z). Rule: **a
    connectivity manager's state is a verdict on its own probe; before a
    row calls a span an outage, read it against a tenant that was using
    the path, and never let an unverified span into an excuse channel.**
    8 tests, 10 mutants red (each asserted to land). Suite 2953 -> 2962.

241. **2026-11-24 20:40Z -- the one live pre-registration's sample went 40
    days uncounted behind "it accumulates on its own; nothing to run"**
    (class: a series nobody differences, #169, on the strategy side). The
    EconClaimsRW registration (10-15) scores once at 26 scorable events and
    does not widen its ten-minute decision window, so an event with no
    snapshot in [close-60min, close-50min] is gone for good and moves the
    read a week; the 07-16/07-23/07-30 events were lost that way, three in
    a row, to one recurring focus-tape hole. Since 10-15 the window moved
    with the US fall-back (11:25Z -> 12:30Z), the host was down 26.4 h and
    the disk filled, and nothing counted the sample across any of it.
    Measured on the 11-24 slot: ICSA 16 of 26, 5 of 5 since 10-15; CCSA 5
    of 26 -- no loss, by luck of the weekday rather than by any reading.
    Fix: `simulator.run_econ_claims --watch` + `hyxlab-econwatch.timer`
    (daily 03:52Z, backup slot, 5 s): count, lost events with the reason,
    earliest read date; exit 1 for 8 days after a loss. It calls
    `scorable_events` only -- a test replaces `Simulator` and `score` with
    a raise -- so the watch cannot become a look at the result. **Rule:
    "data-gated until date D" is a claim that every intervening event
    lands; an accumulating sample whose members can be lost one at a time
    gets a standing count the day it is registered, and the count's
    failure condition is the loss, not the total.**

240. **2026-11-24 14:20Z -- "the 06:10Z elapse lands on a running oneshot
    and is a no-op" was a prediction, and systemd QUEUED it** (class: a
    rule measured in one unit state carried to another). The 11-23 22:08Z
    status entry decided (c4) in advance from the `stop-post` rule (#152
    family): the boot catch-up Kalshi sweep would still be running at
    06:10Z, so 11-24 would have no sweep of its own. Measured: the
    catch-up printed `Finished` at 09:11:21Z and the SAME second the
    journal reads `Starting hyxlab daily incremental sweep...`, with the
    timer's `LastTriggerUSec` = 09:11:21Z. A calendar elapse against a
    oneshot still in `activating` is held by the timer (it sits in
    `running`) and fires the moment the service goes inactive; the
    `stop-post` no-op of 11-01 is a different state and does not
    generalise. Cost here: none -- the second sweep is an increment
    (3,600 of 4,518 series by 13:21Z, ~6 h wall, done ~15:15Z, clear of
    the 23:00Z fade window) -- but a plan that counted on the slot being
    skipped (e.g. to keep the archive lock free for a by-hand job) would
    have met a 6-12 h writer. **Rule:** a oneshot that overruns its next
    slot runs AGAIN, back to back; budget for both walls.

239. **2026-11-24 14:20Z -- QA's disk horizon read `4 d to full` 1.3 d
    from it, because the raw-frame term was rated off an outage day**
    (class: a rate taken from the newest sample, when the failure being
    forecast is what shortens the newest sample). `_raw_frames_growth`
    rated the writer at the newest COMPLETE day's bytes. 11-23 held 1.54
    GB -- the host was down until 17:40Z and the raw copy yielded the
    disk until 21:05Z (#227) -- against 16.98 GB on 11-21, the last whole
    day. With the free-space series reset by the cleanup (so the model
    WAS the burn), the 10:00Z run printed `burn 12.43 GB/day = 10.00 live
    + 0.89 backups + 1.54 raw_frames`, `4 d to full`, at 52 GB free;
    measured since, 54.9 -> 44.6 GB over 08:15-14:16Z = 1.7 GB/h, i.e.
    full in ~1.1 d. The 10:30Z closing read caught it by hand and filed it as
    "corrects itself on 11-25's run" -- true, and the wrong response: a
    full disk and a short raw-frame day are the SAME event, so the term
    reads low exactly on the mornings the horizon matters, and it had
    done so on 11-23's run as well (rated off 11-22, 6.54 GB, yield from
    09:50Z). **Fix:** the rate is the largest of the newest
    `RAW_RATE_DAYS` = 3 complete days as written -- an outage or a yield
    can only LOWER a day's bytes, the hourly-ceiling argument of #162 --
    and the line names the substitution (`the newest complete day 11-23
    wrote 1.54 GB, the rate is 11-21's`). On today's directory the model
    reads 10.00 + 0.89 + 16.98 = 27.9 GB/day, the hand model's 27. The
    price: a real step DOWN in traffic is read three days late, the
    conservative side. Red: `test_a_short_newest_day_does_not_set_the_
    raw_frame_rate` fails against the newest-day rate by construction.
    **The same class sat in the model's other term, found the same pass:**
    `_rotation_growth` is the first-to-last slot MEAN, `10.00 live ...
    over 6.0d`, across the 26.4 h outage and 1.5 d of full disk; the
    whole days in the same slots read 12.9, 10.9, 11.7, 12.3 GB/day
    (stream) and the outage pair 2.9. The live term is now the busiest
    slot-to-slot day when that exceeds the mean by 5% (pairs under 0.9 d
    apart do not vote: the boot slot to 03:30Z read 13.3 across the
    evening peak), printed with the mean beside it: 13.28 here, so the
    model reads 13.28 + 0.89 + 16.98 = 31.2 GB/day against ~29 measured
    for ours over 08:15-14:16Z (other tenants ~10 on top: the sibling's
    12:00Z backup ~4 GB, its rfq sqlite 1.7, a 1.15 GB tar).
    **Rule:** when a handoff says an instrument "corrects itself
    tomorrow", ask whether the condition that broke it recurs with the
    thing it measures; if it does, that is a fix, not a wait.

238. **2026-11-24 08:40Z -- a shadow seed that RAISED left the run trading
    with no seed, and the digest described a dead run for 14.6 h** (class:
    a "first time" flag set before the first-time work it guards; and an
    instrument keyed on a line only the success path prints). At the
    11-23 17:40Z boot the shadow's first poll died inside the seed walk
    on a DuckDB `InternalException: Attempted to access index 0 within
    vector of size 0` (cause not reproduced: the same seed against the
    Mon and Tue backup slots with the stable venv walks clean; the live
    file was seconds past crash recovery with the stream's first flush
    landing). `_read_new` had already set `self.cursor` -- the thing that
    says "the first poll is done" -- and `poll_once` swallows
    `duckdb.Error`, so the next poll went straight to trading deltas:
    no seed, no seed line, one `poll FAILED x1 (NOT a lock refusal...)`
    and `recovered after 1 failed poll(s)`. The ledger carries an anchor
    (17:41:05.33) and a floor (17:40:41.91) for a seed that never ran.
    **It cost nothing this time, by luck that was measured, not assumed:**
    the window (floor, anchor] holds ZERO Kalshi book events on the Tue
    slot (the anchor was a poly row; all 304,113 `snap` rows of the boot
    re-image land after it), so the run is whole. On a shadow-only
    restart the same failure skips a seed of millions of rows -- the #196
    blind start through a new door. `SHADOWSEED` meanwhile printed
    `started 11-18 03:59Z: 27,149 seed events -> 1,003 top states ...
    first hour 7.1%, newest hour 14.7%` -- every number the run the
    11-22 crash ended, because the parser's subject was "the newest seed
    line" and a failed seed prints none. Two digests and two closing
    reads carried that row. Journal since 10-13: 15 starts, 2 with no
    seed line (this, and the 11-02 02:34Z OOM kill mid-seed, which died).
    Fixed: the seed is `ShadowRunner._seed`; on any exception the runner
    drops the anchor, the gap cursor and the half-seeded replayer, prints
    `[shadow] seed FAILED before it finished; anchor dropped, ...`, and
    the next poll re-anchors and seeds (tests red against the reset
    removed -- mutant diffed). `SHADOWSEED`'s subject is the newest
    `[shadow] run` line; with no seed line from that process it prints
    `NO-SEED -- started ... and printed NO seed line (...; the newest
    seed line is <when>, a run that is over)` with that process's own
    yield. **Rule: set the flag that says "initialised" AFTER the
    initialisation returns, and on the way out of a failed one put back
    everything it touched -- a caller that swallows the exception and
    calls again must find the object as it was. And an instrument's
    subject is the event that always happens (the start), never the line
    only success prints: keyed on the success line, a failure renders as
    the previous success.**

237. **2026-11-24 02:25Z -- the pace clause was blind for the six hours
    after a cleanup, and a hand estimate filled the hole** (class: an
    instrument that declines to answer leaves the question to whoever
    is writing the status page). The user freed 96 GB at 21:05Z on
    11-23. `HOSTFS` read `pace: unresolved (... since a +95 GB rise,
    under 6h)` -- correctly, by the #162 rule that a short post-reset
    span is not a rate -- and the 21:20Z status entry wrote "one to two
    weeks, not a fix" from ARCHBURN's ~11-30 GB/day. By 02:15Z the
    hourly ceilings had gone 99.7 -> 70.5 GB: 29 GB, 31% of the
    cleanup, in 4.9 h. Attributed by `find -newermt` over every tenant
    (files written since 21:05Z, hard links counted once): the
    sibling's lake `canonical/` 18.5 GB (the partition backlog for
    11-19..11-21 that its 60 GB floor had refused while the disk was
    full -- a one-off, last write 23:42Z), its research/loop/workspace
    DBs ~3 GB, and OURS ~8 GB: raw frames 4.5 GB (1.4 GB in the 01Z
    hour alone -- the US evening is the day's peak, +7% on the same
    hours a week back), `hyxstream.duckdb` +0.51 GB/h, `hyxlab.duckdb`
    +0.05 GB/h. After the backlog ended the level fell 77.5 -> 70.1 GB
    in 2.4 h = 3.1 GB/h, of which ours ~2.1. So the cleanup's horizon
    is DAYS: ~70 GB at the ~27 GB/day of our own steady burn (archives
    13.4 + raw ~14 before the sibling's recompress halves it) plus the
    sibling's, and its lake jobs refuse again under 60 GB. Fix: the
    unresolved state after a reset prints the FALL -- `; 29 GB of that
    rise is already gone (31% in 4.9h, first ceiling after it to the
    newest -- a fall, not a rate)` -- first post-reset ceiling to the
    newest, silent under 1 GB and with no reset. Still no rate and no
    horizon under 6 h: the 18.5 GB one-off is exactly the term a rate
    would have extrapolated. Rule: **when an instrument must say
    "unresolved", make it print the raw quantity it does hold; and a
    horizon written by hand beside an unresolved instrument is a guess
    -- label it one, with the arithmetic** (the memory note
    "prediction thresholds need a model", again). Also measured: `find`
    on this box is `bfs`, which REJECTS `-newermt "2026-11-23 21:05
    UTC"` (`Invalid timestamp`) -- with `2>/dev/null` every tenant
    reads 0.00 GB. Use `-newermt 2026-11-23T21:05:00Z`, and `%T`
    prints local time.
236. **2026-11-23 21:10Z -- the atlas buckets a SETTLED market by its
    series' CURRENT category, and the venue relabels series** (class: an
    attribute read at report time treated as a property of the archived
    row; an unverified design assumption, ladder item 2). The weekly
    atlas's bucket count went 471 -> 476 -> 456 and `settled_by_category`
    read `Companies` 28 -> 45 -> 14: a settled corpus that shrank. Traced
    on the seven daily backup slots (no live hold): 33 series changed
    `Companies` -> `Financials` in six days -- KXJOINJENSENHUANG on the
    11-17 sweep, 32 on 11-21's -- because `collector` overwrites
    `series.category` and `_OBSERVATIONS_CTE` joins it. One of them
    (KXSBUXA) carried 31 settled markets; 20 `Companies` buckets vanished,
    all n <= 12 and `silent`, so NO tier or verdict moved this week. The
    exposure is the size of the next relabel, not of this one: every
    `tier_stability` churn figure counts a relabelled series' history as
    data churn. SHIPPED (simulator only): `category_stability` in the
    report (`status` no_prior / stable / relabelled, `shrunk` per
    category, `settled_markets_left`, `buckets_vanished`) and a `[atlas]
    VENUE RELABEL since ...` line. Settled markets only accumulate, so a
    category whose count FELL against the prior distinct reading is the
    whole proof; it is one-sided (a relabel into a category, or out of
    one that grew by more, is invisible) and the field's rule says so.
    Replayed over the archive: 27 distinct data steps, 1 shrink (this
    one), no false positive. 5 tests, 5 mutants red (one survived the
    first cut -- `<` vs `<=`, no equal-count category in the fixture --
    and the fixture was fixed). NOT DONE, sized for a decision: pinning a
    market's category at settlement needs a first-seen category column
    the sweep does not keep. Rule: **a grouping key joined from a table
    the collector overwrites is the venue's opinion TODAY; before
    reading churn across readings, check the one invariant the corpus
    has (here: counts never fall) and print when it breaks.**

235. **2026-11-23 20:45Z -- the `ENOSPC` row said "the journal is not
    recording" while reading the journal, and "journal continuous" over a
    window the box was dead for 21 hours of** (class: two in one row --
    an unmeasured manual sentence promoted to a verdict, #222's own "NOT
    MEASURED" shipped as an assertion; and #98's detector whose expected
    population is inferred from the events that happened). The host died
    at 11-22 15:16:48Z (no shutdown sequence, last collector sample 3.99
    GB free) and booted 11-23 17:40:36Z. First digest after: `0 full-disk
    write failure lines | witness: ... journal continuous (widest silence
    315 s ...) | NOW 4 GB free, under journald's 4 GB keep-free: the
    journal is not recording`. (a) The last clause was decided from
    `statvfs` alone. Measured on the first day under the level: journald
    stops GROWING and keeps writing by recycling its own archives (boot
    line `System Journal ... is 3.9G, max 4G, 80.5M free`) -- 11 of the 37
    collector `fs_free_b=` samples since boot were taken under 4 GiB, the
    lowest 1.66 GB at 18:42Z, all present; the stream's 300 s line never
    missed; the 11-22 10:37:18Z `Errno 28` line was itself written at
    ~2.4 GB; the stream unit's oldest line is still 10-05. So the free
    figure cannot say whether lines land. (b) `witness_silences` walked
    consecutive witness lines plus the open tail and never the span from
    the window's opening to the FIRST line, so an outage that ran into
    the window from before it cancelled out: 1,255.8 of 1,440 minutes
    with no journal at all read as the cleanest possible row. FIXED
    (health only): the keep-free clause is `journal_under_keep_free`,
    read off the witness's last line (`STILL RECORDING (last witness line
    N s before this read)` / `NOT RECORDING, or the daemon is down` past
    600 s / `no witness line says`); `EnospcWindow.starts_at` (set by
    `read_enospc` to the read's own opening) makes the leading hole a
    hole, printed `longest the window's start <t> or earlier -> ...`
    because its true start is before the read. Live 20:44Z: `JOURNAL
    SILENT 1 time(s), 1255.8 min, longest the window's start 11-22
    20:44:50Z or earlier -> 11-23 17:40:41Z ... | NOW 4 GB free ... STILL
    RECORDING (last witness line 126 s before this read)`. 3 tests, eight
    mutants red, each asserted to have changed the source. Rule: **a
    clause that states what a component IS DOING is read from that
    component's output, never from the level its manual says changes its
    behaviour; and a silence detector is handed the window's own start,
    or the longest outage it can meet is the one it reports as clean.**

234. **2026-11-22 10:12Z, read 14:20Z -- "the raw copy WAS the burn" was a
    net reading taken while another tenant was freeing** (class: a rate
    inferred from a NET series on a shared resource, attributed to the one
    change the reader had just made). The raw-frame copy began yielding
    the disk at 09:50Z (#227) and the 5-min free-space series went flat:
    6.42 -> 6.66 GB by 10:12Z against ~1.0 GB/h all night. The closing
    read wrote that the raw copy was the burn and that the 6 GB would
    outlast the 21 GB/day pace. Four hours later free was 4.5 GB and
    falling 0.55 GB/h with the copy still off. What had held the series
    flat was the sibling's `hylshi-raw-frames-recompress-d1`, which
    rewrote 29 hour files and handed back 1,374 MB over 08:35-12:00Z (its
    own done line) -- ~0.4 GB/h of credit against a stream archive growing
    ~0.4 GB/h the whole time; the job ended 12:00:42Z and no sample has
    risen since. A 204 s sample (14:17-14:21Z) put 87% of the fall in one
    file, `hyxstream.duckdb` +22.3 MB of -25.6 MB free. The burn's own
    term had been measurable without any sampler: a backup slot is the
    live file as it was at the slot's mtime, so two `stat` calls give
    bytes grown over a known span. Fix: the digest prints **`ARCHBURN`**
    under `ENOSPC` -- each DuckDB archive's growth since its newest slot,
    the summed rate, and how long that rate ALONE takes to fill what is
    free (`collector.health.archive_burn`, `archive_burn_line`). First
    reading 14:45Z: `hyxstream.duckdb +4.32 GB in 11.2 h (+0.39 GB/h),
    hyxlab.duckdb +0.33 GB in 11.2 h (+0.03 GB/h) | ours 0.42 GB/h = 10.0
    GB/day; alone it fills the 4.3 GB free in 10.4 h` -- stated on the
    line as a lower bound on the burn. A slot under an hour old or an
    unread file prints `unresolved`, never 0. 7 tests, 8 mutants red.
    Rule: **a net series going flat after your change proves your change
    only if nothing else moved; on a shared disk name the frees in the
    span (the #166 pace clause prints in-span rises for exactly this)
    before crediting the fall's end to yourself, and measure your own
    term directly when a `stat` can.** (The ops rule "a measured fact
    with an unmeasured cause", arriving through a quantity that looked
    measured.)

233. **2026-11-22 14:40Z -- QA's books capture-gap figure is a union over
    every books connection, and nothing on the line said how much of the
    channel a minute was** (class: an aggregate over N members whose level
    scales with N, budgeted on a calibration taken at N = 1). The check
    failed for the first time on the starved WiFi path -- `books 62.1 min
    budgeted ... OVER books` -- and the status page carried the question
    forward as "which shards carry the 62 min, and is it all books-5".
    Answered from `stream_gaps` (2,201 rows in the 26 h window, one bounded
    read): **45.4 min had exactly ONE shard out, 16.6 min two or more, 7.5
    of those every shard at once** (2.7 daemon downtime); shard 5 was the
    worst with 26.4 min of its own, shards 12, 4 and 11 next at 16.5 /
    15.7 / 14.2, the other eighteen 5.0-11.6 each -- 244.9 shard-minutes
    across 22 shard ids. So it was NOT all books-5: books-5 is 11% of the
    shard-minutes, and what the union mostly counts is one connection of
    many resnapshotting. The same arithmetic re-reads the check's history
    from its own journal lines: books 1.2-2.2 min a day on 10-18..10-23
    with one connection, 0.9-20.8 (median 7.4) on the 29 days since the
    10-23 shard expansion, trades at 0.0-1.5 on most days -- the 30-min
    budget was calibrated on 0.0-5.6 at one connection and was a quarter
    spent by the shard count on the median day (two thirds on the worst)
    before the path degraded. Fix: the books
    clause now ends `[by shard: A min with one shard out alone, B min with
    two or more or the whole channel; worst kalshi-books-K M min of its
    own; N shard(s) logged a gap]` (`qa._books_shard_split`,
    `books_shard_clause`); A + B is the budgeted figure by construction, a
    coverage-wide or unsharded row is the whole channel (weighted two in
    the depth sweep, so it can never read as one shard alone), and no mean
    per shard is printed because a shard with no gap writes no row (#98).
    THE VERDICT IS UNCHANGED, on the union: it is the conservative side,
    and today's 62 is a real loss either way. 5 tests, 6 mutants red (each
    watched to land). Rule: **when a budgeted quantity is a union or a sum
    over members, print the split that says how many members a unit of it
    covers, and re-read the budget's calibration the day the member count
    changes -- the 10-20 expansion note in `streamstore` said "an outage
    on one shard marks the whole channel blind" as a property of the
    EXCUSE readers, and the one reader that budgets the excuses inherited
    it unread.**
    Replayed the same pass over the 21 daily windows with shard-scoped
    rows (11-02..11-22): the one-shard part is 0.0-8.4 min/day (median
    4.3) before today and 45.4 today; the two-or-more part 0.0-16.0 before
    and 16.6 today. A verdict moved to "two or more" would have passed the
    starved night, so it stays where it is -- the split is for reading a
    FAIL, not for excusing one.

232. **2026-11-22 09:10Z -- the lag reading of #231 lived in a terminal,
    and the first suite run of its ledger wrote production's file** (class:
    an instrument run by hand that no report can cite; and a path constant
    imported BY VALUE, which a test redirect of the original never
    reaches). #231 ended on "run the reader over the hours a report covers
    before quoting it" -- an instruction to whoever remembers, with the
    11-day shadow run started 11-18 carrying eleven late hours inside it
    and the divergence report on it unable to say so (the replay and the
    shadow share `recv_ts`, so a match rate cannot see a late path). And
    the raw frames the reading needs are pruned at 15 days and yield the
    disk under 6 GB free. Shipped: the 5-minute collector ledgers each
    closed trades and ticker hour (`collector.rawlag.record_closed` ->
    `data/rawlag_hours.jsonl`; newest first, at most 4 files and 10 s a
    cycle -- measured 4.4-6.2 s for 4 files; the 15-day backlog drains in
    ~15 h), `hyxlab.lagledger` is the one reader and renderer, the digest
    prints `STREAMLAG` and `simulator.divergence` prints `receive lag:`
    and writes a `recv_lag` block. The bar is measured, trades connection
    p50 by hour over 11-19..11-22: 0.01-0.03 s wired, 0.07-0.10 s idle
    WiFi, 0.13-0.29 s as the saturated path drained, 0.77-2.28 s
    saturated; `LATE_P50_S = 0.5` sits in the empty band. The p99 says a
    different thing (the radio's 300 s scan: 5-8 s at p99 in hours whose
    median stayed 0.02 s) and is counted apart as a stalled tail. First
    reading, scratch ledger, 08:50Z: trades `11 of 24 measured hour(s)
    LATE, 11-21 17Z..11-22 03Z, worst 11-21 19Z p50 2.28 / p99 8.96 s`,
    ticker `12 of 24 ... 11-21 17Z..11-22 04Z, worst 11-21 19Z p50 14.15
    / p99 36.72 s`, both `on time` at 07Z. An hour with no ledger line
    prints UNMEASURED, never clean. 11 tests, 15 mutants red, each
    asserted to land. THE SELF-INFLICTED HALF: `collector.rawlag` held
    `from collector.rawsizes import RAW_FRAMES_DIR`, so conftest's
    redirect of `rawsizes.RAW_FRAMES_DIR` did not reach it, and the new
    ledger constant was in no redirect list: the first full suite run
    drove `collect.main` and read 48 of production's hour files into
    production's `data/rawlag_hours.jsonl`. `test_sidecar_redirect_
    coverage` caught the ledger constant on that same run (it derives the
    set from source); it cannot see an imported copy of a constant it
    already covers. The rows were true readings and the file was removed
    before any reader existed; both paths are now read at call time, with
    a test that redirects both. Stated limits: trades and ticker only (a
    books hour is 20-60 s of decompression -- still by hand); the trades
    connection is a proxy for the path, not for each books shard (books-5
    ran p99 25.6 s where trades ran 9.2 s); an unreadable file is ledgered
    once as an `err` row and never re-read. Rule: **a reading that
    qualifies other reports has to be a file those reports can open, in a
    module they may import -- an instruction to "check first" is a note,
    not an instrument. And a module-level path imported by value is a
    second constant: read shared paths through their module at call
    time.**

231. **2026-11-22 03:15Z -- every books connection ran seconds late for
    ten hours and nothing this repo reads could say so** (class: a field
    the venue sends on every frame, archived and never read). Each Kalshi
    frame carries `sending_ts_ms`, the venue's clock when it SENT the
    frame; the raw-frame writer stamps the receive time beside it. The
    difference is the transport lag of that connection with the market's
    own activity taken out -- and the only lag reading in the repo was
    QA's daily p99 of `recv_ts - ts` on trades, one number a day, which
    #225/#226 spent two passes pairing with a clock time by hand. On the
    saturated WiFi path the rows were COMPLETE wherever a connection
    stayed up (no GAP, no drop, STREAMFLOW's total up), so every row of
    the digest that counts rows read clean while `recv_ts` was wrong by
    seconds on all of them. Measured with the new `python -m
    collector.rawlag` (one hour file, 20 s, nothing attached): 11-22 02Z,
    44.6M book frames on 20 connections, p50 0.61-1.91 s, p99 6.8-25.6 s
    (books-5 worst, books-4 17.8 s), the ticker p50 4.27 / p99 32.35 s
    on 3.56M frames, trades p50 1.73 / p99 9.18 s; the same reader on
    11-20 00Z, the wired link: books p50 0.02 / p99 0.06 s on every
    connection, ticker p50 0.03 / p99 0.10 s on 11.46M frames (so the
    ticker tonight is also at 31% of its frame count). 6 tests, 8 mutants
    red, each asserted to land. Stated limits: on demand, not on the
    digest (a books hour is ~0.7 GB to decompress); one line in 20 is
    sampled for the quantiles (the frame count is exact); the box's clock
    offset is inside every number, so the minimum is printed beside the
    median. Consequence for readers: any latency, queue-position or
    shadow-fill reading over 11-21 17Z onward is a reading of this path
    -- run the reader over the hours a report covers before quoting it.
    Rule: **when the wire carries the sender's clock, the lag is a
    subtraction away and belongs to the instrument set from the first
    day; "rows landed" and "rows landed on time" are different claims,
    and a detector that counts rows makes only the first.**

230. **2026-11-22 02:20Z -- nine hours into the ticker's starvation the
    clause built to name it printed `back to 105% in the newest round`**
    (class: a detector whose bar is the window's own median, read past
    the point the event became the median -- #228's stated limit, "a
    starvation longer than ~12 h lowers it", arriving on its first
    night). The 24 h median had fallen 229,435 -> 175,977 a round, so a
    round at 616 kept ticker rows a second read as recovered. It was not:
    `kalshi-ticker` timed out in 24-29 distinct minutes of every half
    hour from 20:30Z to 02:00Z, a round's level only says how much of
    the 300 s the connection happened to be up (55-2,255/s round to
    round), and a FRESH probe connection from an idle process
    (`~/scratch/tmp/wsext.py`, same key, unfiltered ticker) received
    2,316 frames/s for one 30 s run and on the next lagged 8 s -> 24 s
    behind the venue's own `ts` inside 32 s, never got a pong and died
    of the same timeout -- so it is the path and not the daemon's loop
    (permessage-deflate IS negotiated; gateway round trip 376-789 ms at
    0.74 MB/s inbound on a link that negotiates 1,170 Mbit/s; driver
    `ath12k`, no `iw`, no root). The direct reading -- that connection's
    timeouts by distinct minute -- was named in the clause's last words
    as something to count by hand, and five passes did. Fix: the
    digest's `STREAMPING` row (`health.parse_stream_ping`): timeouts per
    connection by distinct minute, minutes in which 10 or more
    connections timed out together counted apart as the whole path (a
    roam is every connection once, #221) and charged to nobody, a
    connection named `STARVED NOW` at 15 or more of the last 60 minutes,
    and the worst of the rest kept so an ended starvation stays legible.
    First reading: `kalshi-ticker in 508 distinct minute(s) of its own
    11-21 13:38Z..11-22 02:22Z, 43 of the last 60 min; kalshi-books-5 in
    47 ..., 29 of the last 60 min` -- the second name is NEW: one books
    shard has been dying about every other minute since ~01Z and no row
    said so. The starved clause now ends by pointing at the row. 6 tests,
    9 mutants red, each asserted to land. Rule: **a share-of-own-median
    bar has a lifetime of half its window; when the event it watches can
    outlast that, the detector needs a reading that does not pass
    through the baseline -- and "count X by hand" at the end of a clause
    is that reading, unbuilt.**

229. **2026-11-21 21:30Z -- the starved-channel clause shipped reading a
    counter whose level is one market's snapshots** (class: a share-of-
    median detector on a quantity with two modes of its own). #228's
    replay named `poly_events` for 14 rounds on 11-19 and the entry said
    "not chased" -- an hour after shipping. Chased: the counter sits at
    ~66k or ~18k a round and switches with no connection event (11-20
    07:56Z, last reconnect 06:20Z). On the Sat backup slot (held 1.2 s,
    no live hold), 20 min each side of that switch: 88,296 rows ->
    261,998 over the same 100 tokens, and ONE market's two tokens went
    152 -> 91,022 rows each, 98% `snap` -- the venue re-sends that book
    whole while it trades; the top 5 tokens are 84-96% of all rows. So
    the 11-19 span was that market's quiet mode, and today's poly dip
    (242 -> 65/s, written into #228 as part of the starvation) is NOT
    evidence about the path. Fix: `STREAMFLOW_STARVED_SKIP =
    ("poly_events",)`; replay now 26 of 27 windows clean and today. 1
    test, 1 mutant red. Rule: **before a share-of-its-own-median
    detector reads a counter, look at what the counter is a sum OF -- a
    count of rows that one member can multiply by a thousand has no
    typical level to be a share of. And a replay hit left "not chased"
    is the replay telling you the detector is not finished.** Found on
    the way and NOT fixed: `streamd.poly_books` runs its hourly
    token-set refresh only inside the 10 s receive TIMEOUT branch, which
    a connection carrying 60-240 events/s never enters -- 0 `token set
    A -> B` lines in 14 d of journal, and the only two refresh attempts
    logged (11-20 01:59Z, 16:26Z) are from link outages. The top-50
    universe is in practice chosen at boot. Left as a decision: making
    it reachable means a reconnect (GAP + reseed) whenever the top 50
    moves, and QA's poly replay is sized on a fixed 100-token universe.

228. **2026-11-21 20:45Z -- the ticker channel ran at ~10% for 3.5 h and
    the flow row read `no round under 50% of its neighbours`** (class: a
    detector on a SUM, blind to one term falling while another rises).
    Found by accident, reading the WiFi sampler for item (g2). From
    ~17:05Z `kalshi_books_events` went 4.9k -> 10-14k/s (a Saturday
    slate) on the WiFi path the box has been on since 11-20; the single
    `kalshi-ticker` connection began dying of `keepalive ping timeout`
    about once a minute (16/92/119/76/72 timeouts in 16Z..20Z, in
    8/57/59/58/36 distinct minutes; a roam episode is 26 in ONE minute,
    at most 5 minutes an hour in the 72 h before) and `kalshi_ticker`
    fell from 2,500-3,400/s to 100-300/s; `poly_events` 242 -> 65/s.
    The sampler's gateway ping (1 s timeout) went from 2-8 all-lost
    samples per half hour to ~200, and by hand the gateway round trip
    is 0.5-2.1 s average. Which side: the stream's 24 sockets held 0-75
    bytes of receive queue in three samples, `loop_lag` 0.2-0.8 s with
    0-2 late wakes, the daemon at 20-80% of one core -- the loop is not
    the bottleneck, the path is. NOT explained: the radio reads healthy
    (signal 60-63 all day, rx rate 288 Mbit/s, channel busy 2 of 50,
    interface 0.7-1.3 MB/s in), so the delay is past our card. STREAMFLOW
    sums six counters and books tripling carried the total UP. Fix:
    `CHANNEL STARVED` on the row -- a channel under 25% of its own window
    median in 8 or more rounds whose total held (>= 50% of the window
    median), with the span, the worst round and whether the newest round
    is still under. Replayed over 14 d at 12 h checkpoints BEFORE
    shipping: the first cut (no round floor) named a channel in 12 of 27
    windows for 1-5 scattered rounds; with the floor 25 are clean, one is
    today, one is `poly_events` for 14 rounds on 11-19 15:38-20:14Z (not
    chased). 4 tests, 8 mutants red, each asserted to land. Stated
    limits: the bar is the window's own median, so a starvation longer
    than ~12 h lowers it; a thin channel (median under 5,000 a round:
    lifecycle, poly trades) is never named. Not ours to fix: the wired
    link, or the WiFi profile, is the USER's. Rule: **a floor on a total
    is a floor on its largest term. When the parts can move in opposite
    directions -- and a shared bottleneck makes them do exactly that --
    read each part against its own history.**

227. **2026-11-21 20:20Z -- on a disk hours from full, the raw-frame copy
    was written to the last byte beside the record it duplicates** (class:
    a secondary writer with no priority against the primary on a shared
    resource). `collector/rawframes.py` says in its own module doc that
    "the parsed rows are still the primary record", and its queue drops
    frames rather than back-pressure the socket for that reason -- but
    that priority was written for MEMORY and the event loop only. On the
    DISK the two were equals: at 16 GB free (20:15Z), raw frames were
    14.4 GB/day of a 28 GB/day net burn, so on the last gigabytes the
    copy takes every second byte the archive's flush needs and both
    fail together; five passes of the disk item (11-17..11-21) hardened
    what each writer does AT ENOSPC (#218, #219, #222, #223) and none
    asked which writer should reach it first. Fix:
    `rawframes.DISK_YIELD_BYTES` (6 GB, above journald's 4 GB
    `SystemKeepFree`): the writer thread samples `statvfs` before each
    5 s flush, and under the floor it closes its files, discards what it
    is handed, counts it (`raw_yielded` on the stats line) and prints one
    `raw frames: YIELDING the disk to the archive` line per transition;
    it resumes 1 GB above the floor. Stated cost: a parser defect inside
    a yielded span cannot be repaired from the wire. Stated limit: it
    buys the archive hours, not days (~0.55 GB/h of our own burn left,
    plus the sibling's), and frees nothing -- the disk is still the
    USER's item. 9 tests, 8 mutants red, each asserted to land; conftest
    gives every other test a roomy disk, because every test root is a
    tmp_path on the filling disk itself. Rule: **when two writers share a
    resource and one is declared a copy of the other, the declaration has
    to exist as a threshold on EVERY resource they share -- a priority
    implemented for the queue and not for the disk is a priority only
    while the disk is not the constraint. Ask "who should fail first"
    before the day both do.**

226. **2026-11-21 15:05Z -- 221 ten-second losses of the whole path in
    22 h moved no counter the stream daemon keeps** (class: an instrument
    that learns of an absence only from the events an absence prevents --
    #98's shape on the receive side). From 16:34Z 11-20 the box's own
    WiFi background scan, started 300 s after the last one completed,
    took the radio off `..f5:98`'s channel for ~10 s: gateway ping 5 of 5
    lost on 9 scans of 9 (14:20-15:02Z, NetworkManager `LastScan` age
    300-307 s at each), every trade more than 5 s late in a watched 15
    min inside three such stalls, 1.29% of trades late over 1,283 min on
    that radio and 0 of 8.1M over 804 min on `..f5:9c`. Ten seconds is
    under the websocket keepalive (20 s + 20 s), so no socket dropped; TCP
    delivered the backlog, so no row was lost: no GAP, no reconnect,
    `loop_lag` flat, STREAMFLOW's rounds whole. The only trace was
    `recv_ts - src_ts` inside the archive -- which QA reads once a day as
    one p99, and which two passes then read as 'the link degraded' and
    'the path itself now stalls' for want of a clock time to pair with
    anything. Fix: `streamd.RxSilenceWatch` -- the receive loops bump one
    counter, `loop_watch`'s 0.25 s tick sees whether it moved, the stats
    line carries `rx_gap=<longest s>/<silences >= 2 s>` between `loop_lag`
    and the hold clauses, and a silence of 5 s or more prints `rx silence:
    no frame on any connection for N.Ns` at the instant it ends. An upper
    bound, at most two ticks over the silence; a silence still open at a
    stats line is in that line's maximum; a stalled loop reads as a
    silence too, so it is read beside `loop_lag`. 8 tests, 6 mutants red
    (each watched to land). Rule: **a daemon that receives for a living
    measures the time it received NOTHING, on every connection at once --
    drops, gaps and totals are all readings of what arrived or what broke,
    and a path that pauses under the keepalive and resumes does neither.**
    Not fixed by us: the scan itself (wired link, or the profile locked to
    `..f5:9c`: the USER's).

225. **2026-11-21 14:20Z -- an ad-hoc read of a CLOSED 36 h window went to
    the live stream archive and held it 18.5 s** (class: a rule already
    written, #158 and the backup-slot rule, not applied to a query that
    looked small). `latbss.py` asked `stream_trades` for per-minute
    lateness from 11-20 02:12Z in one statement; the 24 h read of the
    same table on the pass before had held 0.9 s, and that number was
    carried as the price. Cost: two `flush FAILED` lines naming the pid
    (14:20:23Z, 14:20:25Z), rows buffered and landed on the next flush,
    none lost -- and the script then died on a timezone compare with the
    rows unsaved, so the hold bought nothing. Redone the way the rule
    says: the part before the 03:30Z slot from `hyxstream.Sat.duckdb`
    (0 s live), the rest live in 2 h chunks that each held 0.14-0.15 s,
    pickled chunk by chunk. Rule: **a hold measured on one window prices
    that window, not the table: split a live read at the newest backup
    slot before running it, chunk what is left under one flush period,
    and write the rows to disk before the first line of analysis.**

224. **2026-11-21 08:19Z -- `pkill -f 'dipwatc[h].py'` killed the shell
    that ran it: the bracket class protects the pattern's own text, and
    the SAME command went on to write the file with a heredoc
    (`cat > .../dipwatch.py`), so the command line carried the plain name
    too** (#4/#11 a third time, by a new route). Exit 144, nothing lost;
    the sampler it was meant to stop did stop. Rule: **a `pkill -f` goes
    in a command of its own -- the bracket trick covers one occurrence of
    the name, and a compound command has as many as its other clauses
    put there.**

223. **2026-11-21 08:20Z -- the Kalshi sweep's abort fuse was sized on a
    wait that a full disk never makes: five full-disk skips are a minute,
    and the fuse reads them as 25 minutes of a held file** (class: a
    threshold whose unit is a COUNT standing for a DURATION, reused by a
    failure with a different duration per count; LATENT, 0 occurrences).
    Found reading both sweeps' flush paths against the disk's next full
    moment (27 GB free, falling 1.3 GB/h, with a 4-17 GB dip around
    10:25-10:35Z on five of the last six days: 195.2, 123.2, 51.4, 88.8,
    40.2 GB at the bottom, each back inside 5-15 min).
    `ABORT_CONSEC_LOCK_SKIPS = 5` is commented "every lock skip has
    ALREADY burned the full 300 s budget waiting, so 5 unbroken skips is
    25 minutes of solid contention", and its `except duckdb.Error` cannot
    tell a refused open from a refused COMMIT. DuckDB reports ENOSPC in
    milliseconds (rehearsed again today in a 24 MB private tmpfs, DuckDB
    1.5.2: `FatalException ... Failed to create checkpoint: IO Error:
    Could not write file ...: No space left on device`), a small-class
    series is ~12 s, so a ten-minute dip would have aborted a 12 h run
    about a minute in, printing `the DB is held, not contended` and
    filing every skip as `busy`. Nothing lost by that (watermarks move
    only in the closing burst) -- a day's sweep delayed for a dip that
    had already ended, under the wrong name. Fix (`collector/sweep.py`):
    `is_disk_full` classifies by DuckDB's text; a full-disk skip counts
    in `disk_full_skips`, never `lock_skips`, and WAITS in
    `wait_for_space` -- statvfs every 15 s until 2 GB is free, at most
    `DISK_FULL_WAIT_S = 1500` (the same 25 minutes, pinned to the lock
    fuse by a test) -- then goes on; the wait is taken out of the
    series' own wall and summed in `disk_full_wait_s` on the done line.
    It aborts, naming the disk, when space does not come back in the
    budget, or when `ABORT_CONSEC_DISK_FULL = 5` writes in a row are
    refused with statvfs reading free (btrfs metadata, or another tenant
    taking the space back). 7 tests, 5 mutants red and each checked to
    have changed the file (one red by hanging: the wait with no budget).
    Takes effect at the 11-22 06:10Z run; the run in flight today has the
    old fuse. Read alongside and left alone: the poly sweep already holds
    its batch across a failed flush and retries at the next 100 markets
    (`[poly] flush failed, batch held`); only its LAST flush is outside
    that `try`, so a disk still full at the end of the run loses the held
    batch to tomorrow's re-fetch. Rule: **a fuse counted in events is a
    claim about how long each event took; before a new failure reaches
    the same `except`, ask what one of ITS events costs in the fuse's
    real unit -- and give the fast failure its own wait rather than the
    slow one's count.**

222. **2026-11-21 02:20Z -- "0 `Errno 28` lines" was the disk item's
    reading on ten passes, and the journal it was grepped from lives on
    the disk that is filling** (class: a witness stored ON the resource
    whose exhaustion it reports; #207's "the alarm is the first thing the
    condition gets to kill", applied to the log instead of the ledger).
    34 GB free at 02:15Z, net burn 46 GB/day, the sibling's 7-43 GB spill
    due 05:20Z/07:00Z. `/var/log/journal` is the same btrfs, journald runs
    its defaults (`systemd-analyze cat-config systemd/journald.conf` prints
    no override; boot line `System Journal ... is 3.9G, max 4G`), and
    journald.conf(5) `SystemKeepFree` -- 15% of the filesystem capped at
    4 GB -- stops it growing a file once less than that is free. Files
    grow in 8 MB steps, so under 4 GB free the stream's `flush FAILED
    (OSError: [Errno 28] ...)` lines are dropped within one step: BEFORE
    any writer of ours fails, and for as long as the disk stays there. A
    grep that returns 0 is then what a full disk writes. The collector's
    `fs_free_b=` field (the `HOSTFS` floor and pace) rides the same
    journal, so the floor's lowest samples are the ones that go missing.
    NOT MEASURED: the disk has not been under 4 GB in the journal's
    retention. The manual's words are "journald will stop using more
    space" (journald.conf(5), systemd 260); whether it keeps writing by
    recycling its own 3.9 G of archives is not something the manual
    settles, which is why the row carries a witness instead of an
    assumption -- the first morning under 4 GB reads it. SHIPPED (health only, digest runs from
    the dev tree): an `ENOSPC` row under `HOSTFS`. Count half: lines
    carrying `Errno 28` or `No space left on device` (DuckDB's own text,
    #174) by unit in episodes (lines <= 300 s apart), the span printed as
    a span of failed attempts; `hyxlab-autoloop.service` is left out by
    name -- the only 2 matches in 30 d of journal were a pass's own
    sentence about the string (11-16 21:31Z). Witness half: holes in
    `hyxlab-stream.service`'s journal longer than two stats periods
    (600 s), the open tail to the read included, printed `JOURNAL SILENT
    ... failures inside a silence are uncounted`; plus `NOW N GB free,
    under journald's 4 GB keep-free: the journal is not recording` from
    the live `statvfs`. Replayed before shipping over the 21 d the journal
    holds (20,017 stream lines, three reboots, the 11-14 crash): widest
    spacing 318.96 s, 0 silences -- no false positive. First live reading
    02:19Z: `24h: 0 full-disk write failure lines in any unit's journal |
    witness: hyxlab-stream.service journal continuous (widest silence 318
    s against a 300 s stats line)`. `tests/test_health_enospc.py`, 8
    tests, six mutants red, each asserted to have changed the source.
    Stated limit: a silence cannot tell a dead daemon from a refusing
    journal -- the unit rows and `CUT` say the first. Rule: **before
    reading an absence out of a log, ask where the log is stored and what
    stops it being written; when the answer is the condition under watch,
    a zero needs a second witness that costs no write -- here the gap in
    a line that is owed on a cadence.**

221. **2026-11-20 20:20Z -- the uplink line timed an outage from the
    manager's verdict, and the path had been dead 45 s before it** (class:
    an instrument that learns of a loss from the component that DECIDES it
    is lost; #93's resolution rule on a third detector). On WiFi since
    02:11Z, `HOSTNET` printed five new offline episodes 16:26Z-20:16Z of
    `0.2-0.3 min` each. The system journal says what they are: the box
    roams between two 5 GHz radios of one access point (`a8:40:f8:6f:f5:98`
    ch 48, signal 66; `..f5:9c` ch 132, signal 60) -- 14 roams since
    02:11Z. All 7 roams onto `..9c` re-leased within the second. Of the 7
    onto `..98`, 5 got `dhcp4 (wlp6s0): state changed no lease`, and
    NetworkManager deauthenticated (`Reason: 3=DEAUTH_LEAVING`,
    `locally_generated=1`) exactly 45 s later -- its DHCP timeout -- and
    re-activated in 14-16 s. NM's state line moves only at that teardown,
    so the digest timed 15 s of a ~60 s hole: the stream's sockets were
    already erroring 20 s BEFORE each "start" (16:26:02Z vs 16:26:22Z),
    and all 26 connections reconnected each time (22 `kalshi/books GAP
    (reconnect)` + 22 `seq_reset` per episode; first error to last
    `connected` 35-45 s over the first four). Five whole-universe capture
    holes in four hours, against 0-1 NM transitions a day on the wire
    (11-06..11-19). Fix: the kernel's `disconnect from AP X for new auth
    to Y` lines (already in the `-k` read) are parsed; an episode starting
    within 90 s of a roam is charged from the roam (`0.2 min; no path from
    a roam 45 s earlier = 1.0 min`), the total says both (`13.0 min by
    NetworkManager's state, 16.8 min from the roams`), and the link half
    counts roams by the radio roamed ONTO (`14 wifi roam(s), 5 followed by
    an offline episode (5 of 7 onto ..f5:98, 0 of 7 onto ..f5:9c)`). 4
    tests on the journal's own lines, 3 mutants red, each asserted to
    land. Second half, 21:09Z: `STREAMFLOW` now cross-reads those spans
    (`health.net_dead_spans`) -- a DEAD-AIR episode or LOW round says
    `uplink had no path for N min of it (HOSTNET)`, and the dead ticks end
    `(3 within 15 s of a HOSTNET no-path span)`; until then the 16:56:31Z
    dead tick printed with no cause one line under the roam that made it,
    and "read HOSTNET before chasing a DEAD-AIR row" was a sentence in the
    ops rules. An unread NetworkManager journal cross-reads nothing. 4
    more tests, 4 mutants red (one survived its first test and got an
    assertion). Third reading, 21:42Z, and it amends #220's
    counting rule: the roam drops and the 08-15Z drops are different
    STRINGS. A silent path ends `keepalive ping timeout; no close frame
    received` (130 of 130 in 16-21Z); the #220 window's end `no close
    frame received or sent` (76 of 79 in 08-13Z today). Count #220 by the
    second string, exactly. NOT fixed, and not a pass's to fix: the roaming itself. The
    levers are the user's -- the cable (#216), or pinning the connection
    to the radio that always leases (`nmcli con mod ATTtvBtItw
    802-11-wireless.bssid A8:40:F8:6F:F5:9C`, which re-activates the link
    once). Rule: **a supervisor's state change is the time it GAVE UP, not
    the time the thing failed; when the supervisor has a timeout, the
    episode is at least that much longer than its log says. Time a loss
    from the lowest layer that logged the cause.**

220. **2026-11-20 14:45Z -- the stream daemon has dropped connections in a
    daily window for four weeks and no reading here could say whether its
    own event loop was running.** Found from the side: 78 `GAP (reconnect)`
    lines 08:12-12:48Z on the first WiFi day read as the path, and the
    baseline said otherwise. `ConnectionClosedError: no close frame
    received or sent` by day and UTC hour, journal 10-10..11-20: 4-17 a
    day scattered over all hours through 10-23, then 27-113 a day with
    ~95% inside 08-15Z from 10-24 on (first drop 08:36-08:58Z on 11 of 15
    days) -- the day after the coverage expansion. By connection, in/out
    of the window over 11-06..11-20: `poly-books` 34/0, `kalshi-lifecycle`
    26/2, `kalshi-trades` 18/2, the 22 book shards 12-38 each: EVERY
    connection of BOTH venues alike, so the common factor is this process
    or this box. Refuted from the journal: the path (REST `transport retry`
    lines across all our units are flat, 1-7 per hour of day over ten
    days; wired days show the window as strongly as the WiFi one); the
    daemon's own 429 retries (they run on worker threads, and the 13Z
    hour had 8 with 0 drops); the Kalshi sweep's rate pressure (429s are
    highest 06-08Z, before the window opens); slow flushes (11Z and 12Z
    held 1.4-1.6 s a flush with 12-14 drops an hour). Not refutable: a
    stalled or saturated event loop, the thread that reads every socket
    and answers every ping -- every stall instrument in this daemon
    measures the FLUSH thread. Two near-misses on the way, both mine: the
    first baseline counted every `retry in` line (flush failures and 429s
    included) and so called the window ordinary for the wrong reason, and
    the first hour table was read off `GAP (reconnect)` for one day only.
    Fix: `streamd.LoopLagWatch` -- a 0.25 s timer on the loop, its
    lateness published as `loop_lag=<worst s>/<wakes >= 1 s late>` on the
    stats line (ahead of `flush_hold=`, which the digest's pattern anchors
    at the line's end) and a `loop stall: the event loop ran N.Ns late`
    line for any wake 2 s late, with a clock time to pair against the
    drops. A lower bound, at most one tick short (#92). PRE-REGISTERED
    READING for the 11-21 window: drops preceded within ~60 s by a `loop
    stall` line, or `loop_lag` worst >= 2 s in the periods that carry
    them = the loop, and the next step is finding what blocks it;
    `loop_lag` under 1 s through a burst of drops = the loop is cleared
    and what is left is the flows themselves (the box's network stack,
    the router's state table, or a venue-side timer shared by
    coincidence), to be read with a packet-level probe. Rule: **when a
    loss hits every connection of two unrelated venues alike, the
    suspect list is this process and this box, in that order -- and a
    daemon whose receive path is one thread must publish that thread's
    lateness, or every such chase ends at "not refutable". Build a
    baseline from the exact error string, never from a retry marker that
    several unrelated paths print.**
    FIRST READING, 2026-11-21 10:14Z (08:00-10:13Z of the window, WiFi):
    15 `no close frame received or sent` -- 12 at 09:18:28-09:30:49Z on
    10 connections of both venues, 3 at 10:06-10:12Z -- none inside a
    roam span; `loop_lag` 0.15-0.24 s in the periods that carry them,
    0.54 s worst in the window, 0 wakes a second late, 0 `loop stall`.
    By the pre-registration the loop is CLEARED; the next step is the
    packet-level probe. The same morning QA failed `trade latency
    dispersion sane` for the first time (p99-p50 5.1 s): from 16Z 11-20
    1-2% of trades on both venues arrive 5-15 s late in every hour, with
    or without a roam -- a path that stalls for seconds without closing,
    which is what the probe has to catch.

214. **2026-11-19 08:15Z -- the digest printed `first ENOSPC NOW at the
    window's largest dip (105 GB)` with 103 GB free: the "dip" was the
    user's own 104 GB cleanup.** `fs_pace` measured every sample against
    its clock hour's ceiling, and the cleanup landed between the 00:10Z
    and 00:20Z samples -- so the three samples of that hour taken BEFORE
    it (34.7 GB) sat 105 GB under a ceiling taken after them. Nothing
    came back; the level went up and stayed. The pace clause had already
    called the same step a deletion (`since a +103 GB rise`) eleven words
    earlier in the same line, and the floor clause called the pre-cleanup
    level `105 GB under that hour's ceiling`. For the 24 h the samples
    stay in the window the one number #204 says to quote was an alarm
    with no content, on the day the true answer (about a day) mattered.
    Fix: `health.sample_dips` -- a sample under a ceiling taken AFTER it
    that stands above everything seen up to the sample (previous hour's
    ceiling, this hour's earlier samples) by more than the pace's own
    reset rule is measured against that earlier level. Live after the
    fix: `34 GB at 11-19 00:10Z, 2 GB under that hour's ceiling ... first
    ENOSPC in 1.1 d at the window's largest dip (21 GB)`. 1 test with a
    vacuity guard (rule out of reach -> the cleanup is a 100 GB+ dip) and
    the mirror arm (an 80 GB dip AFTER the cleanup is still a dip); 1
    mutant red, asserted to land. Rule: **a quantity defined as "below a
    reference" needs the reference to PRECEDE the sample or the level to
    return; a maximum over a window is not a reference for the samples
    taken before it. And two clauses of one line that classify the same
    step must share the classifier** -- same family as #160 (a deletion
    netted into a rate).

213. **2026-11-18 20:15Z -- #212's cause: the stable venv has no pandas,
    and every replay ran from the venv that does** (class: a replay that
    shares the code and not the interpreter's site-packages; a fact
    observed and filed as an exclusion). DuckDB's Python binding consults
    pandas for every value it converts from Python, and a FAILED import is
    not cached: two `import pandas` attempts per bound value, each a walk
    of `sys.path` (no syscalls -- the path finders cache their directory
    listings -- so it reads as pure user CPU on the calling thread).
    `Store._stage_rows` binds a list per column: 250,000 rows x 8 columns
    = 4M failed imports. Measured in the stable venv with a bare
    in-memory DuckDB: 50.04 s; with pandas importable (dev venv) 0.46 s;
    with `sys.modules["pandas"] = None` 5.60 s. The stable venv is built
    from `scripts/requirements-stable.txt` (duckdb, requests, websockets,
    cryptography), the dev venv from `requirements.txt`, which has pandas
    for the phase-0 research code -- so `Store.insert_trades` cost 1 s in
    every probe of #212 and 45-80 s in both sweeps, per 250k-row flush, on
    the 5-min collector's archive. How it was found: the real
    `collector.sweep.sweep_series` for KXWTI15M against a reflink copy of
    the Wed slot, tape fetched from the API, ran its 252,991-trade
    mid-series flush in 1.63 s from the dev tree (`stage 0.9, dedup 0.8`)
    -- and in 210.8 s under cProfile (`stage 210.2 ... cpu 210.5s main
    thread`; ~50 s without the profiler) the moment the same script ran on
    the stable tree's interpreter in a 4G transient unit:
    `importlib._bootstrap._find_and_load` 4,047,876 calls = 252,991 x 16.
    The 14:15Z pass had LOOKED at this -- "optional modules DuckDB's
    binding might consult (the sweep maps `_duckdb`, `charset_normalizer`
    and one mypyc library, no numpy or pandas)" -- and filed the absence
    as a refutation: nothing optional is loaded, so nothing optional can
    cost. The absence was the cost. The timezone-file hypothesis is
    REFUTED by the second sampler capture (16:34Z, 16:35Z, 16:50Z bursts):
    the reads are ~2,000-2,500 of ~256 KB (DuckDB blocks) in the first and
    last second, zero read syscalls through the 21-51 s between; 3,661 B
    per row against a 3,592 B file was a coincidence of two totals. Also
    refuted on the way: a tracked-object count effect on the Python half
    (0.09 s at 0, 3M, 10M and 30M live objects, gc on or off), an index on
    `trades` (none; `trades_swept`'s PK upsert of 96 new keys 0.25 s), a
    large read at open (26 MB on the copy). CHECKED AFTER THE FIX, and my first guess was wrong: `executemany` is
    NOT this tax -- 20,000 rows x 4 through it on the fixed stable venv
    cost 3.71 s, 186 us/row with pandas loaded, so the repo's older
    "80-240 us/row" figures stand as DuckDB's per-statement cost and the
    set-based stage remains the right shape. FIX: `numpy==2.4.4` + `pandas==3.0.2` pinned in
    `scripts/requirements-stable.txt` (nothing of ours imports them);
    promote's smoke import names pandas; `collector.stmtcost.bind_tax_warning` prints a
    WARNING once per process, at a writer's first burst, when pandas is
    not importable (in `collector/`, so no daemon's closure moved); `tests/test_bind_tax.py` proves the mechanism from a
    subprocess with pandas hidden (>= 1 import per value) and shown (< 50)
    -- when a DuckDB upgrade caches the miss that test goes red and the
    pin can go. Cost of the fix: +38 MB anon and ~0.2 s wall per process
    that binds a value, running daemons included (the import is retried,
    so they load pandas at their next bind without a restart). First production reading, same evening:
    the 5-min collector's `write_s` 3.5-3.8 -> 1.0-1.2 from the 20:35Z
    cycle, breadth's hold 1.3 -> 0.5 s -- the tax was on every writer,
    not only the two that printed a long-burst line. **Rule: a
    replay reproduces production only if it runs production's
    interpreter -- `hyxrestration-stable/.venv/bin/python`, not the dev
    venv -- and when a production-only cost survives every variation of
    the INPUT, diff the two environments' `pip list` before the next
    hypothesis. "X is not loaded" is a finding about cost only after
    asking what the code does when X is missing.**

212. **2026-11-18 14:15Z -- a decision rule was written for a per-call
    number from a measurement at 1/60th of the call's real input, and the
    first reading fit neither branch.** #209 split the poly flush by
    `Store` call and predicted `trades` near 180 x 6-7 s = 18-21 min (the
    dedup at its slot cost) or "well above" (the read slower in the sweep
    hours). The 11-18 done line: `trades 52.2` of `flush_min 69.2`, and
    six `long flush` lines 04:25-04:58Z at `trades` 64.2-79.7 s for
    224,438-300,000 trades staged -- 0.244-0.247 ms per staged row on the
    first four. The 6-7 s was measured on a 5,000-row batch; the run stages
    5.17M rows, 300,000 in each of its first flushes. NOT the cause, each
    measured the same day on a reflink copy of the Wed slot in a 6G unit
    (copy removed after): the batch size itself (the real
    `Store.insert_trades`, 300,000 staged / 6,000 new: 9.2 s cold, 7.7 s
    warm = stage 1.1 + anti-join insert 6.3-7.8); the batch's content (the
    real `collector.poly_sweep` run for its first 200 markets against the
    copy, tails fetched from the API: `trades 10.2` and `9.7` for 300,000
    and 297,268 staged); memory squeeze (1.7 GB of ballast, anon 5.8 of
    6 GB: 7.7-9.4 s); the garbage collector (3.7M tracked objects held:
    7.1-8.5 s, same with `gc.disable()`); the live file (one read-only
    dedup read of the same batch on `data/hyxlab.duckdb`, 14:40Z: 8.27 s);
    the code or DuckDB build (stable and dev trees identical, 1.5.2 both).
    The Kalshi sweep shows the same shape on another code path: its
    14:10Z `KXSOL15M mid-series flush at 21 candles + 251425 trades` held
    55.1 s (0.219 ms/row; 11:04Z 254,850 -> 53.9 s, 12:03Z 256,634 ->
    54.3 s) and the same insert, 251,425 all-new rows of that series,
    replays in 1.18 s. So both sweeps pay ~0.22-0.25 ms per staged row
    that no replay pays: about 30 of the poly sweep's 52 `trades` minutes
    on the collector's file (5.17M staged rows; the other ~21 are the
    dedup at its slot cost) and an unmeasured share of the Kalshi sweep's
    long bursts (29 `long write burst` lines of 41-98 s by 14:10Z, on a
    sweep that ran 72 s over its 12.5 h budget on 11-11) -- and the cause
    is NOT ESTABLISHED. One reading points at
    the calling thread: at 15:50Z the running Kalshi sweep's main thread
    had 2,329 s of CPU (2,114 user) in a 9.66 h life whose ordinary
    fetching burns 1.8% of a core (163 ticks in 90 s, ~630 s if that rate
    held all day), and its 29 long bursts had held 1,628 s -- so the bursts
    look WORKED, not waited. That is all it says: DuckDB executes on the
    calling thread too (the replay's 8.8 s flush is 4.9 s of main-thread
    CPU), so main-thread CPU does not separate Python from DuckDB -- the
    new line's `stage` / `dedup` / `python` split does. Not conclusive
    either way (the fetch rate was sampled in one class). Also refuted after that: a fragmented heap (4.2M mixed-size
    allocations made and mostly freed before the insert: 1.35 s vs 1.21),
    the unit's environment (same variable names as a transient unit's),
    and optional modules DuckDB's binding might consult (the sweep maps
    `_duckdb`, `charset_normalizer` and one mypyc library, no numpy or
    pandas). A `/proc` sampler (per-thread CPU and I/O at 1 Hz while the
    sweep holds `writer.lock`, the hold read from `/proc/locks`) caught no
    long burst in 50 min and was left running as the bounded transient
    unit `hyxprobe-burstsample` (3 h, read-only, 200M), writing
    `~/scratch/dedup300k/bursts.out`. IT CAUGHT ONE at 16:08:17Z (`KXWTI15M
    mid-series flush at 22 candles + 251542 trades`, journal `held
    53.0s`): for 51 of 52 sampled seconds the MAIN thread alone ran at
    0.93 s user + 0.08 s sys per second, all 46 other threads asleep and
    0 MB of disk read; the workers woke for one second at the end (0.85
    CPU-s, 9 MB read) -- the real insert, at the replay's cost. So the
    burst is ~51 s of single-threaded work on the calling thread BEFORE
    the parallel statement, about 200 us per staged row, with a steady
    stream of system calls. The process read 921 MB through `read()` in
    those 52 s = 3,661 B per trade row, and `/etc/localtime` on this box
    is a 3,592 B regular file: one full read of the timezone file per
    staged row is the hypothesis that fits both the bytes and the
    per-row CPU (opening and parsing a TZif file is ~200 us). NOT
    REPRODUCED: 5,000 rows built by `kalshi.trade_row` / `poly_trade_row`
    / naive, inserted through `Store.insert_trades` under `strace -e
    openat`, open `/etc/localtime` once -- on a fresh archive and on a
    copy with the live schema (`ts TIMESTAMP`, session `TimeZone`
    `America/Chicago`); and a whole replayed burst (22 candles, 251,425
    trades, swept marks) takes 2.5 s with the bind 0.9 s of main-thread
    CPU. So the per-row reader runs only in the long-lived unit and I
    have not found what calls it. The sampler was restarted as
    `hyxprobe-burstsample2` with read bytes AND read-syscall counts per
    second (first capture kept as `bursts.1.out`): ~4,900 reads/s of
    ~3.6 KB through a burst confirms the file; the new line's `stage`
    seconds say which statement they sit in.
    SHIPPED: `collector.stmtcost.StatementCost`, a proxy on `store.conn`
    that files every statement a burst runs under `stage` (the bind into
    the temp table), `dedup` (the anti-join insert), `other`, `close`, with
    `python` the wall outside any statement, and reads CPU for the calling
    thread and the process; both long-burst lines end `[by statement:
    stage .., dedup .., close .., python ..; cpu N s main thread, N s
    process]`. In `collector/`, not `hyxlab/store.py`: no daemon's closure
    moved. Baseline from the replay: `held 8.8s ... [by statement: stage
    1.1, dedup 7.2, close 0.2, python 0.3; cpu 4.9s main thread, 15.0s
    process]`. What the first production line decides, written before it
    exists: the excess in `stage` with main-thread CPU near the wall = the
    Python-to-DuckDB bind is slow in the long-lived process (look at the
    row values and the allocator, #140); in `dedup` with process CPU near
    the replay's 15 s = the statement WAITED (I/O or a lock inside DuckDB;
    read `/proc/pressure/io` at those minutes); in `dedup` with CPU far
    above 15 s = a different plan on the live file (take `EXPLAIN ANALYZE`
    from a writable copy made that hour); in `python` = the normalisation.
    8 tests, 8 mutants red, each asserted to land (one was GREEN first:
    the frozen-clock test rendered before it moved the clocks). **Rule: a
    decision rule for a number is only as good as the input size it was
    measured at -- before writing "N seconds means X", read the largest
    batch the production journal shows and measure there; and when a
    replay cannot reproduce a production cost, stop varying the replay
    and instrument the production line.**

211. **2026-11-18 03:54Z -- the owner of the stream archive was the one
    holder of it nobody measured, and the shadow never said who refused
    it** (class: an instrument built for every caller except the
    largest; a swallowed error with an unchecked cause in its comment).
    After the 03:51Z power-off the shadow started with the stream
    (03:54:37Z) and seeded at 03:59:14Z: three attach ladders on
    `hyxstream.duckdb` exhausted at 28 s each (`exhausted_n 3`,
    `budget_frac_max 1.0`), 4 min 37 s locked out, and the journal has
    nothing between streamd's 03:54:50Z token line and the 03:59:13Z
    `flush FAILED`. Read back, the shadow's `exhausted_n` moves ONLY at
    stream restarts -- 2-3 ladders at each of seven (11-11 08:43Z,
    14:37Z, 20:52Z; 11-13 23:37Z; 11-14 04:26Z, 21:16Z; 11-18 03:54Z),
    cold boots worst (seed delayed 3 min 14 s, 2 min 40 s, 4 min 37 s) --
    and neither side could say who held the file: every READER ledgers
    its hold (#91, #96, #102) and the digest differences the shadow's
    (`SHADOWHOLD`, 0.70 s/poll, 1.1% duty), but the writer, which
    attaches 5,760 times a day, printed only the ROWS a flush wrote
    (`tests/test_hold_discipline.py`: "`streamstore` IS the owner's
    writer, so it holds no file anyone else wants" -- true of the attach
    ledger's purpose, false of the lock); and `ShadowRunner.poll_once`
    swallowed every `duckdb.Error` under the comment "daemon mid-flush;
    next poll catches up", while the ledger's exhausted row keeps no
    error text. SHIPPED, holder side (321cca2):
    `StreamStore.flush_outcome` times each flush from the moment the
    connection exists through its close (the checkpoint), in `finally`
    so a failed insert counts and a refused open does not;
    `FlushOutcome.held_s` (None when the file was never opened); the
    stats and shutdown lines carry `flush_hold=<flushes>/<total s>/<max
    s>` per period through the one renderer, reset per line so a boot's
    maximum does not stand forever; a flush holding a whole `FLUSH_SECS`
    prints `long flush: held Ns for N rows` at its clock time;
    `take_flush_holds` takes no lock (the shutdown publisher runs after
    a drain that may have been refused BY that lock). 5 tests, 8 mutants
    red, each asserted to land. FIRST READINGS (warm restart at the
    08:44Z promote): `flush_hold=19/21.3/2.5`, `18/29.9/2.0`,
    `18/35.9/2.7` at 08:49 / 08:54 / 08:59Z = 1.12 -> 1.66 -> 1.99 s per
    flush, 7 -> 10 -> 12% duty: the writer holds its own file ten times
    as long as the shadow does. AND THE FIRST CUT OF THIS ENTRY WAS
    WRONG: it named the flush as the lockout's holder "by elimination"
    (the two boot reads had returned by 03:54:40Z). The same promote
    refuted it for the warm case inside ten minutes -- the shadow lost a
    28 s ladder in 08:40-08:45Z (the stop/start: drain, `final counts`,
    boot reads) and ANOTHER in 08:45:43-08:51:17Z, a period whose
    longest flush held 2.5 s and whose open time is bounded under 1 s by
    the flush count. Four attempts at 0/4/12/28 s cannot all meet 2.5 s
    holds 16 s apart, so that refusal was not a flush. THE HOLDER, found
    by reading every attach in the daemon instead of the two the first
    cut remembered: `StreamStore.last_recv_ts`, `SELECT max(recv_ts)
    FROM book_events WHERE venue = ?`, run by EVERY at-boot books shard
    (18) and each of the three other channels before it connects, to
    bound its first `seq_reset` row. The venue filter turns `max` into a
    scan of the whole table: 43.57 s per call on the Wed backup slot
    (13.4B rows; `stream_ticker` 10.66 s), against 0.69 s for the same
    answer bounded to the table's last hour and 2.27 s for its last day
    (zone maps prune a `recv_ts >` conjunction). Eighteen of those on
    one instance is the lockout, and its end is on the journal to the
    second: last shard `connected` 03:59:11Z, shadow seeded 03:59:14Z.
    It cost more than the shadow's wait -- a shard does not connect
    until its read returns, so every restart left the books dark for
    1-4.5 min (first shard 62 s after the cold start, last 4 min 35 s;
    warm 08:44:27Z -> 08:48:04Z). The read was sized once, on 08-26, for
    MEMORY (`tests/test_memcap_discipline.py`: 0.27 s) when the table
    was ~1/50th of this; #158 named the same shape for ad-hoc readers on
    11-05 and nobody turned the rule on the owner. FIXED: `last_recv_ts`
    reads the table's unfiltered `max` (statistics), then the venue
    within `LAST_RECV_LOOKBACKS_H` (1 h, 24 h) behind it, and only then
    the unbounded scan, so the answer cannot change; streamd asks
    through `last_recv_ts_once`, one attach per channel however many
    shards ask. 4 tests (statement spy: one venue read, bounded; the
    three-tier ladder; 18 calls = 1 attach; a failed read is not
    memoised), 6 mutants red, each asserted to land. VERIFIED at the
    09:20:00Z promote restart (8e352f0): trades / lifecycle / ticker
    connected at +2-3 s, all 19 books shards between 09:20:03Z and
    09:20:05Z (was 08:44:27Z -> 08:48:04Z an hour earlier on the same
    warm host), and the shadow's `exhausted_n` stayed 5 across it --
    the first stream restart since at least 11-11 to cost it no ladder.
    First period `flush_hold=18/30.3/2.2`. SHIPPED, victim
    side:
    `shadow.PollFailures` prints the first failure of an episode with
    the holder resolved from /proc while it is alive (`poll FAILED x1
    (refused by <unit> pid N; ...)` or `NOT a lock refusal`), repeats
    every 60th poll, and prints `poll recovered after N failed poll(s)
    over Ns`. It lands at the shadow's next restart (deferred: 5 h run).
    3 tests, 7 mutants red, each asserted to land. The
    digest reads the holder side as `STREAMHOLD` (s/flush, duty over the
    lines that carry the clause, worst flush, `LONG:` with a clock time;
    `UNMEASURED` rather than a zero for pre-#211 lines): 4 tests on
    lines rendered by the daemon's own functions, 7 mutants red. WHAT
    THE 11% IS (09:26Z, offline, a reflink copy of the Wed slot in a 4G
    unit, flush-shaped write attaches): open 0.04 s, inserts ~0.95 s,
    commit 0.05 s, close 1.1-1.5 s, total 2.2 s -- and a flush of TEN
    rows costs the same 2.18 s as one of 97,000. The hold is a constant
    per attach (table metadata loaded to append, then rewritten by the
    checkpoint at close; ~25 MB of copy-on-write per flush on btrfs),
    so it follows the FILE like the shadow's constant (#202), not the
    traffic: no flush-side tuning removes it, a longer flush period
    only amortises it against a wider crash window (not taken), and
    the retention decision already on the user's list is the one lever
    that shrinks it. Rules:
    **when a discipline exempts the owner of a resource, check the
    exemption is about the resource and not about the ledger -- the
    owner is usually the largest holder, and its hold is every other
    tenant's wait.** And: **"by elimination" names a suspect, not a
    holder; when the victim can be made to say who refused it, ship
    that before writing the cause down.** And: **a query sized when its
    table was small is re-sized by nobody -- a rule written for ad-hoc
    readers (#158: bound every predicate on `recv_ts`) applies first to
    the daemon that owns the table, because its copy runs at every
    boot.**

210. **2026-11-18 01:20Z -- the divergence re-derive line said `DIFFERS`
    for a replay that reproduced every number** (class: a comparison
    widened by a field added later). `rederive_delta` exists to answer
    one question -- did the SUBJECT move under new code -- and leaves out
    the fields that move on every derivation (`RUN_STAMP_FIELDS`). On
    2026-11-16 the report gained `stream_source` (which backup slot the
    replay read); the nightly unit reads the newest covering slot and
    the slot rotates every night, so from the second night on the line
    read `DIFFERS over 44 compared field(s) -- changed 1: stream_source
    (hyxstream.Mon.duckdb -> hyxstream.Tue.duckdb)` and would have every
    night after. The status page had predicted `identical` for this run
    four passes in a row. Not silenced: a move from a slot to the LIVE
    file is a real change of what was read and stays named with its
    values. Fix: `SOURCE_FIELDS` + a `status` enum (`no_prior` /
    `identical` / `source_moved` / `differs`) that strictly refines the
    frozen `identical` boolean; the line for `source_moved` reads
    `subject identical over N field(s), read from a different source --
    changed 1: stream_source (...)`. Rule: **a field added to a compared
    structure joins the comparison by default; when adding one, say
    which of the comparison's questions it belongs to.** 2 tests, 5
    mutants red, each asserted to land. Suite 2756.

209. **2026-11-17 21:15Z -- the poly sweep's flush printed one number for
    eight statements, so a 60% rise in its hold on the collector's file had
    no owner.** #208 left it open: `held ~180 for 3,091-3,768 s` on
    11-10..11-14 became 4,097 / 5,647 / 4,835 s on 11-15/16/17 (`flush_min`
    54-76 -> 100.9 / 92.6) with the same flushes and rows, and no write-path
    code moved (`git log 11-13..11-17 -- hyxlab collector`: health, QA and
    unit files only). The only way to ask "the dedup read, the insert or
    the checkpoint?" was to replay statements on backup slots by hand,
    which answered for the read (flat) and cannot answer for the write.
    The burst is `open` -> markets upsert -> stats -> prices (unscoped
    anti-join, 0.2 s) -> trades (anti-join decoding 145M `trade_id`s,
    5.8-7.6 s) -> tail stops -> sweep log -> `close` (DuckDB's checkpoint),
    and the run printed their sum. SHIPPED: `_flush` charges each
    statement's wall to `FLUSH_STEPS` (charged when it raises too), the
    done line carries `flush_steps_min`, a flush holding `LONG_FLUSH_S`
    (60 s) or more prints `[poly] long flush: held Ns after Ns queued
    (prices .., trades .., close ..) for N prices + M trades staged`
    stamped by the journal, and QA's breach line reads `flush N min (lock
    N min) = trades .., close .., prices ..`. 5 tests + 3 clause cases, 8
    mutants red, each asserted to land. First reading: the 11-18 04:15Z
    run's done line (~10:45Z). What it decides, written before it exists:
    `trades` near 180 x 6-7 s = 18-21 min means the dedup is at its
    slot-measured cost and the excess (~20-35 min over the old band) is
    in `close` or the inserts = the WRITE side, i.e. the filesystem at 0
    unallocated or the checkpoint; `trades` well above 21 min means the
    read is slower in production than on a quiet slot = page cache or
    host I/O in the sweep hours, and the long-flush lines' clock times
    say whether it is the sibling's 07:00Z lake nightly. **Rule: a hold
    made of several statements is published as its split the first time
    its sum is published -- the sum can only say that something moved.**

208. **2026-11-17 20:15Z -- the Kalshi sweep queued on `data/writer.lock`
    for an unmeasured share of its wall, and its attach ledger called the
    run uncontended.** Found reading the 11-17 done line against the 12.5 h
    budget: 746.2 min = 12.46 h, 2 min inside, on a day with FEWER markets
    than 11-03's 709 min (68,863 vs 74,220). The excess is not the work:
    `small` ran 11,538 s for 4,314 series / 4,476 markets against ~8,700 s
    at the 11-04/11-08 rates (1.16 s/series + 0.82 s/market), +2,700 s on
    11-16 and +2,860 s on 11-17. Read per series from `sweep_log` on the
    Tue backup slot (no live hold): zero-market series -- one listing
    request, two bursts -- keep a 0.55-0.59 s median, and their tail over
    5 s grew 681 s (11-13) -> 1,544 s (11-15) -> 2,381 s (11-16), single
    series at 30-97 s clustered 09:09-10:18Z with no 429 and no `long
    write burst` line beside them. The poly sweep overlaps this one
    06:10Z -> ~10:45Z, and its own holds on the same file rose from a
    3,091-3,768 s band (11-10..11-14) to 4,097 / 5,647 / 4,835 s on
    11-15/16/17 for the same ~180 flushes; its worst hold and this
    sweep's worst zero-market series agree to the second on two days
    (94.1 s vs 97.4 s on 11-16, 76.3 vs 76.6 on 11-15). `writer_burst`
    takes the flock BEFORE `held_open`, so the ledger's clock starts
    after the queue: `34 contended ... 82.0s slept in total` on a run
    that waited tens of minutes. The poly sweep has timed this queue
    since 10-23 (`flush_lock_min`); the Kalshi side, the one with 8,700
    bursts a run, never did -- #91's rule (measure what contention cost
    the caller) applied to one of two callers of one lock.
    SHIPPED: `writer_burst` times the flock wait into a per-run ledger,
    the done line carries `lock_wait: {n, min, worst_s, long_n}`, a wait
    of `LONG_LOCK_WAIT_S` (30 s) prints `[burst] long lock wait: queued
    Ns on writer.lock; last holder <unit pid since>` (the holder record
    read before this burst overwrites it), and QA's breach line ends
    `writer-lock queue N min (worst N s)`. 6 tests + 3 clause cases, 7
    mutants red, each asserted to land. NOT ESTABLISHED: why both
    sweeps' holds stepped on 11-15/16 (this sweep's own: 2,108-2,885 s ->
    3,670 / 3,706 s). Refuted: the archive's state (the flush's dedup
    reads time the same on the Sat 11-14 and Tue 11-17 slots: scoped
    trades anti-join 8.7/7.0 s vs 8.5/6.9 s); generic write slowness (the
    collector's `write_s` median is 3.7-4.0 s on every day from 584 GB
    free to 90 GB; the KXBTC15M flushes are ~58 s per ~275k trades on
    11-13, 11-15, 11-16 and 11-17). Moving with it: both units' memory
    PSI (`psi_full_us` sweep 0.25-1.7 s -> 11.1 / 14.7 / 12.0 s, poly
    ~18 s -> 26.5-28 s, from 11-15, reclaim counts unchanged), and btrfs
    going from 56 GB unallocated (11-15 21:20Z) to 0. A direct write
    benchmark was refused by the safety hook and not worked around.
    By-product, measured on the Tue slot and NOT a predicate-level
    lever: the poly flush's `insert_trades` dedup reads `trade_id` for
    every poly trade (the `market_id BETWEEN` prunes the Kalshi row
    groups, 907M -> 145M rows, and nothing inside the hex ids): 5.8-7.6 s
    and 4.5 GB anon per flush, ~180 a run. Adding `ts BETWEEN` the
    batch's range: 5.0 s (a batch spans 90 days); a bound `IN` list of
    the 51 markets without the BETWEEN: 11.6-13.2 s, worse; materialising
    the markets' trade_ids first: 5.8-6.6 s, equal. All four return the
    same 2,498 of 5,000. The cost is decoding 145M `trade_id` strings,
    so only a layout or watermark change removes it. **Rule: a lock in FRONT of an
    instrumented attach is a second queue, and every caller of it owes
    the wait its own number -- an instrument one caller of a shared lock
    has is evidence the other caller lacks it.**

207. **2026-11-17 14:20Z -- three ledger appends ran ahead of, or inside,
    the work they record, and each raises on a full disk: the instrument
    aborts what it observes.** Found reading every non-DuckDB write of the
    collection side against the disk's scheduled first ENOSPC (11-18;
    #174 = stream store, #205 = shadow ledger, #206 = state files), then
    rehearsed on a real full filesystem (`unshare -Urm`, 4 MB tmpfs,
    vacuity guard = a new file refused with errno 28): (a)
    `collect.record_skip` is the FIRST statement of `_skip_cycle`, outside
    the `try` that guards the spool -- `OSError 28` there meant the rows in
    hand were never offered to the spool, and the `skipped:` line and the
    designed exit 75 became a traceback and exit 1; the docstring two lines
    up says "a spool failure must never mask the skip" and the skip's own
    ledger masked both. (b) `qa._record_free` appends the day's free-space
    sample INSIDE `qa_disk_headroom`, ahead of its verdict, and `main` has a
    `finally` but no `except`: the disk alarm would have died of the full
    disk before printing its line, with the eleven sections after it and
    the run record unwritten -- the 10:00Z run on the day the disk fills
    reads as a crash instead of `archive disk headroom FAIL`. (c)
    `spool.note` runs after the payload is renamed into place (a refusal
    reports a cycle that IS on disk as "spool failed, cycle LOST") and
    after a drained file is unlinked (a refusal aborts the run between the
    drain and the live cycle's write; on the tmpfs the unlink itself freed
    the block the note needed, so this arm did not fire in the rehearsal --
    read from the code, not measured). (d) a refused `spool_cycle` left its
    torn `.partial` holding blocks nothing would ever name again. LATENT:
    0 occurrences in production (the disk has not filled). Fixed: all three
    appends print a `WARNING ... unwritable` line and return; the `.partial`
    is unlinked on failure; `tests/test_collect_enospc.py` (real full
    tmpfs, one test, 0.2 s), four mutants red, each watched to land. A lost
    skip line is still seen: `qa_collect_skips` counts exit-75 runs from
    systemd against the ledger. Stated limit: tmpfs refuses only an append
    that needs a NEW page, so the rehearsal starts from absent ledgers;
    btrfs is copy-on-write and expected to refuse every append -- not
    measured. Rule: **an append that records an event goes AFTER the event
    and cannot raise into it -- `lockid.note_holder` said so in its
    docstring ("a witness, not a participant") and three neighbours written
    later did not inherit it. And a check that reports a resource running
    out must be read for every write IT makes to that resource before its
    verdict line: the alarm is the first thing the condition gets to
    kill.** (#174's "a full filesystem fails whichever write comes first",
    applied to the instruments instead of the stores.)

206. **2026-11-17 08:20Z -- QA's own record (`reports/qa/sections.json`)
    and the divergence report were written with `Path.write_text`, which
    TRUNCATES first; with the disk 1.7-2.5 d from its first ENOSPC, a write
    that fails after the truncate leaves an empty or torn file, and
    `qa._load_state` reads that as `{}` inside an `except OSError: pass`.**
    Every section clock (`first_seen`/`last_ok`, what bounds a standing
    skip) and the prior-run record the digest's `QA` line prints would go
    in silence on the first full-disk morning; #174 rehearsed the stream
    store and #205 the shadow ledger, and neither named the small files.
    Rehearsed on a real full filesystem (`unshare -Urm`, 4 MB tmpfs): (a) a
    rewrite that fits the block its own truncate freed SUCCEEDS -- 3,700 ->
    3,800 B `ok` at `f_bavail` 0 -- so the first probe read clean and proved
    nothing; (b) one block more fails part-way: 3,700 -> 4,200 B raises
    ENOSPC with 4,096 torn bytes on disk; (c) btrfs is copy-on-write and
    does not hand the truncated extent back before the write asks, so in
    production every rewrite is expected to be case (b) -- NOT measured,
    there is no unprivileged way to fill a btrfs here. SHIPPED:
    `hyxlab.atomicio.write_text_atomic` (sibling temporary, `fsync`,
    `os.replace`; raises with the old file untouched and the temporary
    removed) under `qa._save_state` and `simulator.divergence`'s report;
    QA prints `WARNING qa record unwritable, ... left as it was` once per
    run instead of passing. `tests/test_state_enospc.py`, 4 mutants red.
    **The first two of those mutants were red for the wrong reason:** the
    record sat ~150 B short of the block boundary, the reverted
    truncate-then-write therefore SUCCEEDED on the full tmpfs, and the test
    failed `assert 40 == 34` -- the record had grown, not died. A red
    mutant was read as a caught mutant until the number in the assertion
    was; padded to 4,090 B the same mutants fail `assert 5 == 34`. Left as
    is, named: `hyxlab.lockid.note_holder` has the same truncate-first
    write (a witness file; `read_holder` degrades to `holder unrecorded`),
    and it is in both daemons' import closures -- it rides the next promote
    that restarts them anyway, not a restart of its own (#197). Rule: **a
    state file that a reader degrades on is replaced by rename, never
    rewritten in place -- "unreadable means empty" plus "truncate then
    write" is a full disk erasing history politely. And a mutant is caught
    only when it fails the assertion it was written for, at the value the
    defect produces: read the number, not the colour.**

205. **2026-11-17 03:10Z -- `ShadowLedger.persist` was three autocommitted
    statements under a caller that retries the WHOLE batch on any raise.**
    `ShadowRunner.poll_once` advances `_n_fills_persisted` only when
    persist returns ("held for retry", the 2026-08-10 lesson) and re-sends
    the same fills when it raises. That is exactly-once only if a raise
    wrote nothing; fills, settlements and the equity point each committed
    alone, so a failure on the second or third left the fills in the
    ledger and the next poll inserted them again -- doubled
    `shadow_fills`, which the divergence report would read as a halved
    match rate. Found by reading the shadow's writes against the full
    disk the HOSTFS line schedules for ~11-18 (#174 rehearsed the stream
    store and DuckDB's commit, not this caller): a disk filling between
    two WAL writes is the case that splits the three. NOT observed: 0
    `persist declined` lines in 30 d of journal. Fixed with one
    `BEGIN`..`COMMIT`; pinned by a real DuckDB error on the last statement
    (`test_a_persist_that_fails_part_way_lands_nothing_so_the_retry_writes_once`,
    red before: fills 1 != 0). Live at the shadow's next restart (the
    promote deferred it; the young-run guard). Rule: **"hold for retry"
    is a claim about the write as well as the counter -- a retry of a
    batch is safe only if the failed attempt was atomic. Read the write a
    retry loop wraps before trusting the loop.**

204. **2026-11-16 20:15Z -- the disk-pace clause went `unresolved` two days
    from full, because its deletion rule was a share of a number that
    shrinks.** `HOSTFS` read `pace: unresolved (8 hourly ceiling(s) over
    4.8h since a +14 GB rise, under 6h)` with 130 GB free and ~58 GB/day
    of burn. The reset rule (#160/#161) calls a ceiling rise above 10% of
    the previous ceiling a deletion; it was measured at 577 GB free, where
    10% is 58 GB. At 124 GB free it is 12 GB -- inside the 7-43 GB of the
    sibling's nightly lake spill (#189), which on 11-16 sat under every
    sample from 07:30Z to 13:00Z (5.5 h, so the hourly ceilings fell with
    it) and lifted between the 12:30Z (115.4 GB) and 13:15Z (137.8 GB)
    samples: +13.6 GB ceiling to ceiling, 11%, a "deletion". Second
    finding in the same clause: `full in N d` divided the LEVEL by the
    burn, on the line whose own floor clause exists because the threshold
    was crossed by the dip and not the level (#189). The same is true of
    the last byte. Fix: the reset needs `max(10% of the ceiling,
    FS_PACE_RESET_FLOOR_B = 50 GB)`; `FsPace.dip_max_b` is the window's
    largest fall of a sample under its own hour's ceiling, and both
    `full in` horizons (net and gross) carry `first ENOSPC in N d at the
    window's largest dip (26 GB)`, `NOW` when the level no longer covers
    it. Replayed at 17 six-hourly checkpoints over 11-12..11-16: the 15
    resolved readings are unchanged to the decimal, the two `unresolved`
    ones read 60.1 and 55.4 GB/day; the dip was 22-34 GB at every one.
    First reading: `net burn 55 GB/day over 22.0h ..., full in 2.3 d,
    first ENOSPC in 1.9 d ...; gross burn 70 GB/day -> full in 1.8 d,
    first ENOSPC in 1.5 d`. Stated limit: the dip is a lower bound (a
    spill present a whole hour lowers that hour's ceiling too, and one
    hour's own burn, ~2.4 GB, reads as a dip). +2 tests, 6 mutants red,
    each landed. **Rule: a threshold expressed as a fraction of a
    quantity is a different threshold at every value of the quantity --
    before reusing one, evaluate it at the value where the instrument
    matters most, which for a horizon is the end of it.**

203. **2026-11-16 14:34Z -> 15:25Z -- a flaky test was "fixed" for a cause
    nobody had observed, and the code comment said `measured`.** A promote
    was refused by `tests/test_attach_ledger_direct.py::
    test_the_retry_ladder_holds_nothing_while_it_sleeps` reading `[True,
    True, True]` for `[True, True]`: the test patches `time.sleep`
    process-wide to probe, from a subprocess, whether `connect_retry`
    holds the file while its ladder sleeps. The ladder has one sleep site
    per failed attempt, so the first read was "another thread slept",
    and 28f41a1 shipped a thread filter with a comment naming a daemon
    thread left by an earlier test -- after 6 of 6 isolated runs had
    passed WITHOUT the fix, i.e. with nothing reproduced. The next pass
    ran the whole suite under a scratch plugin listing live threads after
    every test: none survives any test. The third call came from the
    test's own thread: `subprocess.run(..., timeout=)` ends in
    `Popen._wait(timeout)`, which polls `waitpid(WNOHANG)` with
    `time.sleep(delay)` whenever the child has closed its pipes but not
    yet exited (`subprocess.py:2078` on 3.14.5) -- so under a loaded box
    the probe re-entered itself through the patched name. The filter did
    not cover it. Fix: a re-entrancy guard (a sleep inside a probe is the
    real sleep), and a `lingering-exit` arm whose child closes its pipes
    and sleeps 0.3 s -- red with the guard removed, green with it. Rule:
    **a flake fix ships with the flake reproduced, or it is labelled a
    guess where it is written; "the only way this can happen" is a claim
    about every caller of the patched name, including the standard
    library under the probe itself. Patching a process-wide name
    (`time.sleep`) patches it for the code the patch calls.**

202. **2026-11-09 -> 2026-11-16 14:15Z -- the digest's `SHADOWHOLD` line
    printed `CLIMB` on every read for a week, and the explanation carried
    beside it ("a 9B-row table growing 100M rows/day -- the archive's
    size") could not be checked from the line and was wrong by 3-6x on
    the rate.** The line went x1.28 -> x1.49 between the 08:15Z and 14:15Z
    reads and this pass chased it as drift. Bucketed by 3 h from the
    shadow's own 300 s lines (8 days, no attach): 0.44-0.47 s/poll on
    11-09, 0.50-0.53 on 11-10/11, 0.57-0.60 on 11-12/13, 0.62-0.69 on
    11-16 -- +47% in a week. At 100M rows/day on 9B rows the archive grew
    8% in that week, so either the model was wrong or something new was.
    The file sizes answer it without opening anything: the seven backup
    slots are the live file's `st_size` at each 03:30Z, 273.2 -> 287.3 ->
    300.3 -> 311.0 -> 322.7 -> 337.8 -> 352.1 GB (11-10..11-16), +13.2
    GB/day, x1.29 in six days against the hold's x1.34 (1.72 vs 1.79 ms
    per GB). The stream's stats line says the same of the rows: a median
    2.28M events per 300 s round, ~650M/day (and #169's own two counts,
    9.02B on 11-09 and 9.66B on 11-11, are 320M/day). So the mechanism
    is the one #169 measured and the rate written next to it was a
    pre-expansion figure nobody re-read; the jump inside the day is the
    baseline span sliding onto 11-09's low hours plus a ~10% swing by the
    hour. Fix (`collector.health`): the line prices the archive file at
    the midpoint of each compared span (`read_archive_sizes`: `stat` of
    the live file and of each slot at its mtime; linear between slots,
    at most 24 h past them, else `archive size over the same spans
    unread`) and says `tracks the archive: file 267 -> 355 GB x1.33, hold
    per GB x1.12`, or `BEYOND THE ARCHIVE` when a CLIMB's hold per GB is
    itself up x1.25. Replayed at five instants three hours apart before
    the threshold was set: x0.93, x0.94, x0.96, x1.09, x1.12 (a first cut
    at x1.15 sat one hour-of-day swing from firing). +8 tests, 9 mutants
    red, each asserted landed, under `PYTHONDONTWRITEBYTECODE=1`. What it
    costs, restated with the right rate: +30 ms/poll/day at a 60 s poll
    is 1.1% duty today and ~1 s/poll by 11-27; the levers are unchanged
    (a `book_events` retention caps both the file and the hold -- the
    user's decision; a small tail table for the shadow to poll -- not
    built). Rule: **a standing alarm with a known cause carries the
    cause's own measurement on the same line, or every read of it is a
    fresh chase; and a growth RATE quoted in a rule is a reading with a
    date -- when the thing it prices moved 20x (#134, #142), re-read the
    rate, not just the level.**

201. **2026-11-15 21:12Z -- a mutant that had been restored failed the
    full suite anyway: the suite imported the MUTANT's bytecode.** A
    four-mutant check of `collector/health.py` (edit, run one test file,
    `cp` the original back) ended on `all(` -> `any(`, the same byte count
    as the original, and the restore landed in the same second as the
    mutant's write. CPython validates a `.pyc` by the source's mtime IN
    WHOLE SECONDS and its size, so the restored file matched the mutant's
    cached bytecode and the suite started one second later ran the mutant:
    `1 failed, 2697 passed`, the traceback printing the ORIGINAL source
    line above an error only the mutant can raise. The first pass's
    five-mutant run had the same exposure and was green only because its
    last mutant changed the file's length. Seven minutes of suite, and a
    red that could as easily have been a green hiding a real defect the
    other way round (a restored file shadowed by a mutant that passes).
    Rule: **a mutation harness restores bytecode, not just source -- run
    mutants with `PYTHONDONTWRITEBYTECODE=1` (or delete
    `__pycache__/<module>.*.pyc` after the last restore) before anything
    else imports the module. When a traceback's source line cannot raise
    the error under it, the process is not running the file on disk.**
    (#101's "watch the perturbation LAND", for the restore.)

200. **2026-11-15 -- the fix for an import-time clock stamp moved the
    staleness into test ORDER, and the full suite was green on it.**
    [class: test-validity; wrong-instrument] #199's two leftovers, both
    paid this pass. (b) first: `tests/test_hyxlab_qa.py`,
    `tests/test_qa_holds.py` and `tests/test_sweep_untraded_skip.py` read
    the wall clock at IMPORT (`NOW = datetime.now(UTC)`), and pytest
    imports every module at collection, so the stamp is as old as the
    suite's progress. Reproduced by aging the stamp 943 s: QA's own
    300 s / 20 min freshness budgets fail on fixtures built "now". Fixed
    with a per-test autouse stamp, and
    `tests/test_clock_stamp_discipline.py` discovers every tracked test
    module and forbids a wall-clock read outside a function body -- it
    found the third site, which a grep for the name `NOW` had missed
    (`T0`). THE SLIP: the first cut (f5bb06f) gave `test_qa_holds.py` a
    fixture-stamped `NOW` while `test_qa_stream_snapshot.py` imports its
    `_stream` helper. An autouse fixture does not follow an imported
    function: the importer raised `NameError` run alone, and the full
    suite passed 2667/2667 only because `test_qa_holds` runs first and
    leaves its last stamp in the global -- the same staleness, now a
    function of test order. Found one commit later by running the
    importing file by itself. Repaired in a6408ce (the helper stamps at
    the call; a second discipline test forbids importing from a module
    with a fixture-stamped global). (a): a run KILLED mid-section never
    reaches `_stream_snapshot`'s `finally`; the unit now runs
    `python -m collector.qa --clear-snapshot` as a second `ExecStopPost`.
    Rehearsed in a transient unit on a scratch archive: main PID SIGKILLed
    -> `stop-post: cleared 2 leftover entries`; a whole-cgroup
    `systemctl kill -s KILL` killed the stop-post too (`code=killed`),
    both entries left -- that arm is covered only by the next run's
    pre-clean. Two structure tests objected on the way and were right to:
    no exit may precede the run record in `qa.main` (the flag is its own
    entry, `qa.stop_post`), and the unit's stop-posts are pinned by name
    (`STOP_POST_OK`). **Rule: a full-suite green is evidence about the
    suite in ITS order; after changing how a test module gets its state,
    run each module that imports from it alone. And a module-level value
    in a test file is evaluated at collection -- anything that must be
    "now" is stamped inside the test.**
    Second pass, same day, #199's rule made executable: "name the row
    count at which it must be re-measured" was a sentence beside
    `SEQ_SLICE_HOURS` (~25M) and the busiest slice was already 27.07M when
    counted. QA now counts each walk's busiest slice and fails past the
    measured rows (`slice walks inside their measured input`; 40M seq,
    2.0M poly, both measured on a backup slot under the unit's cap).

## Pattern analysis (Step 5)

`wrong-assumption` cluster (1, 3, and arguably 7): claims about external
system semantics went unverified until they bit. Systemic fix already
adopted: **probe-before-build** (the data_contracts.md live-validation
pass) — keep applying it to every new source/driver. Items 2+3 justified
the capability guard, which landed 2026-07-07 and immediately caught two
further latent instances of item 3's pattern.

Recurrence audit (2026-07-08): item 1 recurred as item 10 (escalated to
test-enforced), item 4 recurred as item 11 (escalated to rule). Both
recurrences were gotcha-tier lessons that relied on memory — the pattern
is clear: **gotchas do not survive sessions; anything that recurs must
jump straight to rule/test/hook.** A counter-example worth recording:
the ops-blindness lesson (item 5) DID pay off 2026-07-08 — a dead
probe's captured output was the only reason the Gamma offset-cap
regression was caught before it silently halved the poly sweep.
Enumeration-shrink tripwire: DONE 2026-07-11 (QA).

Recurrence audit (2026-07-12): readers dying on transient DuckDB lock
collisions recurred 3× in one day (QA reachability, queuescore,
divergence.replay_run) — ESCALATED to a kernel helper
(`hyxlab.store.connect_retry`); every raw read-only connect must use
it. Item 12's lesson ("a log line describing a recovery guarantee is a
claim — test it like one") held: the flush-retry fix was regression-
tested and later converted a would-be data loss into clean
backpressure during heavy replay reads.

Recurrence audit (2026-08-25, EXP-1368/1369): the 2026-07-12 escalation
above — "every raw read-only connect must use it" — **was written as a
sentence and never enforced, and it cost five instances.** Three surfaced
2026-08-25 (mistakes #34); a deliberate sweep the same day found two
more: `collector.trades_backfill.pending_markets` queries the worklist
with a bare read-only `Store` AFTER releasing the flock, so a ~7h
`poly_sweep` taking the file in that gap kills the pass at its first
statement — in the very file whose `_flush` comment, 18 lines below,
records the lesson for the WRITE open.

Two things generalise past this instance.

**(1) A rule stated as a sentence is a gotcha wearing a rule's clothes.**
The 07-08 audit above already concluded that gotchas do not survive
sessions and anything recurring must jump to rule/test/hook. The 07-12
escalation stopped at "rule" and skipped the test, and six weeks of
recurrence followed. It is now `tests/test_connect_discipline.py`: an
AST enumeration of every attach site in the four packages, each carrying
RETRY / DEGRADE / OWNER and a written reason, asserted as set EQUALITY
so neither a new site nor a stale entry can pass. The reason a grep
never sufficed is the reason the rule was hard to enforce: **most raw
connects here are legitimate**, so the enforceable artifact is an
allowlist with reasons, not a ban.

**(2) The rule as stated described the wrong half of the hazard.**
`simulator.run_sim` and `simulator.run_backtest` opened the live archive
READ-WRITE while only ever calling readers. That violates no wording of
the read-only rule, yet it is strictly worse: a read-write open takes
the exclusive lock and excludes the collector, streamd and the shadow
daemon — mistakes #20 exactly, which was logged as an *ad-hoc query*
hazard when in fact `python -m simulator.run_backtest` is a command
CLAUDE.md tells people to run. **When escalating a rule to a test, ask
what the rule's wording excludes**; the guard enforces both directions
(ro sites need a disposition, rw sites must OWN the file), and the write
half is the half that would have caught this.

Corollary to #34's corollary, earned here: **the enumeration is also the
sweep.** Writing down every site to build the allowlist is what exposed
`bookreplay.load_stream_snapshots` — a third, dead copy of the walk
carrying the EXP-1364 materialised sort, an EXP-1367 bare attach, and a
full materialisation, with zero callers since BookReplayer landed.

Recurrence audit (2026-08-25, EXP-1370): the lesson directly above —
"when escalating a rule to a test, ask what the rule's wording
excludes" — was applied the same day and found the next rung down.
`tests/test_connect_discipline.py` enumerates who ATTACHES the archive.
It says nothing about **who holds `data/writer.lock` while writing**,
and that rule was, again, a sentence: H1 of the 2026-07-11 deep review
("all writers touch the DB only in open -> write -> close bursts")
lived in `collector.sweep.writer_burst`'s docstring with an informal
roll call, "which poly_sweep, trades_backfill and signals already
follow". **A roll call in prose is not an enumeration.**
`collector.backfill` predates the rule, was never in the roll call, and
held a read-write `Store` on the live archive across every REST call of
a multi-hour run — 5 series x up to 50 pages, then a candlestick call
per settled market at 0.35 s apart — while taking the flock at no
point. `hyxlab.migrate.main` had the same shape for schema writes.

Three things generalise.

**(1) Omitting the lock is strictly worse than holding it too long, and
it is worse in a way that hides.** The 08-02 outage held the lock for
hours and dropped 421 of 3,706 capture cycles — but each drop was
COUNTED. A writer that takes no advisory lock lets the collector WIN
`acquire_writer_lock`, pass the skip-recording branch, and only then
collide on DuckDB's file lock. Same lost capture, no skip row. **An
instrument that measures contention on the advisory lock cannot see a
writer that never takes it.**

**(2) That blind spot was reproduced inside the test written to catch
it.** The first behavioural test reused `_FakeSession.observe`, which
probes the advisory lock — and it PASSED on the pre-fix source. Only
mutation-testing against the original code exposed it; `_ArchiveProbe`
now probes both locks. **Mutation-test the test against the actual
defect, not against a plausible one** — a regression test that was
never run red is a claim, not a check.

**(3) An allowlist guard can launder the very shape it enumerates.**
The first version of `tests/test_writer_lock_discipline.py` decided
BURST per FUNCTION, ORing across its writes, so one burst-wrapped write
made every unlocked write beside it read as compliant — exactly
backfill's shape. It ANDs now, per write. Both this and (2) were caught
only by mutating the source back to the defect and demanding red.
Generalising: **when a guard's unit of judgement is coarser than the
defect's unit of occurrence, the guard is decorative.**

The artifact: every archive write is enumerated with BURST / FLOCK /
CALLER; BURST and FLOCK are verified against the AST rather than
trusted; CALLER (the only locally-unverifiable one) must open nothing
and must NAME a caller that is resolved in the source and shown to hold
the lock. The mutator set is derived from `hyxlab/store.py`, not
listed, so a new writing method cannot enter invisible.

134. **2026-10-23 14:08Z -- the deferral that protects a shadow run reasons
about the run's CODE and WORTH and never about its INPUT, so the promote
that multiplied the input killed the run the deferral was protecting.**
At 12:45:42Z a promote outside the autoloop (a `systemctl` from a
Chromium-scoped session) fast-forwarded stable 081bce7 -> 24da8be: the
stream coverage expansion (sharded lifecycle-driven books: `4502 open
tickers across 76 series on 10 connection(s)`) AND `b3ed40a`, the shadow's
universe filter, in the same promote. It restarted `hyxlab-stream` and
left `hyxlab-shadow` (PID 797, up since the 10-14 boot, 1w2d) on its OLD
reader, which walks the whole of `book_events`. Measured from the
shadow's own 300s lines: events per 5 min went 71-85k (11:44-12:46Z) ->
1.0-1.7M from 12:51Z, 20x; `market metadata loaded` 46,420 -> 48,200;
two 1-fail stall episodes on `hyxstream.duckdb` held by the shadow (15.6s
at 14:02:48Z under the dying process, 16.0s at 14:08:32Z under the new
one's 1,345,101-event seed). At 14:08:00Z the kernel killed it:
`constraint=CONSTRAINT_MEMCG ... anon-rss:1039464kB, file-rss:51820kB`
-- anon, not cache. 82 minutes after the producer restarted. The restart
(`Restart=always`, counter 1) came up on the NEW code: 4.7k events/poll,
~117 snapshots/poll, `retained_n == n`, anon 113-129 MB in its first
10 min. The filter that would have kept the old run alive was in the
promote that killed it, unexecuted. Root cause: `young_run_guard`
(bounds 14/14b, #59) answers "did the code move" and "what does the run
still owe" -- both about the CONSUMER -- and the promote log gave the
operator nothing about the PRODUCER's output changing underneath it;
the deferral's own premise ("deferral costs nothing on a promote that
does not move shadow's code") is false whenever the promote moves what
shadow READS. Fix: `restart_decision.sh deferred_consumer_hazard` --
when the deferred unit is the shadow and `hyxlab-stream` is really
restarting (in the kept list, not itself deferred), promote.sh prints a
HAZARD naming the mechanism and the measured cost, right under the
DEFERRED line (5 scratch-bash tests, the stream check red-verified by
mutant); the decision stays the operator's, because a streamd bug fix
with identical output is the common case and killing an 8-panel-day run
for it is the cost the guard exists to avoid. And the holder now
measures itself: `simulator.shadow.stats_line` is the ONE renderer for
the 300s and `done:` lines (#95) and carries `rss_anon_mb` from
`/proc/self/status` `RssAnon` -- the cgroup cannot separate anon from
the page cache the seed and polls pull in (ops rule on `MemoryPeak`), so
the next climb is legible in the journal at 5-min resolution and the
next kill has a slope in front of it (2 tests; the dropped-reading
mutant red). Rule: **a guard that defers a consumer must say what the
same promote does to the consumer's PRODUCER, and a daemon under a cap
publishes its own anon RSS -- the kernel's one line at death is not a
trend.** Classification: rule (ops.md). Suite 2186 -> 2193.

135. **2026-10-23 06:10Z -- an instrument whose PRIOR is "the largest run
in a window" reads the previous ABORT as the prior when the window is one
day wide and yesterday died.** The kalshi sweep's ETA prices each
remaining series at its wall in the previous run (`collector.sweep.
_prior_run`: the largest run of `sweep_log` rows inside
`ETA_PRIOR_LOOKBACK_H = 30`), and the listings line compares today's
enumeration against that run's series set. The 10-22 run aborted at
07:14Z with 715 of 4,031 series swept (Kalshi's Thursday closure, #123's
designed exit 75), and the 10-21 complete run ended 17:47Z -- 36.4h before
the 10-23 06:10Z start, outside the window. So the 10-23 prior was the
715-series stub: the first line read `4043 targets vs 715 swept last run
| +3328 new (KXBRAINLIVE, ... +3316)` -- 3,328 "new listings" that were
all a day old -- and the ETA tag `3328 unpriced` priced them at the
median wall of the alphabetically FIRST 715 series, the cheap ones, then
scaled by a pace learned on the same cheap ones: `~113 min left` at
100/4043, `~44` at 700, `~80 min left` at 3100 (19:19Z) with the
dense crypto leg and ~3h really ahead, on a run that at 3100 had
72,544 markets / 326,271 candles against 10-21's 47,698 / 150,201 at the
same index -- the two-day catch-up the abort left, which QA's own
`_catch_up_abort` names correctly tomorrow. The by-class tag (#130) was
right all day (`ladders 24/67020 mkts 0.484 s/mkt`): the instrument that
reads TODAY'S run survived, the one that reads the PRIOR did not. Why
it was invisible: every prior run since the ETA landed (10-16) was
complete, so "largest in 30h" and "the previous daily run" were the same
set, and the one abort in the band (10-22) was the first since. Fix:
the window is three days (`78h`) and the pick is the LATEST run that is
at least `ETA_PRIOR_COMPLETE_FRAC = 0.8` of the largest one in it --
an abort, a hand `--series` repair and a tradepass are all far below
that, two complete days differ by ~2% -- falling back to the largest when
nothing qualifies (three aborts in a row), and the listings line now
stamps `(ended MM-DD HH:MMZ)` on the prior so a reader can see WHICH run
"last run" is (2 tests red-verified by mutant, 4 line tests extended,
the stamp in the perturbation set). Rule: **a prior chosen by size inside
a window is a prior chosen by WHATEVER SURVIVED the window; name the
population the choice is over, and when the previous instance can fail,
make the rule reach the instance before it.** First production line at
the 10-24 06:10Z run. Classification: gotcha (the ETA is advisory; the
budget check already carried the catch-up clause). Suite 2196 -> 2198.

---

Recurrence audit (2026-09-08, breadth-floor pass): the 09-06 pass closed
a real defect — a truncation guard wired to a `print` — and then wrote
down the remaining decision as a choice between three options: widen
`MAX_PAGES`, exclude the parlay family, or narrow the close window. All
three were dead, and one was dead STRUCTURALLY rather than on cost.
Measuring them took one probe. Three things generalise.

**(1) A written-down option is not a measured one, and listing three
makes the set look surveyed.** The status page framed this as a
COST/SCOPE DECISION awaiting a judgement call, which is what kept it open
for 27 hours while the tape ran at 1 row/cycle. It was never a judgement
call; it was an unmeasured one. **An open decision that has been open for
more than a pass should be re-read as a missing measurement, not as a
hard trade-off** — the tell is that no option in the list carries a
number for the thing it is supposed to fix.

**(2) The trap option: a filter on the RESULT cannot fix a limit on the
WALK.** "Exclude the KXMVE* parlay family" reads like the targeted fix —
it names the exact culprit — but truncation happens during pagination,
and a client-side ticker filter removes rows from the result while
removing zero requests from the walk. It would have shipped as a fix,
changed the numbers not at all, and looked like a deeper mystery.
Generalising: **when the fault is "we ran out of budget before reaching
X", only a change to what the SERVER enumerates can be a fix.** Ask where
in the pipeline the constraint binds before asking which filter to write.

**(3) The fix was in a field nobody had looked at.** The universe was 65%
markets whose `close_time` had already PASSED and which the exchange had
not cleared. Every option on the list was about volume, family or
horizon-length; none was about whether the market was still tradeable at
all. The measurement that ended the debate — zero of 400,000 markets with
any 24h volume closes in the past — also proved the fix free, converting
an apparent scope cut into a defect fix. **Before trading scope away to
afford an enumeration, check what is in it that should never have been
there.** The useful universe had not grown at all: 8,586 markets against
8,718 measured five weeks earlier.

**Recurrence (2026-09-14, parlay-flood-above-the-floor pass).** The floor
held for five days, then a second KXMVECROSSCATEGORY flood listed legs with
FUTURE close times. At 09-13 11Z the 24h universe went from ~5-9k to the 250k
cap, and `picked` fell 1,000 -> 3. Lesson (2) above was right about WHERE
the constraint binds, but it closed off "exclude the parlay family" by testing
only the CLIENT-side form. The server-side form existed all along:
`/markets?mve_filter=exclude` gives 8,767 markets / 3.5 s, untruncated, and
cost exactly zero, since 14 days of breadth_snapshots hold 0 KXMVE rows. **When an
option is ruled out, write down which FORM of it was measured.** "Exclude
the family" was dead as a result filter, not as a request filter. A new
trap came with it: Kalshi answers 200 to an unrecognised `mve_filter` value
and ignores it, so the test pins the literal on every page (typo mutant red).
Detection this time was prompt: `breadth_cycles.truncated` + the digest's
RECENT line on the three 504s surfaced it within 15h, versus 27h silent on
09-06.

---

Recurrence audit (2026-09-08, promote-deadlock pass): the 09-07 pass
found that a drift REPAIR must not gate on the check it repairs, fixed it
for `promote.sh --units-only`, and wrote the deadlock down as tribal
knowledge for the full path — where it was still live. It is the same
defect, one mode over, and it survived because the fix was written as a
property of a MODE ("units-only excludes test_unit_drift.py") instead of a
property of the CHECK.

136. **2026-10-24 20:30Z -- a burn rate derived from one tenant's file
    sizes, times a multiplier, is a MODEL of the disk, and it read 2.24
    GB/day live the morning after the stream archive started growing at
    ~12.** `qa_disk_headroom` measured growth from the backup rotation's
    slot sizes (`_rotation_growth`: newest slot minus oldest over their
    span, a 6-day average) and multiplied by 8 for "backups share this
    filesystem". Three things wrong with it, all in the optimistic
    direction except the last: (a) a 6-day average dilutes a step --
    the 2026-10-23 12:45Z coverage expansion took `hyxstream.duckdb`
    from 0.75-0.9 GB/day (slots 10-17..10-22) to 7.4 GB in its first
    14.75h and 8.1 GB in the next 16.8h (**11.6-12.1 GB/day**), and the
    10-24 10:00Z line still read `2.24 live`; (b) the live list is
    `backup.DBS`, so `data/raw_frames` (18 GB in 31.5h, **13.7 GB/day**,
    plateauing at 14 days) and every other tenant of /home were invisible;
    (c) x8 assumes each slot is a full copy, but the slots are btrfs
    reflinks (ops: the 0.2s copy) whose real cost is the live file's churn
    since the snapshot, so the multiplier is wrong in the OTHER direction
    too -- measured 20:40Z with `btrfs filesystem du -s`: `data/backups`
    471.27 GiB apparent, **2.77 GiB exclusive**, 75.30 GiB shared with
    the live files; the x8 overstated the rotation's cost ~170x and the
    disk's burn is the live growth itself. The check FAILED that morning (55 d to full vs floor 90) for the
    right reason with the wrong number: free fell 990 -> 960 GB in the ten
    hours after it ran, ~72 GB/day on that short window, with no backup in
    between. Fix: each QA run appends `shutil.disk_usage(...).free` to
    `reports/qa/disk_free.jsonl` and, once a sample is a day old, the burn
    is the WORST rate over any sample >= 1 day old inside a 14-day window
    (a step shows from its first day; a window average hides it for two
    weeks), with the rotation model printed beside it. A sub-day sample is
    not a rate (#92). 6 tests, 2 mutants diffed red. Rule: **the resource
    you are asking about has its own counter; read it. A rate rebuilt from
    one tenant's artifacts needs a multiplier, and the multiplier is where
    the mechanism (reflink, retention, other tenants) you did not model
    hides.** The capacity question itself is user-gated: nothing in this
    repo purges stream rows, so at ~12 GB/day + the 14-day raw plateau the
    disk has roughly two months; the levers are a stream retention purge,
    dropping `hyxstream` from the 7-slot rotation (the expansion's own note
    called that backup "unbounded at that rate"), or an off-box backup.

137. **2026-10-24 20:30Z -- a reconstruction check that compared a sum of
    two-decimal fixed-point quantities, stored as DOUBLE, against `-1e-9`
    failed on round-off the first day the sums got long.** `reconstructed
    book levels non-negative` summed one snapshot row plus every later
    delta per (market, side, price) and flagged `qty < -1e-9`. Kalshi's
    `count_fp`/`delta_fp` are 2-dp decimals; thousands of them in a DOUBLE
    sum leave +/-1e-9 of error. Before the expansion the hourly re-seed
    bounded a level's post-snapshot deltas to ~1h; after it (set changes no
    longer reconnect, snapshots only at subscribe) levels carry 1,108-6,791
    deltas over 10 min to 3h+, and the 10-24 10:00Z QA printed `5 negative
    levels`. Read directly (one 33s held read-only attach as a transient
    unit): 7 levels, qty -1.0e-9 .. -3.3e-9, four KXBTC15M 0.001 levels and
    three sports 0.01 levels, each with exactly one snapshot row and no gap
    -- arithmetic, not an overdraw; the smallest real overdraw is -0.01.
    Fix: `round(qty, 2) < 0`, the venue's own precision. Red-verified on a
    -1e-9 net (passes) and a -0.01 net (trips). Rule: **a tolerance on a
    floating-point SUM scales with the number of terms; pick it from the
    quantity's own precision, never from "small".** Secondary: the check
    reports a count and nothing else, so the read cost a query against the
    daemon's file the QA line could have carried.

138. **2026-10-25 14:30Z -- a wall published as one SEGMENT total was
    re-budgeted three times without ever being divided by the COUNT of the
    operation that produced it, so a per-flush constant cost read as
    per-row growth.** The poly sweep's done line has carried `flush_min`
    since 10-19 and the attach ledger `held N for Xs` since 10-17; the 8.0h
    budget was re-measured 10-21 from three skip-era lines and the 10-22
    breach (#132) was attributed to `closed_fetched` growth with "the
    constant stands". Skip-era runs: 7.00, 7.72, 8.17, 8.39, 8.08 and today
    9.55h -- four of six over the budget, flush 115.8 -> 157.6 -> 133.9 ->
    166.8 min while the fetch segments stayed within 10%. Measured today on
    the 10-24 backup (read-only, 4 threads): `insert_new`'s trades dedup is
    a full read of `trades.market_id` (703M rows; poly ids are random hex,
    the BETWEEN scope prunes nothing) at 6.8-7.8s whether the batch is 25,
    100 or 200 markets -- a cost per FLUSH -- and the `executemany` staging
    in front of it runs 80-240 us/row INSIDE the hold (1.65s for 18k rows,
    17.1s for 70k). 775 flushes x (scan + staging) = `held 775 for
    8544.8s`, worst 670.8s, and the collector's cost: `wait_s` 62-101s on
    five cycles and one skipped at 10:08Z (`writer lock held ... by
    hyxlab-poly-sweep.service since 09:59:45`). Every number needed was on
    the done line (`flush_min`, 775 attaches, 8544.8s) -- nobody divided.
    Fix: `Store._stage_rows` binds one list per column through `unnest`
    with a cast to the staging column's type (0.29s for the 70k rows,
    `EXCEPT ALL` both ways = 0 against executemany, NULL and mixed int/float
    columns included; ragged rows raise) and `FLUSH_MARKETS` 25 -> 100
    (~4x fewer scans; 200 was no faster per scan and doubles what a failed
    flush carries). Rule: **a segment wall is count x unit cost; before
    re-measuring the budget it breaks, divide it by the count the same line
    publishes and ask which factor grew.** The budget constant stays at
    8.0h (reports.md: never tune the threshold to reach a verdict); the
    next done line is the measurement. Classification: gotcha. Suite
    2213 -> 2214.

139. **2026-10-25 20:45Z -- a model multiplied every live byte by the
    SLOT COUNT of a rotation whose own copy mechanism the repo had already
    measured as a reflink.** `qa_disk_headroom`'s rotation model was
    `live x8 (backups share this filesystem)`: seven slots plus the live
    file, each a full copy. The #89/#90 notes record that `collector.backup`
    copies through `os.copy_file_range` and that /home is btrfs -- measured
    at 0.2s for 26 GB precisely BECAUSE it reflinks -- and the ops rule
    written from them says "name the mechanism that makes it cheap, then
    ask which planned change removes it". Nobody asked the mirror question:
    what the same mechanism makes the COST. Measured today,
    `btrfs filesystem du -s --raw data/backups`: 14 slots, 534.5 GB
    nominal, **3.03 GB exclusive (0.57%)**; per slot 30-65 MiB for the
    stream, 0.3-0.4 GiB for hyxlab. The live `hyxstream.duckdb` itself is
    6.4 GiB exclusive of 68 -- its slots hold the rest. So the rotation's
    whole marginal cost is ~0.5 GB/day against the 31.9 GB/day the model
    charged it, and the one term the model's own comment named as a blind
    spot -- `data/raw_frames`, 14-day retention -- is 13-17 GB/day with 3
    of 14 days held, the LARGEST term by 3x. The check printed `25 d to
    full` on 10-25 and `55 d` on 10-24; the decomposed model reads `39 d`
    (`4.56 live + 0.51 backups + 17.58 raw_frames = 22.65 GB/day`), and
    the filesystem's own 10h delta, 922 -> 891 GB, is ~70 GB/day of which
    ~21 GB is a sibling tenant's stale DuckDB spill
    (`hylshi/.claude/worktrees/*/scratchpad/V2-403/spill/`, 10:42Z,
    untouched -- not ours) and ~7 GB the stream file. Wrong in BOTH
    directions at once -- x8 pessimistic on the slots, blind to the wire
    -- and the two errors nearly cancelled, which is why a 25-day horizon
    on a disk with 900 GB free was read as "the model, the series speaks
    tomorrow" rather than as a defect. `stat` cannot see any of this: a
    reflinked file reports its full size, so only the filesystem can
    price a slot, and the model now asks it (`_slot_exclusive_bytes`),
    charges a full copy only when it cannot answer, and carries
    `raw_frames` as its own term with the held/retain count so the
    plateau is legible (`_raw_frames_growth`). Type: `wrong-assumption`,
    #89 family (mechanism named for the benefit, not costed). Rule:
    **a multiplier in a capacity model is a claim about a mechanism;
    when the repo has measured that mechanism for another purpose, the
    measurement binds here too -- and a horizon that reads plausible
    while its terms are unverified is the most dangerous reading a
    headroom check can give, because nobody chases plausible.** 5 tests,
    two model arms red-verified by mutant (full-copy fallback forced;
    raw term dropped). The capacity decision itself stays user-gated;
    the numbers it is made on are now measured.

140. **2026-10-26 02:20Z -- a daemon's anon RSS was read as LOAD for two
    days while it was UPTIME.** `rss_anon_mb` landed on the stream's stats
    line 2026-10-25 (#134) and every pass since read it against the book
    universe: "734M -> 1049M over the first 18h of the expanded universe",
    "anon 1003-1049M on 7k books at 655-688k/min". The Sunday peak then
    read HIGHER (1149M) on FEWER books (5.9k) at a LOWER rate (480k/min),
    and the first regression anyone ran, 136 stats lines of one 12h run,
    said anon = 401 + 0.38 x rate_k + 50.2 x hours, R2 0.90 -- hours alone
    0.89, rate alone 0.54. `/proc/<pid>/smaps` named the holder: 753 of
    987 MiB in 76 glibc malloc arena heaps (64 MiB-aligned anonymous
    regions, one per thread that mallocs: 24 DuckDB workers + 8 asyncio
    + main), pymalloc 23 MiB, DuckDB's jemalloc 14 MiB, brk heap 38. Live
    confirmation: 02:22Z -> 02:27Z, one flush round, arenas 753 -> 808
    MiB with everything else flat at 240-245. Rehearsed on the real
    `StreamStore.flush` (20 x 150k rows): default +139 MiB, all of it
    arena; `MALLOC_MMAP_THRESHOLD_=131072` +44 with the arenas at 2 MiB
    across 22 heaps -- so the retained bytes are LARGE chunks, and the
    mechanism is glibc's dynamic threshold (a freed mmapped chunk raises
    it, the next large chunk is carved from an arena and stays there);
    `MALLOC_ARENA_MAX=1` +43 by serializing every thread on one arena;
    `malloc_trim` per flush +99; DuckDB `threads=2` +160, WORSE (fewer,
    fatter heaps -- the collector-drain precedent of 2026-10-11 does not
    transfer). Flush wall unchanged in every arm. At 50 MiB/h the 4G cap
    was ~3 days out and had never been reached only because promote
    restarted the stream 12 times in 10 days. Type: `wrong-assumption`
    (#134's instrument read without a model of what moves it; see the
    "prediction thresholds need a model" note). Fix: the unit pins the
    threshold (`Environment=MALLOC_MMAP_THRESHOLD_=131072`, measured
    rationale beside it, `tests/test_stream_malloc_env.py`), and the
    stats line publishes the split, `arena_mb=<MiB>/<heaps>`
    (`hyxlab.memcap.glibc_arena_heaps`), so the next climb says which
    allocator it is before anyone fits it to a universe. Rule: **a
    memory figure that climbs across a run is explained by a regression
    on uptime before it is explained by anything the daemon does; and
    when two allocators share one RSS, publish the split -- `RssAnon` is
    a sum, and a sum fitted to the wrong term reads as growth in the
    work.**

141. **2026-10-25 10:00Z, read 2026-10-26 03:20Z -- the QA hold that #102
    scoped came back 30x larger, and two passes read past it.** `qa_stream`
    holds `hyxstream.duckdb` for its whole section (`_held_ro`, #102), and
    the section's cost is the seq walk over the window's `book_events`.
    QA's own ledger line: hold 28.0 / 29.0 / 52.0 / 30.7 / 32.4s on
    10-19..23, **174.1s on 10-24, 872.3s on 10-25** (CPU 54m55s over a
    14m36s wall, 12G peak == the unit's cap) -- the 2026-10-23 12:45Z
    coverage expansion (~20x book events) filled the 26h window over two
    days and the walk scaled with it. The victim's side: streamd's stall
    ledger opened at 10:00:08Z, 17 failed flushes, `hold_lower_s 859.8`,
    `peak_pending 1,035,757` (past `PENDING_ALARM`, a CRITICAL line), then
    the 1,077,007-row flush under the 4G cap clamped the daemon's sockets
    8,789 times (`WARNING sock_throttled +8789`, psi 177s on the stop
    line) and 7 reconnect/dead_air GAP rows followed. Nobody read any of
    it: the 14:35Z pass read QA's three FAILs ("archive disk headroom",
    "batch units", "prior QA run") and not its attach_wait line; the
    stream's WARNING line was written for exactly this and the next pass
    restarted the daemon 5 minutes later for an unrelated promote. The
    10-24 step (32 -> 174s, 5.4x) was already the signal, one day early.
    Type: `missing-verification` (#102 family; a bounded hold is bounded
    only while its input is). Fix (SHIPPED + promoted 03:22Z, `2e87fec`):
    `qa_stream` reads a REFLINK SNAPSHOT of the stream file through
    `collector.backup.backup_one`'s locked leg (`qa._stream_snapshot`):
    measured on the 68 GB live file, hold 0.29-0.37s, 0 exclusive bytes,
    the copy attaches read-only in 0.39s; `_held_ro(snapshot)` charges
    the walk to a file nobody else holds under its own name on the
    attach_wait line, the live hold IS the copy, and the directory is
    emptied before the copy and in `finally` (spill dir included; a
    SIGKILLed run's leftovers go at the next run). Any snapshot failure
    falls back to the live file and says so. `tests/test_qa_holds.py`
    now asserts the two-hold truth and `tests/test_qa_stream_snapshot.py`
    the live bound; mutant (section back on the live file) red.
    Rehearsed on the live archive as a 12G transient unit: the seq walk
    ran 2m16s on the copy with ZERO failed stream flushes behind it --
    and the run was then OOM-KILLED (anon-rss 12.47G, 7.8 GB spilled) in
    the NEXT check, `poly deltas replay to the next snapshot`, whose
    memory scales with the window's Polymarket deltas (the stream's
    `poly_events` ran ~280k/min on the Sunday evening, 37.9M in 12h).
    The 10-25 10:00Z run survived the same check at a 12G peak ==
    cap; tonight's window holds the full Sunday evening and will very
    likely not. SEPARATE DEFECT, OPEN (08:15Z run, first item): bound
    `_poly_replay` by slicing the window like `_seq_holes` does, or
    size the QA cap from a measured curve of anon vs deltas-in-window
    (#87's method) -- a 2x raise on a 60 GB box shared with siblings
    is a guess, not a cap. Under the snapshot a killed QA at least
    holds nothing of streamd's.
    Rule: **a hold scoped to a section is bounded by the section's
    input, so a QA line that publishes the hold needs a BAND the digest
    reads (`held hyxstream.duckdb` over the trailing week), and a victim's
    WARNING written for a specific failure is unread until a check names
    the line that must be absent.**

142. **2026-10-26 03:14Z, fixed 08:50Z -- a cap's rationale said the check
    inside it fails CLEANLY, and the check that outgrew it was killed by
    the kernel instead.** `hyxlab-qa.service`'s 12G `MemoryMax` was sized
    on 2026-09-25 from a curve of the poly-replay query at pinned DuckDB
    limits (1.8 GiB refused with `OutOfMemoryException`; 2.7-5.5 GiB ran
    at ~limit+0.7G, zero spill), and the unit comment concluded that an
    outgrown window fails as "an OutOfMemoryException -- one red QA check
    naming itself". The 03:14Z rehearsal of #141's snapshot fix (12G
    transient unit, DuckDB limit 6G from `DUCK_SHARE 0.5`) reached anon
    **12.47G with 7.8 GB spilled** in `poly deltas replay to the next
    snapshot` and was cgroup-OOM-killed at 4m17s (CPU 52m34s): the
    ASOF/aggregate pipeline ran 2x past the buffer manager's limit without
    refusing, so the only bound that held was the cgroup's -- the window
    was the Sunday evening (`poly_events` ~280k/min, 37.9M in 12h, ~2x the
    10-25 10:00Z window, which had passed in 31s at a 12G peak == cap).
    The 09-25 curve measured a 26h window of 2,428 intervals; nothing in
    it said WHICH operator refuses and which overruns, and the limit's
    "clean refusal" was read at 1.8 GiB, where the first scan is already
    over budget -- the refusal happens at the operator that first asks for
    more than the limit, and an operator that asks in pieces (hash join
    build, aggregate, spill) is granted each piece. Type:
    `wrong-assumption` (a measured fact with an unmeasured CAUSE, the
    reflink family of #90/#139: a cheap number was carried without the
    mechanism that made it cheap, so the change that removed the mechanism
    -- 20x the stream's rows, #134 -- was not recognised as the one it
    guarded against). Fix (SHIPPED + promoted): `_poly_replay` walks the
    window in `POLY_SLICE_HOURS` slices with a per-market frame carry, the
    shape of `_seq_holes`: each slice replays only the intervals that CLOSE
    in it, the carry is each market's last frame so far (the open end of
    the interval the next slice may close), deltas are read from the
    earliest such open to the slice edge, and a delta whose interval
    closes later is dropped by the ASOF's `< c.b` exactly as a gap-excused
    one is, to be replayed in its own slice; every reported number is a
    sum over disjoint intervals. `tests/test_poly_replay_asof.py` pins
    the six numbers against the range-join oracle at slice widths 1h / 3h
    / 100h over 40 random fixtures (mutant: no carry -> red), plus the
    open-ended last slice and an aware-vs-naive `now` (the old form bound
    an aware `now` as TIMESTAMPTZ, shifting the window by the box's local
    offset -- the oracle shifted with it, which is why the test had NOW
    aware for 19 days). Rehearsed on the 03:30Z backup of the stream file
    (the exact window that killed the rehearsal), 12G transient unit, 6G
    DuckDB limit, identical six numbers at every width: **0.5h slices
    anon peak 8.46G / 36.8s; 1h 8.29G / 32.0s; 3h 9.28G / 30.4s**; the
    whole-window form >12.47G, killed. The floor is the buffer pool (anon
    6.7G after the first 0.9s slice, the limit being the footprint, as
    the unit comment says correctly), the per-slice excess is the overrun
    and scales with the slice -- flat below an hour, so 1h stands. The
    cgroup's `memory.peak` reads 11.3-12G for a run that only ran
    `max(recv_ts)` (page cache), so the unit's stop line cannot show this
    at all; `RssAnon` sampled inside the run can.
    Rule: **a memory limit is a budget only for the operators that ASK
    before allocating, and which operators those are is a property of the
    query, not of the engine -- so a cap rationale that promises a clean
    refusal has to name the query it was measured on and be re-measured
    when that query's input changes by an order of magnitude; the bound
    that survives is a slice width on the work, not a cap on the process.**


143. **2026-10-26 22:00Z, caught 2026-10-27 02:20Z -- a timer's run time was
    read off `journalctl -o short-iso` output and carried as UTC.** The
    22:00Z pass named "the 22:30Z backup rotation" as the next run's
    first read; the 10-25 20:50Z entry carried the same hour. The timer
    is `OnCalendar=*-*-* 03:30:00 UTC`: what both passes read was the
    journal's LOCAL rendering, `2026-10-25T22:30:00-05:00`, with the
    offset dropped. The next pass, following the plan, read the unit's
    journal over `--since -6h`, got `-- No entries --` (correct: the run
    was 73 min ahead), saw a backup directory whose newest slot was "a
    day old", and was one line from filing a missed backup -- the
    directory listing used `--time-style=+%FT%TZ`, a literal `Z` on a
    local time, so the second instrument agreed with the first by
    construction. `list-timers` (`LAST Sun 22:30:00 CDT`, `NEXT Mon
    22:30:00 CDT`) and the digest's `last ran 22.8h ago` disagreed with
    the plan and settled it. Type: `misread` (the output half of #ops
    `--since` rule: that rule covers the INPUT zone of a bound and said
    nothing about the OUTPUT zone of a line). Cost: one planned read
    scheduled 5h early and a near-false alarm; no data lost.
    Rule: **a timestamp with no zone suffix in a tool's output is in
    the tool's zone, not yours, and on this box that is CDT. Read
    journals with `--utc`, list files with `TZ=UTC ls --full-time` (or
    a `%z` in the style, never a literal `Z`), and when a plan names a
    clock time for a unit, take it from `OnCalendar` or `list-timers`,
    which print the zone, not from a log line that does not.**

144. **2026-10-27 20:25Z, read 2026-10-28 02:20Z -- a pre-registered
    threshold on a SHARED rate budget was set from the one window in
    which the other tenants were quiet.** The 0.35s pace floor
    (`eaf07d7`) was pre-registered at ">= 90% of sweep-idle cycles at
    `kalshi_429 0`" and read 16/16 clean over 20:25-21:40Z; the night
    read, 21:40-02:15Z, is **48 of 56 = 85.7%, FAIL**. The 8 non-clean
    cycles (1-2 retries each, 10 in all) sit at 23:20Z, 00:10/00:15/
    00:30Z, 00:55/01:00/01:10Z and 02:15Z -- the Kalshi US-evening peak
    that the SAME morning's pass (02:45Z, #143's run) had already
    measured as diurnal for the disk burn, and 4 of the 8 are the cycle
    right after the stream's own hourly-rollover REST burst
    (`books_added` +204 / +245 / +208 / +263 at 00:06, 01:07, 02:07,
    23:09Z, against +0-70 in other 5-min periods); `hyxlab-breadth`
    (`*:2/5`) drew 429s of its own at 22:37, 00:52 and 00:57Z, and the
    sibling project's `hylshi-family-books` fires on the collector's
    own `*:0/5` tick (AccuracySec 15s, since 10-13). The pre-
    registration's MODEL survived -- idle mean 0.18 x 429 per cycle
    against the ">= 1 refutes the bucket" line, so the next step to
    0.40s is NOT taken -- but its threshold was written as if the
    collector were the bucket's only emptier at night, and the one
    tenant this repo never listed is its own stream daemon's snapshot
    fetches. Price of the residual: 10 retries x 5s = 50s over 56
    cycles (0.0027 per request, a 9x cut from the 0.025 idle rate under
    0.125s); a 0.40s floor would cost 65 x 0.05 = 3.25s EVERY cycle,
    182s over the same span, to remove 50s. Recorded as FAIL on the
    line as written, floor unchanged. Rule: **a threshold on a shared
    budget is pre-registered from the window where the MOST tenants
    draw on it, enumerated by name -- including this repo's own
    daemons -- and the read names which tenant was drawing in each
    failing cycle, or the next re-tune pays for a neighbour's burst.**

145. **2026-10-28 08:35Z -- a tenant enumerated by NAME in #144 was then
    read as absent because its journal is empty, and the one instrument
    that records every request it makes sits outside this repo.** #144
    listed `hylshi-family-books` (the sibling project, same host, same
    `*:0/5` tick) as a drawer on the shared Kalshi bucket; the 02:15Z
    and 03:25Z passes then attributed the night's 429s by `journalctl
    -o json` grouped on `_SYSTEMD_USER_UNIT` and found only
    `hyxlab-collect`, so the residual was called 'the US-evening peak'
    and the stream's rollover burst. The sibling's service writes its
    stdout to a file beside its state, not to journald -- ZERO unit
    lines across a night in which, by its own governor trace
    (`~/.local/state/hylshi-research/public_api_governor.trace.jsonl`,
    one JSON line per grant and per 429), it made 14,619 requests and
    took 41 x 429 against hyxlab's 18. By the second, 7 of hyxlab's 14
    failing cycles carry a sibling 429 within 10s (23:20, 00:15, 02:20,
    02:25, 03:10, 03:25, 04:00Z), and the sibling took 7 in the 21-22Z
    hour hyxlab logged as 12/12 clean -- one bucket, two counters, each
    seeing only its own refusals. Worse, the two projects calibrated
    against each other as weather: the sibling's 1.25 req/s host
    ceiling (V2-087, 10-06) was measured under hyxlab's then-unpaced
    8-18 req/s bursts, and hyxlab's 0.35s floor (#144) under the
    sibling's ~1.2 req/s. Also measured before touching anything: the
    collector timer has no `AccuracySec`, so systemd coalesced it onto
    the sibling's :13 wakeup in 44 of 80 cycles -- and :13 starts fail
    at 16% vs 19% for :00 starts, so that pin alone is not the lever
    (the 150s pass covers the 22s walk either way). Rule: **an absence
    of journal lines is evidence about the LOGGING, not the traffic;
    before attributing a shared-budget refusal, find each named
    tenant's own request ledger (trace file, state, summary line) and
    read the two ledgers side by side on the same seconds. A budget
    shared across projects needs ONE ceiling measured with every
    tenant named, or each re-tune fits the other's noise.**

59. **2026-09-18 -- the guard that protects a shadow run was sized off
    the threshold that makes the run READABLE AT ALL, not the one it is
    being accumulated for. Same defect class as #58, found the same day
    at a second site.** `young_run_guard` (bound 14, shipped 09-02)
    defers a promote's shadow restart while the live run is younger than
    `YOUNG_RUN_S` = 3 days, and 3 days is `shadow_diurnal.MIN_DAYS` --
    the PROFILE floor, below which hour-of-day means are not readable at
    all. But nobody keeps a shadow run alive for its profile. It is kept
    alive for `level_shape_status`, which needs the `panel_days_needed`
    PANEL days the run itself publishes: **10**, at the `LEVEL_FWER / 24`
    ceiling. The guard protected the cheap threshold and waved the
    expensive one through.
    **Measured over the 54-run ledger: NO run has ever reached 10 panel
    days.** The two closest died at 9 (`20260810T081931`, the 08-20 4.3h
    streamd outage -- not a promote, so no guard could have saved it) and
    at 8 (`20260829T191841`, killed 81 s after the 54d05c7 promote, which
    moved `hyxlab/store.py` -- squarely in shadow's closure). In the 16
    days the guard has been live it **deferred ZERO restarts and waved
    through TWO**, at 8 and at 4 panel days. It has never once fired.
    **The unit was wrong too, which is why the fix is a query and not a
    bigger constant.** A panel day needs a whole clock of whole hours, so
    it lags wall-clock by a NON-CONSTANT amount: 253.2h (10.6d) -> 9
    panel days, 211.2h (8.8d) -> 8, 149.7h (6.2d) -> 5. The lag runs
    1.0-1.6 days. Any threshold in seconds is wrong by about two days
    before it is wrong by anything else.
    **What made it survive a deliberate review.** The 09-02 pass
    considered reading the live run's own requirement and refused it in a
    30-line comment, reason (1) being "the number does not exist when it
    matters -- an unscored run publishes `own_days_needed` = None". That
    is true, and it is about a DIFFERENT field: `own_days_needed` belongs
    to the off-panel counterfactual and is None for any run that HAS a
    panel. The LEVEL path publishes `panel_days_needed` for every run
    with a balanced panel, open or closed, scored or not. The comment
    even wrote its own revisit condition -- "revisit if a reading ever
    publishes [the requirement] for an OPEN run below MIN_DAYS" -- and
    the condition had been met by every reading since. Type:
    `wrong-statistic`, #58/#55 family.
    Fix: `shadow_diurnal.panel_shortfall` + `--panel-shortfall` (one
    line, no report file), a PANEL CEILING in `young_run_guard` above the
    unchanged age FLOOR, and `PANEL_GUARD_MAX_S` (14d) so the deferral
    can always release -- the 09-02 refusal's reason (2), answered rather
    than re-argued. Suite 1441 -> 1452; six of the new bash tests verified
    red against the old guard, including the 09-07 case at its measured
    numbers.
    **RULE (#58's rule, restated for guards): a guard's threshold must be
    the quantity the thing it protects is being ACCUMULATED for, not the
    nearest published threshold with the same units. Before shipping one,
    name the report field the number comes from and check that field is
    the one that decides -- `MIN_DAYS` and `panel_days_needed` are both
    "days" and differ by 3.3x.** Corollary, from how this one hid: **a
    comment that states its own revisit condition has to be re-read
    against the data, not just against the next change to its file.** The
    condition had been true for weeks and nothing was watching it.


**(1) A gate that only the gated action can satisfy is a deadlock, and it
is invisible until someone edits the file.** `tests/test_unit_drift.py`'s
live arm asserts the installed units match this repo. `promote.sh` gates
on the full suite; `promote.sh` is the only thing that installs units. So
the suite went red the instant a unit file was edited — uncommitted, no
daemon involved, measured with one appended comment line — and the only
way to clear it was the promote that could not run. The repo's stop hook
reads the same suite, so the block landed on the EDIT, not on the ship.
**Whenever a check asserts something about the box that only one script
can change, ask whether that script has to pass the check to run.**

**(2) The 09-07 fix was scoped to a mode; the defect was in the verdict.**
Narrowing the gate (deselect the arm) is right for `--units-only`, which
moves no code, and would have been a lie for the full path, which does.
The real error was that DRIFT covered two OPPOSITE facts — "something
outside this repo wrote to the installed file" and "this checkout is ahead
of what was promoted" — with the same word and the same severity. Splitting
them (PENDING-PROMOTE) made the gate correct in every mode at once.
**When two causes with opposite remedies share one verdict, the fix
belongs in the verdict, not in each caller's exception list.**

**(3) The baseline was the giveaway, and it was already written down.**
`promote.sh` installs from the dev tree only AFTER fast-forwarding
`stable`, so between two promotes the correct contents of the install
directory are `stable`'s, not the working tree's. The checker compared
against the working tree because that is the tree it lives in. **A
checker judging a DEPLOYED artifact must read the deployed baseline; the
tree it happens to run in is not evidence of anything.**

---

60. **2026-09-18 -- a check that MEASURED its condition and deliberately
    did not fail on it was reported, by the next line of the same run, as
    a check that never ran.** `qa_prior_run` splits yesterday's failures
    into HEALED (green today -- report it, nothing else will) and
    UNWATCHED ("not re-checked today -- the section did not run, so
    neither healed nor still-failing can be claimed"). It derives both
    from `_ran`, which only `check()` feeds. But qa.py has a third
    outcome: the WATCH line, printed by a section that measured its
    condition, found it STILL THERE, and returns without failing because
    the report was already acknowledged. That path never calls `check()`,
    so it lands in neither set -- and the leftover falls into UNWATCHED by
    default.
    **Production said so on the 09-18 10:00Z run, in its own output.**
    `batch units within measured run budget` printed
    `WATCH ... (already reported)` naming the 09-11 sweep catch-up, and
    eleven lines later the same run reported it as `not re-checked today
    -- the section did not run`. It ran. Still-failing was precisely what
    could be claimed, and it was the strongest thing on the record. The
    digest then carried the false sentence up to the operator verbatim, on
    the `UNREAD` line.
    **The comment above the defect asserted the coverage it did not
    have.** The 09-11 pass added `_ran` to fix the *opposite* error -- the
    same WATCH path being announced as "green today" -- and wrote: "`_ran`
    is fed from `check()`, the one place a verdict is reached, so it
    covers both paths and whatever third one is written next without being
    told about it." Half true. `check()` is the one place a PASS or FAIL
    is reached, not the one place a VERDICT is: the fix moved the name out
    of the false-green bucket and into the false-unrun one, and the
    docstring of the test that pinned it called the WATCH a "no-verdict
    path", which is the same mistake stated as an assertion.
    **RULE: when a fix moves a name OUT of a wrong bucket, name the
    bucket it lands in and state what that bucket claims. Two buckets can
    only encode two outcomes; a third outcome silently takes the default
    one.** Corollary, and it is the cheap detector: **an emitted line is
    evidence about a check. If a classifier says "did not run" about a
    name that printed a line in the same run, the classifier is wrong --
    grep the run's own output against the verdict it reaches.**
    Fix: a `watch()` emitter and a `_watched` registry as the explicit
    third outcome, so such a name is reported as `still open today,
    reported by their own lines` -- and can never be claimed healed, since
    its condition was found. The three MEASURED sites (already-reported
    fade-window hole, already-reported batch abort, draining tape tail)
    route through it; the four UNMEASURED WATCHes (no shadow run, no
    cycles in window, no `breadth_cycles` table) deliberately do NOT --
    "did not run" is the true thing to say about those, and banking them
    as measured would be #28 by a new route. A source guard fails any
    future `already reported` WATCH that hand-rolls `print`.

63. **2026-09-19 -- a report's first positive in its history was printed
    at the significance of a single pre-registered test, when it was the
    best of EIGHTEEN.** `simulator/atlas.py`'s quoted tier is the
    strictest of five, and every refinement it ever received made an
    individual bucket's evidence harder to fake: cluster-robust, then
    day-robust, then day-weighted, then two-sided books only (#32/#33),
    then powered (09-12). **Not one of them bounded the NUMBER of
    buckets.** The tier ran 18 quoted tests on the 09-19 reading, each at
    a nominal two-sided 0.05, so a complete null was expected to hand back
    **0.9 confirmations**. Exactly one arrived -- `Economics|1h|d2`, the
    first `confirmed` in the archive's 31-reading history -- and the
    report printed it as a boolean with no denominator beside it.
    **Measured: its nominal alpha is 0.0443** (interval boundary at
    z* = 2.012 against the 1.96 the test uses). The tier's entire history
    of positives is one bucket clearing its bar by 0.0026 in probability,
    which is the single most marginal outcome consistent with confirming
    at all; Holm over the family needs 0.00278, so **family-wise the atlas
    has still never confirmed a quoted bucket.**
    **The defect hid behind a zero.** For five readings the tier printed
    `0`, and a zero needs no denominator -- so the missing one cost
    nothing and stayed unread, exactly like #58's false premise. The
    denominator only became load-bearing on the first reading that had
    something to divide, which is the reading where a wrong one does
    damage.
    **The second denominator is the LOOKS, and it is worse than it
    sounds.** That bucket was tested on 09-09, 09-12, 09-16 and 09-19 with
    its quoted gap FLAT across all four (0.0912, 0.0868, 0.0883, 0.0901)
    while `quoted_days` grew 82 -> 92 and narrowed the interval down onto
    an unchanged reading. **Nothing about the market changed on the day it
    confirmed; the bar moved down to meet it.** That is optional stopping
    on an accumulating sample, and a standing report that is re-run
    "whenever the data has grown" does it by construction.
    **RULE: a threshold that selects the best of m candidates is a SEARCH,
    and its headline cannot be reported at a single test's alpha. Before
    trusting a report's first positive, ask three questions in order --
    how many tests ran, how many looks has this candidate had, and by how
    much did it clear? A tier that reports only the third has told you the
    least informative of the three.** This is #28 (the strength of
    evidence is not the strength of the claim) in a place five rounds of
    strictness had already been applied, which is why it survived: each
    round made the per-bucket test harder and left the search untouched.
    Fix: per-bucket `quoted_alpha` (the p-value the boolean was hiding),
    `quoted_verdict.family` carrying the family size, `alpha_family`, the
    expected false-confirmation count and a Holm step-down;
    `quoted_days_to_detect_family` for what confirming against the search
    would cost (102 quoted days against the 92 it has); and `quoted_looks`
    per bucket, REPORTED and deliberately not spent -- nested samples are
    not independent tests, and an alpha-spending function fitted to an
    archive already read would be the threshold-fitting this module
    refused at `MIN_N`. `flagged_quoted` and `quoted_status` UNCHANGED, as
    at every tier before this one: cross-report comparability is why the
    archive is readable at all. `tests/test_hyxlab_atlas_family.py`
    (15 tests); verified red four ways -- flat alpha instead of the Holm
    step-down, `refuted_sign` dropped from the family (shrinking the
    divisor using the outcome), the boundary bisection inverted, and
    `quoted_looks` counting report FILES rather than distinct data states.

64. **2026-09-19 -- the multiplicity fix shipped that morning had a
    second site, and at that site the selected candidate was usually a
    TIE broken by clock order.** #63 bounded the atlas quoted tier's
    family. `simulator/shadow_diurnal.py` runs the same shape of search
    one report over: the de-trended level panel tests every hour of the
    clock, and bound 9 correctly divides the ceiling by `hours_tested`
    (`LEVEL_FWER / 24` = 0.00208) so `significant_hours` pays for its
    multiplicity. **The PROSE beside it did not.** `strongest =
    min(table, key=sign_p)` is the best of `hours_tested` candidates,
    named in two of the three verdict strings with no denominator -- and
    `min` resolves a tie by returning the lowest `hour_of_day`.
    **MEASURED over the 29 distinct panel states in the archive: the
    named hour is TIED in 26 of them, and in 23 it is not even the
    largest deviation.** `20260716T130721` is the limit case -- one panel
    day, all 24 hours at p=1.0, verdict "strongest hour 00Z at p=1". The
    alphabet, published as a finding. The live report re-read after the
    fix says the same thing from the other side: 22 of 26 scored panels
    tied, only 4 naming an hour at all.
    **AND THE LOOKS DENOMINATOR WAS ABSENT EXACTLY AS IN #63.** A run's
    panel is re-read as it grows, so the same clock is searched again
    every reading -- optional stopping by construction. `20260829T191841`
    is the only run in the archive read at more than one panel size, and
    across 1, 3, 7 and 8 panel days it named NOTHING: four ties (24-way,
    8-way, 3-way, 3-way), every one of which the old prose rendered as a
    confident "strongest hour 00Z"/"08Z". The status page had been
    quoting those names for weeks.
    **WHY IT SURVIVED #32, #33, #35 AND BOUND 9.** Every one of those
    hardened the per-hour TEST -- leave-one-out centre, median centre,
    ties dropped from `n_effective`, the FWER ceiling, the underpowered/
    flat partition. Not one touched the SELECTION, because the selection
    was in an f-string and not in a verdict field, so no `*_verdict`
    registry, no status partition and no AST walk could see it. **A
    number that only ever appears in prose is outside every guard this
    module has.**
    **RULE: #63's three questions apply to the number a reader QUOTES,
    not only to the number a report calls a verdict. And add a fourth
    before the other three -- does the minimum name one candidate at all?
    A tied argmin is not a weak finding, it is no finding, and `min()`
    will hand you one anyway.** Absence beats an arbitrary pick, which is
    bound 11's rule for the unreadable applied one axis over.
    Fix (bound 15): `_strongest_hour` returns a STRUCTURE whose
    `hour_of_day` is None when `tied_n > 1`, carrying `tied_hours` and
    the `of_hours_tested` it was drawn from; the verdict prose reports a
    tie AS a tie; `strongest_hour: None` in the unscorable branch (no
    clock searched, so no best of anything); and `level_looks` publishes
    the prior DISTINCT panel states a run's clock was already searched in
    (fingerprinted on the panel, never on report FILES -- 20 files here
    cover 8 states), what each named, and `anchor_held`, which is None
    rather than True when any reading in the sequence named nothing.
    REPORTED, never spent: nested samples are not independent tests, the
    same refusal `atlas.annotate_quoted_looks` makes. `level_shape_status`,
    `significant_hours` and `sign_p_ceiling` UNCHANGED, per the
    cross-report comparability precedent at every tier before this one.
    Suite 1495 -> **1506**; verified red five ways (the `min` tie-break
    restored, looks counted in report files, the current reading counting
    itself, `anchor_held` reading True off two unnamed readings, and a
    pre-bound-15 prior contributing a name instead of its recomputed tie).

65. **2026-09-20 -- the third site of #63/#64 was the anti-p-hacking core
    itself, and there the arbitrary tie-break chose between publishing
    `dsr: 0.5` and raising ZeroDivisionError.** `simulator/iterate.py`
    opens "the anti-p-hacking core ... the machinery makes the family
    size impossible to omit", and `family_report`'s own docstring calls
    its output "the number a pre-reg verdict may quote". The 09-19
    sweep looked at it, found `deflated_sharpe(..., n_trials=n)` present
    and correct, and moved on -- **that sweep asked only #63's
    denominator question.** #64's FOURTH question, asked first ("does
    the minimum name one candidate at all?"), had never been put to it.
    `best = sorted(srs, key=lambda k: srs[k])[-1]`: the best of
    `n_trials`, with no tie check, feeding both the quoted name and the
    returns series DSR is computed from.
    **THE TIE IS MANUFACTURED BY THE FAMILY, NOT STUMBLED INTO.**
    `sharpe` is documented "0 for degenerate input" and maps EVERY
    variant with `n < 2` or zero variance onto the same float, so a
    sweep in which nothing traded is exactly tied by construction.
    Measured on `{thr_10: [], thr_20: [0.0], thr_30: [0,0,0],
    thr_40: [1,1,1]}` -- four variants, no trades, all SR 0.0:
    insertion order named `thr_40` best and published
    `deflated_sharpe_of_best.dsr = 0.5`, a coin-flip probability of
    skill for a family that never traded. **The SAME family with its
    keys reversed raised ZeroDivisionError**, because `sorted` is stable,
    `[-1]` takes the LAST-INSERTED tied member, reversed that is the
    empty series, and `moments([])` divides by zero one line ABOVE
    `deflated_sharpe`'s own `t < 3` guard. So the tie-break was not
    cosmetic: it selected between a false verdict and a crash, and which
    one you got was a property of dict construction order.
    **AND THE MEDIAN SLOT WAS NOT A MEDIAN.** `ordered[n // 2]` is the
    UPPER straddler of an even family; at n == 2 -- the family size
    `run_favlong_tight` actually uses -- `median` IS `best`, printed as
    an independent row of the summary. An even family has no median
    member; saying so is the only honest read.
    **WHY IT SURVIVED.** `family_report` has no production caller yet:
    one test, no archive, no report artifact. Nothing could measure it,
    so nothing did -- and it is the path the FIRST real sweep's pre-reg
    number goes through. #64's rule was "a number that only ever appears
    in prose is outside every guard this module has"; this is the same
    hole one turn earlier, **a number that does not exist yet is outside
    every guard the archive can apply.**
    **RULE: a dormant quoting path gets the same four questions as a live
    one, on the pass that hardens its live siblings -- there is no
    archive to catch it later, and its first reading is a verdict.**
    Corollary, narrower and reusable: **a function documented to return a
    sentinel for degenerate input (`sharpe` -> 0.0) is a TIE GENERATOR;
    any argmax over its output needs a tie check before it needs a
    denominator.**
    Fix: `_slot` returns a structure whose `variant` is None when
    `tied_n > 1`, carrying `tied_variants` and `of_n_trials`; `_extreme`
    and `_median_slot` build best/median/worst through it, and
    `_median_slot` returns reason `even_family_has_no_median_member`
    rather than the upper straddler. DSR is DECLINED on a tied best
    (`deflated_sharpe_of_best: None` + `deflated_sharpe_declined`),
    since it reads the chosen member's own length and moments, with
    `tied_best_dsr_span` REPORTED so a reader sees how much the refused
    pick would have moved -- 0.0 to 0.5 in the measured case, identical
    min and max for duplicate variants. `moments` returns the normal
    moments for `n < 2`, matching `sharpe`'s own convention.
    `degenerate_variants` names the variants that manufacture the tie.
    `n_trials` UNCHANGED and still counts duplicates and degenerates: a
    look is a look, and deduplicating would shrink the divisor using the
    outcome (#63). The untied report is byte-identical to before, so
    readings stay comparable. `tests/test_hyxlab_iterate_family_ties.py`
    (9 tests); suite 1506 -> **1515**; verified red five ways (the slot
    naming a tied member anyway, DSR deflating an arbitrary tied member,
    `median` restored to the upper straddler, `moments` without the
    degenerate guard, and `n_trials` deduplicating identical variants).

66. **2026-09-20 -- three report fields published as `median` were the
    UPPER STRADDLER, and on the one with an archive the bias ran 7 of 9
    readings in the flattering direction.** `sorted(xs)[len(xs) // 2]`
    is the larger of the two middle values on an even population, never
    the smaller and never their mean, so a field built that way is
    biased in ONE direction by construction. Three live sites, found by
    sweeping the whole repo for the pattern the 09-19 `iterate.py` fix
    had just named:
    * `atlas._quoted_verdict.gap_retained_median` -- the share of the
      pooled implied-minus-realized gap that survives on two-sided
      books, i.e. the headline diagnostic for how much of a flagged
      bucket's edge is real, printed by the report and quoted on the
      status page for weeks. **MEASURED by recomputing every archived
      reading from its own published buckets: SEVEN of the nine have an
      even `gap_retained_measurable`, and all seven published a number
      ABOVE the true median** -- +0.0096, +0.0131 (x2), +0.0138,
      +0.0215, +0.0349 (x2); worst `20260829T021631`, 0.4508 published
      against a true 0.4159, 8.4% relative. The two odd readings were
      right, which is why nothing ever looked wrong.
    * `divergence.compare.price_delta_median` -- the signed fill-model
      calibration haircut. Six of thirteen archived runs have an even
      `matched`; all thirteen read exactly 0.0, so no archived number
      moves, but this is the field that would carry a real haircut's
      SIGN, and the upper straddler reads a symmetric disagreement as a
      positive one.
    * `shadow_diurnal` bound 14's `span_hours.median` -- in a file that
      already owns a correct `_median` helper and uses it at its other
      two median sites. Three sites, one wrong, no reason.
    **WHY IT SURVIVED.** Same class as #64: none of the three is a
    threshold, a verdict or a partition, so no check reads them. They
    exist only in the report artifact and in prose -- outside every
    guard the modules have. And the defect is two characters wide and
    reads as correct: `[n // 2]` is what a median looks like.
    **RULE: a field named `median` is a CLAIM about a population, and on
    an even population the upper straddler is not that claim. Compute
    it (`statistics.median`), or -- when the list holds CANDIDATES
    rather than quantities, so no member is the median -- refuse to name
    one, as `iterate._median_slot` does. The two cases are one axis
    apart and take opposite fixes; which one applies is decided by
    whether the thing being published has an identity.**
    Corollary on scope: a one-directional arithmetic bias is only
    visible against its own corrected series, and that series costs
    NOTHING to derive when the inputs are published per row. Atlas
    publishes `quoted_gap_retained` per bucket, so the whole nine-
    reading correction is arithmetic on looks already taken -- no new
    look spent, which is the only reason this was measurable at all
    without burning one.
    Fix: `statistics.median` at the atlas and divergence sites,
    `_median` at the shadow_diurnal one, `price_delta_median` rounded to
    6dp to match `price_delta_mean` beside it. Odd populations are
    byte-identical, so readings stay comparable. Guarded by an AST walk
    (`tests/test_report_medians.py`) that fails any dict field whose key
    mentions `median` and whose value indexes at `... // 2`, with
    `simulator/iterate.py` named -- not pattern-matched -- as the
    member-naming exemption. Suite 1515 -> **1520**; verified red five
    ways (all five tests fail with the three straddlers restored,
    including the archive recomputation).

67. **2026-09-20 -- the timing distribution quoted to prove a 2s pairing
    window was "generous, not tight" was SAMPLED FROM INSIDE A 5ms
    window, so it could not have reported a wide pairing if one existed
    -- and when the sample was opened up, the widest pairing turned out
    to use 90% of the budget.** `prioritycheck` is the probe the maker
    queue bracket's mechanical foundation rests on: it verifies that a
    trade print consumes the COMPLEMENT book level, and publishes the
    (decrement_ts - print_ts) distribution that sizes `ABSORB_WINDOW`.
    `check_market` appended `dt_ms` only in the `exact_match` branch --
    the branch already gated on `|dt| <= EXACT_WINDOW` (5ms). So the
    timing block's population was conditioned on the answer: `max_ms`
    could never exceed 5ms, and the 159 `late_decrement` prints of the
    2026-07-13 reading -- the entire 5ms-to-2s tail, i.e. precisely the
    evidence that sizes the window -- were the ones it dropped. The
    module docstring's claim ("confirms ABSORB_WINDOW=2s is generous,
    not tight") was unfalsifiable by the statistic offered for it.
    **MEASURED on 24h of fresh stream archive, 12,142 prints over 8
    markets: the absorb-window population's `min_ms` is -1796.2ms.**
    The conditioned sample reports -4.997ms for the same run. The true
    tail is 360x wider than any number the old block could print, and
    at 1.80s it sits at 90% of the 2.0s window -- a 1.1x margin, not
    the ~400x the artifact implied. The census says the shape is
    benign (229 pairings over 5ms, only 2 over 50ms, and those same 2
    over 500ms), but that is a thing now MEASURED rather than assumed.
    **WHY IT SURVIVED.** #64/#66's class again -- a report-only field
    no check reads -- with a new mechanism: not arithmetic that is
    subtly wrong, but a population that is subtly wrong. The five
    statistics were each computed correctly; they were computed over a
    sample selected by the very predicate under test. One reading
    existed (2026-07-13) and looked excellent, because a sample clipped
    at +-5ms cannot look anything else.
    **RULE: a statistic offered as evidence about a threshold must be
    drawn from a sample that could have violated that threshold. Before
    publishing a distribution, name the branch the sample is collected
    in and check whether that branch is gated on the quantity being
    measured -- if it is, the report is a tautology with error bars.**
    Corollary: keep the conditioned view, but NAME it. Readings taken
    under the old rule are not comparable to the new population, only
    to the sub-block, so the fix publishes `timing.exact_window` beside
    the full one rather than silently redefining five key names.
    Fix: `dt_ms` is collected for every absorb-window match, late ones
    included; `timing` gains `population`, `n`, and an `over_ms` census
    at 5/50/500ms so "the window is generous" is checkable from the
    artifact instead of from prose. Same pass also fixed `p95_ms`,
    which was `ordered[int(n * 0.95)]` -- the (floor(0.95n)+1)-th order
    statistic, whose rank is >= 95% always and is EXACTLY the maximum
    whenever 0.95n is an integer, so for every n <= 20 the report
    published `max_ms` a second time under the name `p95_ms`. Nearest
    rank is `ceil(0.95n)-1`. Suite 1520 -> **1524**, verified red.

68. **2026-09-20 -- #67's sweep: the divergence matcher sized its 2s
    window with a mean taken over the pairs that window had already
    admitted, and that field has read `None` in all 13 archived
    reports.** #67's rule was applied to the other standing reports by
    asking which published distribution is collected inside the branch
    that gates it. `simulator/divergence.compare` builds the nearest
    tier's candidate list under `if r[2] == s[2] and abs(r[0] - s[0])
    <= window`, then publishes `nearest_dt_abs_mean_s` over exactly
    those pairs -- the field EXP-004's own report named as the tier's
    calibration information. Its maximum is the window edge by
    construction. The second half is worse than the first: the nearest
    tier has never claimed a pair in production, so the number offered
    as the window's justification has never once had a value, and
    nothing noticed because `None` reads as "nothing to report" rather
    than as "no evidence exists".
    **MEASURED** on run 20260803T142853 (the worst benign window in the
    record, 261 leftovers): of the 182 leftovers with an available
    same-price counterpart, **all 182 sit beyond the 2s window** --
    min 2.53s, median 267.7s, max 4.3h; 176 beyond 60s. So the window
    is fine, and for the first time that is a measurement: the
    leftovers are the re-seed population, not near-misses (2s -> 60s
    would rescue 6 of 182).
    **WHY IT SURVIVED.** Same class as #67, found by deliberately
    sweeping for it -- which is the point: the rule is only worth
    having if it is run against the reports that already shipped, not
    just the one where the defect was noticed.
    Fix: `nearest_unpaired_dt` publishes the uncensored population
    (n, no_counterpart, min/median/max, `over_s` census at the window,
    10x the window, 60s and 600s), sought among the opposite stream's
    still-unpaired fills -- what a WIDER window could actually have
    paired, deliberately narrower than `reseed_twin`'s existence test.
    `nearest_dt_abs_mean_s` keeps its name and its conditioned meaning
    (#67's corollary) with the censoring stated at the field. Re-run of
    20260907T142900 is bit-identical on every pre-existing field. Suite
    1524 -> **1528**, verified red.

69. **2026-09-20 -- the divergence report's nearest tier can ONLY ever
    pair fills that disagree on quantity, and quantity is the one thing
    it never published.** #68 left the open question "the nearest tier
    has matched zero pairs in 13 reports -- dead code, or unreachable
    for a reason nobody has stated?". It is the second, and the reason
    is structural. `compare`'s exact tier holds ONE candidate list per
    (market, side) across its whole greedy pass and only ever POPS
    matches from it, so every replay fill still in `r_left` was visible
    to every shadow fill that became a leftover. Inside the nearest
    window (2s, a strict subset of exact's 60s `MATCH_TOLERANCE`) the
    only predicate that can have refused such a pair is `r[1] == s[1]`.
    So every pair the tier is *able* to make has unequal qty -- while
    its docstring said "Neither relaxed tier invents agreement" and the
    two numbers it published about itself were a price delta that is
    0.0 by selection and a |dt| bounded by the window. A nearest match
    was therefore indistinguishable in the report from an exact one,
    inside `matched_all_*` and `match_rate_all_*` and diluting
    `price_delta_abs_mean_all` -- the haircut -- with a 0.0 sample per
    pair, while the size disagreement it stood for appeared nowhere.
    **MEASURED**: 30,000 random fill datasets through the real matcher,
    12,397 of which reached the tier -- **0 equal-qty pairs**. The same
    generator at `window=300s` (past the 60s tolerance, reachable via
    `--nearest-window`) produces 1,278, so the invariant is a real
    property of the shipped configuration and not a tautology.
    And the zero in production is now explained rather than assumed:
    **8 of the 13 archived runs have ZERO leftovers of any kind**, so
    the tier had nothing to see at all; of the 5 that do, #68 measured
    the worst (20260803T142853) at min counterpart dt **2.53s** -- the
    nearest tier missed its closest reachable pair by 0.53s.
    **WHY IT SURVIVED.** The tier was named for the wrong thing. "The
    nearest tier" reads as a timing-offset rescue, and its shipped
    evidence (|dt|, price delta) is entirely about timing and price --
    so every review of it asked whether the WINDOW was right (#68) and
    none asked what the pairs inside the window actually disagree on.
    A tier that publishes only the quantities it selects on can never
    report the one it does not.
    Fix: `nearest_qty_delta` publishes the size gap (n, `equal_qty`,
    mean/abs_mean/min/median/max, replay - shadow, even-straddling
    median per #66). `equal_qty` is the tripwire for the one
    configuration that breaks the proof -- a hand-widened
    `--nearest-window` above 60s -- and is asserted at both settings.
    The docstring's "neither relaxed tier invents agreement" is
    corrected to say that nearest does, on qty, and can do nothing
    else. Suite 1528 -> **1532**, verified red.
    **RULE.** When a matcher relaxes a predicate to claim a pair, the
    report must publish the relaxed predicate's residual. A tier's own
    selection criteria are the one set of numbers it cannot use as
    evidence about itself.

70. **2026-09-21 -- `LIVE_GRACE_S` claimed "~8x the worst observed gap";
    the real figure is 0.24x on the live run, and the number was
    measured outside the code so nothing could say so.** (#67's last
    open thread, and the one that turned out to be load-bearing.)
    `simulator/shadow_coverage.py` decides `live` by whether a run's
    last equity tick is within 300s, and the comment sizing that
    threshold read "the gap between consecutive ticks tops out at ~37s
    (p99 ~35s) across every recent run, so 5 minutes is ~8x the worst
    observed gap". No artifact carried the distribution, so the claim
    was unfalsifiable from anything the repo produces.
    **MEASURED, 308,027 ticks over 54 runs of the live ledger:** the
    median (16.9s) and the p99 (~36s) are exactly as claimed. The MAX
    is 21,027s -- 5.8 hours -- and the max is the only end of the
    distribution this threshold is exposed to. **Twenty of the 54 runs
    contain at least one gap past the grace, 150 gaps in total**, and
    the current 221h run has 8 of its own with a max of 1,269s. So the
    grace is 0.24x that run's worst gap, not 8x.
    **THE CONSEQUENCE IS THIS MODULE'S OWN 08-01 CORRECTION, RUNNING
    BACKWARDS.** Inside such a stall a LIVE run reads dead, and
    `_bucket` moves its open fills from `pending` (censoring) to
    `missed` (failure) -- the precise conflation `build_coverage` was
    rewritten to refuse, reintroduced through the liveness predicate
    rather than through the partition. Pooled over the ledger **1.92%
    of shadow wall-clock sits inside a stall**, so roughly 1 reading in
    52 is taken there. Checked rather than assumed: **none of the 9
    archived readings landed in a stall window** (0.17 expected), so
    nothing archived moves and nothing is being rescued.
    **WHY IT SURVIVED.** Two halves of the sentence had different
    epistemic status and read as one. The p99 was true and checkable in
    spirit; the max was neither, and a reader who spot-checked the
    typical gap found the comment accurate. The failure is #67's class
    with the gate moved outside the program entirely: not a sample
    conditioned on the predicate under test, but a sample that never
    entered the artifact at all.
    Fix: `tick_gap` (per-run and pooled) publishes n, median, nearest-
    rank p95, max, `over_grace_n`, `grace_multiple_of_max` -- the
    number the prose asserted was ~8 -- and `stall_exposure_frac`, the
    share of a run's ticked span spent past the grace with no tick,
    i.e. the prior that this reading's own `live` call is wrong.
    Collected with no `WHERE` on the gap, which is the property under
    test. `None` rather than a zeroed block when a run has one tick.
    **`LIVE_GRACE_S` is UNCHANGED, deliberately**: re-sizing a
    threshold off the observed max is how the wrong number got here,
    and the archived readings stay comparable. Suite 1532 -> **1539**,
    verified red seven ways.
    **RULE.** A constant's justification is part of the program. If the
    distribution that sizes a threshold is not emitted by an artifact
    the repo produces, the comment is a claim no future reading can
    contradict -- and the half of it that is wrong will be the tail,
    because the tail is the half nobody spot-checks. Measure it in the
    report, publish the margin as a multiple, and publish the exposure
    the margin buys.

71. **2026-09-21 -- #70's sweep: every DuckDB attach budget in the repo
    is sized by a wait-time distribution no artifact emits, and the
    retry ladder's own outcome is BINARY -- so a budget eroding toward
    its cliff is invisible until the run it kills.** (#70's rule
    applied as a sweep: which OTHER threshold is justified by prose
    nothing can contradict.) `hyxlab.store.connect_retry` is the kernel
    helper every read-only attach goes through, and three budgets ride
    it: its own default (15 x 2.0s), `atlas.ARCHIVE_ATTACH` (20 x 1.0s
    x 1.3, ~214s) and `divergence.STREAM_ATTACH` (30 x 1.0s x 1.4,
    ~639s). Each is justified by a measured distribution -- "FOUR OF
    FIVE attempts died on a clean IOException after 30s", "the lock
    samples free 87% of the time", "24 reader attaches gave p50 0.0s,
    p90 7.6s, max 22.6s" -- and **the helper records none of it.** It
    returns a connection or it raises, so an attach that succeeded on
    its first attempt and one that succeeded on its nineteenth of
    twenty are byte-identical in every report downstream.
    **MEASURED, and the first production-shaped reading already shows
    the tail is live**: three read-only attaches to the three live DBs
    on 09-21 while `hyxlab-poly-sweep` was 10h into a run gave
    hyxstream 0.008s and hyxshadow 0.114s -- and **hyxlab.duckdb took 6
    attempts and 10.02s, 0.358 of the 28s default budget.** A third of
    the way to a failure, on a run that read as instant. Both ends were
    measured to make `budget_frac` an honest share: the common case is
    ~11ms (p50 over 12 samples per DB) and a REFUSED attach returns in
    0.03ms (measured against a held writer), so an exhausted ladder's
    elapsed time IS its sleep total.
    **WHY IT SURVIVED.** The same shape as #70 with the gate moved one
    step further out: not a sample conditioned on the predicate under
    test, not a sample kept outside the artifact, but a quantity the
    program never forms at all. And the one place a wait WAS printed --
    atlas's busy-archive line, `waited {ATTACH_BUDGET_S:.0f}s` --
    formatted a CONSTANT as though it were an observation, so it
    asserted "waited 214s" whatever the run had actually spent.
    Fix: `attach_budget_s()` is now the single definition of the ladder
    arithmetic every call-site comment was doing by hand (and that
    `atlas.ATTACH_BUDGET_S` carried as a re-typed 214.0 literal);
    `connect_retry` and `open_retry` record every attach -- gated on
    nothing, success included -- as db / attempts / waited_s /
    budget_s / `budget_frac`; `attach_wait_block()` publishes n, the
    per-attach rows, `waited_s_max`, `waited_s_total`,
    `budget_frac_max` (the margin the prose asserts is generous) and
    `exhausted_n`. Atlas and divergence both carry the block, atlas
    prints the margin beside the reading it paid for, and its failure
    line now prints the MEASURED wait next to the budget. `None` rather
    than a zeroed block when nothing attached, and `budget_frac` is
    `None` on a one-attempt ladder that has no budget to spend a share
    of. **No budget is re-sized** -- including the one this pass found
    reaching furthest: `divergence.main` attaches the daemon-held
    `hyxshadow.duckdb` on `connect_retry`'s brief-reader DEFAULT, which
    that helper's own docstring calls inadequate against a 24/7 writer.
    Re-sizing off prose is the #70 failure; `budget_frac` is the
    evidence that would justify a change. Suite 1539 -> **1552**,
    verified red eleven ways.
    **RULE.** #70 says publish the distribution that sizes a threshold.
    Its corollary: a retry ladder must publish what it SPENT, not only
    whether it finished. A budget whose only observable is
    succeeded/raised reports full health at 99% consumption, so the
    first reading that can warn is the one that already failed -- and a
    constant formatted into an operator line is not an observation, it
    is the same claim with a decimal point.

72. **2026-09-21 -- #71's sweep: the widest retry ladder in the repo
    publishes nothing but the count of times it went OVER, so its
    artifact is censored to its own failures; and #71's ledger
    computed its statistics from a row list capped at 256, so the one
    caller that would have exposed this would have published its last
    2% under the run's name.** (#71's rule applied to the ladders #71
    did not reach. Class: a measurement whose population is selected
    by the outcome -- #67's shape, one level up.)
    **THE DEFECT, HALF ONE.** `collector.sweep.writer_burst` spends
    `BURST_OPEN_RETRIES` -- 150 x 2.0s, at 298s the widest ladder in
    the repo -- once per burst, and a `--limit 1` smoke measured **3
    attaches for ONE series**, so a production run of 3,709 series
    spends that ladder ~11,000 times. The only thing a run ever said
    about it is `lock_skips`, which increments **only when the budget
    is exhausted**. Thirty days of `lock_skips: 0` (measured
    2026-09-21) is therefore equally consistent with every burst
    opening in 8ms and with every burst spending 290 of its 298s. The
    run that DID go over -- 2026-09-10 06:10Z, dead at series ~600 of
    3,656 because a reader held `data/hyxlab.duckdb` past the budget
    -- had nothing in front of it, by construction.
    **MEASURED, from the one unit that does publish its wait.**
    `writer_burst` takes the exclusive flock and THEN spins
    `open_retry` while holding it, and `collector.collect` prints
    `wait_s` for that same flock every cycle (EXP-963). Over **2,016
    cycles / 7 days to 2026-09-21: p50 0.0s, p99 47.0s, max 95.0s**,
    and **37 of the 51 cycles at >= 20s (73%) fall in the 06-08Z sweep
    window** -- 12.5% of the day carrying **56% of all flock wait
    time**. The ladder's spend is real and was legible only from
    ANOTHER unit's instrument. It is also the mechanism by which
    sweep's invisible wait becomes the collector's visible one: the
    sweep's 298s open budget is spent inside collect's 240s
    whole-cycle budget.
    **THE DEFECT, HALF TWO -- in #71's own code, one day old.**
    `attach_wait_block` computed `n`, `waited_s_max`,
    `waited_s_total`, `budget_frac_max` and `exhausted_n` from
    `_ATTACH_WAITS`, a list trimmed to the most recent 256. Atlas and
    divergence attach three times, so retained == observed and the cap
    is invisible -- which is exactly why it shipped. At ~11,000
    attaches the block would describe the last ~2% of the run while
    carrying the run's name, and **the first statistic a drop destroys
    is `budget_frac_max`: a max lives in the observations you threw
    away.** A block keeping the last 256 would have held not one
    attach from the 09-10 incident.
    **WHY IT SURVIVED.** Both halves are the same reflex: a bound
    written for the caller in front of you, and a counter written for
    the failure you are afraid of. Neither is wrong where it was
    written. `_ATTACH_WAITS_MAX` is correct for a daemon that attaches
    forever and for a report that attaches three times; `lock_skips`
    is correct as a skip count. They become a defect only when the
    number is read as a statement about a RUN, and nothing in either
    artifact said which it was.
    **FIX.** The rows stay a bounded SAMPLE and the statistics stop
    being one: `_AttachTotals` accumulates at record time, is never
    trimmed, and the block publishes `retained_n` / `dropped_n` out
    loud so a truncated sample can never pass as a population. An
    explicit `waits=` list IS its own population, so nothing is
    dropped by definition. `attach_wait_block(rows=False)` for callers
    whose per-attach sample is journal noise. `collector.sweep` calls
    `reset_attach_waits()` at run start and prints the margin beside
    `[sweep] done:` -- with the budget from `attach_budget_s`, never
    `RETRIES * DELAY`, because 150 attempts is 149 sleeps and a
    printed 300 would disagree with the fraction's own 298 (#71's
    atlas literal, one module over). **No budget re-sized**, per #70.
    Suite 1552 -> **1562**, verified red four ways against the exact
    old semantics (statistics recomputed from the trimmed rows), plus
    six more against the missing API.
    **RULE.** A bounded buffer is a sample, and a statistic computed
    over a sample must say so. The moment a capped list feeds a field
    named `n`, `max` or `total`, the cap has silently redefined the
    population -- and it does so invisibly for every caller small
    enough to fit, which is every caller that reviews the code.
    Corollary to #71: publishing what a ladder SPENT only works if the
    publication covers every time it spent it.
73. **2026-09-22 -- the 2026-09-08 retry fix drew its boundary at
    whether a RESPONSE OBJECT EXISTS, which is a fact about Python's
    exception plumbing rather than about whether a retry can succeed;
    so it shipped retrying a ReadTimeout and leaving its identical
    twin, a 504 Gateway Time-out, fatal. Four lost `collector.breadth`
    cycles followed, three of them FIVE DAYS AFTER the fix -- and
    those three were seen, triaged, and dismissed as symptoms of a
    different, already-fixed cause.** (Class: a fix whose predicate is
    drawn from the mechanism that reported the fault instead of the
    fault's own semantics -- plus the triage failure that let it
    survive a second look.)
    **THE DEFECT.** `collector/venues/kalshi.py` had two retry
    ladders: `_TRANSPORT_ERRORS` (Timeout, ConnectionError) retried on
    a per-walk budget, and everything else handed to
    `raise_for_status()`. The 09-08 comment justified the split in so
    many words -- "`requests` raises these BEFORE any response object
    exists" -- and excluded `HTTPError` because such responses "are
    answers, not lost packets". That clause is true of 4xx and FALSE
    of the gateway class. A 504 means an intermediary gave up waiting
    for the origin: the origin never answered. It is the same physical
    event as a ReadTimeout and differs only in whether Kalshi's edge
    ran out of patience before our own 30s `timeout` did. Which of the
    two you observe is a property of the network path, not of the
    fault -- so a fix for one that excludes the other is a fix keyed
    on the reporting mechanism.
    **MEASURED.** Fifteen days of journal: **four 504s, all four on
    `collector.breadth`, all four killing a whole cycle mid-walk with
    a live cursor, all four recovering unaided on the next 5-minute
    firing** -- 09-13 19:33/20:07/20:24Z and 09-21 00:37Z. That is the
    exact signature, 4 for 4, that the 09-08 fix was written for; the
    ladder simply could not see them.
    **WHY IT SURVIVED, AND THIS IS THE HALF WORTH KEEPING.** The three
    on 09-13 DID reach the health digest as `RECENT hyxlab-breadth 3x`
    and were triaged in the 09-14 08:30Z status entry: "came from the
    same flood: 504 Gateway Time-out while paging deep into the 250k-row
    walk. Those runs failed; they were not a separate fault." The
    parlay flood was real, concurrent, and had just been fixed, so
    attributing them to it explained the timing and closed the class.
    **09-21 falsifies it:** that 504 fired on a 9,229-market, ~10-page,
    8.5-second walk with `truncated: False` -- the healthy
    post-`mve_filter` configuration. Walk depth was a coincidence, not
    a cause; a gateway does not care how many pages preceded it. The
    dismissal was not lazy, it was *unfalsifiable as written*: it named
    no observation that would have distinguished "flood symptom" from
    "independent fault", and the one that would have -- does it recur
    once the flood is gone? -- was available only by waiting.
    **FIX.** `_GATEWAY_STATUSES = (502, 503, 504)`, the
    "origin did not answer" statuses, retried by
    `_get_transport_retrying` on the SAME per-walk `_TransportBudget`
    -- one allowance, not two, because the classes are one event and
    the per-walk bound exists to cap added wall-clock, which a second
    allowance would double. An exhausted budget returns the gateway
    response unchanged so `raise_for_status()` fails the unit exactly
    as before: bounded, then surfaced, never swallowed.
    **500 IS DELIBERATELY EXCLUDED**, on this repo's own evidence: a
    500 means the origin answered, and the one 500 in the record is
    PERSISTENT, not transient -- Polymarket's Gamma tail fault (probed
    2026-08-22) answers the last page of a long walk with a 500 on
    demand, reproduced in four daylight probes across three volume
    bands. Retrying that spends the walk's whole allowance on a
    request that cannot succeed.
    **SECOND, SMALLER HOLE, #71's class.** The field `breadth`
    published as `http_retries` counted transport retries ONLY, so it
    was blind to the 429 ladder that had existed since 2026-08-02:
    3,796 of 3,799 archived cycles read 0 and not one of those zeros
    could ever have been a 429. Retries are now counted per class
    (`transport` / `gateway` / `rate_limit`) with `total` derived, so
    a rising count says who to ask rather than just "the network is
    worse", and `walk_budget_frac` publishes what the shared ladder
    SPENT -- `fetch_universe` performs exactly one walk per cycle, so
    it is that walk's honest consumption. **No budget re-sized**, per
    #70.
    **NOT WIDENED, and recorded instead:** `get_market_trades` and
    `get_series_list` bypass every ladder with a bare `sess.get` (the
    former says so in a comment). Extending it there changes the
    budget arithmetic for a multi-thousand-ticker sweep, unlike
    breadth's single 10-page walk, and is its own decision with its
    own measurement. Suite 1562 -> **1570**, verified red four ways
    (gateway class emptied; 500 admitted; 429 counter removed; and a
    per-response budget, which does not merely fail but HANGS --
    confirming the shared budget is load-bearing for termination).
    **RULE.** When a fault is dismissed as a symptom of a concurrent
    cause, the dismissal must name the observation that would
    distinguish the two -- otherwise it is a coincidence promoted to a
    diagnosis, and it closes the class. And when fixing a transient
    fault, write the predicate from the fault's SEMANTICS ("the origin
    did not answer"), never from the mechanism that happened to report
    it ("an exception was raised before a response existed"): the
    mechanism varies with the network path, so the untested twin is
    already in production waiting.
74. **2026-09-22 -- `daemon_imports.py intersect` reads the changed-file
    list from STDIN. Run by hand with no redirect it intersects the
    EMPTY SET, prints nothing, and exits 0 -- which is byte-identical
    to "this daemon is unaffected, safe to skip the restart". I read
    that silence as evidence for all three daemon roots, wrote "nothing
    restarts" into the status page, and the promote then correctly
    restarted a 239.7h `hyxlab-stream` run.** (Class: a check whose
    unfed answer is its SAFE-LOOKING answer. Agent-process mistake, not
    a code defect.)
    **WHAT HAPPENED.** The pass changed `collector/venues/kalshi.py`.
    Before committing I ran `daemon_imports.py intersect
    collector.streamd` (and `simulator.shadow`, `simulator.simui`),
    got empty output three times, and concluded no daemon would
    restart. `scripts/restart_decision.sh` invokes the same tool as
    `printf '%s\n' "$CHANGED" | daemon_imports.py intersect "$root"` --
    the file list is PIPED IN. With no pipe, stdin is empty, so the
    intersection is empty by construction. Proven both ways after the
    fact: fed the real list it prints `collector/venues/kalshi.py` for
    `collector.streamd`, matching promote.sh's decision exactly; fed
    `/dev/null` it prints nothing and exits 0.
    **WHY THE SILENCE WAS PERSUASIVE.** Empty output is the tool's
    normal way of saying "no intersection", and "no intersection" is
    the answer I was hoping for. There is no distinguishing signal: no
    warning, no nonzero exit, no echo of how many input paths it read.
    The failure mode is therefore invisible at exactly the moment it
    costs the most -- and it errs toward restarting too LITTLE, the
    direction `restart_decision.sh`'s own header comment promises never
    to fail silently in ("conservative in the 'restart too much'
    direction, never 'restart too little' silently"). That promise
    holds for the tool ERRORING; it does not cover the tool being
    starved.
    **COST, AND THE PART THAT WAS NOT LUCK.** The 239.7h stream run
    ended and the reconnect added 2 `seq_reset` gaps. `simulator.shadow`
    was NOT restarted -- `intersect` is empty for it even when fed
    correctly -- so the 8-of-10 panel, the asset the guard exists for,
    survived because the guard is real, not because I checked properly.
    The restart also delivered item (5), the first production
    `shutdown; stats` line, which PASSED (1.336s of a pinned 180s
    `TimeoutStopSec`, drain committed, zero loss lines) -- a genuine
    gain, arrived at by accident, and it does not retire the mistake.
    **FIX (escalated straight to a hook, since the gotcha had already
    cost something).** `intersect` now EXITS 2 when stdin supplies no
    paths, naming the missing input and pointing at `closure`. The
    legitimate empty case -- a promotion that moves nothing a given
    daemon runs -- is declared by the caller that actually pipes the
    change set: `restart_decision.sh` passes `--allow-empty`. Requiring
    the flag is the whole point, because it makes "I have a file list
    and it happens not to match" distinguishable from "I never supplied
    one", which is precisely the distinction the tool could not express.
    A test pins that the bash caller keeps the flag: without it
    `needs_restart()` sees exit 2, falls back to the coarse regex, and
    restarts daemons on every no-op promotion.
    **THE FIRST VERSION OF THIS FIX WAS WRONG IN THE SAME WAY AS THE
    BUG, and that is the most useful line in the entry.** I first
    guarded on `sys.stdin.isatty()`, reasoning that a pipe is never a
    TTY so promote.sh could not trip it. It would NOT HAVE CAUGHT THE
    CASE IT WAS WRITTEN FOR: an agent shell's stdin is not a terminal
    either, so it EOFs immediately and reads as a legitimate empty pipe
    -- the exact path that produced the wrong answer. A TTY check
    protects a human at a keyboard, who is not the actor that made this
    mistake. Caught only by asking "which stdin did I actually have?"
    rather than trusting the model of it. Same shape as #73 one entry
    up: a predicate keyed on the MECHANISM (is this a terminal?)
    instead of the condition (did any input arrive?).
    **RULE.** A check whose input arrives on stdin must be given it or
    made to refuse; **silence is not evidence, and here silence was the
    dangerous answer.** Prefer the diff-independent question when one
    exists (`closure <root>` takes no stdin and cannot be starved).
    And never write a restart prediction into the status page that
    promote.sh is about to decide for itself -- read its output and
    report THAT, because it is the component with both the authority
    and the correct input.

75. **2026-09-22 -- the capture-gap budget summed `stream_gaps` rows that
    are not disjoint, so every outage after 08-18 counted 2-3x, and the
    09-17 calibration was read off the inflated sum.** (collector/qa.py
    `_capture_gap_minutes`; class: measurement / calibration.)
    **WHAT.** streamd writes one row per REASON, not per outage: a
    `reconnect`, a `seq_reset` over the same span (added 08-18, ffcbc06),
    and a `dead_air` when the outage began silent (added 08-10). Each
    addition was correct for the readers it was written for -- all of
    them ask "is t inside a gap?", where a duplicate changes nothing. The
    one reader that asks "how LONG was capture lost?" was written on 09-17,
    a month after the duplicates began, and summed. The 09-22 host OOM
    storm read 83.8 books minutes against a true 34.9.
    **WHY IT SURVIVED.** The calibration replay ran over the same summing
    function it was calibrating, so it could not see the inflation, and it
    then EXPLAINED the inflation: the comment attributed a 0.6 -> 3.8
    min/day rise to the subscribed universe growing. Merged, the floor is
    flat (2.6 / 2.2 / 2.3 Jul / Aug / Sep). A plausible cause was supplied
    for an artifact, and nothing tested the cause.
    **RULE.** Before summing durations from an event table, check that its
    rows are disjoint -- a table whose writers emit one row per REASON is
    a membership record, not a duration record. And a drift explained by
    a mechanism is only explained once the mechanism is measured; "creeps
    with the universe" was never checked against the universe.

76. **2026-09-22 -- the divergence report's `--if-new` cache was keyed on
    the RUN and not on the CODE, so five fields shipped over four passes
    to get a production reading could never get one.** (Class:
    stale-artifact / cache-key; site: `simulator/divergence.py` `--if-new`.)
    **WHAT.** The daily `hyxlab-divergence` unit runs `--if-new`, which
    exits 0 without replaying when `reports/shadow_divergence/<run_id>.json`
    exists. `run_id` is `latest_complete_run`, which advances ONLY when the
    shadow daemon restarts. `hyxlab-shadow` has been up 257.7h with 0
    restarts and its restart is deferred by the panel guard (8 of the 10
    panel days), so the subject has not moved since 09-07. Journal, read
    rather than assumed: the report was derived once at **09-13 01:29Z**
    and the **nine** runs from 09-14 to 09-22 01:20Z each printed
    `already reported ... nothing to do`.
    **WHAT THAT COST.** Everything the last four passes added to this
    report is absent from the only artifact: `nearest_unpaired_dt` (#68),
    `nearest_qty_delta` (#69) and `attach_wait` (#70/#71) are not keys of
    the on-disk JSON at all, and `price_delta_median` is there but computed
    by the pre-#66 upper-straddler. #69's pass PROMOTED specifically to end
    a six-pass deferral and get that reading into production.
    **WHY IT SURVIVED FOUR PASSES.** Each pass wrote a NEXT-PASS line
    predicting the reading, and the 09-22 02:45Z one asserted the 01:20Z
    run "carries the first production `nearest_qty_delta`". It carried
    nothing; it did not replay. One `journalctl -u hyxlab-divergence`
    falsifies all four in a second -- and that is this repo's own #54 rule
    ("prove a path ran by grepping for the line it prints, absence of the
    line is the whole proof"), never applied to a REPORT because the rule
    was filed under daemons.
    **RULE.** A cache key must cover every input to the cached value. A
    report is a function of (subject, code); keyed on the subject alone it
    freezes at whatever code first produced the artifact, and it fails
    SILENTLY at exactly the moment you add instrumentation -- i.e. when you
    are looking for a reading. Corollary: the failure is invisible in the
    unit's own logs, because "nothing to do" is the line a healthy day
    prints too.
    Fix: `hyxlab/importclosure.py` now owns the EXP-1276 closure walk (moved
    out of `scripts/daemon_imports.py`, which is a CLI over it -- the
    restart decision and the staleness decision must not hold two answers to
    "which files does this module execute", the `attach_budget_s()` pattern
    from #70). `closure_sha` hashes every file of the closure, path and
    bytes; `report_code` stamps it into the report; `--if-new` skips only
    when run_id AND sha match, and a missing or unreadable stamp re-derives
    (#74's direction: an unknown must not take the cheap branch). The stamp
    is the CLOSURE, not the root file -- `attach_wait` lives in
    `hyxlab/store.py`, so a root-file stamp would have answered "same code"
    for #70/#71. Not a hand-bumped version constant, because a constant
    somebody must remember to bump is the class of claim #70 and #71 were.
    Cost of the mechanical answer: a comment-only edit also re-derives, at a
    measured 9m06s / 1.9G peak (journal 09-12), paid at most once per change
    instead of once per day. Swept: `--if-new` is the only artifact cache of
    this shape in `collector/`, `simulator/` and `hyxlab/`.
    `tests/test_hyxlab_divergence.py` pins the skip, both re-derive paths
    and that the sha moves when a non-root closure file moves; verified red
    by restoring the run_id-only branch (2 failures).
    **Verified in the real unit, both directions, the same pass** (not
    deferred to a next-pass note -- the habit that let this sit for nine
    days): against the unstamped artifact `hyxlab-divergence` printed
    `but by DIFFERENT code (report None != ... closure 3635c64...) --
    re-deriving` and replayed in 8m58s / 1.6G peak for an identical
    18,982-fill result now carrying `report_code`; started again 13s later
    it printed `already reported ... nothing to do` and exited at once.

77. **2026-09-23 -- the one verdict branch that ASSERTS an effect had never
    run in 54 runs of ledger history, and when it finally ran it published
    neither its control nor its margin.** (Class: the-number-a-reader-quotes
    / untested-branch; site: `simulator/shadow_diurnal.py`
    `level_shape_verdict`, swept to `level_split_verdict` and
    `settlement_verdict`.)
    **WHAT.** Run `20260912T023431` banked its 10th panel day overnight --
    the FIRST run ever to reach `panel_days_needed`, on a ledger where the
    two longest predecessors died at 9 and 8 -- so `level_shape_status`
    read `powered` and 11Z cleared the ceiling at -129.1/hr,
    p=0.001953 <= 0.002083. That fired the `sig` branch of
    `level_shape_verdict`, which no reading in this repo's history had ever
    taken. The string a status page quotes said "HOUR-OF-DAY LEVEL EFFECT at
    11Z" and stopped, while `settlement_status` in the very next field read
    CONFOUNDED: 47 of 240 contributing rows carried a settlement, the hour
    keeps -109.5 of its -129.1 over 2 of 10 draws, and the balanced control
    ranks it 4 of 24. The two had only ever been read together because the
    CLI happens to print them adjacently.
    **AND THE MARGIN WAS NOT WHERE IT LOOKED.** p=0.00195 beside a 0.00208
    ceiling reads as "just cleared, marginal". It is the opposite: `_sign_p`
    is granular in 2^-n, so at 10 draws 0.001953 (10 of 10) is the ONLY
    value under the ceiling and the next rung down the ladder is 0.0215
    (9 of 10) -- ten times over, from ONE day moving. Between
    `panel_days_needed` (10) and `panel_days_needed_one_dissent` (14) the
    test is all-or-nothing: the panel can report a unanimous hour and
    nothing weaker, and every claim it makes is retracted by one day.
    **WHY IT SURVIVED FIFTEEN BOUNDS.** Every one of them hardened a branch
    that RUNS. `underpowered` and `FLAT` make no positive claim, so their
    prose needed no control; `sig` was dead code with a live audience. A
    branch no reading has ever taken is not covered by the fact that the
    module is careful.
    **RULE: a verdict branch that has never executed is unreviewed, however
    old the module is. When a threshold is finally crossed, read the branch
    it unlocks BEFORE reading the number it prints -- and a claim's margin
    is stated in the unit the reader can act on (days), never in the p
    value, whenever the test statistic is granular.**
    Fix (bound 16): `claim_margin` publishes per named hour its k/n,
    `flip_margin_days` and `unanimous`, plus the panel's
    `min_flip_margin_days` -- None, not an empty block, when no hour clears;
    `panel_days_needed_one_dissent` sits beside `panel_days_needed`; and the
    `sig` verdict carries the margin in days and the settlement control's
    status in its own sentence. `level_shape_status`, `significant_hours`
    and `sign_p_ceiling` UNCHANGED, the same refusal bound 15 made.
    **Swept the same pass** (the `reports.md` rule): bound 15 stopped the
    LEVEL verdict naming a tied argmin and left the identical
    `min(table, key=sign_p)` at two more sites -- `level_split_verdict`,
    whose "a MARKING move on the standing book" is the loudest claim this
    module makes about one hour, and `_settlement_control`, which SCORES
    that hour and can return `survives` on it. 26 of the 29 archived panel
    states have a tied minimum, so on most of the archive both sentences
    named an hour the clock picked. The split now names no hour when the
    minimum names none, and otherwise defers to the control out loud
    (`reval` is a residual and absorbs settlement, bound 11); the control
    keeps its subject -- a control needs one -- and says in its prose and in
    `settlement_check.anchor_tied_n` that the subject came from a tie.
    11 tests, all red-verified against the old module (suite 1581 -> 1592).

78. **2026-09-23 -- "96.3s spent waiting in total" was mostly the sweep
    opening its own database, because the attach ledger charges the retry
    budget for work the budget does not govern.** (Class:
    the-number-a-reader-quotes / statistic-measures-something-else; site:
    `hyxlab/store.py` `AttachWait`, swept to `collector/sweep.py` and
    `simulator/atlas.py`.)
    **WHAT.** #71 put every attach on a ledger and #72 made its statistics
    describe the whole run rather than the retained tail. Both recorded ONE
    number per attach: `waited_s`, the elapsed time inside the retry helper,
    which is the sleeps PLUS the cost of the open attempts themselves. The
    justification is on the line above the dataclass, and it is a true
    statement about the wrong case: "a refused attach itself costs 0.03ms,
    so the elapsed time IS the sleep ladder". That holds for an EXHAUSTED
    ladder, which was the case measured. A SUCCEEDING attach pays the full
    cost of opening the file, and the ladder it is being charged to was
    never entered.
    **AT THREE ATTACHES IT IS INVISIBLE; AT 7,483 IT IS THE WHOLE NUMBER.**
    The divergence report makes three attaches and publishes 0.008s / 0.011s
    against 28s and 58s budgets -- `budget_frac` 0.0003, noise. The first
    production sweep line, 09-22 11:52Z, published 7,483 attaches and "96.3s
    spent waiting in total". Measured 2026-09-23, 30 read-only opens of the
    20GB archive, first excluded: 7.2ms median, 9.1ms max. That is **53.8s
    of the 96.3s at minimum -- 56%** -- and the sweep's open is read-WRITE,
    which runs `_SCHEMA` on every burst and costs more, so the honest
    reading is that the published contention figure may be entirely open
    cost and the ladder may never have been entered at all.
    **AND NOTHING PUBLISHED COULD TELL.** `waited_s_max` 2.0s and
    `waited_s_total` 96.3s are the same two numbers for one 96s block (one
    long reader) and for 48 x 2s (constant beating) -- and those two call
    for opposite decisions about a 298s budget. The ledger exists to make a
    budget's erosion readable before the run it kills; it was reporting a
    quantity that erodes with the SIZE OF THE ARCHIVE instead.
    **RULE: a statistic named after a budget must be measured in the same
    unit the budget is denominated in. A retry budget is a sum of sleeps, so
    its numerator is sleep -- not elapsed time in the function that sleeps.
    And when the per-observation cost is small but the count is large,
    "negligible" is a claim about the product, not about the cost: re-derive
    it at the new n before carrying the old justification forward.**
    Fix: `AttachWait` records `slept_s` (timed AROUND `time.sleep`, not
    summed from the intended delays -- a stubbed sleep must read as zero and
    a real one overshoots) alongside `waited_s`, and exposes
    `open_s = waited_s - slept_s`. `budget_frac` is now `slept_s / budget_s`
    -- a sleep against a sleep budget -- and stays `None` only when there is
    no budget, so 0.0 now means the real statement "the ladder existed and
    was never entered". The block adds `slept_s_max`, `slept_s_total`,
    `open_s_total` and `contended_n`; the sweep line and the atlas lines
    print the two costs apart. NO BUDGET RE-SIZED: `budget_frac_max` is the
    tripwire, per #70, and the 09-24 06:10Z sweep is the first run whose own
    split is readable. 5 tests, red-verified against the old semantics
    (suite 1592 -> 1597).

79. **2026-09-23 -- the retry class that actually fires in production was
    the one publishing only its count.** The 09-21 fix (#73) split
    `http_retries` into `transport`/`gateway`/`rate_limit` and gave the
    transport/gateway ladder a `walk_budget_frac`. It gave the 429 ladder a
    counter and nothing else, and the first 48h of production readings say
    that is backwards. **Measured 2026-09-21..23, 421 breadth cycles: 19
    spent rate-limit retries (12 at 1, 7 at 2) against 1 transport and 1
    gateway all window.** The class with the budget fraction fired twice;
    the class with only a count fired nineteen times.
    **AND THE COUNT IS AMBIGUOUS IN EXACTLY THE WAY THE FRACTION EXISTS TO
    RESOLVE.** The transport allowance is per WALK, so its count and its
    consumption carry the same information. The 429 allowance is per
    REQUEST -- `_get_with_429_retry` builds a fresh 4-attempt loop for every
    page and `get_markets` walks up to 10 of them -- so `rate_limit: 2` is
    either ONE page at 2 of its 3 allowed retries, one 429 from raising and
    killing the cycle, or TWO pages at 1 of 3, which is not close to
    anything. Seven cycles read 2 this window and nothing on the box can say
    which they were. The 429 branch also printed NOTHING: the 2
    transport/gateway retries each left a journal line naming what was left,
    the 19 rate-limit retries left zero lines, which is the other half of
    why the hole survived a pass aimed at it.
    **RULE: when a fix gives a family of ladders one observable, check the
    observable against EACH ladder's concurrency unit, not against the one
    it was written for. `spent/budget` is a different quantity per walk than
    per request, and the sum over requests is not a consumption of
    anything.** The corollary is a ranking rule: instrument by MEASURED
    firing rate, not by which class the fix was chasing -- #73 was written
    for a 504 seen once and shipped its best observable to that class.
    Fix: `_get_with_429_retry` tracks the worst single request's share of
    its own allowance (`RATE_LIMIT_TRIES - 1`, since the last attempt raises
    rather than retries) into `kalshi.rate_limit_budget_frac()`, reset with
    the counts; `collector.breadth` publishes it as `rate_limit_budget_frac`
    beside `walk_budget_frac`, deliberately NOT folded into it -- the two
    allowances share no denominator. THE WORST REQUEST, NOT THE MEAN: a mean
    over pages falls as the walk deepens, so it would report the walks with
    the most chances to exhaust as the safest. The 429 branch now prints a
    WARNING naming the REQUEST's remaining allowance, matching the other two
    ladders. NO BUDGET RE-SIZED, per #70. 6 tests, red-verified four ways
    (worst-tracking removed; a mean substituted for the max; the print
    removed; the field unpublished) -- suite 1597 -> 1602.

    **POSTSCRIPT, same pass -- the deferral attached to this fix was itself
    unverified.** The commit shipping #79 declined to promote, on the stated
    ground that `collector/venues/kalshi.py` is in the SHADOW daemon's
    closure and `hyxlab-shadow` is pinned to old code until the 09-27 panel
    re-read. Both halves of that were wrong and one command says so:
    `daemon_imports.py intersect simulator.shadow` over the change set is
    EMPTY, and `promote.sh`'s shadow restart predicate is
    `^(simulator|strategies|hyxlab)/`, which a `collector/`-only change
    cannot match. The true cost of promoting was one `hyxlab-stream`
    restart. **RULE: the closure guard is cheap and exact, so a promote
    DEFERRAL has to clear it exactly like a promote does. A deferral is a
    claim about the import graph, and reciting which daemon is currently
    pinned is a claim about the SCHEDULE -- the two feel alike and only one
    of them is checkable.** The asymmetry is what hides it: deferring looks
    like the conservative default, so the reasoning behind it is not asked
    for the evidence that shipping would have to produce. Promoted the same
    pass once measured; shadow never restarted, panel run intact.

80. **2026-09-23 -- the endpoint where this exchange's 429s actually land
    has no retry ladder, no counter, and the safety net named in its
    comment had never been checked. And the biggest consumer of every
    other ladder published nothing at all.** #79 closed the gap between a
    retry class's count and its consumption. The sweep of that fix asked
    which OTHER observables are shared by ladders with different
    concurrency units, and the answer indicted the instrument's placement
    rather than its arithmetic.
    **MEASURED FIRST, in one journal scrape nobody had run: `hyxlab-sweep`,
    2026-09-07..23, 714 trade-tape 429s -- ~42 per run, EVERY run, 17 runs
    for 17 days.** Against which the richest breadth window ever recorded
    is 19 retried 429s per 48h. `collector.breadth` is a 3.5-second oneshot
    publishing four retry fields; `collector.sweep` is a 10.5-hour run over
    ~3,700 series driving every multi-request loop in the Kalshi client,
    and it published none. It did not even reset the module counters, so
    they spanned every run since the process model was written.
    **DEFECT 1: THE TRANSPORT LADDER'S CONCURRENCY UNIT WAS SET BY KEYWORD
    OMISSION.** The module comment states the policy in so many words --
    "Retries are budgeted per WALK, not per request, and this is why" --
    and computes a marginal bound from it: "2x30s reads + 2s + 4s backoff =
    66s". `get_markets` threads one `_TransportBudget` through its pages.
    `get_markets_ascending`, `get_markets_by_tickers` and `get_candles`
    each got a FRESH budget per request, because `transport_budget=` had a
    default and they did not pass it. Three of four loops silently ran a
    unit the policy above them denies, and the 66s bound is off by their
    request count. **RULE: a parameter whose default SELECTS A CONCURRENCY
    UNIT must not have one.** Which unit is right is a per-loop judgement
    (here, per-request is correct for all three: the window-narrowing probe
    discards its own attempts, and candle chunks are stitched, not
    retried). What is never right is choosing it by not typing it.
    **DEFECT 2: `get_trades` CALLS `sess.get` DIRECTLY, so every counter in
    the module is structurally blind to the class that fires most.** Same
    shape as the 08-02 markets-page hole and the 09-08 transport hole: the
    ladder exists, and one endpoint is outside it.
    **VERIFIED, NOT ASSUMED -- and the verification is what set the fix.**
    The `except` arm carries a comment: "hyxlab-tradepass.timer's daily
    retro-pass is what actually catches it". Never checked in 17 days of it
    firing. It HOLDS: of the 714, **670 carry a `trades_swept` row**, the
    44 that do not had all closed within 3 days (normal oldest-first
    tradepass lag, far inside the ~64d retention clock), and the recovered
    cohort is **82.4% `empty` against an 86.5% control** over the same
    close-time window -- so the recovery is real capture, not a cosmetic
    row. That is why this pass shipped a COUNTER and not a ladder: the
    population is recovered, and adding retries would spend wall-clock on
    a fault the archive already absorbs.
    Fix: `transport_budget` is required and keyword-only, each site naming
    its unit and why; `_TRANSPORT_WORST_FRAC` recorded inside
    `_TransportBudget.take()` (a per-request budget is discarded the moment
    its request returns, so a reduction computed by the caller reads the
    survivors only) and exposed as `transport_budget_frac()`;
    `rate_limit_unretried` counted in `get_trades` and published OUTSIDE
    `total`, because a 429 nobody retried spent no allowance and folding it
    in would report 714 faults as 714 recoveries; `collector.sweep` resets
    the ledger per run and prints it beside `attach_wait`. Never
    `retries / TRANSPORT_TRIES` -- that is a sum over thousands of budgets
    divided by ONE budget's denominator, and it is correct in breadth only
    because `fetch_universe` walks exactly once. NO BUDGET RE-SIZED (#70),
    no behaviour changed. 5 tests, each red-verified by reverting its
    target; suite 1602 -> 1607.

81. **2026-09-24 -- the same two questions, asked of the OTHER venue's
    client: one loop has a ladder, three have counters, and the class that
    fires eighty times a run was outside both.** Classification: instrument
    blindness (same family as #78/#79/#80). #80 closed with an explicit
    open item -- `get_trades` was now counted, but `poly_sweep`'s client had
    been asked neither question. Asking them found a bigger population than
    the one that motivated the question.
    **THE THREE LOOPS, AND THEIR UNITS.** `iter_markets_by_volume` has a
    4-attempt ladder whose unit is one PAGE (allowance 3; the trailing
    `None` falls through to the restart path instead of retrying), and a
    chain-restart budget whose unit is one WALK. `prices_history_range`
    loops chunks with no ladder, and raises into `sweep`'s per-market
    `except`. `trades_tail` loops offsets with no ladder AND does not raise:
    a non-list body `break`s and returns the prints it has, which the sweep
    archives as though it were the whole tail.
    **MEASURED: 1,356 early stops over 2026-09-01..23 of the
    `hyxlab-poly-sweep` journal -- 1,099 HTTP 429, 257 HTTP 408, ~80 per
    run, every run -- while the same runs' `done:` line reported `errors`
    between 1 and 8.** 687 of the 1,356 came back with ZERO prints, so the
    market contributed nothing that run. The counter the operator actually
    reads was off by two orders of magnitude on this class, because the
    class never touched it.
    **VERIFIED, NOT ASSUMED -- and again the verification set the fix.**
    The absorber here is the next day's sweep, which re-fetches the tail
    from offset 0. It HOLDS: of 1,297 distinct markets, **1,239 stopped
    early on exactly one day, 57 on two, 1 on three** -- no market is
    starved, so the fault is venue noise the daily re-sweep re-collects,
    not a systematic hole. The one bound is the documented 3,000-print cap,
    and that binds on **74 of 140,975 market-days (0.052%)**, archive-
    measured. So, exactly as in #80: a COUNTER, no ladder, and NO BUDGET
    RE-SIZED (#70). Retrying here would spend wall-clock on a fault the
    archive already absorbs.
    Fix: a ledger in `collector/venues/polymarket.py` mirroring kalshi's
    names -- `keyset_page` (the only class that SPENDS an allowance, so the
    only term in `total`), `keyset_restart`, `tail_truncated` and its
    strictly-worse subset `tail_truncated_empty`, all three published
    OUTSIDE `total`. A restart's unit is the WALK and a page retry's is the
    PAGE; summing them is arithmetic over two denominators that share
    nothing, the #79 error. `keyset_budget_frac()` records the WORST page's
    share inside the page loop -- a per-page allowance is gone the moment
    the page returns, and a mean over pages falls as the walk deepens,
    reporting the walks with the most chances to exhaust as the safest.
    `poly_sweep` resets the ledger per run (module counters otherwise span
    every run in the process -- the bug #80 found in kalshi's) and publishes
    it in `done:`, alongside `error_classes`, which splits the single
    `errors` integer that had been carrying 107 `HTTPError` and 4
    `ConnectionError` under one name. No behaviour changed: `trades_tail`'s
    unguarded `resp.json()` was left alone deliberately, since 23 days of
    journal show no `JSONDecodeError` -- instrument first, and let the
    reading choose the next change. 8 tests, six red-verified by reverting
    their target (counter removed; tail folded into `total`; mean
    substituted for worst page; restarts folded into `total`; sweep's reset
    removed; ledger unpublished). Suite 1607 -> 1615.

82. **2026-09-24 -- the delta frame was parsed against the venue's DOCS and
    never against the wire, so 78 days of polymarket book capture holds
    242,828,734 rows and not one delta.** Class: `unverified-claim` +
    `vacuous-assertion` -- the same pair as #12 and #77, here about a WIRE
    FORMAT. `collector/venues/polymarket_ws.py` read `obj["changes"]` with
    a frame-level `asset_id`, per a docstring headed "Verified live
    2026-07-06". The live wire (re-probed 2026-09-24, 412 frames in 90s)
    sends `price_changes`, with `asset_id` on each ENTRY and none on the
    frame -- one frame spans both legs of a market. So `obj.get("changes")
    or []` was empty for every delta ever received, and `_parse_one`
    returned `([], [])`: **no row, no counter, no log.** Archive: 07-08 ->
    09-24, 242,828,734 poly `book_events`, `kind='delta'` count **zero**.
    **WHY IT SURVIVED 78 DAYS -- three independent silencers.** (1) The
    unit test `test_poly_price_change_carries_absolute_size` was written
    from the same docstring, so it pinned the shape the server has never
    sent and passed green the whole time. (2) Kalshi's parser has written
    `kind='void'` rows since 2026-07-30 for exactly this hazard -- its own
    comment says "a new frame type silently swallowed here would otherwise
    just thin the book capture" -- and polymarket had no equivalent. (3)
    QA's `void frames are known types` check was scoped `venue = 'kalshi'`,
    so even a void row would not have been read. A device invented for one
    venue and not carried to the other leaves the second venue in the state
    the first was in before the fix.
    **THE ARCHIVE DAMAGE IS REAL AND BOUNDED, AND THE BOUND WAS CHECKED,
    NOT ASSUMED.** What survives is only the reconnect/refresh `book` seed,
    ~35 frames per token per day: of 49,534 poly trades over 14 days, just
    **6,728 (13.6%) have a book frame within 2s** -- median wait to the
    next frame 26s, p90 1,397s. A trade removes liquidity, so a book stream
    carrying its own changes would follow every one within milliseconds.
    Poly L2 before 09-24 is a sparse stale image, not a stream, and no
    absorber exists -- unlike #80/#81, where the next day's sweep re-fetched
    what was dropped. **So this pass shipped the FIX, not a counter**: the
    opposite verdict from the two passes before it, and the same rule
    produced both -- verify the absorber first, and let the answer choose.
    Blast radius is nil for conclusions: `simulator.capabilities` already
    declares polymarket `INDEPENDENT_NO_BOOK` and `simulator.bookreplay`
    raises `NotImplementedError` on any non-kalshi event, so no verdict
    ever read this table.
    **SECOND DEFECT, SAME ROOT.** The reply to the daemon's idle `PING` is
    the bare text `PONG`; `parse_message` fed it to `json.loads`, which
    raised through `poly_books`' read loop into the reconnect handler.
    **802 `JSONDecodeError` reconnects in 24 days of journal -- the largest
    poly-books fault class by 9x** (next: 46 `ConnectionClosedError`), each
    one tearing down the connection and writing a coverage gap. The
    keepalive meant to hold the socket open was what kept closing it. The
    old `return [], []` even carried the comment "tick_size_change / PONG /
    unknown", naming a frame that could never reach that line.
    **THIRD CLAIM, RE-TESTED BECAUSE THE OTHER TWO FELL.** "size is the NEW
    ABSOLUTE size, not a signed change" is the one part of the 07-06 note
    that held -- and the obvious witness does not prove it: scoring both
    readings against the server's own `best_bid`/`best_ask`, carried on
    every entry, gives **1730/1730 for BOTH**, because a top-of-book
    witness only sees which prices are non-empty and the two readings agree
    on that until a level empties. The discriminating test replays 150s of
    live deltas from a seed book, then opens a second connection for a
    fresh server `book`: 2,068 deltas (622 of them `size: 0`) over 96
    assets, **absolute-replace reproduces 944/948 touched levels (99.58%),
    signed-add 138/948 (14.56%)**. A witness that cannot separate two
    readings is not evidence for either -- that is the trap #77 named, met
    again here.
    Fix: parse `price_changes` with the per-entry `asset_id` (frame-level
    only as fallback); name `PONG` in `KEEPALIVE_REPLIES` so it returns
    empty while ANY other non-JSON text still raises loudly; and give
    polymarket kalshi's void device -- every frame that archives no level
    and no trade writes `kind='void'` with `side` = the frame's
    `event_type`, including an empty `book` ladder and an empty
    `price_changes`. `streamd` counts `poly_void` APART from `poly_events`
    (folded in, a frame type the parser stopped understanding would read as
    capture -- the exact failure being fixed). QA's void check is now
    per-venue with a per-venue benign set, and **`price_change` is
    deliberately NOT benign for polymarket**: a delta frame that archives
    no level is a parse failure until proven otherwise, which is the single
    reading that would have gone red on day one. Rule: **a wire-format
    docstring is a claim about a server, and only a capture of that server
    verifies it -- a unit test built from the same docstring tests the
    docstring.** Suite 1615 -> 1620 (3 parser + 2 QA).

83. **2026-09-24 -- the void device catches a frame the parser stopped
    UNDERSTANDING; nothing caught one it understands WRONGLY, and #82's own
    third claim was exactly that.** #82 shipped polymarket the void device
    and widened QA's void check per venue. Both read a STRUCTURAL failure:
    a frame that archives no row at all. Neither can see the other half of
    what #82 had to decide. Its third claim -- `size` is the new ABSOLUTE
    size, not a signed change -- was a choice between two readings that
    both archive a level, a side, a price and a plausible quantity. Read it
    the wrong way and every row is present, every void count stays zero,
    the seq check stays green (polymarket carries no sequence number at
    all), and the book is silently wrong. The measured gap between the two
    readings was 99.58% vs 14.56%; nothing standing in the repo could have
    told them apart.
    **THE ORACLE WAS ALREADY IN THE ARCHIVE AND FREE.** `streamd` re-seeds
    each polymarket token with a full `book` frame ~35x/day, so every
    consecutive snapshot pair is a stated end state: replay the deltas
    between them from the earlier image and compare to the later one.
    Measured over the first 5.6h of capture after #82 went live -- the
    whole history there is, because the table held ZERO deltas before it --
    **446 gap-free intervals over 100 tokens, 48,102 levels, 2 disagree,
    444 intervals exact (0.99996)**. The 8 further mismatches the raw query
    showed were all reconnect-spanning and the gap exclusion drops them;
    the 2 survivors are the venue's own snapshot/delta race, which no
    ordering key can resolve because polymarket sends no sequence number.
    **THE CLASS SWEEP CAME BACK NEGATIVE, WHICH IS ALSO A RESULT.** Kalshi
    cannot have this check: it re-seeds only on SUBSCRIBE, so every
    consecutive snapshot pair spans a reconnect by construction -- 4,266
    delta-carrying pairs in the same 24h, **zero** gap-free. The oracle is
    unavailable there, not missing. Kalshi instead has a sequence number
    and signed deltas, so loss and over-subtraction are both already read;
    polymarket has neither, which is why the venue with no seq is the one
    that gets the replay oracle.
    Fix: QA check `poly deltas replay to the next snapshot`, floor
    `POLY_REPLAY_MIN_AGREE = 0.99` -- three orders of magnitude below the
    measured 0.99996 and two above the 0.1456 the WRONG parse scores, so it
    cannot be tuned to noise. Intervals a coverage gap touches are skipped
    (the deltas that would close the book were never received), and
    intervals carrying NO delta are skipped too: 200 idle levels beside one
    wrong delta interval read 0.995, over the floor, so counting them lets
    a dead feed hold the check green in exactly the way 78 days of #82 did.
    A window with deltas but not one snapshot PAIR fails outright -- that
    is the seeding itself dying, and it must not read as a pass. Rule: **a
    check that reads whether a frame PARSED is not a check that it parsed
    CORRECTLY. When two readings of the same field both produce plausible
    rows, only the venue's own restatement of the end state can separate
    them -- find the free oracle before choosing the threshold.** 5 tests,
    each red-verified by reverting its own target (floor removed; gap
    exclusion removed; delta-free intervals counted; no-oracle guard
    removed; last-write-wins replaced by a signed sum). Suite 1620 -> 1625.

84. **2026-09-24 -- the counter added to retire a journal scrape could not
    retire it: the fact was per-market and per-depth, and a count discards
    both.** `collector/venues/polymarket.py` declines a retry ladder on
    `trades_tail` by an explicit, documented decision -- ~80 early stops a
    run (measured 81% HTTP 429, 19% HTTP 408) are absorbed because the next
    daily sweep re-fetches the same tail from offset 0. The ledger comment
    said the `tail_truncated` counter was published "so the absorber can be
    re-checked from the box instead of a journal scrape." It could not be.
    The absorber's claim is that the ARCHIVED tail ends up holding more
    prints than the truncated pass returned -- a statement about one market
    and one depth -- and the published count keeps neither the market nor
    the depth. Re-checking it this pass still cost a 1,358-line journal
    scrape plus two archive queries, which is exactly the cost the counter
    was added to remove. The original justification was also weaker than it
    read: "1,239 of 1,297 markets stopped early on exactly one day" is a
    histogram of DATES and establishes that a later sweep RAN, never that
    it went DEEPER; a sweep that re-visits a market and truncates again, or
    re-visits and archives nothing new, satisfies the date argument and
    falsifies the absorber. Measured directly instead, over all 1,299
    distinct markets ever logged stopping early: 1,296 hold strictly more
    archived prints than their deepest truncated pass, 3 hold exactly as
    many, ZERO hold fewer -- including all 351 that returned no prints at
    all on an already-CLOSED market, the cohort with no live tape left to
    refill it. The decision survives; what changed is that it now rests on
    a measurement. Fix: archive the stops as ROWS (`poly_tail_stops`:
    market, when, prints reached, status) and re-run the measurement in SQL
    daily (`qa.qa_poly_tail_absorbed`). A stop inside a 48h grace -- two of
    the ~15h sweep cycles -- is EXCLUDED rather than passed, because the
    next sweep has not run and the archive holds no evidence either way;
    passing there would make the check loudest exactly where it knows
    least. The rows ride in the flush batch instead of being drained at the
    client, so a failed flush retries the row rather than archiving a short
    tail with no record that it was short. Falsified in passing: the
    guard's own comment claimed "error object with HTTP 200" -- the
    statuses are 429 and 408. Rule: **before publishing a counter to
    retire a manual check, write down the query the check will become and
    confirm the counter's SHAPE can answer it. A tally cannot settle a
    per-entity claim, and a distribution of when something happened cannot
    settle a claim about how much of it was recovered.** 12 tests (4 client
    + 8 QA); three repo registries (STAMP/WITNESS, UNREAD's now-dead
    `trades` exemption, the writer-lock mutator set) were caught unprompted
    by the meta-tests. Suite 1625 -> 1638.

85. **2026-09-25 -- the check written to test the absorber could only ever
    fail on the one reading that is not a hole.** #84 shipped
    `qa.qa_poly_tail_absorbed` to re-run the absorber measurement in SQL
    daily: a polymarket market that truncated its trade tail must end up
    holding MORE archived prints than the truncated pass returned, and
    `archived <= worst` is a FAIL. But the truncated pass ARCHIVES the
    prints it did get, and nothing in this repo deletes from `trades`
    (grepped: the only `DELETE FROM` in the packages is `schema_meta`), so
    `archived >= worst` holds STRUCTURALLY. The strict half of that
    comparison is unreachable, and the ONLY verdict depth can ever produce
    is equality -- on which the check fails. Measured over the whole
    recorded population (1,299 markets, 2026-09-06..24 of the journal):
    3 markets sit at exactly equal depth, worst 500 and archived 500, and
    every one of them was re-visited by 1-2 later sweep runs that found the
    same 500 prints. `prints` is always a multiple of the 500-row page --
    the loop `break`s on a short page, so only a full page can be followed
    by the request that errors -- so a tape of exactly 500 ends there and
    what got the 429 is only the request that would have CONFIRMED the end.
    Nothing was lost in any of the three. The check as shipped would have
    gone red on its first judged reading, on three healthy markets, for the
    one reason it could go red at all; and the hole it was written to catch
    -- a tape that was longer and was never completed -- produces the very
    same equality, so depth cannot tell them apart in either direction.
    **The oracle was already in the archive, for the second pass running.**
    `poly_sweep` writes one `poly_market_stats` row per ENUMERATED market
    per run, sharing that run's start instant, appended before the tail
    fetch; a row whose `ts` is after the market's LAST stop is a run that
    came back and did NOT truncate it, because if it had, that stop would be
    the last one. Fix: absorbed = deeper, OR equal and re-visited by a later
    run. Stranded (equal, never re-visited) is the reachable hole and reads
    0 of 1,299 today; a shallower tape is reported apart, since its remedy
    is unrelated. The comparison must be against the LAST STOP and not the
    run that produced it -- the sweep takes ~15h, so a stop's wall clock is
    always hours AFTER its own run's start instant, and a naive `ts > stop`
    at run granularity reads every truncating run as its own absorber.
    Separately, #84's population was journal-only and the journal had
    already rotated away everything before 09-06, so
    `collector.poly_tail_backfill` recovers the 1,358 stops before they
    expire: 16-char prefixes resolved against `markets` with ambiguous and
    unmatched ones REPORTED AND DROPPED rather than guessed, an unreadable
    marker line refusing the whole run (#82), and stops at or after the live
    recorder's first row skipped so journald's second-resolution stamps
    cannot sit beside the recorder's microsecond ones as near-duplicates
    that the (market_id, stopped_at) key will not dedup. Rule: **before
    shipping a check, ask which of its verdicts are REACHABLE. A comparison
    whose strict half is excluded by an invariant is not a test of the claim
    -- it is a test of the invariant, and it will fire on the boundary case
    instead. Derive the failure set on real data BEFORE the first scheduled
    run, not from the first red.** 12 tests, each red-verified by reverting
    its own target; the writer-lock meta-test caught the new write site
    unprompted. Suite 1638 -> 1650. First live reading, with the recovered
    history: `PASS -- 1218 truncated market(s) past the 48h grace all
    absorbed -- 1215 out-fetched (thinnest margin +4 prints), 3 re-visited
    by a later run at the same depth`.

86. **2026-09-25 -- two standing QA checks had never once been driven red,
    and nothing in this repo could tell.** #85's rule was to ask, before
    shipping a check, which of its verdicts are REACHABLE. Asked of every
    check in `collector/qa.py`, the answer needs evidence rather than
    reading: a FAIL arm is demonstrably reachable when something has
    reached it. Measured by wrapping `collector.qa.check` for one whole
    suite run (1,650 tests) and recording every verdict it emitted. 25
    production checks reached a verdict and **two of them had never been
    failed by any test in the repo: `kalshi mirror invariant` (55 greens,
    0 reds) and `trade price/qty domains` (29 greens, 0 reds)**. Both are
    invariant tripwires over data this project does not produce -- the
    venue's own quote fields, the firehose's own prints -- which is exactly
    the class whose query can match nothing at all (a renamed column, a
    `venue` filter that never matches, a window that excludes everything)
    and read green forever with nobody the wiser. They are also the class
    with no natural red: production has never violated either invariant, so
    the check has never been exercised by the thing it watches, and the
    suite was the only place it could be. Probed directly, both DO go red
    (`no_ask=0.99` against `yes_bid=0.44` prints `FAIL kalshi mirror
    invariant -- 1 violations`; a `StreamTrade` at price 0.0 / qty 0.0
    prints `FAIL trade price/qty domains -- 1 bad rows in window`), so this
    was an UNPROVEN verdict and not a dead one -- but that distinction was
    unavailable until somebody spent the ten minutes, which is the defect.
    Fix: the two red tests, each written through the PRODUCTION writer
    (`Store.insert_snapshots`, `StreamStore.append_trades`) rather than a
    raw INSERT, because the reachability question worth asking is whether a
    writer can produce the state; plus the audit that found them, made
    standing. `tests/verdict_audit.py` records every verdict the suite
    reaches and `pytest_sessionfinish` fails the session when a name seen
    GREEN was never seen RED. The asymmetry is deliberate: a red-only name
    is a mutant test doing its job, while a check that greens the morning
    run and has never been shown capable of anything else is a claim nobody
    has tested. It reports from `sessionfinish` because the evidence is not
    complete until the last test has run, and it declines any session that
    selected, deselected or reordered -- a partial run would indict every
    check it did not reach. Declarations must name a test file that exists
    and are reported STALE the moment the session stops agreeing with them.
    Rule: **a check whose FAIL arm nothing has ever reached is an untested
    claim, and "the suite is green" is precisely what it looks like. Derive
    reachability from EXECUTION rather than from reading the source, and
    keep deriving it -- the next check ships green too.** Stated limits, in
    the module: this does not claim the red arm fires on the RIGHT input,
    nor that the state a test built is one a writer can produce (#85 would
    have passed this audit), and it is satisfiable by calling `qa.check`
    with a production name directly. It is a floor under the mutant tests,
    not a substitute for them. 26 tests; the audit itself red-verified by
    disabling the two new reds and watching a 1,674-green session exit 1
    naming both. Suite 1650 -> 1676.

87. **2026-09-25 -- the memory cap that would have saved the box was
    never declared, and the mechanism that needed it tested green
    throughout.** At 10:00Z `hyxlab-qa.service` reached **48.1 GiB anon**
    and the kernel's **global** OOM killer answered: `constraint=
    CONSTRAINT_NONE, global_oom`, **21 kills across 10 unrelated
    services** -- prometheus (x2), prometheus-config-reloader (x4),
    alertmanager (x2), redis-server (x2), argocd-repo-server (x2),
    argocd-notifications (x2), local-path-provisioner (x2),
    node_exporter, gpg-agent, tini (x2). QA itself was killed **last**,
    71 s after it invoked the OOM killer at 05:00:22 CDT, because the
    k8s besteffort pods sharing this box advertise `oom_score_adj=1000`
    and are chosen first regardless of size -- 10-27 MB each. The one
    thing on the box that was actually eating it had the lowest score in
    the room. Root cause: `hyxlab.memcap` exists to prevent exactly this
    -- it sizes DuckDB's `memory_limit` from the cgroup instead of from
    host RAM (EXP-1374, written 2026-08-26 after `hyxlab-stream` was
    OOM-killed by its own 2G cap) and `hyxlab.store` applies it at every
    connect chokepoint -- and it is documented as, and is, a **no-op
    where no cap is declared**: `duck_memory_limit()` returns None so an
    uncapped box keeps DuckDB's own default. `hyxlab-qa.service`
    declared no `MemoryMax`, no ancestor slice declared one, so QA
    opened the 26 GB stream archive believing it owned 80% of the box =
    48.2 GiB, and the poly delta-replay check -- reading a full 24 h for
    the first time, 2,428 intervals, exactly as the 09-25 02:35Z status
    page predicted it would -- took 48.1 of them. **The mechanism was
    green in ten tests the entire time, and one of them,
    `test_no_cgroup_cap_leaves_duckdb_alone`, certifies the OFF state as
    correct behaviour.** It asks whether the no-op no-ops. It never asks
    whether production is in it -- and it could not, because the
    precondition lives in a systemd unit file that no Python test
    opened. Measured against the offending query on a read-only attach,
    DuckDB limit pinned by hand: 1.8 GiB -> `OutOfMemoryException`,
    refused cleanly; 2.7 GiB -> 3.44 G peak RSS, 31.8 s; 3.7 GiB ->
    4.36 G, 35.2 s; 5.5 GiB -> 6.19 G, 35.6 s; all three returning the
    **identical** answer with **zero** spill, and ~48 GiB -> dead box.
    Wall time is FLAT across a 2x range of limits and peak RSS tracks
    the limit at ~limit + 0.7 G: the extra 42 GiB bought nothing at all.
    That is EXP-1374's finding restated -- **the limit is not a budget
    the work fits into, it IS the footprint** -- and the fleet shows the
    same thing in aggregate: the one batch unit that did declare a cap,
    `hyxlab-divergence` at 8G, runs at p50 1.9 G / max 4.2 G, while
    every uncapped batch unit runs at p50 11-18 G. They are not doing
    more work; they are being handed a bigger buffer and filling it.
    Fix: `MemoryMax=12G` on the QA unit (DUCK_SHARE=0.5 -> a 6 G DuckDB
    limit, ~2.2x the measured floor), and `tests/test_unit_memory_caps.py`
    to make the precondition standing -- units DISCOVERED from
    `scripts/systemd/`, "opens a DuckDB" answered by walking the
    entrypoint's real import graph rather than by an enumeration that
    cannot fail when a unit is added, and the seven still-uncapped
    DuckDB units held in an `UNCAPPED` debt list that cannot outlive its
    debt (an entry must name a unit that is really uncapped and really
    reaches an attach, so paying one off deletes its line). A vacuity
    guard asserts the walk still finds the unit that actually died.
    Rule: **a guard that is correct-when-off is not a guard until
    something checks that production turned it on, and the switch is
    usually in a file the guard's own tests cannot see. Test the
    PRECONDITION where it lives, not the mechanism where it is
    convenient.** Also: `OOMScoreAdjust` orders victims, it does not
    bound a blast radius -- the 2026-07-20 tuning ranks hyxlab units
    against each other, which says nothing when hyxlab IS the pressure.
    Only a cgroup cap turns a global OOM into a kill of the offender.
    5 tests, each red-verified by reverting its own target. Suite
    1676 -> 1681. Verified end-to-end: QA re-run under the cap finished
    in 74 s, `Result=exit-code` not `oom-kill`.
