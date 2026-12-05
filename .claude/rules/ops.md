# Shell / Process Ops

- Never `pkill -f` / `pgrep -f` a pattern that appears in your own
  command line — the harness wraps commands in `bash -c`, so the
  pattern self-matches and kills your own shell (mistakes #4, #11).
  Use a bracket class (`sim[u]i`), or kill by a PID you hold.
- Long-running background jobs: `python -u`, harness-tracked tasks
  only — never nohup chains without captured output (mistakes #5).
- A job meant to OUTLIVE the turn must be a `systemd-run --user`
  transient unit (journald-captured, session-independent). Harness
  background tasks die with the session — the 08-04 drain died
  silently at launch this way (mistakes #19). Verify liveness by
  querying the job's persisted state (DB rows, journal), never by
  trusting that it was started.
- Multi-hour DuckDB writers exist (poly sweep 15.5-17.4h wall, 930-1042 min over 17 done lines 09-27..10-14, median ~966; 10-05 absent = the boot abort; since 2026-10-17 QA reads every done line against a 17.5h wall budget, `qa.BATCH_RUN_BUDGET_H`; 10-18 ran 17.57h = FAIL; since 2026-10-19 the sweep skips the fetches for markets a prior run archived as resolved -- 67% of the enumeration, 74% of its requests -- so the band was re-measured on 2026-10-21 from the first three skip-era done lines, 420-463 min / unit walls 7.00-7.72h, one incident-inflated: the budget is 8.0h, and the 10-18 line keeps failing it until it ages out on 10-25; 10-22 ran 486.3 min / 8.17h = FAIL, the excess entirely the #131 repair's 322 extra `closed_fetched` markets at ~5.0 s each, so the constant stands and the QA breach line now carries the done line's segments, mistakes #132). Sim-side readers
  degrade + retry lazily; never wait on the archive lock in a loop.
- Ad-hoc queries on ANY live DuckDB (hyxlab.duckdb, hyxstream.duckdb,
  hyxshadow.duckdb) MUST connect read-only (`hyxlab.store.connect_retry`
  or `read_only=True`). A default read-write connect takes the writer
  lock and made the shadow daemon crash mid-persist, ending a 1d20h
  run (mistakes #20).
- A daemon that OWNS a DuckDB file (streamd -> hyxstream.duckdb, shadow
  -> hyxshadow.duckdb) must take `hyxlab.lockid.db_owner_lock_or_reason`
  and exit 75 when refused. DuckDB's own file lock is held only for the
  duration of each write burst, so it excludes nothing between them: two
  copies interleave duplicate rows into tables with no key and no dedupe
  (EXP-1372, measured). Never start a second copy by hand to "check"
  something — the archive is unrecoverable.
- Never attach DuckDB with a bare `duckdb.connect` outside
  `hyxlab/store.py`. Use `connect_retry`/`open_retry`/`Store`, or
  `hyxlab.store.duck_connect` when the site hand-rolls a retry budget,
  degrades on error, or owns the file. A bare attach inherits DuckDB's
  DEFAULT spill directory, `<db>.tmp`, which is shared by every process
  that opens the file and whose temp files carry no pid: two spilling
  processes there SIGSEGV or read each other's blocks as their own data
  (EXP-1373, measured — the same pair with separate directories is
  clean, every time). Two readers of one archive are legitimate and take
  no lock, so no lock covers this; the kernel gives each connection
  `<db>.tmp/pid-<pid>` instead. Never pin `temp_directory` to a constant
  path — that is the bug with a name on it.
- `MemoryPeak` on a cgroup-capped unit is NOT the process's footprint.
  `memory.max` charges the PAGE CACHE the unit's own reads pull in, and
  the kernel reclaims that rather than killing, so a healthy daemon doing
  heavy file I/O reports `MemoryPeak` == its cap forever. Measured
  2026-08-27 on `hyxlab-stream` (cap 2G): `MemoryPeak` 2,147,500,032,
  `MemoryCurrent` 1.08 GiB, `memory.stat` anon 68 MiB / file 839 MiB. The
  health signal is `memory.events` — `oom_kill 0` with a large `max`
  count is reclaim, not death; `oom_kill > 0` is the kill. Read the
  cgroup, never `MemoryPeak` alone.
- A daemon's shutdown path is production code only if the signal that
  actually stops it reaches that path. systemd stops a unit with
  SIGTERM, and Python's default disposition for SIGTERM is the OS one:
  terminate at once -- no `finally`, no `atexit`, no context-manager
  `__exit__`. `collector.streamd`'s final drain, commented "never lose
  buffered events", was reachable only from Ctrl-C and `--smoke` and had
  run ZERO times in production (mistakes #54; 14 days of journal, 4
  starts, 0 shutdown lines). Before writing cleanup into a `finally`,
  name the signal the supervisor sends and install a handler for it --
  then prove it by grepping the journal for the line that path prints.
  Absence of that line is the whole proof. SIGKILL and a cgroup OOM kill
  skip every one of these regardless, so cleanup that must survive those
  belongs on disk, not in a handler.
- "Single writer" has to name its concurrency UNIT. The daemon-owns-the-
  file rules above (EXP-1372 lock ID, EXP-1373 spill directory) exclude a
  second PROCESS and prove nothing about the threads inside the one
  legitimate owner. `streamd` ran its shutdown drain CONCURRENTLY with a
  periodic flush on one `StreamStore`, because `run()`'s `finally` cancels
  the flusher task and cancelling a task awaiting `asyncio.to_thread`
  returns in 0.00s while the worker thread keeps running (joined only at
  interpreter exit). Measured: 400 sidecar rows archived as 800, and a
  60-row `spill_all` deleted by the in-flight flush's post-commit unlink --
  absent from archive, sidecar and buffer, with the gap rows that would
  have marked the hole in the same lost batch (mistakes #62). So: a
  buffered writer takes its OWN lock across every buffer/sidecar mutation,
  a shutdown path acquires that lock across its decision AND the write it
  leads to, and it waits with a bound charged against the supervisor's stop
  budget -- never `cancel()` as a synchronisation primitive.
- A cleanup handler that RUNS is not a cleanup handler that FINISHES.
  systemd SIGKILLs a unit `TimeoutStopSec` after SIGTERM, so a shutdown
  path has a row budget, not just a code path. `streamd._final_drain`
  flushes at a measured 7,100 rows/s against an unbounded sidecar (a 7h
  wedge is 6.3M rows, ~890s) while the unit inherited systemd's 90s
  DEFAULT -- the deadline was not written down anywhere in this repo.
  Losing that race is worse than declining it: SIGKILL lands after
  `flush()` has moved the buffers into locals, skipping the `except` that
  restores them and the spill that would have saved them (mistakes #61).
  So: pin `TimeoutStopSec` in the unit, measure the cleanup's throughput,
  and make the cleanup REFUSE work it cannot finish in the budget --
  preferring the fast lossless path (spill to disk, drain next boot) over
  the slow one that gets killed halfway.
- A oneshot on a minute-cadence timer owns a SECOND deadline: a timer
  elapse against a unit still in `stop-post` is a no-op, so an
  `ExecStopPost`'s budget is the cadence minus the main wall -- 16 s on
  2026-11-01 12:29Z, when a lock-wait skip exited just before the tick and
  `cgmem.sh` hung under the #152 storm against systemd's 90 s default; the
  12:30Z slot never fired. Pin `TimeoutStopSec` on every `*:M/N` unit at a
  multiple of the reporter's MEASURED max (0.335 s over 1,996 runs -> 15 s)
  and under `cadence - LOCK_WAIT_S` (`tests/test_systemd_units.py` derives
  the set from the timers, so a new 5-min unit must name its own).
- An ad-hoc read attach costs the writer its LONGEST query, and on the
  stream archive a full-table aggregate is a minute: `max(recv_ts)` +
  `count(*)` over `book_events` (6.86B rows) held `hyxstream.duckdb` 88.2 s
  on 2026-11-05 09:56Z and cost streamd a 78 s stall (mistakes #158).
  Bound every predicate on `recv_ts`, or read a table that is small by
  construction (`stream_heartbeats`, `stream_subscriptions`, `stream_gaps`);
  "is data landing" is answered by the stats line or `alive`, never by an
  attach. DuckDB `now()` is the box's LOCAL clock against naive-UTC
  `recv_ts`: a `now() - interval` bound is 6 h off here.
- A lock held ACROSS an operation is held only if the operation cannot
  drop it, and on POSIX any `close()` does. DuckDB's file lock is an
  `fcntl` record lock, and POSIX releases every record lock a process
  holds on a file the instant that process closes ANY descriptor on it
  -- not just the one the lock was taken through. `collector.backup`
  held a read-only attach across `shutil.copyfile(src, ...)`, which
  opens the source and closes it: measured 2026-09-26, an outside
  process is refused before that close and takes the file READ-WRITE
  after it, with the holder still attached (mistakes #90). So: inside a
  hold, copy from a descriptor opened once and closed only after the
  connection is gone (`os.copy_file_range`, which also reflinks), never
  by path -- and prove the hold AND the release from outside the
  process, both arms, because a test that only checks the release
  passes equally against code that never locked.
- A measured fact with an unmeasured CAUSE cannot tell you which changes
  are safe. `collector.backup`'s 26 GB copy took 0.2s for months because
  /home is btrfs and dest shared the filesystem, so `copyfile` reflinked
  (measured: `--reflink=always` 0.199s vs `--reflink=never` 20.5s on the
  same NVMe). Nothing recorded that, and the repo's own written next
  step -- point `HYXLAB_BACKUP_DIR` at an off-box mount -- deletes the
  reflink and turns a 0.2s writer exclusion into minutes. Before
  trusting a cheap number in a journal, name the mechanism that makes it
  cheap, then ask which planned change removes it. And ask the mirror
  question: what the same mechanism makes the COST. `qa_disk_headroom`
  charged the rotation as x8 full copies for 11 days while those slots
  were reflinks holding 0.57% exclusive (3.03 GB of 534.5 GB; mistakes
  #139). `stat` reports a reflinked file at full size; only
  `btrfs filesystem du -s --raw` prices a slot. A multiplier in a
  capacity model is a claim about a mechanism the repo may already have
  measured -- for the benefit -- elsewhere.
- A SHARED filesystem's burn is the sum over EVERY tenant, and the tenants
  you did not think of are the ones outside the workspace. The 2026-10-26
  chase of a 69 GB/day `archive disk headroom` reading searched
  `~/workspace` and `~/scratch`, attributed 42 GB and called 27 GB
  unattributed; the rest was in `~/.local/share` and `~/.cache` (a Steam
  shader-cache rebuild, 12.9 GB in 85 min; a neighbour's research DBs,
  8.5 GB; Firefox 1.9 GB). Enumerate with `du -sxl -BG /home/devs/* /home/
  devs/.local/share/* /home/devs/.cache` BEFORE attributing (`-l`: one `du`
  counts a hard-linked inode once, under the FIRST argument that reaches
  it -- without it the sibling's lake read 230G for 406 GB on disk, the
  164 GB it shares with our `data/raw_frames` already spent on
  `workspace/`; and `btrfs filesystem du` errs the other way, calling a
  hard-linked file exclusive under BOTH names; mistakes #187), and locate a
  step with the collector's 5-min `fs_free_b=` journal field (hour
  resolution) rather than the QA series (one sample a day, #93 rule).
- An instrument for a SHARED resource has to measure both directions:
  what contention cost this caller, and what this caller cost the
  contenders. Only the first is visible from inside the caller, which is
  exactly why only the first ever gets built. `hyxlab.store.AttachWait`
  recorded `attempts`/`waited_s`/`slept_s`/`open_s`/`budget_frac` -- all
  five the harm a contended reader SUFFERS -- and so called the worst
  lock event in this archive perfect: the 2026-09-25 divergence attach
  got in on its first attempt in ~10ms spending 0.0s of a 30s budget,
  then held `hyxstream.duckdb` 45m45s and cost streamd 387,856 rows to
  the torn-append sidecar (mistakes #91). Hold the file through
  `store.held_attach`, which times from when the CONNECTION EXISTS (the
  lock is taken by the open, not by the first query -- that hold was 97%
  idle connection) and records in `finally` (a replay that dies at minute
  40 held it for forty minutes). An unmeasured hold is `None`, never
  0.0, and the report block says `held_unknown_n`: average the
  uninstrumented in as zero and a 45-minute reader publishes a flawless
  maximum.
- When the only witness to a fix is the SILENCE of whatever it used to
  hurt, the fix is not instrumented. The #89 copy-out was confirmed in
  production only by streamd's stall ledger staying quiet across the new
  closure's first run -- evidence that holds only while the victim
  happens to be writing into the window. Measure at the holder, then the
  reading survives the victim being idle, restarted, or fixed.
- A hold is charged to an attach ROW, so only a ledgered attach can carry
  one. `store.held_attach`/`held_open` (and `charge_hold`, the seam a
  wrapper like `shadow.stream_conn` borrows) credit the seconds to
  `_LAST_ATTACH` -- the row the caller's own open recorded. `duck_connect`
  and a bare `Store(...)` record no row, so wrapping one charges its hold
  to whatever unrelated attach happened to be last: a WRONG reading,
  which is worse than the missing one. Instrument at a helper that
  ledgers, or leave the site enumerated as debt
  (`tests/test_hold_discipline.py`) -- never split the difference.
- An instrument that learns a quantity by SAMPLING has a RESOLUTION, and
  below it the number it reports is the sampling period wearing the
  quantity's name. `data/stream_stalls.jsonl` was named (in #91) as the
  half that "measures the hold exactly and always did", because it sees
  both ends of a stall. But streamd learns the archive is unwritable only
  by ATTEMPTING a flush, every `FLUSH_SECS = 15`, so an episode's span is
  the hold rounded up to the next attempt: measured 2026-09-27, 254 of
  275 closed episodes (92%) span 18.56s +/- 1.63s -- a constant -- and
  holds of ~0.1s, 7.141s (the holder's own `held_s`) and ~0.1s that night
  all logged ~19.3s (mistakes #92). So: publish the period and the bound
  the samples actually prove (`hold_lower_s = (fails-1) * period_s`, 0.0
  for the 92%), never a bare span; inject the period rather than reading
  the module constant at write time, or retuning it re-scales every
  archived record; and before trusting a victim's duration over a
  holder's, ask how the victim found out. A field named `duration_s` and
  documented "exact" invites every reader to difference it -- name a span
  a span.
- The same resolution rule reaches every detector that learns of an
  ABSENCE by the absence of a periodic event -- not just pollers.
  `qa._check_continuity` reports the widest interval between consecutive
  cycles of a 5-min writer, and one full cadence of that span is always
  the timer: measured 2026-09-27, all three writers' worst 24h gap is
  5.2-5.6 min, i.e. one cadence, on a day nothing was down, and the
  2026-08-20 outage's true 4h19m printed as a 264.8 min span (mistakes
  #93). For cycles `c` apart and a gap `G`, downtime is in
  `[max(0, G - 2c), G]`, so `G = c` and `G = 2c` prove ZERO. Publish the
  span as a span plus that bound, print a proven-zero bound as
  "unresolved below the cadence" rather than `0`, inject the cadence so
  the next writer on a different timer must name its own -- and leave the
  VERDICT on the span, which is the conservative side of the bound and so
  alarms early rather than late.
- A field whose definition UNIONS two populations is correct only while
  one of them is empty, and the emptiness is usually a property of the
  CALLERS, not of the field. `held_unknown_n` was `observed_n - held_n`,
  documented "holds nobody measured" -- but `connect_retry` ledgers an
  EXHAUSTED attach too, from the `except` on its last attempt, and that
  attach never opened the file: a MEASURED zero, not an unknown. The field
  was really "attaches with no hold", and it read correctly only because
  every publisher was a batch report, which RAISES out of the run a
  refusal happens in and never reaches a block. `simulator.shadow` is the
  first publisher that SURVIVES one (`poll_once` swallows `duckdb.Error`
  and polls again in 20s, forever), so it would have published a forever-
  rising `held_unknown_n` reading as instrumentation debt and really being
  contention -- the number already one field to the left, `exhausted_n`
  (mistakes #94). So: before reusing an instrument in a new KIND of
  caller, ask which of its terms the old callers made unreachable.
- A limit written into a docstring is documentation, not a deadline.
  `tests/test_hold_discipline.py` named its own blind spot exactly and
  correctly -- `simulator.shadow._read_new` attaching a daemon-owned
  archive every ~20s and across a 2,084,503-row seed replay, with no
  artifact to publish a hold into -- and that note was carried forward
  four passes while the thing it described ran in production for 77 hours.
  Enumerate the debt in an ASSERTION that names each site (the way
  `UNLEDGERED` and the `UNCAPPED` list do), so paying one off deletes a
  line and the list cannot outlive the debt.
- A lock is leaked by the code BETWEEN the open and the caller, and that
  code is usually a tuning line nobody thinks of as a failure path.
  `simulator.shadow.stream_conn` attaches through `connect_retry`, then
  lowers `memory_limit` and re-derives the spill bound -- and an exception
  from either left a read attach on `hyxstream.duckdb` with no reference
  left to close it: held until the daemon exits, against the ~0.1s a poll
  needs. The same shape is still live one level down, inside
  `connect_retry`'s own retry loop, where a post-connect tuning failure is
  caught by the `try` that then sleeps and connects AGAIN with the first
  connection open and unreferenced. A wrapper that owns a connection
  between the open and its caller closes it on every escape path.
- A field added to a shared structure reaches every publisher that
  SERIALISES it and no publisher that LISTS it -- and the one that lists
  it is usually the one with no artifact to fall back on. The hold half
  of `attach_wait_block` (#91, #94) landed free in `atlas`, `divergence`,
  `run_l2` and `shadow`, all of which `json.dumps` the dict, and never
  reached `collector.sweep`, whose hand-written journal line IS its whole
  reading. Measured: the 2026-09-27 06:10Z sweep computed the first
  `held_s_total` for the 150 x 2.0s burst ladder over 7,549 attaches and
  dropped it at the format string; the number is unrecoverable
  (mistakes #95). Render a shared block in ONE place and assert
  completeness by PERTURBATION -- bump each field of a real block and the
  line must change -- because a scan of the renderer's source passes
  against code that reads a field into a local and drops it. Then forbid
  the second renderer: no module may subscript a block key into an
  f-string. Note which tests this defeats: three source-scraping tests
  covered that line and all stayed green, because they pinned f-string
  literals in the source rather than the rendered string.
- A carve-out from a discipline is only as good as WHAT its argument is
  about. `tests/test_hold_discipline.py` excused four attaches because
  `duck_connect`/`Store` record no ledger row, so a hold charged there
  would land on an unrelated attach -- every word of that about the
  INSTRUMENT, none of it about the file lock, which is identical. The
  site the note itself called "the one that matters" was a 24/7 daemon
  holding `data/hyxlab.duckdb` -- the 5-minute collector's file -- across
  an hourly 101k-row query, charged to nobody (mistakes #96). Fix the
  premise: both now record a one-attempt, no-budget row (`budget_frac`
  `None`, never 0.0 -- a ladder of one has no budget to spend a share
  of), `held_duck`/`held_store` are the seams, and the enumeration was
  DELETED rather than emptied. Then ask the second question, which is
  the one that bites: which existing readings were correct only because
  the debt kept a population empty? A process-wide `attach_wait` block
  meant "this file" for any daemon whose only ladder ran against one
  file, and `simulator.shadow` publishes exactly that under exactly that
  name -- so the block needed a `db` scope, from untrimmed per-db totals
  (filtering the 256-deep sample rows reports a run's tail under the
  run's name, #72), rendered through ONE function per publisher (#95).
- "The same shape exists one level down" is part of the fix, not a note
  for next pass. `simulator.shadow.stream_conn`'s tuning-failure leak was
  fixed on 2026-09-27 and the identical shape inside `connect_retry` --
  where the `except duckdb.Error` cannot tell a tuning failure from a
  refused open, so it sleeps and reconnects with the first connection
  open and unreferenced -- was named in the same pass and deferred. There
  were four copies of `connect` + three tuning calls, three of them
  inside `hyxlab/store.py`, the module that exists to be the one place
  this is right (mistakes #97). Sequence it once, and close on
  `BaseException`: a cancellation between the open and the return leaks
  the lock as thoroughly as an error does.
- A DuckDB release test that never leaves the process is not a release
  test. DuckDB serves a second SAME-PROCESS attach from the instance it
  already has open, so an in-process re-attach succeeds against a leaked
  connection: measured 2026-09-28, every leak arm stayed green with the
  fix reverted until the probe became a subprocess. Probe from outside,
  carry a vacuity guard proving a held attach IS refused, and probe where
  the leak has a DURATION (inside the retry ladder's sleep). For a
  standalone raise, hold the traceback (`pytest.raises(...) as excinfo`)
  -- CPython's refcount closes the connection the moment the temporary
  traceback drops, and without it the test is green against the leak.
  This is #90's rule ("prove both arms from outside") reaching the helper
  a pass after it was written about the caller.
- A detector whose EXPECTED population is inferred from the events that
  HAPPENED is blind in exactly the direction it exists to look.
  `qa.read_fade_windows` counted holes as `max(0, starts - completions)`
  over the 23:00-04:00Z window, both counted from the collector's
  journal: a slot the timer never fired in is absent from BOTH terms,
  cancels, and renders as a clean night. Measured 2026-09-28 -- the
  2026-08-20 outage left one 265.0-minute gap in `snapshots`, 21:30Z ->
  01:55Z, i.e. 35 of that night's 60 slots, and the 25 cycles that did
  run all completed, so the check printed `0 lost cycle(s)` for the
  largest capture hole in this archive (mistakes #98; the same outage is
  #93's example, printed there as a 264.8-min span). Take the
  denominator from the CADENCE -- what was owed -- inject it so a
  retuned timer must restate it, and publish owed / started / finished
  as three numbers, never one difference. Pair the two event kinds
  across the window edges over a read one cadence wider than each,
  or a straddling cycle adds a completion with no start and
  `max(0, ...)` clamps a real hole to zero. And when a window has
  rotated out of journald, non-activation is UNRESOLVED, not 60 losses.
- A CLI's human output is not data. `journalctl -o short-iso` prints
  `-- No entries --` to STDOUT on an empty read, so
  `bool(text.strip())` reads an empty journal as content: the
  fade-window check's sweep attribution was therefore True for every
  window ever examined -- seven consecutive QA runs announced the poly
  sweep inside 7 of 7 windows while `-o cat` over the same spans
  returns zero lines (mistakes #99). An absence rendering as PRESENCE,
  in a check whose docstring is about the opposite mirror. Before
  testing a subprocess's stdout for truthiness, ask what the tool
  prints when it found nothing; answer it in ONE predicate, since the
  same sentinel defeats every yes/no question asked of that output; and
  make the fixture emit what the real tool emits -- the test that
  covered this flag fed it a line with no timestamp, which is nothing
  journalctl can produce, so it was green by mimicking the defect's own
  tolerance.
- A detector whose subject is how much was LOST selects, in its WHERE
  clause, on who was alive to write the row. `qa._capture_gap_minutes`
  budgets the volume of `stream_gaps` -- the excuse channel every other
  reader in this repo treats as a suppressor -- and read
  `venue='kalshi' AND channel IN ('books','trades')`: `reconnect`,
  `seq_reset` and `dead_air`, all written by a LIVING daemon about one of
  its own connections. `mark_startup_gap`'s `daemon_start` row, the one
  that says the daemon was DEAD, is `venue='*', channel='*'` and was
  dropped. Measured 2026-09-28 over all 83 daily slots in the stream
  retention: the 07-21 window reported `books 9.5 / trades 16.1 min` and
  PASSED across a 17-hour outage (1,019.7 min, truly 1,029.6 / 1,036.2,
  34x the budget), while the outages it DID catch (08-21, 09-22) were a
  daemon killed and restarted in a loop by a host OOM storm, which emits
  channel-scoped rows on the way down (mistakes #100). So: enumerate the
  kinds of row that can record a loss BEFORE filtering, and ask which
  kind the failure itself prevents from being written. And when two
  readers of one table disagree about its scoping in the same file -- the
  seq check twenty lines up had always excused on `OR venue = '*'` --
  that disagreement is a finding, not a style difference.
- A perturbation test is evidence only once you have watched the
  perturbation LAND. The renderer test for the above was red-verified by
  a `sed` that matched nothing, because ruff had joined the f-strings it
  was written against; the test passed green against an unchanged file
  and looked like a passing mutant. Assert the mutant changed the source
  (diff it, or fail the edit) before reading the test's colour.
- A mutant RESTORED is not a mutant gone: CPython reuses a `.pyc` when the
  source's size and whole-second mtime match, so a same-length mutant
  restored inside one second leaves its bytecode live for the next
  importer (mistakes #201: `1 failed, 2697 passed` on restored source).
  Run mutants under `PYTHONDONTWRITEBYTECODE=1`, or delete the module's
  `__pycache__` entry after the last restore.
- A rule that makes a shared resource's cost legible has to reach every
  CALLER of that resource, not every caller that calls itself a report.
  `tests/test_hold_discipline.py` binds "measure your holds" to modules
  that publish an attach block, and `collector.qa` published none -- so
  the one unit that attaches all three live DuckDB files, daily, was the
  last reader outside the rule. Measured on its first instrumented run
  (2026-09-29 02:29Z): `hyxlab.duckdb 1.1s, hyxshadow.duckdb 0.0s,
  hyxstream.duckdb 819.0s` -- 13m39s of exclusion of `collector.streamd`,
  with the victim's ledger independently naming the process, 12 failed
  flushes and 158,408 rows buffered (mistakes #102). A reader's hold is
  the length of its SECTION, not of its query: `_connect_ro` handed the
  connection to a body that ran for minutes. So scope the hold with a
  `with` (`collector.qa._held_ro`, `charge_hold`), publish it from a
  `finally` so a run that died still says what it held, and keep the
  section-completion write OUTSIDE the release. And before running any
  standing report ad hoc against the live archives, know that you are
  buying that exclusion now rather than at its timer: this one also made
  a 1804-test suite take 15.5 minutes and fail a freshness assertion on
  its own clock.
- An instrument learns about a resource only from operations that REACH
  it, and the operation that does not is the cheap early-out nobody
  counts as a code path. `StreamStore.flush()` returns without attaching
  when the buffer is empty, and `streamd.flusher` called `stalls.ok()`
  on that return -- so a tick that never opened `hyxstream.duckdb` was
  read as proof the archive was writable, closing an open stall episode
  mid-hold and refusing to open one while a reader still held the lock
  (mistakes #103). Measured first, from a SECOND process, both arms: a
  read-only attach refuses a writer 21ms after the OPEN with no query
  ever issued and admits it 59ms after the CLOSE, so the premise under
  #91/#96/#102 is sound and it is the VICTIM that under-reports. So:
  before reading "the operation succeeded" as "the resource was
  healthy", enumerate the return paths that never touched it, and make
  the return value say which happened (`FlushOutcome.touched`) -- a row
  count cannot, since a drain of an empty sidecar opens the file and
  writes nothing. Corollary that CORRECTS #92 rather than extending it:
  a victim's episode span is not an upper bound on the hold either, because
  the episode begins at the first sample that had work to do. Only the
  holder measures a hold.
- A sampling period published as an instrument's RESOLUTION must be
  measured, never read off the constant the loop sleeps: the loop sleeps
  it and then does the work, so the observed spacing is always longer and
  here was 6x longer. `hold_lower_s = (fails - 1) * FLUSH_SECS` said
  300.0s where the ledger's own two timestamps said 483.1s; measured over
  the 21 failures of the 2026-09-29 02:34:45Z episode, the spacings ran
  15.2s to 93.0s against a 15.0s constant, one 93s hole inside one
  continuous stall. Derive a bound from timestamps you HOLD, and publish
  the widest spacing actually observed (`sample_gap_max_s`) beside the
  nominal cadence rather than instead of it -- records written before the
  measurement exists must still be legible as nominal.
- A recovery path whose cost grows with the outage it recovers from turns
  a long outage into a permanent one. streamd's sidecar drain parsed the
  whole file in one transaction (~750 B/row), so a 1.69M-row spill could
  not fit the 2G cap. The sidecar survives restarts by design, so every
  boot re-ran the same OOM: 189 kills in 1h53m (mistakes #112). Bound
  every replay of durable state by a constant (`DRAIN_CHUNK_ROWS`) and
  checkpoint it, so a kill makes progress instead of repeating.
- A "safe decline" between two racing writers of one file is a bounded
  loss, and the bound is the length of the RACE WINDOW in the units of the
  outage, not of the code. `streamd`'s refused drain (#62) let the buffer
  die rather than spill into the sidecar an in-flight flush would unlink,
  reasoning the window was one flush long; under an outside hold the flush
  is stuck inside the hold and the window is the hold: 143,520 rows at the
  2026-10-14 poweroff (mistakes #119). The escape from a two-writer race on
  a shared file is a file only one writer can name (`spill_snapshot` ->
  `adopt_snapshots` at boot, before the second writer exists), never a
  refusal that leaves rows in memory. The same arithmetic prices a HOST
  crash: the 15 s flush cadence bounds the buffer a kernel-level death
  takes only while nothing holds the file. Measured 2026-11-03 02:18:59Z:
  an ad-hoc read hold from our own autoloop run covered 70 of the 88 s
  between the last landed flush and the reset, so the loss was the hold,
  not the cadence. A pass that holds the stream archive is holding rows
  that have no disk copy until it lets go.
- `memory.events` has a key that says reclaim had a COST: `sock_throttled`,
  the times the kernel clamped the cgroup's sockets under memory pressure.
  `max` does not predict it (stream: 37,742 `max` with 441 throttles on
  one run, 49,604 with 0 on the next; mistakes #121), and on a daemon
  that receives for a living it is the number the "reclaim, not kills"
  reading leaves out. Read it live from the digest's `CGMEM` line and,
  timed, from streamd's stats line (`sock_throttled=N (+d)` plus a
  `WARNING sock_throttled` line in the period it lands); a nonzero
  increment is the cue to read that period's GAP lines and stall ledger
  before calling the cap sized right. Since 2026-10-30 the digest does the
  GAP half: a `SOCKTHR` line under the unit's `CGMEM` places the lifetime
  count on THIS run's `WARNING sock_throttled +N` periods (floored at the
  unit's start -- the counter resets with it) with the GAP lines in that
  period and the next, and says `unplaceable` when it cannot (no WARNING
  lines in the run's journal; a unit with no per-period instrument)
  rather than printing a bare count. The stall ledger is still read by
  hand. First reading, 10-30 08:15Z: `41 in 1 period(s): 05:04Z +41 (GAP
  lines: 0 in period, 0 in the next)` -- a cost-free throttle burst.
- `max` in `memory.events` is a COUNT of reclaim events, and the count
  says nothing about what they cost. The cost is PSI, `memory.pressure`
  `full ... total=` (microseconds every task in the cgroup was stalled
  on memory). Measured 2026-10-14 15:07Z: the fresh stream daemon's
  43,761 `max` events were ALL accrued at boot (flat across 90s with
  file cache at 833M of a 2G cap) and cost 0.14s of stall over 36 min;
  poly-sweep's 5.18M events cost 27.9s over 10.8h (0.07%). Read the
  digest's `memory stall Xs (Y% of Zh)` and the stop line's
  `psi_full_us` -- a cap is costing something only when that share is
  material, whatever the event count says. A running oneshot never
  enters `active`, so its base is `ExecMainStartTimestamp`, not
  `ActiveEnterTimestamp`.
- Waiting on a oneshot unit from a script: poll `ExecMainExitTimestamp`
  (or the state set {inactive, failed}), never `ActiveState=inactive`
  alone -- a oneshot that exits non-zero lands in `failed`, and the
  11:20Z 10-14 waiter sat 50 min on a 28s QA run that way.
- A supervisor's timeout is a backstop, not a budget. `hyxlab-autoloop`'s
  only bound was the unit's `TimeoutStartSec=3h`, and under the never-stop
  working mode (one claude process alive across passes via ScheduleWakeup)
  both 10-14 runs reached it: SIGTERM at an arbitrary point in a pass,
  filed `result=timeout` -- a FAILURE on the digest's RECENT line -- twice
  a day (mistakes #122). The process that knows where a clean stop is owns
  the deadline: `scripts/autoloop.sh` runs claude under `timeout` strictly
  inside the unit's bound, exports `AUTOLOOP_DEADLINE`, and files the
  TERM-honoured stop as exit 0 with the stop named in the journal. A pass
  checks `date +%s` against it before arming a wakeup; under 30 min left,
  commit what is in flight and end clean -- the 6h timer is the armed next
  turn.
- The autoloop has a SECOND budget, usually the tighter one: `claude -p
  --max-turns` (`AUTOLOOP_MAX_TURNS`, 120). At that assistant turn the
  process ends between a tool call and its result (`Error: Reached max
  turns (N)`, exit 1): both 2026-12-03 runs were cut there, 99 and 71 min
  into a 170-min budget, filed `exit-code/1` (mistakes #269). Read
  `.venv/bin/python scripts/autoloop_turns.py` beside `date +%s` -- it
  counts the run's own transcript; one message is one turn however many
  tool calls it carries, so batch them; under 15 left, commit and end.
  Two non-zero exits in a row on the autoloop unit are opened by reading
  how each transcript ENDS (`~/.claude/projects/-home-devs-workspace-
  hyxrestration/*.jsonl`; a last `stop_reason` of `tool_use` is a cut),
  never accepted as `CLEARED`. Raising the cap is the USER's: it bounds
  what a run spends.
- A unit's LAST words can be missing from `journalctl --user-unit=X`: a
  line written by a child as the unit empties carries no unit field
  (journald reads it from `/proc/<pid>`, and the writer is gone). Both
  12-03 `Error: Reached max turns (120)` lines are in the journal as
  `autoloop.sh[<tee's pid>]` with no `_SYSTEMD_USER_UNIT` (mistakes #269).
  When a failed run ends without saying why, re-read the same seconds with
  no unit filter (`journalctl --utc --since ... -t <identifier>`) before
  concluding it said nothing. The autoloop launcher now quotes claude's
  last line from its own process on any unnamed non-zero exit; a new
  launcher that pipes a child through `tee` owes the same line.
- `claude -p` exits 1 for every refusal it cannot act on -- usage limit
  (2026-10-24) and an expired OAuth session (`Failed to authenticate: OAuth
  session expired and could not be refreshed`, 3 runs 11-04 14:15Z..11-05
  02:15Z, mistakes #157) -- and the digest's RECENT line reads a 1 as a
  crash. `scripts/autoloop.sh` greps the kept output (`data/autoloop.last.
  out`) for both sentinels and exits 75 with the owner named. A new refusal
  line is a new sentinel there, not a launcher bug to chase; the fix for an
  expired session is the USER's login on this box, which no pass can do.
- A running shell script is read from disk BY OFFSET as it executes, so
  editing it in place edits the process. bash discards its read buffer
  before forking an external command and re-reads from the file when the
  child returns; the 10-14 20:15Z autoloop run shipped a longer
  `scripts/autoloop.sh` in place while its own launcher waited on
  `claude -p`, and the launcher resumed inside the new comment block:
  `syntax error near unexpected token ')'`, exit 2, unit `failed`
  (mistakes #123). So: a launcher's body is one `main()` called on the
  last line with `exit` on the same line (parsed whole before it runs);
  and a script that may be live is replaced by RENAME (`mv new path`,
  new inode -- `/proc/<pid>/fd/255` then shows `(deleted)` and the old
  copy keeps running), never by truncate-and-write. The Edit/Write tools
  truncate in place; check `pgrep -a -f 'autoloo[p].sh'` first.
- Two timers that share a RATE BUDGET collide in the seconds, and the
  hour-reading tests (pin, order, fade window) are blind to it. The
  tradepass fired `06:35:00 UTC` ON the 5-min collector's `*:0/5` tick for
  75 days; the hold instrument on the shared FILE read clean (`held 6.5s`,
  collector `wait_s 0.0`) while the shared API cost the collector 9-15 x
  429 retries and the band's slowest `fetch_s` six days of six (mistakes
  #125). Read a victim's cost by the TICK the suspect fires on, never by
  the day; a short daily unit on a shared budget starts past the periodic
  writer's p99 wall and ends before its next tick (`AccuracySec=1s`, or
  systemd's 1-min coalescing slides it back). The mirror rule: a suspect
  that is FLAT where the loss moves is refuted without an intervention.
  The sibling's grants were a constant 2,179-2,211/h across every
  sweep-idle hour while the collector's clean rate swung 100% -> 67% and
  the sibling's own 429s rose with ours, so the pre-registered `*:3/5`
  phase shift was closed untaken (mistakes #146). The disk then ran
  the intervention (12-02 18Z, 12-03 18:35Z: the sibling's collector off
  under its 60 GB floor, grants 3,100 -> ~580/h -> none): our collector's
  429s did not move -- 23-25 an hour before and 33-47 after in sweep hours,
  1-5 an hour in idle hours with or without it. Bin both ledgers by the
  hour first: `python -m collector.health --kalshi429-hourly [HOURS]`, then
  by the second (`--kalshi429-pairs`): two tenants refused in the SAME
  second at flat own-load is one host bucket closing (20Z 10-28: 3 of 3
  idle-hour collector 429s within 0.3s of a sibling 429; the sweep's own
  tail 429s pair with nothing -- that is its own load).
- A suffix-less `OnCalendar` is evaluated in the host's LOCAL zone even
  when it pins no hour, and at DST fall-back the repeated local hour is
  SKIPPED: systemd takes the next elapse strictly after the last trigger's
  wall-clock instant, so every tick of the second 01:00-02:00 is already
  past. Measured 2026-11-01 07:00Z: `hyxlab-collect` (`*:0/5`) and
  `hyxlab-breadth` (`*:2/5`) each lost 12 slots, 06:55:41Z -> 08:00:00Z,
  with `Persistent=true` replaying nothing (mistakes #151). Every timer
  spec carries ` UTC` (`tests/test_systemd_units.py::
  test_every_timer_pins_a_timezone`, no carve-outs); a whole hour missing
  from `--kalshi429-hourly` prints as `collect --` and is a finding, not a
  blank.
- `daemon-reload` on a `Persistent=true` timer whose OnCalendar moved
  FIRES the service at reload whenever the new time's first occurrence
  AFTER THE TIMER'S LAST TRIGGER is already past: systemd derives the next
  elapse from the last trigger, never from now. Measured 2026-10-17
  08:27:58Z at promote (one extra tradepass run) and on 2026-12-04 with a
  throwaway timer in `$XDG_RUNTIME_DIR/systemd/user` (mistakes #276): last
  trigger YESTERDAY, new time later than the old one and still ahead
  today -- fired at reload, because yesterday's new time is after the last
  trigger and past. So "promote before the old time fires", this rule's
  advice until then, is wrong for a move LATER in the day; "a time not yet
  passed today" is safe only once today's old time has fired (last trigger
  today, new time ahead: no fire, measured). Read `systemctl --user show
  X.timer -p LastTriggerUSec` and do the arithmetic before a promote that
  moves one. When no safe window exists, defuse it: `systemctl --user stop
  X.timer`, `touch ~/.local/share/systemd/timers/stamp-X.timer`, then the
  promote (its reload and `enable --now`) -- measured no fire, and the same
  sequence without the `touch` fires. The touch makes the timer's
  `LastTriggerUSec` the touch time; the service's own timestamps are
  untouched. For the 12h sweep or QA an extra run is a surprise hold on
  the live archives. Since 2026-12-04 `scripts/promote.sh` does the
  arithmetic itself before it moves anything (`== moved Persistent
  timers ==`, `scripts/timer_move_check.py`: systemd's own
  `systemd-analyze calendar --base-time=<last trigger>` per moved timer)
  and REFUSES with exit 3 and the two ways out printed; read that block
  on any promote that touches a `.timer`, and never pass
  `--fire-moved-timers` for the sweeps or QA.
  A NEW Persistent timer (no stamp file) does not fire at `enable --now`:
  measured 2026-10-17 14:30Z on `hyxlab-atlas.timer`, `LastTriggerUSec`
  empty, next elapse its first slot. The digest reads that as `FIRST-DUE`
  (ok-class, says when), not NEVER-RAN (mistakes #126).
- `journalctl --since/--until` parse a BARE timestamp in the box's LOCAL
  zone (CDT here, UTC-5); `--utc` changes only the OUTPUT. Measured
  2026-10-18: `--since "2026-10-18 06:00"` returned lines from 11:00Z,
  which read the 06:10Z kalshi sweep's 07:38-08:45Z `KXBTC15M mid-series
  flush` leg as ZERO flushes on six consecutive days against the 12-14 the
  same query finds with `--since "2026-10-18 06:00 UTC"`. Always suffix
  ` UTC` on a literal bound (relative bounds like `-2h` are safe), and
  prove a window once by printing its first line's timestamp before
  counting anything inside it.
- The OUTPUT side has the same trap: `journalctl -o short-iso` and
  `ls -l` print LOCAL time (CDT), and a plan that copies `22:30:00-05:00`
  as "22:30Z" schedules its read 5h early (mistakes #143; the backup
  timer is `03:30:00 UTC`). Read journals with `--utc`, list files with
  `TZ=UTC ls --full-time`, and take a unit's clock time from
  `OnCalendar`/`list-timers`, which print the zone.
- A promote that restarts a PRODUCER and defers its CONSUMER has changed
  the consumer's input without changing its code, and the deferral guard
  (`young_run_guard`, bounds 14/14b) reasons only about the consumer. The
  2026-10-23 12:45Z promote shipped the stream coverage expansion (~20x
  book events) with the shadow's universe filter in the SAME promote,
  restarted the stream and deferred the 9-day shadow run on its old
  unfiltered reader; the kernel OOM-killed it at its 1G cap 82 min later,
  `anon-rss:1039464kB` (mistakes #134). promote.sh now prints a HAZARD
  under the DEFERRED line when the stream really restarts; read the
  shadow's next 300s line -- events per poll and `rss_anon_mb` -- and
  restart it with `--restart-young` before the cap does. A daemon under
  `MemoryMax` publishes its own anon RSS (`/proc/self/status RssAnon`):
  the cgroup's numbers include the page cache and cannot show the climb.
- `RssAnon` is a SUM across allocators, and a sum fitted to the wrong
  term reads as growth in the work. The stream's anon was read against
  its book universe for two days while a regression on its own stats
  lines said uptime: 50.2 MiB/h with rate controlled (R2 0.90 vs 0.54),
  76% of it glibc malloc arena heaps -- glibc's DYNAMIC mmap threshold
  routes freed-then-reallocated large chunks into per-thread arenas,
  where they stay (mistakes #140). Rehearsed on the real flush: pinning
  `MALLOC_MMAP_THRESHOLD_=131072` cuts the growth 3x and empties the
  arenas; `MALLOC_ARENA_MAX=1` matches it by serializing; fewer DuckDB
  threads makes it WORSE; `malloc_trim` helps 30%. So: before fitting a
  daemon's memory to its load, regress it on hours; read the split the
  stats line now carries (`arena_mb=<MiB>/<heaps>`); and bucket
  `/proc/<pid>/smaps` anonymous regions by 64 MiB alignment to see the
  arenas directly. Any daemon that mallocs from many threads under a
  `MemoryMax` wants the threshold pinned in its unit.
- A DuckDB `memory_limit` is a budget only for the operators that ASK
  before allocating, and which operators those are is a property of the
  QUERY. `hyxlab-qa`'s 12G cap was sized on a curve where the poly-replay
  query refused cleanly at 1.8 GiB (`OutOfMemoryException`) and the unit
  comment promised an outgrown window would fail as one red check; on
  2026-10-26 the same query's ASOF/aggregate pipeline ran to anon 12.47G
  with 7.8 GB spilled past a 6G limit and the KERNEL killed it (mistakes
  #142). A cap is a blast-radius bound, never a budget a check fits into:
  bound the WORK (`qa.POLY_SLICE_HOURS`, `SEQ_SLICE_HOURS` -- a slice width
  with a per-key carry), measure anon peak vs slice width inside the run
  (`RssAnon`; the cgroup's `memory.peak` is page cache and read 11.3G for a
  run that only did `max(recv_ts)`), and re-measure a cap rationale when
  its query's input moves an order of magnitude (#134 was 20x). Since
  2026-11-15 QA reads that itself: `slice walks inside their measured input`
  prints each walk's busiest slice and fails past the rows its width was
  measured at (#199). Count archive rows for such a measurement on a BACKUP
  SLOT (`/home/devs/hyx-backups/hyxstream.<Day>.duckdb`) in a `MemoryMax`
  transient unit: no live hold, and the cap is the unit's, not the run's.
- A report on a CLOSED window reads a backup slot, not the live archive.
  The seven day-named slots in `/home/devs/hyx-backups` are reflinks
  (~0.2 GB exclusive each) and a read of one holds nothing a daemon
  writes: the divergence replay of a 36.5 h run cost 33.7 s on
  `hyxstream.Mon.duckdb` and 0 s live, where the nightly unit's live
  holds were 14.3 s and 81.0 s (2026-11-16). `simulator.divergence` does
  it by default when a slot was taken >= 1 h after the run's end
  (`hyxlab.backupslot.covering_slot`; needs `HYXLAB_BACKUP_DIR`, set in
  the unit -- export it for a by-hand run) and says which in its
  `stream source:` line. A slot lacks rows that LANDED after it was
  taken, so it cannot serve a window still open; to read a RUNNING
  shadow run, point `--shadow-db/--stream-db/--archive-db` at the same
  night's three slots and a scratch `--out`. The three slots are taken
  minutes apart (12-04: stream 03:30:3xZ, shadow 03:36Z, after the 358 s
  scan), so the shadow's fills in between have no stream rows behind them
  and print as `unexplained` -- 3 of 12,262 that night, all 03:31-03:34Z;
  check an unexplained fill's `ts` against the stream slot's `taken`
  before chasing it.
- A read-only SCAN of the stream archive costs anon RSS of `memory_limit`
  plus ~2 GB the limit does not count, whatever the query does after it:
  measured 2026-11-13 in a 4G transient unit, the econ bracket's hold
  ended at 3,957 MB with the pool at the cgroup-derived 2.0 GiB and
  3,022 MB at 1 GiB, same 122 s hold, and 114 MB once the connection
  closed; `SET threads = 4` was OOM-killed (mistakes #191). The pool is a
  cache a single pass never re-reads, so a one-pass reader lowers it
  (`queuescore.archive_pool`, the one enumerated site in
  `tests/test_memlimit_override_discipline.py`) and takes its rows OUT
  of the hold unsorted (`queuescore.copy_to_scratch`, then `bookreplay.scratch_rows`) rather
  than sorting on the archive connection. Read `rss_hold_mb` in the cost
  block before resizing a unit: it is the scan's share of the peak.
- A process that holds a DuckDB file read-WRITE cannot open the same file
  read-only from another thread: DuckDB serves same-process attaches from
  one instance and refuses a different CONFIGURATION while one is open
  (`Can't open a connection to same database file with a different
  configuration than existing connections`). `streamd`'s boot read of its
  own `stream_lifecycle` asked `read_only=True` while the flusher held the
  writer, degraded quietly and shipped inert (mistakes #149). An owner's
  reads attach exactly as its writes do (`StreamStore.announced_opens`,
  registered in `tests/test_connect_discipline.py` `WRITE_ALLOWED`), and a
  test of such a read holds a writer connection open across it.
- A DuckDB connection carries ONE pending result, and the next `execute`
  on it replaces that result without an error: a generator streaming
  `fetchmany` from the connection ends at the caller's first query
  between yields as if the data had. Measured 2026-10-30: a
  `duckdb_memory()` sample after the first yield cut a 6.9M-row scan to
  exactly 12 x 65,536 rows and yielded six of eight markets empty
  (mistakes #150). Stream through `conn.cursor()` (closed in `finally`),
  and sample a hold from a different connection than the one streaming.
- A per-unit cgroup line is one tenant's view of ITS OWN cap, and a host
  that runs out of memory kills whoever the kernel ranked -- the cost
  lands on daemons no line names. Measured 2026-11-01 12:12-13:41Z: 50
  global OOM kills in 8 episodes, none a hyxlab unit, while `hyxlab-stream`
  (anon a flat ~430 MB of 4G) logged `sock_throttled +16,000`, 66 GAP
  lines and reconnects on every channel, the poly sweep's flush segment
  ran 102 min against a 53-62 band (its `psi_full_us` 168s vs 21s the day
  before) and the collector lost a slot to an `ExecStopPost` that hung
  past the 90s stop timeout. The two terms that explained it were in no
  digest line: a 20.1 GiB python under the user's Chromium app scope, and
  **21.4 GiB of Shmem -- `/tmp` is a tmpfs on this box, so a file left in
  it is RAM held until someone deletes it** (20.5 GiB of a sibling's stale
  pytest and DuckDB-spill files, nine days old; `df -h /tmp` reads it as
  disk). The digest now prints `HOSTMEM`: 24h kernel kills with episode
  count, whether any victim was ours and the largest victim (the thing
  that WAS the memory), `MemAvailable`/`MemTotal`, `Shmem` with the tmpfs
  verdict, and lifetime memory PSI. The kill count is GLOBAL
  OOMs only; kills at a cgroup's own `memory.max` (a different kernel
  sentence) ride in a `(+N kill(s) at a cgroup's own memory.max, ...)`
  clause since 2026-11-12 (mistakes #184) -- a sibling's `testbomb`
  scopes put ~36 a day there and are not a host event. The disk rule ("enumerate every
  tenant before attributing") applies to RAM unchanged: `du -sx -BG
  /tmp/*` is a memory reading here, and so is `grep Shmem /proc/meminfo`.
  Never write a large temporary into `/tmp` on this host (pytest
  `basetemp`, DuckDB `temp_directory`, probe copies): use a directory on
  `/home` (`TMPDIR`), or it comes out of the daemons' page cache first and
  their sockets second.
- The uplink is a shared resource with no unit: read the digest's `HOSTNET`
  line before chasing a `DEAD-AIR` row, a burst of `gaierror`, or a
  receive-lag step. It prints NetworkManager's not-online spans in 24h
  (`across a REBOOT` when a boot boundary sits inside one), the kernel's
  link-downs per interface, and the default route's interface and kind.
  Measured 2026-11-20: `enp7s0` lost link 01:59:35Z, 11.7 min offline, and
  the box has run on `wlp6s0 (WIFI)` since 02:11Z (mistakes #216). A lag or
  throughput comparison across a route change is a comparison of two
  paths; say which path each side was on. Rejoining the wired link is the
  USER's (a cable, a switch port), not a pass's. On WiFi, an episode NM
  prints as `0.2 min` is ~1 min of dead path: NM's line moves when its 45 s
  DHCP timer gives up after a roam, so read the `no path from a roam N s
  earlier` clause and the roam count by radio (11-20: 5 of 7 roams onto
  `..f5:98` lost the lease, 0 of 7 onto `..f5:9c`; each cost all 26 stream
  connections ~40 s; mistakes #221). Pinning the BSSID is the USER's too.
  While associated to `..f5:98` the box's own background scan costs ~10 s
  of total path every 300 s: measured 2026-11-21 14:20-14:32Z, gateway
  ping 5 of 5 lost starting at scan age 300 s on 3 of 3 scans, and all
  3,413 trades more than 5 s late in those 15 min inside the three stalls
  (1.29% of trades late on `..98` over 1,283 min, 0 of 8.1M on `..9c` over
  804 min). QA's `trade latency dispersion sane` is this until the radio
  or the route changes; read NM's `LastScan` beside a lag burst
  (`~/scratch/tmp/netwatch2.sh`) before blaming a venue. The stream's
  stats line carries the stalls itself since 2026-11-21: `rx_gap=<longest
  s>/<silences >= 2 s>` per 300 s and `rx silence: no frame on any
  connection for N.Ns` when one of 5 s or more ends (mistakes #226) -- a
  line every ~308 s is the scan; `rx_gap` near 0.25 is a clean period. A
  STREAMFLOW row the uplink explains now says so (`uplink had no path for N
  min of it (HOSTNET)`, dead ticks `N within 15 s of a HOSTNET no-path
  span`); chase the rows that carry no such clause.
  An NM episode is a verdict on NM's own probe: since 2026-11-25 one the
  stream received straight through prints `stream received throughout,
  longest silence N s` and excuses nothing (mistakes #242; 7 of 7
  `CONNECTED_SITE` blips on the wired route, real losses were
  `CONNECTED_LOCAL`). Since 2026-11-26 those are counted, not listed
  (`N of them ... (longest silence N s in the one at ..., newest ...)`);
  quote as outages only the episodes the row SPELLS OUT (after `-- the
  rest:`); a loss NM never sampled (11-24 19:51Z, 11 s) is on STREAMRX only.
  Since 2026-11-26 the row's `N wifi association loss(es) (not roams), M
  with every stream connection silent ...` clause places such a loss: on
  the WIRED route it is the mesh node both legs plug into stalling (2 of 2
  silences 11-24..11-26, 11-19 s, ~12 connections reconnecting each) --
  the USER's gear, not a route, a venue or the daemon; do not re-trace it.
- NetworkManager's `policy: set '<conn>' (<iface>) as default for IPv4
  routing` line names NM's best DEVICE, not the kernel's route: on 12-02 it
  named `enp7s0` 5-10 times an hour while the only default route stayed on
  `wlp6s0` (mistakes #265). The route's history is the collector's `net=`
  field; HOSTNET's last clause prints it (`at each of the last N collector
  sample(s), since ... (enp7s0 before it)`) and names a wired leg with a
  link up and `NO IPv4 route at all`. That state is NM withdrawing the
  routes after `conflict detected for IP address ... with host <MAC>` where
  the MAC is the box's OWN other interface (both legs on one /24,
  `arp_ignore=0`): the row counts those (`N answered by this box's OWN other
  interface`). While the stream's sockets are on WiFi, each `N lost DHCP
  lease(s) ended a connection` is ~70 s of dead path on every Kalshi
  connection (`M within 30 s of a minute in which 10 or more stream
  connections timed out`) -- read that clause beside STREAMPING's
  whole-path minutes before tracing one. The repair (`nmcli device reapply
  enp7s0`; `arp_ignore=1`/`arp_announce=2` to keep it) is the USER's. It
  also ends at the next lease renewal that draws no conflict (10:05Z /
  22:05Z; 12-02 10:06:14Z did, after 16 h) -- and the stream's sockets
  stay on the old leg until they next reconnect.
- A shared DISK has a tightest tenant too, and on this box it is the
  kubelet: `/` is one btrfs for the archive, the siblings' lakes, Steam and
  the kubelet's image store, and the kubelet evicts pods on
  `ephemeral-storage` above `highThreshold=85`% -- ~285 GB free on a 1.9T
  device, three times QA's 90 GB floor. It crossed on 2026-11-04 07:16Z
  (196 reclaim attempts by 09:05Z, argocd evicted in a loop) while QA read
  `free 381 GB` and 5 days (mistakes #156). Read the digest's `HOSTFS`
  line: free/size/used% from `statvfs`, the window's eviction attempts,
  and the signed distance to the kubelet's threshold -- read from the
  kubelet's CONFIG (`/var/lib/kubelet/config.yaml`, defaults 85/80) when
  the window has no GC line, because the kubelet logs its threshold only
  while usage is above it (mistakes #163). QA's `archive disk headroom`
  horizon counted days to FULL for 13 days after that crossing (the
  digest had the threshold, the daily record did not); since 2026-11-07
  it is the NEARER of days-to-full and days-to-that-threshold from the
  same config, printed as both (`16 d to full, 7 d to the kubelet's 85%
  threshold (209 GB above)`), and a disk already PAST the threshold
  fails even while it is not filling (mistakes #165). A horizon on a
  shared resource is bounded by its tightest tenant's limit, never by
  the resource's last unit. What to delete on the
  shared disk is the USER's call; enumerate first (`du -sxl -BG`, then
  `find -xdev -newermt ... -printf '%s'` per tenant for the burn -- `find` here
  is `bfs`: write the bound as `2026-11-23T21:05:00Z`, a ` UTC` suffix is
  `Invalid timestamp` and under `2>/dev/null` every tenant reads 0; #237), and
  price our own reflinked slots with `btrfs filesystem du`, never `du`
  -- and its `Exclusive` is a LOWER bound (extents shared only INSIDE the
  directory print as `Set shared`); `scripts/extprice.py DIR --vs OTHERS`
  gives the upper one, and a candidate is priced when they agree (#217).
  The `HOSTFS` line's `pace:` clause is the TIME to that threshold, from the
  collector's 5-min `fs_free_b=` field read as HOURLY CEILINGS: a temporary
  file can only LOWER a free-space reading, so the hour's MAXIMUM is the
  sample with the fewest temporaries present. The first cut took the hour's
  MINIMUM from the same premise -- it pictured the churn as momentary rises
  -- and the churn is DIPS: 15-30 GB gone and back inside 5-15 min in the
  sweep hours (11-06 05:21 569.9 -> 05:30 551.8 -> 05:40 564.9 GB; 07:06
  562.0 -> 07:30 535.8 -> 07:35 552.8 -> 07:45 532.6 -> 07:55 548.4), so the
  minimum WAS the churn: hour-to-hour minima moved sd 10.6 GB, maxima 4.9;
  the 07Z minimum sat 41 GB under its neighbours', the maximum 2.3; at short
  post-reset spans the minima read 132 and 103 GB/day where the maxima read
  85 and 70 around QA's ~70 (mistakes #162). Before choosing min or max of a
  window, LOOK at the raw series around a dozen of its jumps and name the
  sign of the churn. The pace is the NET fall between the median ceiling of
  the three oldest and of the three youngest (the median ELEMENT, time and
  value together -- separate medians pair one hour's value with another's
  instant), restarted only at a ceiling rising by more than QA's
  `DISK_RISE_RESET_FRAC` (10%) -- the disk is also FREED 2-25 GB a few times
  a day (image GC, slot rotation) and those recur, so they net into the burn
  rather than resetting it; the clause names the largest in-span rise,
  because a sub-10% deletion inside the span reads as a small or negative
  net for ~12h (11-05 19Z, +30 GB). Under 6h of span the clause is
  `unresolved`, never a rate; after a reset it carries the FALL since
  (`29 GB of that rise is already gone (31% in 4.9h ...)`, since
  2026-11-24, mistakes #237) -- quote that, never a hand horizon. A cleanup that lands in STEPS each under
  the 10% reset nets in unseen (11-08 00:20-01:30Z: a sibling's worktrees,
  +19.9/+21.3/+7.4 GB, horizon 2.3 d -> 8.4 d; mistakes #166), so the
  clause also sums the in-span rises and prices the GROSS burn with its
  own horizon (`in-span ceiling rises +38 GB (largest +24 GB), gross burn
  62 GB/day -> threshold in 3.0 d`): net assumes the frees recur, gross
  assumes they do not; act on the nearer one. Replay a new instrument over the window it
  will live in BEFORE shipping its first reading: the 1 GB-reset version
  shipped at 02:40Z read `unresolved` at 18 of 24 three-hourly checkpoints
  of the prior 72h (mistakes #161); ceilings resolve 22 of 25. Since
  2026-11-16 a rise resets only above `max(10%, 50 GB)` -- at 124 GB free
  the sibling's spill lifting (+13.6 GB) was "a deletion" and the clause
  read `unresolved` 2 d from full -- and `full in N d` is followed by
  `first ENOSPC in M d at the window's largest dip`: quote the second
  (mistakes #204). A sample taken before a cleanup in the
  cleanup's own clock hour is not a dip (`health.sample_dips`; until
  2026-11-19 it printed `first ENOSPC NOW ... (105 GB)` at 103 GB free,
  mistakes #214). Since 2026-12-05 that holds for a rise of ANY size: a
  dip is measured to the level the disk had been at before it, so a
  +9.9 GB rise at 26 GB free no longer reads `largest dip (10 GB)` for
  the next 24 h (mistakes #281). The clause still carries up to two
  hours of plain burn as "dip"; a largest dip near the hourly burn is no
  dip at all -- tabulate `fs_free_b=` by the hour before quoting it.
- A retention window's plateau is the PRUNER's comparison, not its
  constant: `RawFrameWriter.prune` drops `name < today - RETAIN_DAYS`, so
  with 14 it holds 15 day directories (14 closed + the running day) and
  the first prune of a directory lands the day AFTER it turns 14 days old
  (`rawframes.held_day_dirs`, mistakes #159). A model that plateaus at the
  constant is one day's frames (~15 GB) short. The writer counts its own
  prune errors and never raises; the stream stats line carries
  `raw_pruned_days`/`raw_errors`/`raw_last_error` since 2026-11-05 -- grep
  the journal for `raw_pruned_days': 1` on 11-07 to prove the first prune.
  The plateau is a count of DIRECTORIES, not of bytes: every raw file is
  hard-linked into the sibling's lake (`st_nlink` 2, measured 2026-11-06
  on all 48 files of the day the first prune drops), so the prune frees
  0 B and raw frames stay a ~17 GB/day burn, the model's largest term
  (mistakes #164). `qa._raw_frames_growth` stats the oldest held day and
  the headroom line says `oldest day has N hard-linked file(s), the prune
  frees nothing` (N counts FILES, not links); before calling any rotation net zero, read `st_nlink` on the
  file it drops.
  The files under `data/raw_frames` are NOT only ours to write: the
  sibling's `hylshi-raw-frames-recompress-d1` rewrites every closed day in
  place at `zstd -19 --long=27` (about half the bytes; name and mtime kept;
  mistakes #188). The 5-min collector ledgers each closed file's as-written
  size first (`collector.rawsizes`, `data/raw_frames_sizes.jsonl`), the
  digest tells a rewritten file by its zstd header (window >= 2^27) and
  counts it at the ledgered size, and only a file rewritten before it was
  ledgered prints `NOT COMPARABLE` / `N rewritten prior day(s) left out`
  -- never difference raw-frame bytes by hand across days (`du`, `ls`)
  without the ledger, and a free-space
  series that goes flat while that job has a backlog is the job, not the
  burn stopping (`journalctl _UID=1000 -g raw_frames_recompress_d1`).
  The burn's SPLIT is the digest's `RAWFRAMES` line (newest complete day by
  channel vs the median of the 7 before it, `STEP` over +50%; the running
  day's closed hours vs the same hour files 1 d and 7 d back): the 11-07
  ticker-channel doubling was read by hand on four passes before it had a
  name. Read the line, never `du` the day directory, before calling a
  raw-frame step a weekend effect. The writer compresses at zstd level 9
  since 2026-11-11 08:43Z (`rawframes.ZSTD_LEVEL`; measured -31% books /
  -32% ticker as a share of raw against level 3, mistakes #177), so a day
  or hour compared across that instant reads ~-30% with the wire
  unchanged: compare bytes as a SHARE OF RAW (decompress and count)
  before calling it a traffic drop. "No lever of ours" on a burn is a
  claim about every constant of the writer, not only scope and retention.
- A worst-over-window rate assumes the quantity is MONOTONE inside the
  window. `qa._fs_burn` (max burn over 14 d of free-space samples) nets
  a deletion into every older sample: the 11-06 run would have printed
  30 GB/day over 12 d the morning after the user freed 339 GB, against
  ~70 GB/day on both sides of the step (mistakes #160). Samples before a
  rise above `DISK_RISE_RESET_FRAC` do not vote, the LIVE reading is the
  series' last point for that test (the series is appended after the
  rate is read), and the line says `series reset by a +N GB rise`. The
  day after a cleanup, the model is the burn; the measured burn returns
  the day after that.
- A retry ladder's budget is a GUESS about another process's hold, and
  the ladder's ledger says when the guess goes stale. `hyxlab-signals`
  (04:40Z, by design 25 min into the poly sweep) read the GDELT watermark
  through `open_retry`'s 58 s ladder OUTSIDE `data/writer.lock`, while
  the sweep's done lines printed a worst write-burst hold of 69-81 s
  every routine day; the signals ledger read `budget_frac` 0.10 -> 0.90
  across nine contended runs and the unit died at 1.0 on 2026-11-08
  (mistakes #167). A reader that is already in the writer club (it takes
  the flock to write seconds later) takes the flock to READ too: a
  queue waits exactly as long as the holder holds. For a reader that is
  not, size the budget from the holder's MEASURED worst hold, and treat
  a `budget_frac` that climbs run over run as the alarm it is.
- A daemon that PUBLISHES its own hold on a shared file has handed the
  digest a series, and a series nobody differences is a reading nobody
  took. `hyxlab-shadow`'s 300 s line carried `held_s_total`/`held_n` for
  17 days while its per-poll hold on `hyxstream.duckdb` climbed 0.085 s
  -> 0.46 s (the stream's `flush FAILED` 22 -> 150/day was filed as a
  plateau; mistakes #169). The climb is ~0.27 s of per-attach scan setup
  over a table that follows the FILE (273 -> 352 GB over 11-10..11-16,
  +13 GB/day, ~0.3-0.65B rows/day; 1.72 -> 1.79 ms of hold per GB) -- the
  archive's size, not the poll's rows -- so it does not stop. Read the
  digest's `SHADOWHOLD` line (hold/poll now vs the 7 d window's start,
  `CLIMB` at x1.25, flush collisions by holder; since 2026-11-16 `tracks
  the archive: file A -> B GB xR, hold per GB xS` from `stat` of the live
  file and the backup slots -- chase only `BEYOND THE ARCHIVE`, hold per
  GB up x1.25; mistakes #202; since 2026-12-03 a span no slot on disk reaches is
  sized from the backup's nightly `[backup] ... (N MB` journal line, the row
  says `sized from the backup's journal lines`, and `unread` means that
  journal is gone too); the levers are the poll period (amortises the
  constant) and the archive layout, neither taken yet. Since 2026-11-15
  the ratio is taken WITHOUT a single 300 s line that carried 10% or more
  of the span's held seconds, and the line names it (`one line carried
  66.3 s of the 260.2 s (11-14 22:02Z), 0.565 s/poll without it`): chase
  that by its timestamp, it is not the constant climbing. The constant is
  DuckDB loading the table's row-group metadata on a fresh attach (78.6k
  groups at 9.66B rows, ~5 us each), measured 2026-11-11: the first
  filtered statement pays it -- at PLAN time under statistics propagation
  (`EXPLAIN` alone 0.55 s, the execute after it 0.04 s), at scan time with
  that optimizer off (same total) -- and a cursor past the table's newest
  row pays nothing (0.001 s, pruned on the table-level stats). `close()`
  after a load is another ~0.12 s inside the hold. Refuted as levers:
  `disabled_optimizers='statistics_propagation'` (0.39 vs 0.39 s on the
  real poll body) and a `rowid >` cursor (1.04 s for zero rows). Time a
  query's `EXPLAIN` apart from its execute before naming which half of a
  hold is "the scan".
- A window that excuses a VENUE's schedule is anchored to the venue's
  clock. Kalshi shuts Thursdays 03:00-05:00 US Eastern (07-09Z EDT, 08-10Z
  EST); QA excused a constant 06-10Z for two Thursdays after the 11-01
  fall-back, with the shift predicted in the wiki on 10-15 and left as a
  sentence (mistakes #182). `qa.kalshi_closure_windows` is the one
  definition; the digest prints `VENUE-CLOSED` for dead air wholly inside
  it and `DEAD-AIR` with the minutes outside otherwise -- chase only the
  second. A dated prediction about our own code ships as the change or as
  a test that goes red on the day.
- The kubelet's disk threshold is crossed by the FLOOR, not the level.
  The sibling's `hylshi-partition-nightly` (05:20Z) and `hylshi-lake-nightly`
  (07:00Z, 1-3.6 h) spill DuckDB temp files into `hylshi-lake/.spill`:
  7-43 GB gone and back in minutes, daily (measured live 2026-11-13: free +
  spill constant at 308-312 GB while free swung 297-305; mistakes #189).
  With the level 11 GB short of the line the 07:30Z dip evicted pods. Read
  the `HOSTFS` line's `24h floor ... PAST the threshold by N GB` clause; a
  5-min floor is an upper bound on the kubelet's 10 s one, so `short of`
  proves nothing. The usable headroom on this disk is the level's distance
  minus ~45 GB of the sibling's nightly spill. The line's attempt count is
  the pressure's DURATION in ~10 s passes; its cost is the clause after it
  (`= N pod(s) evicted (...), M pass(es) with no evictable pod left, ...`,
  mistakes #190) -- quote the pods, never the attempts.
- HOSTFS is the disk's NET fall and cannot say whose it is: the digest's
  `ARCHBURN` row (since 2026-11-22) is our own DuckDB archives' growth
  since each one's newest backup slot (`stat` only), the summed rate and
  how long it ALONE takes to fill what is free -- a lower bound on the
  burn. First reading: `hyxstream.duckdb +0.39 GB/h, hyxlab.duckdb +0.03
  GB/h | ours 0.42 GB/h = 10.0 GB/day`. A free-space series that goes flat
  after a change of ours is the change only if no tenant freed in the
  span: the 10:12Z "the raw copy WAS the burn" was the sibling's recompress
  handing back 1,374 MB (mistakes #234). Since 2026-12-02 the row ends with
  what the stream daemon WROTE for that growth, from its own
  `/proc/<pid>/io` (first reading `wrote 313.1 GB to the device in the 11.9
  h of this run (26.4 GB/h = 634 GB/day ...): x66 the +0.40 GB/h its
  archive grew`): every flush's checkpoint rewrites the row-group metadata
  of each table it touched, ~123 MB whatever it inserted, growing with
  `book_events`. Size any bench of a write attach by the target's
  row-group count; a per-flush byte figure is stale a week later.
- A write rate spends the DRIVE even while the disk has room: the digest's
  `HOSTWEAR` row (since 2026-12-04, mistakes #273) is the archives' device's
  since-boot writes from the root cgroup's `io.stat` (equal to
  `/proc/diskstats`), per day and per year, against the model's rated
  endurance (`health.RATED_ENDURANCE`; the 990 EVO Plus 2TB is 1,200 TB
  over 5 y) -- `OVER THE WARRANTY'S PACE xN` is the rating spent inside the
  warranty's term. First reading: `5.75 TB written in the 3.43 d since boot
  = 1.68 TB/day = 612 TB/year ... spends in 2.0 y from new -- OVER THE
  WARRANTY'S PACE x2.6 | by cgroup: user.slice 64.2%, ..., charged to no
  cgroup 35.6% | hyxlab-stream.service 671 GB/day ... = 62% of
  user.slice's`. `charged to no cgroup` is the kernel's own writeback
  (btrfs metadata, DUP here, and log commits), not a missing tenant. The
  row is a RATE since boot: wear to date is `sudo smartctl -a
  /dev/nvme0n1` (`Percentage Used`, `Data Units Written`), the USER's.
  `/proc/<pid>/io` `write_bytes` is charged when a page is dirtied,
  whatever backs it -- a session whose child copied 509 GB to the NAS
  reads as a 300 GB/day writer (inferred, not isolated: the three largest
  live counters sum past `user.slice`'s device bytes only with that copy
  in); take a cgroup's device bytes from `io.stat`, and a process's own
  counter only for a process that writes locally.
- `statvfs` free on btrfs is an estimate: a write fails ENOSPC when METADATA
  cannot grow (chunks full, no unallocated space for another), whatever
  `df` reads. The `HOSTFS` line ends with the split since 2026-11-15
  (`btrfs: 56 GB unallocated + 126 GB free inside data chunks; metadata 5.5
  of 12.0 GiB (6.0 GiB of room past the reserve)`); `METADATA TIGHT` there
  means the days-to-full figure is already wrong. `btrfs filesystem usage
  -b data` runs unprivileged.
- The journal is on the disk it reports on: journald stops GROWING under
  4 GB free (`SystemKeepFree` default) and keeps recording by recycling
  its own 4 G of archives -- measured 2026-11-23, continuous for 3 h at
  1.7-4 GB free (mistakes #235); it drops lines only once it cannot
  write at all, so a grep for `Errno 28` that returns 0 is clean only
  beside a witness. Read the digest's `ENOSPC` row: `journal continuous`
  or `JOURNAL SILENT` spans (the stream's 300 s stats line missing >
  600 s, the span from the window's start to the first line included --
  `the window's start ... or earlier` is an outage that began before the
  read), which are uncounted failure time with no `HOSTFS` sample inside
  them either (mistakes #222); under 4 GB the row's last clause says
  `STILL RECORDING` or `NOT RECORDING` from the witness's last line.
- A last-eviction time hours old is not relief. When the control plane is
  down the kubelet has no node object and its eviction manager logs
  `failed to get summary stats` every 10 s instead of an attempt (11-13
  23:37Z after a reboot: 1,109 passes in 3 h, disk 23 GB past the line;
  mistakes #193). `HOSTFS` prints `eviction manager BLIND since ...`; while
  it does, the pod count is frozen and says nothing about the disk.
- Report a finished shadow run BEFORE restarting the shadow again:
  `latest_complete_run` (the nightly divergence unit's and QA's subject)
  is the NEWEST finished run with fills, so a restart moves it off a run
  whose report failed without a word (11-14: the 11-day run needed
  `python -m simulator.divergence --run <id>`; mistakes #192).
- After a host crash, read the digest's `CUT` rows first: a oneshot the
  crash killed leaves a start with no close in a dead boot, its timer
  stamp says the slot was taken, and nothing reruns it until the next
  slot (11-14: the poly sweep, 7 min in; mistakes #195). Restart a CUT
  daily unit by hand (`systemctl --user start --no-block <unit>`) unless
  its next slot is nearer than its wall time.
- A shadow seed line with few top states for its events is a BLIND start,
  not a boot race: the seed floor must be the earliest of each stream
  shard's last break (`bookreplay.seed_floor`), never the newest gap row
  (mistakes #196: `452312 archived events (0 top states)`; ten hours for
  snapshots/h to climb 4k -> 39k as shards reconnected). Read the seed
  line after every shadow restart -- `N shard(s)`, the gap rows replayed,
  any shard named past the 24 h lookback -- and read snapshots per event
  on the 300 s line; a divergence match rate cannot see a premise the
  replay shares. The digest's `SHADOWSEED` line does both readings
  (`BLIND`: a large seed with no top state; `BLIND-START`: a first hour
  under 2% snapshots per event, or under 0.4x the newest hour's; `CAPPED`:
  shards past the lookback; `NO-SEED`: the newest start printed no seed
  line at all -- the seed raised, mistakes #238, and until 2026-11-24 the
  run then traded unseeded while the row described the previous run)
  -- replayed over the journal it flags all four
  blind starts of 11-03..11-14 and passes the fixed run. The shadow's poll is 60 s since 2026-11-14 (hold is a
  constant ~0.54 s per attach whatever the batch): on SHADOWHOLD, s/poll
  should not have moved and duty should be ~1/3.
- Before a promote, the prediction "nothing restarts" is a command's
  output: `git diff --name-only stable main | .venv/bin/python
  scripts/daemon_imports.py intersect <root> --allow-empty` for
  `collector.streamd` and `simulator.shadow`. On 2026-11-14 a
  directory-wide `ruff format hyxlab simulator` rewrapped
  `hyxlab/lockid.py`, `git add -A` staged it unread and the promote
  restarted a 16.8 h stream run for whitespace (mistakes #197). Format
  and stage FILES, by name; read promote's output from the top
  (`== what this promotion moves ==`), never through a `tail` -- and
  never through `head`, which closes the pipe and SIGPIPEs the script
  before its restart step (12-01: `stable` moved, the stream stayed on
  old code, no line said so; mistakes #259). Send it to a file, read the
  file, then check each daemon's `ActiveEnterTimestamp`.
- Two time windows on the stream archive are two queries (or a `UNION
  ALL` of two single-range selects), never one `OR`: DuckDB's zone maps
  prune a conjunction on `recv_ts` and do not prune a disjunction.
  Measured 2026-11-15 on a 400M-row sorted synthetic: one range 0.010 s /
  4 MB pool, the OR of two 0.329 s / 176 MB, a full scan 0.516 s / 275 MB,
  the UNION ALL 0.019 s / 6 MB. On the real archive the OR form ran 85 s
  to 46.4 GiB anon from the then-uncapped autoloop unit and the global OOM
  killer ended the run (mistakes #198). `hyxlab-autoloop.service` is now
  `MemoryMax=20G` + `OOMPolicy=continue`: an ad-hoc read that dies with
  exit 137 hit that cap -- fix the predicate, do not retry it.
- The Kalshi sweep's wall includes its QUEUE on `data/writer.lock`, which
  no attach ledger sees (the flock is taken before `held_open`): read the
  done line's `lock_wait` (`min`, `worst_s`) and the `[burst] long lock
  wait ... last holder` lines before calling a slow `small` class the API
  or the host. It overlaps the poly sweep 06:10Z -> ~10:45Z, so the poly
  sweep's `held ... in total` is this sweep's queue (mistakes #208:
  poly holds 3,487 -> 5,647 s, small class +2,700 s, wall 12.46 h of 12.5).
- The Kalshi sweep asks for candles of same-window markets 100 to a request
  since 2026-12-04 (`sweep.BATCH_CANDLES`, mistakes #277; the venue charges
  the bucket per REQUEST, 50 of 600, whatever the ticker count). Its done
  line carries `candle_batches` (`requests`, `markets`, `fallback_markets`):
  a fallback count that is not ~0, or `candle batch of N refused` lines, is
  the batch endpoint changing -- the sweep then runs at the old 0.45 s a
  market and loses nothing. Every wall figure in the wiki dated before
  12-05 is in the old unit; before budgeting around a measured rate, name
  the unit the venue charges in.
- The Kalshi sweep's watermark steps over a market that settles AFTER a
  later-closing sibling was swept (mistakes #282: `KXSILVERH-26DEC0401`,
  closed 06:00Z, settled 15:26Z, the watermark already at 14:00Z; 74
  markets in 34 h, 58 of them untraded -- the traded ones `collector.
  reconcile` repairs from the trade wire after its two-day grace, the
  untraded ones nothing else sees). `python -m collector.settled_audit
  --hours 30` walks
  everything that settled in the window across all series (~4 requests an
  hour of window at 1 a second, the archive held under half a second) and
  prints each never-listed market's series with the repair command;
  `--commit` runs the sweep's below-watermark repair for each. Since
  2026-12-06 the standing sweep runs it as its LAST STEP
  (`sweep.SETTLED_AUDIT_STEP`; window = since the start of the last run
  whose audit completed, less an hour, from `data/settled_audit.jsonl`;
  every hole repaired and read back): read `settled_audit` on the sweep's
  done line by its `status` -- `clean` / `repaired`; `unrepaired` (a
  market still has no row after its close time was asked, or `no_close`:
  it carried none to ask by); `incomplete` / `error` (the next run's
  window reaches back, nothing is lost by waiting); `not_run` (the sweep
  aborted) -- and QA's `kalshi late settlers audited and repaired` fails
  on the middle three and on `clipped` (a floor older than 168 h: the
  hours before it are the by-hand run's). By hand only for those hours or
  after days without a completed sweep, never inside 04:15Z-11:30Z.
  `tape_owed` is the trade pass's (a market listed whose tape request was
  refused), `above_watermark` an errored or truncated series' own resume.
  The audit's repair is NOT clamped to the 60-day purge horizon
  (`sweep_series(purge_clamp=False)`): the venue settles markets months
  after their close (12-03: 1,414 that closed 08-03..09-25) and still
  lists them by close time with their candles -- the horizon is no
  evidence about a market on today's settled listing. Every other
  `--refetch-from` stays clamped.
  The venue purges at ~60 days: a hole older than that is gone.
- The poly sweep walks an OPEN market's prints since the run that last
  fetched it, 20 markets to a merged request, since 2026-12-05
  (`poly_sweep.SINCE_WALK`, mistakes #278). Read `[poly] tail plan:` and
  the done line's `tail_since`: `audit_missed` must be 0 (a rotation-day
  market is walked AND tailed; nonzero is the merged feed dropping prints
  -- set `SINCE_WALK = False` and promote; QA's `polymarket since-walk
  audited clean` fails on it daily and prints SKIP on a day with no done
  line); `fallback_markets` in the
  hundreds is the venue refusing the merged request, and the run then
  costs what it did before with nothing lost. `segments.open.trades` now
  counts prints FETCHED by walks and rotation tails (~1M, was 4.4M): its
  fall is not a traffic drop. The walk lives in
  `collector/venues/polymarket_tail.py` because `polymarket.py` is in the
  stream daemon's import closure: client code for a batch unit goes in a
  module the daemons do not import, or the promote restarts the stream.
- `trades_tail`'s 3,000 is OUR cap since Data API v2, not the venue's
  (mistakes #279): a closing market that printed more than 3,000 since
  the previous run loses the rest for good under the tail alone (4 of 238
  closings on 12-03, 2,484 prints). `poly_sweep.CLOSED_WALK` (on from
  the 12-06 run) walks a closing market as well as tailing it; read
  `tail_since.walk_extra` and `closed_partial`;
  `FIRST_SEEN_PAGES` (0 = off) does the same for a market with no floor.
  A market holding 3,000+ prints in `trades` holds a SAMPLE of its tape
  (19 of 21 probed tapes were longer at the venue, median x1.17, max
  x10.7): never read volume, VWAP or a trade count off one as if it were
  the tape. The by-hand repair is `python -m collector.poly_tape_backfill`
  (plan-only without `--commit`; resumes from `data/poly_tape_backfill.
  jsonl`; refuses under 20 GB free; never inside 04:15-09Z).
- The poly sweep's flush is priced per FLUSH, not per row (one read of
  every poly `trade_id`, 3-11 s), and since 2026-12-05 a batch is due at
  100,000 staged rows or 1,000 enumerated markets (`poly_sweep.flush_due`,
  mistakes #280) -- until then every 100 enumerated markets, 195 bursts a
  run, 138 of them for a closed segment that fetched 9 markets in 100.
  Read `attach_wait: N attaches` (26-46 expected) and `flush_steps_min.
  trades` beside `held ... in total`. A trigger counted in a unit (markets,
  series, cycles) is re-read whenever a change empties or shrinks what
  one unit carries.
- The poly sweep can ask price history 20 tokens to a request
  (`poly_sweep.PRICES_BATCH`, built and rehearsed 12-05, OFF until the
  12-06 run is read; `PricePlan`). Once on, read `[poly] price plan:` and
  the done line's `prices_batch`: `audit_missed` must be 0 (a rotation-day
  token is asked both ways; nonzero is the batch dropping points that sit
  below tomorrow's watermark -- switch off and promote), and
  `fallback_batches` in the tens is the venue refusing the batch, which
  then costs what singles did with nothing lost. A token with no
  watermark rides a batch of its own kind, five 14-day requests for 20
  tokens (`first_tokens`; `requests` counts requests, `batches` batches):
  `first_tokens` far above twice the tail plan's `full_new` is tokens the
  venue never priced, asked 62 d back every run.
- Before a promote, run every test that scans the repo plus every test
  naming a touched module (43 files, ~60 s on 12-05) -- the gate stopped
  twice in two days on a scanner outside a by-eye pre-check, 8 min each:
  `.venv/bin/python -m pytest $(grep -lE 'rglob\(|PACKAGES = ' tests/
  test_*.py) $(grep -lE '<module names>' tests/test_*.py) -q`.
- Kalshi's limiter is ONE bucket per host: 600 deep, 200 a second, 50 for
  a candlesticks, batch, trades or events request AND for a `/markets`
  listing the venue has not just served, which prints no header (venues.md,
  measured 2026-12-04). So the collector's `/markets` 429s under the sweep
  are the sweep's candle and tape requests emptying it, whatever endpoint
  each side calls. The sweep's progress lines end `bucket min N mean N of
  600 over N (N under 100, N refused)` and its done line carries `bucket`:
  read those beside `--kalshi429-hourly` before attributing a 429 to a
  tenant. A probe of the venue is a handful of paced requests bracketed by
  costed ones, never a load test (`kalshi.py`'s own rule): the refill was
  read off six requests.
- A full disk does not ride the Kalshi sweep's lock fuse (mistakes #223):
  `[sweep] ... SKIPPED: archive disk FULL` waits up to 25 min for 2 GB
  (`disk_full_skips`/`disk_full_wait_s` on the done line) and only then
  aborts. The sibling's `lake-nightly`/`partition-nightly` refuse under
  60 GB free (`tools/free_space.FLOOR_GB`, exit 73) -- below it their
  spill dip is OFF and it returns the day free space passes 60 GB; its
  `loop-propose` (10:20Z) has no such floor and its start gate WAITS on
  `hyxlab-autoloop.service`, so it starts when our run ends. Its 5-minute
  `hylshi-family-books.service` refuses under the same 60 GB with exit 1
  and no output (12-03 18:35Z, the first tick at 59.95 GB; 12-02 15-21Z
  to the tick). The sibling's governor trace is EVERY sibling job that
  calls Kalshi, twelve callers on 12-04 (mistakes #274): with the
  collector stopped the hourly `sibling` column still reads ~580 req
  (`coinrace_capture` + `lip_book_recorder`) or ~2,000 (a
  `trade_history_backfill` from 05:15Z), and `--` only when all are
  idle. Read the digest's `KALSHI429` `by caller:` clause before calling
  the sibling's number its collector; `--kalshi429-hourly` prints each
  hour's top two callers as `name req/429s` and `--kalshi429-pairs` the
  job behind the nearest sibling 429. The 10:25-10:40Z dip was
  absent on both mornings read under 60 GB (11-29, 12-02).
- The poly sweep's hold on `hyxlab.duckdb` is a SUM of statements: read
  the done line's `flush_steps_min` (`trades` = the dedup that decodes
  every poly `trade_id`, ~6-7 s a flush on a quiet slot; `close` = the
  checkpoint) and the `[poly] long flush:` lines' clock times before
  attributing a slow flush to the disk, the sibling or the table
  (mistakes #209). A predicate rewrite of that dedup does not help
  (ts bound -30%, bound IN list x1.9 worse, two-step equal; #208).
- A replay reproduces production only on production's INTERPRETER:
  `hyxrestration-stable/.venv/bin/python`, never the dev venv. DuckDB's
  binding retries a failed `import pandas` twice per bound Python value
  (~25 us each, pure user CPU on the calling thread): a 250,000-row x 8
  stage was 50.0 s in the stable venv and 0.46 s in the dev one, which was
  both sweeps' 45-80 s `long write burst` for months and invisible to every
  dev-venv replay (mistakes #212, #213). pandas/numpy are pinned in
  `scripts/requirements-stable.txt` for DuckDB alone; a `[store] WARNING:
  pandas is not importable` line means the tax is back. Read a long burst's
  `[by statement: stage .., dedup .., python ..; cpu N s main thread, N s
  process]` tail against `stage 0.9, dedup 0.8` (252,991 Kalshi trades) and
  `stage 1.1, dedup 7.2` (300,000 poly); when a production-only cost
  survives every variation of the input, diff the two venvs' `pip list`.
- "Reads a copy" moves a batch reader off the stream's LOCK, not off its
  DISK: the stream's held seconds per period are x1.3-2.3 inside QA's
  eleven minutes on eight days of eight (worst flush 4.6-25.8 s), and the
  03:30Z backup's block scan does it to one period a night (mistakes
  #270). Nothing is lost; no lever is available to a user unit here (`io`
  is not delegated to the user manager, the NVMe scheduler is `none`).
  QA is not alone in those minutes: the sibling's
  `hylshi-archive-reconcile.service` starts ~09:51Z daily and runs 13-22
  min, and the one period under it BEFORE QA starts already holds
  x1.13-2.00 the morning's baseline (9 days of 9; mistakes #275); flushes
  of 14 s or more appear only where both run. Since 2026-12-04 the row
  names the other run itself (`J of them overlap a batch run that is not
  a hyxlab unit (hylshi-archive-reconcile.service ...), P of those under
  a run of ours as well -- there the cost is the pair's`; every user
  unit's completed runs are read, a run shorter than the hold is no
  address) and QA runs at 17:10Z, off the reconcile: the registered
  5-run read is in `docs/wiki/status.md` (12-04), read with
  `scripts/run_window_hold.py hyxlab-qa.service --since "<day> 00:00"`
  (worst flush and most held seconds under each run of a unit, against
  the 30 min before it; journal only). Read over every daily unit on
  2026-12-04 (11-22 on): of OUR batch units only QA moves the stream
  (backup, divergence, atlas, signals, tradepass: median x0.99-x1.16, no
  flush of 15 s); the sibling's `lake-nightly` (07:00Z, 1.8-3.5 h, off
  under 60 GB free) is the other cost -- worst flush median 8.7 s, 30.2 s
  alone on 11-27 08:55Z, most held x1.55-x3.58 -- and its
  `combo-uniform-sample` (09:39Z, ~80-130 min) is a third tenant of
  QA's old window. Re-read every hour-anchored
  budget in `collector.qa` (grep `10:00Z`, `17:10Z`) before moving QA
  again: `POLY_TRADE_TAIL_FRESH_H` breaks for a slot past ~00:00Z.
  Read the STREAMHOLD row's `N of them overlap a batch run of ours (...)`
  and `K of them overlap a sweep's long write burst on the same device`
  (the two longest QA-window flushes also sat under 94-142 s poly bursts;
  a burst alone moves the worst flush 1.9 -> 3.4 s) and chase only
  `overlap(s) none`. A burst printed as `[lock wait behind <unit>] N s` is
  a hold its holder never printed (the poly sweep prints its own flush at
  60 s, the Kalshi sweep at 30): the digest read it from the line of the
  sweep QUEUED behind it, so N is the queue, a lower bound on the hold
  (12-03 10:34Z, 51 s behind the poly sweep under a 16.0 s flush). That
  flush also sat inside the sibling's 10:20Z `loop-propose` dip: on the
  three days it took 9-19 GB (11-26, 11-27, 12-03) the stream held 56-90 s
  a period in 10:30-10:40Z against ~31 s an hour later, worst flush
  12.3-16.0 s; on two days without it (11-29, 12-02) 46-59 s, worst
  4.0-7.6 s. Read `fs_free_b=` across a long flush before calling a burst
  its cause. A rehearsal on reflink copies of the
  stream archive is not "no daemon touched" either: each clone is
  0.5-2.4 s and each delete 0-7 s of filesystem-wide fsync stall (up to
  6.4 s on one stream flush) -- reuse ONE copy per rehearsal, and never
  delete one in steps (6-18 s, measured).
- The stream daemon's own hold on `hyxstream.duckdb` is on its stats line
  since 2026-11-18: `flush_hold=<flushes>/<total s>/<max s>` per 300 s
  period, `long flush: held Ns for N rows` for any flush holding a whole
  15 s period, and the digest's `STREAMHOLD` row sums the window (first
  readings 1.1 -> 2.0 s/flush, 7 -> 12% duty; mistakes #211). Read `total
  / 300` as the writer's duty on the file before pricing any reader's
  retry ladder against it. Since 2026-11-19 14:38Z the flush stages its
  CSV files BEFORE the open (1.57 -> 1.35 s/flush, trade receive-lag p99
  87-141 -> 46 ms) and goes back to open-first after any failed flush
  until one lands; what is left of the hold is DuckDB's insert, commit
  and checkpoint. A prediction priced on a bench's 300k-row flush missed
  by 2x at production's ~105k: size a bench input from the stats line.
  The line also carries `flush_steps=<stage in hold>/<load>/<commit>/
  <close>` (STREAMHOLD `by step`): first reading close 1.17 of 1.55 s a
  flush -- the hold is the checkpoint at connection close. Deferring it
  (`disable_checkpoint_on_shutdown`) is REFUTED, 2026-11-19: the WAL it
  leaves makes every open replay it and load the row-group metadata --
  writer 0.65 -> 0.39 s a flush, each reader attach +0.55 s (scratch, 110k
  groups). Both costs follow the ROW-GROUP COUNT of the written file; a
  synthetic sized in rows (1,230 groups at 150M) shows neither. And a hold
  timed from "the connection exists" cannot see a cost moved into the open.
- Until 2026-11-18 every stream restart locked readers out of the
  stream archive for 1-4.5 min and held every books shard back from
  connecting: each at-boot shard ran `max(recv_ts) FROM book_events WHERE
  venue = ?`, a 43.6 s full scan (mistakes #211). `last_recv_ts` is now
  bounded by the table's own tail (0.69 s) and read once per channel.
  After a stream restart, read the gap between `starting` and the last
  `kalshi-books-N: connected`, and the shadow's `exhausted_n`: shards
  minutes apart or a ladder lost again means a boot read has outgrown its
  bound. Any query the daemon runs at boot gets the #158 rule first --
  bound it on `recv_ts`. The shadow prints `poll FAILED x1 (refused by
  <unit> pid N; ...)` / `NOT a lock refusal` once it runs post-#211 code.
- The stream daemon's receive path is ONE thread, and since 2026-11-20 its
  stats line says how late that thread ran: `loop_lag=<worst s>/<wakes >=
  1 s late>` per 300 s, plus `loop stall: the event loop ran N.Ns late` at
  its own clock time for a wake 2 s late (a lower bound, at most 0.25 s
  short). Since 10-24 ~95% of its `no close frame` drops (27-113 a day)
  land in 08-15Z on every connection of both venues alike (mistakes #220):
  read `loop_lag` across a burst of drops before blaming the path, a venue
  or the sweeps -- and count drops by the exact error string, never by
  `retry in`, which flush failures and 429s print too. The exact string is
  `no close frame received or sent` (closed under us); `keepalive ping
  timeout; no close frame received` is a silent PATH -- 26 per WiFi roam
  episode on 11-20, every connection once (mistakes #221).
- Under 6 GB free the raw-frame copy YIELDS the disk to the parsed archive
  (`rawframes.DISK_YIELD_BYTES`, since 2026-11-21; mistakes #227): files
  closed, frames discarded and counted as `raw_yielded` on the stream stats
  line, one `raw frames: YIELDING the disk to the archive` line going in
  and one `writing again` coming out (1 GB above the floor). A `RAWFRAMES`
  day or hour that reads short across such a span is the yield, not the
  wire -- grep the journal for `YIELDING` before calling it a traffic drop;
  and a parser repair cannot reach inside the span. Two writers where one
  is a copy of the other need that priority on EVERY resource they share.
- STREAMFLOW's total is a sum: read its last clause. `CHANNEL STARVED under
  25% of its own median while the total held` names one channel losing to
  another on a shared bottleneck (11-21 17:05Z: books x2.7 on the WiFi path,
  `kalshi-ticker` timing out once a minute, ticker at ~10% for 3.5 h+ while
  the total ROSE; mistakes #228). Then count that connection's `keepalive
  ping timeout` lines by distinct MINUTE per hour -- a roam is 26 in one
  minute, a starved path is one or two in nearly every minute -- and check
  the sockets' receive queues (`ss -tnH -p`, near zero = the path, not the
  loop) before touching the daemon.
- The digest's `STREAMRX` row (since 2026-11-21) counts the 300 s periods
  whose longest frame-less stretch on ALL connections reached 4 s, with the
  late loop wakes in those same periods as the path-or-loop alibi. First
  reading: `37 of 70 period(s) ... (53%), 15:29Z..19:46Z, busiest hour 17Z
  with 12 | longest 9.0 s | 0 late loop wakes` -- the WiFi scan every ~308 s
  on `..f5:98`. Under a congested path the stalls stop reaching 4 s (none
  after 19:46Z on 11-21 while the ticker starved): a clean STREAMRX is not a
  clean path -- read STREAMFLOW's starved clause beside it.
- STREAMFLOW's starved clause measures a channel against the window's OWN
  median, so a starvation past ~9 h lowers its bar and prints `back to N%`
  while the connection is still dying (mistakes #230). The direct reading
  is the digest's `STREAMPING` row (since 2026-11-22): `keepalive ping
  timeout` per connection by distinct minute, whole-path minutes (10+
  connections at once: a roam) counted apart, `CONNECTION STARVED NOW` at
  15 or more of the last 60 min. Quote that row, not the clause's share,
  for whether a starvation is over; a books shard named there is losing
  its markets' books to a resnapshot every reconnect.
- "Rows landed" is not "rows landed on time": every Kalshi frame carries
  `sending_ts_ms` and `python -m collector.rawlag [YYYY-MM-DD/HH] [--channel
  books|ticker|trades]` reads receive-minus-send per connection from one
  raw-frame hour file (20 s, nothing attached; mistakes #231). Wired
  baseline p50 0.02-0.03 s / p99 0.06-0.10 s; on the saturated WiFi path
  11-22 02Z books p50 0.6-1.9 s / p99 7-26 s, ticker p99 32 s. Run it over
  the hours a latency, queue-position or shadow-fill report covers before
  quoting the report, and before blaming a venue for a late trade.
- The lag ledger reads raw-frame FILES, so it is `UNMEASURED` exactly
  while the raw copy yields the disk (#227). The stream stats line carries
  the same reading from the daemon's own two clocks: `rx_lag=ticker:<p50>/
  <p99>/<frames>,trades:...` per 300 s (`streamd.RecvLagWatch`; replayed on
  the 11-22 09Z hour it prints the ledger's 0.14 / 5.86 and 0.16 / 4.85 s
  exactly). Shipped DEFERRED 2026-11-22: it appears from the stream's next
  restart -- grep the stats line for `rx_lag=` before assuming it is there.
  It includes this box's clock error; read a step, not the last 10 ms.
- Since 2026-11-22 the collector ledgers that reading for every closed
  trades and ticker hour (`data/rawlag_hours.jsonl`, `hyxlab.lagledger`;
  mistakes #232): the digest's `STREAMLAG` row counts the last 24 hours
  LATE (median frame >= 0.5 s behind the venue's send time; measured
  bands 0.01-0.03 s wired, 0.07-0.29 s WiFi, 0.77-2.28 s saturated),
  the stalled tail apart (p99 >= 2 s: the radio's scan), and says `LATE
  NOW` or `on time` for the newest hour; `simulator.divergence` and
  `simulator.queuescore` print `receive lag:` over their own window and
  write a `recv_lag` block. `UNMEASURED` hours are not clean hours (no
  raw file under the 6 GB yield, or the backlog not read yet). Books
  shards are still by hand: `python -m collector.rawlag DAY/HH`. A new
  report that reads `recv_ts` cites the ledger the same way.
- A oneshot that overruns its next calendar slot runs AGAIN the second it
  finishes: the timer holds the elapse while the service is `activating`
  (11-24: catch-up sweep `Finished` 09:11:21Z, `Starting` 09:11:21Z; mistakes
  #240). The `stop-post` no-op above is a different state. Budget both walls.
- QA's `raw_frames` burn term is the LARGEST of the newest 3 complete days
  as written (`qa.RAW_RATE_DAYS`) and its `live` term the busiest slot-to-slot
  day (`_rotation_peak_growth`, mean printed beside it), because an outage or a disk yield shortens
  the newest day on exactly the mornings the horizon matters (11-24: `4 d to
  full` rated off a 1.54 GB day, ~1.1 d true; mistakes #239). The line says
  `the rate is <day>'s` when it substituted; "corrects itself tomorrow" on an
  instrument whose fault recurs with its subject is a fix, not a wait.
- Nothing automatic rewrites local commits: `scripts/autoloop.sh` pulls
  `--ff-only`. Its old `pull --rebase` flattened two unpushed merge commits
  that `promote.sh` had already moved `stable` onto (2026-11-25 14:15Z,
  mistakes #243): same tree, new hashes, the next promote's `merge
  --ff-only main` could only fail. If the launcher prints `origin/main did
  not fast-forward`, reconcile with a MERGE, never a rebase, and check
  `git merge-base --is-ancestor stable main` before promoting. Other
  sessions work in this repo (worktrees under `/tmp/EDG-*-wt`): leave
  their branches and worktrees alone, and push a promote the same turn.
- The stream's flush hold and the shadow's per-poll hold track the HOST's
  IO pressure through DuckDB's commit and checkpoint, whoever causes it
  (11-25 11:10-14:16Z: 3.02 s/flush against 1.5-1.6 either side under a
  sibling's 8 GB spill and our own test suite). Since 2026-11-25 the
  collector's 5-min line carries `io_full_us=` (the kernel's lifetime
  `full total=` of `/proc/pressure/io`) and the digest's `HOSTIO` row
  differences it by clock hour: `PRESSURED` names the hours at or over 3%
  and prices the stream's s/flush inside them against the rest. Read that
  row before chasing a STREAMHOLD step or a SHADOWHOLD `BEYOND THE
  ARCHIVE`; `UNMEASURED` hours are not quiet hours, and a full suite run
  (~15 min) is itself a disk tenant the stream pays for.
- HOSTIO's stall is every tenant's waiting on every kind of IO, a network
  mount included, and it is not a reading of the NVMe: 2026-12-03 21:04Z
  the host read 35.7% of 120 s stalled with the device 18% busy at 38 MB/s
  and btrfs 2% of the clock in commits -- all of it one `cp` of a backup
  slot to `/mnt/nas` waiting on the network (19-33% of the day for three
  days, `PRESSURED` 24 of 24 hours), while the stream's own cgroup waited
  0.2%. Since 2026-12-03 each unit's CGMEM line carries its OWN wait (`io
  wait 238.9s (0.22%)`, `io.pressure` `some`, lifetime of the run): read
  that before pricing a hold against HOSTIO, and name the waiting tenant
  with `.venv/bin/python scripts/io_tenants.py 120` (per-cgroup
  `io.pressure`) and `... 90 --bytes` (bytes by cgroup against
  `/proc/diskstats`).
  A copy of one of our slots that is still running pins the old inode's
  extents when the slot rotates; it is not ours to stop.
- A stall on SOME connections with the median lag untouched (STREAMPING
  timeouts on many connections of both venues, STREAMLAG `stalled tail`,
  STREAMRX clean, `loop_lag` on time) is loss on the path, and since
  2026-11-26 the digest's `HOSTTCP` row carries the host's side of it by
  clock hour from the collector's `net=` field: arrivals out of order over
  segments received (inbound; 0.87% on a quiet path), data segments resent
  over segments sent, and the interface's MB/s (a tenant of THIS box
  saturating the link shows there). SYN retries are printed apart and are
  not loss: ~140 a minute are the kubelet dialling the dead control plane
  (mistakes #250). No bar on the HOUR; since 2026-11-27 the row's `by
  collector interval` clause counts 5-min intervals at or over 5% out of
  order (median 1.19% over the first 64; the four over it, 23:26Z-02:10Z,
  were each followed by a `keepalive ping timeout` within 6 min while their
  hours read x1.7-x3.8 the median) -- a detector, not a clearance: four
  timeouts at 21:09Z sat in an interval at 1.65%, 41 s after a WiFi-leg
  roam on the wired route (HOSTNET's clause, not this one). An interval across a
  route change is dropped; `the route CHANGED` is printed only when two
  interfaces each carried a measured interval, and a lone sample taken
  inside a probe blip prints as `N sample(s) on wlp6s0 closed no interval`.
  NetworkManager's `CONNECTED_SITE/LOCAL` blips flip the default route to
  WiFi for 3-51 s and back; 34 of 38 in 72 h cost no timeout -- do not
  re-trace the flip as a cause.
- Read a user unit's journal as `journalctl --user-unit=X` (no unit:
  `_UID=1000`), never `journalctl --user`: that flag reads only
  `user-1000*.journal`, which journald fills only while the persistent
  journal is open. Booted on a full disk (11-30 22:05:03Z, `Failed to open
  system journal: No space left on device`) it records every user unit into
  the runtime journal under `/run` and `--user` prints `-- No entries --`
  for a box that is logging (mistakes #258; in code,
  `hyxlab.journalscope.user_scope`). While `ls /run/log/journal/*/` shows a
  growing `system.journal`, the journal since boot is RAM and dies at the
  next reboot: `sudo journalctl --flush` is the USER's.
- The end of a journal is the end of the JOURNAL, not of the host. On
  2026-11-30 the last line of any journal is 07:54:48Z and four status
  entries dated the host's death there; the stream left a zero-byte
  `data/.book_events-*.csv` at each cgroup kill until 12:51:12Z and the
  sibling's hourly jobs wrote until 12:12Z -- the box was up at zero disk
  for five more hours with journald unable to write (mistakes #261).
  Before dating an outage, read a witness that does not go through
  journald: `TZ=UTC find data ~/.local/state -newermt <last line> !
  -newermt <boot> -printf '%T+ %p\n'` (`%T+` prints LOCAL time without
  `TZ=UTC`), and the archive's head. QA's batch-run reader treats a start
  followed by a boot marker as a run cut at its last RECORD -- a lower
  bound (`qa._reset_cut`, mistakes #260).
- A full disk can TEAR a DuckDB file on btrfs: a checkpoint rewrites a
  256 KiB metadata block in place and ENOSPC mid-block leaves a checksum
  that fails over intact data (11-30 06:18:27Z, six tables of
  `hyxlab.duckdb` unreadable; mistakes #257). After any stretch at zero run
  `hyxrestration-stable/.venv/bin/python -m hyxlab.blockscan data/<file>`
  on all three archives (raw read, no attach, 500 GB in ~6 min) BEFORE
  attaching anything; the repair recipe is in that script's docstring.
  Since 2026-12-01 `hyxlab.diskfloor` refuses a write burst under 1 GiB
  free before it attaches (`[sweep] ... SKIPPED: archive disk FULL`,
  `[poly] flush SKIPPED: archive disk FULL` then `ABORT`, exit 75). Since
  2026-12-01 08:15Z run the 5-minute collector and the stream's flush have
  it too: the collector spools the cycle, exits 75 and prints `[collect] ...
  SKIPPED: archive disk FULL ... fs_free_b= io_full_us= net=` (the three
  host rows keep their sample); the stream prints `flush FAILED
  (DiskFloorRefused: [Errno 28] ... refused BEFORE the write` with the rows
  held in memory and NOT spilled -- under the floor its buffer still dies
  at the 4G cap every ~20 min (#174), so the floor buys an untorn archive,
  not the rows. QA's `streamd flush stalls stay inside the buffer` FAILS on
  those since 2026-12-02 (`N episode(s) ended in the daemon's DEATH with no
  handoff: at least M buffered row(s) died with it`: a plain `open` ledger
  record followed by a daemon start; mistakes #266) -- until then it read
  `spilled` alone and PASSED over 26 dead buffers. The first flush AFTER the floor carries whatever the buffer
  reached; since 2026-12-02 a batch past `StreamStore.FLUSH_CHUNK_ROWS`
  (500k) lands in committed chunks (+146 MB at 6.3M rows; as one
  transaction +1.06 GB, the 01:06:18Z kill, mistakes #264). After any
  outage that ends, read the stream's first landed flush: a `long flush:`
  line with the outage's rows, not an `oom-kill`. Since 2026-12-01 14:15Z run the shadow has it as well:
  `[shadow] ledger persist declined (DiskFloorRefused...); held for retry`
  each poll (fills kept in memory, landed when space returns) and, booted
  under the floor, ONE `[shadow] start WAITING: ledger disk FULL` line
  instead of a restart every 30 s. The Kalshi sweep and breadth caught
  only `duckdb.Error` and died with tracebacks on the first sustained
  crossing (12-01 15:31Z, mistakes #262); fixed 16:08Z -- `[breadth]
  skipped: archive disk FULL`, exit 75, and the sweep's `SKIPPED` /
  25-min wait / `ABORT`. The by-hand tools on `writer_burst` (backfill,
  reconcile, the poly repair tools) still traceback on it. Until
  2026-12-05 the daily trade pass (06:35Z) and signals pull (04:40Z) had
  NO floor at all -- they take the flock by hand and attach through
  `held_open` (mistakes #283); now `[tradepass] SKIPPED: archive disk
  FULL` / `[signals] SKIPPED: ...`, exit 75, nothing lost (unflushed
  markets stay pending; the signals watermark is the archive's). A new
  unit that attaches `hyxlab.duckdb` read-write asks
  `diskfloor.refuse_below_floor` inside its flock before the attach;
  `tests/test_batch_writers_disk_floor.py` derives the units from
  `scripts/systemd` and fails one that does not. Tests never
  read the host's disk (`tests/conftest.py`, pinned outside `monkeypatch`
  because `monkeypatch.undo()` is wholesale). The
  03:30Z backup scans its staged copy before replacing a slot: `[backup]
  ... every block checksum verified in N s` is the nightly clean reading,
  `NOT PUBLISHED` (unit FAILED) means the LIVE file is torn and the slot
  still holds the last good copy -- do not re-run the backup, scan and
  repair the live file first.
- A sweep's ENUMERATION is a required call, not a unit of work: both daily
  sweeps route it through `netwait.OutagePause.run_required` since
  2026-12-03 (one pause may spend the whole 2,700 s run budget; a transport
  error with the venue reachable is retried on 5/15 s). Before that one
  `ReadTimeout` on one Gamma page, 25 s from the end of a 4-min walk, spent
  the poly sweep's day (mistakes #267). A daily unit that FAILED minutes
  after its start with a transport traceback is restarted by hand
  (`systemctl --user start --no-block <unit>`) unless its next slot is
  nearer than its wall; then read the done line's `net_pauses`
  (`transport_retries` is the reachable-venue arm, never an outage). An
  `HTTPError` on an enumeration and an outage past 45 min still fail the
  unit -- loudly, by design.
- The collector's cycle spool (`data/collect_spool`, `cycle-*.json.gz` since
  2026-12-01 20:25Z) holds 24 h of skipped cycles, 288 files / 52 MiB,
  ~105 kB each; before that it held 2 h of plain JSON and dropped 36 cycles
  on 12-01, 15:30Z..18:25Z (mistakes #263). `grep -c '"dropped"' data/collect_spool.jsonl`
  is the loss; the drain has 60 s a cycle (`DRAIN_BUDGET_S`), so a long
  spool lands over several cycles after the disk comes back -- read the
  collector line's drained/remaining counts. Measured at a depth of 80 on
  12-02 01:11Z: 54 files (363,096 rows) in the first cycle's budget, 26 in
  the next, ~1.1 s a file -- so a full 288-file spool is six cycles, 30 min.
