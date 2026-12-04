# Stream archive: a head table behind a view

Status: **measured 2026-12-03 02:17-03:35Z and designed; readers, writer
and a by-hand split / roll / unsplit tool are built on branch
`stream-head-split` and rehearsed end to end on reflink copies; not merged,
the live file is untouched.** Merge, promote and split only after the
cross-venue window's read (12-10): the promote restarts the stream daemon.
Still to build before a split is worth keeping: the weekly roll INSIDE the
daemon (build step 4).

## The problem

Every flush of `collector.streamd` ends in a checkpoint that rewrites the
row-group metadata of each table the flush touched. `book_events` is 19.6B
rows / ~160k row groups, so a flush that inserts ~117k rows writes ~137 MB:
686 GB/day to the NVMe for an archive growing 11 GB/day (digest `ARCHBURN`,
x63), and the same rewrite is 1.37 s of the 1.85 s the daemon holds
`hyxstream.duckdb` per flush (`STREAMHOLD`, 10.9% duty). Both grow with the
table. Every reader's fresh attach pays the same table's metadata load
(~0.55 s) plus ~0.3 s at close, which is the shadow's 0.93 s a poll.

The watch item named the lever as "a small head database ... it moves every
reader of `book_events`". This note measures a cheaper form that moves none
of the filtered readers.

## The layout

Inside the same file, per big table `T` in (`book_events`, `stream_ticker`,
`stream_trades`):

```
T_base        today's table, renamed. Never written again.
T_w<YYYYMMDD> sealed weeks, each a former head, named by the UTC day it
              was SEALED (names then sort in written order whatever a late
              spill drain put inside one).
T_head        the only table a flush inserts into.
T             a VIEW:  SELECT * FROM T_base
                       UNION ALL SELECT * FROM T_w...   (oldest first)
                       UNION ALL SELECT * FROM T_head
```

No row is copied by the split or by a roll: both are renames. Only the
inverse moves rows.

## What was measured

Reflink copy of `hyxstream.Wed.duckdb` (474 GiB, the 12-02 03:30Z slot), 6G
transient unit, stable venv, DuckDB 1.5.2. Scripts and outputs:
`~/scratch/tmp/split/` (`bench.py`, `edge.py`, `realflush.py`,
`lifecycle.py`, `*.out`); the three copies are deleted.
A "flush" is 105,000 + 9,000 + 2,600 rows into the three tables plus one
heartbeat row, in one transaction, the connection closed after it. Reads
attach read-only at 512 MiB / 2 threads, as the shadow does.

| layout | close writes | close | commit (WAL) | shadow-shaped poll, open to close |
|---|---|---|---|---|
| today (one table) | 115-133 MB | 1.96-2.07 s | 11.9 MB | 1.41-1.47 s (493k rows) |
| head, empty | 16-21 MB | 1.10-1.23 s | 11.9 MB | 0.17-0.26 s (208k rows) |
| head, 50M-151M book rows (3-9 h of a day) | 19-26 MB | 1.17-1.30 s | 11.8 MB | 0.48-0.50 s (622k rows) |
| 54 sealed tables + head | 20-26 MB | 1.11-1.18 s | 11.9 MB | 0.16-0.17 s (208k rows) |
| separate head FILE (writer only) | 2.9-3.4 MB | 0.37-0.44 s | 11.7 MB | not measured |

- **The migration** (rename, create head, create view, all three tables, one
  transaction): 1.02 s of hold, 16.3 MB written. **A roll** (rename the
  head to a sealed name, new head, new view over 55 branches): 1.06 s,
  21.4 MB.
- **The poll's saving is pruning, not row count.** With the cursor past the
  base's newest row, DuckDB drops the base and every sealed table on their
  table-level statistics without loading their row groups: query 0.15 s and
  close 0.02 s, against 1.12-1.17 s and 0.29 s today. With head rows whose
  `recv_ts` sat INSIDE the base's range (my first run, a bench artifact) the
  poll was 1.71-2.09 s -- no saving at all. The saving exists only while
  `recv_ts` is monotone across the tables, which production's is.
- **54 branches cost the plan nothing:** `EXPLAIN` 0.004-0.005 s, a poll past
  the newest row 0.003 s, against 0.001 s for two.
- **Windows inside the base are unchanged** (query seconds): a 10-minute
  count 5 d back 0.84-0.89 s (1.16 s today), 40 d back 0.77-0.79 s
  (0.88 s); a 1-hour ordered read of 10.9M rows 3.26 s (2.93 s today,
  +11%).
- **What is left of a flush is the file's floor:** ~17 MB and ~1.1 s that any
  write attach to this file pays whatever it touched (read here as "the
  pointer list of all ~198k row groups" -- true of the seconds, refuted for
  the megabytes on 2026-12-03, see 'A retention by `DROP TABLE`'). A separate head file removes that too (3 MB,
  under 0.44 s) and is what would move every reader; the in-file split takes
  108 of the 125 MB without it. The floor shrinks only with the file's
  row-group count -- a retention, the user's standing item (e).

**The real flush, not a stand-in** (`StreamStore.flush_outcome` from the
branch -- staged CSV, `read_csv` load, commit, close -- 116,600 rows a
flush, on a second reflink copy, the SAME store instance before and after a
by-hand split with no restart between; `realflush.py`):

| | hold | load | commit | close | written, staged CSV included |
|---|---|---|---|---|---|
| unsplit, 4 flushes | 1.76-2.39 s | 0.05-0.06 | 0.38-0.43 | 1.33-1.94 | 134-191 MB |
| split, 6 flushes | 1.14-1.20 s | 0.05-0.06 | 0.02-0.07 | 1.05-1.11 | 41-44 MB |

The unsplit rows reproduce production's own step profile (`STREAMHOLD`:
load 0.06, commit 0.40, close 1.37, 1.85 s a flush), so the split rows are
the expectation for it: **~1.15 s a flush (10.9% -> ~7% duty) and roughly
a third of the bytes** -- about 0.5 KB more per flush for every row group
the head gains until the weekly roll (~28k groups, ~14 MB, by the week's
end). The commit falls with the close: 0.40 -> 0.04 s. Not measured: the
shadow's poll on the live daemon (bench 1.41-1.47 -> 0.16-0.50 s).

## What breaks, measured

1. **An unfiltered aggregate loses the statistics fold.** Through the view
   `SELECT max(recv_ts) FROM book_events` took 75-79 s (1.1 s today) and
   `SELECT count(*)` 52-55 s (0.29 s today): full scans, each a hold on the
   daemon's file. A bench run that issued three of them at the default pool
   was killed at its 6G cap ninety seconds in (not isolated further).
   A bounded `min/max ... WHERE recv_ts > top - 7 d` is no rescue: 8.1 s.
   The replacements, measured: `max(recv_ts) FROM T_head` 0.001-0.010 s;
   the max of the per-table maxes 1.31-1.39 s (today's cost); the sum of
   per-table counts 0.30-0.40 s.
   Our statements that rely on the fold today -- seven, in five modules:
   - `simulator/shadow.py` first poll: `SELECT max(recv_ts) FROM book_events`
   - `hyxlab/streamstore.py`: `mark_startup_gap` (three maxes),
     `last_recv_ts` (`top`), `counts`
   - `simulator/queuescore.py` and `simulator/prioritycheck.py`:
     `max(recv_ts) - INTERVAL ...` (a test pins the folded form)
   - `collector/qa.py`: `epoch(? - max(recv_ts)) FROM stream_trades`
   Everything else of ours that names the three tables carries a `recv_ts`
   predicate, or is already a full scan today (`simui/session.py`
   `list_events`, `collector/reconcile.py`).
2. **Writer code older than the branch fails every flush on a split file.**
   `CREATE TABLE IF NOT EXISTS book_events` over the view is a silent no-op,
   and `INSERT INTO book_events` raises `CatalogException: book_events is
   not an table`. The rows stay buffered and die at the cgroup cap (the
   #174 class). The branch's writer asks the catalog for its target on
   every load (`streamstore.insert_target`), so it runs on either layout
   and kept flushing ACROSS a split in the rehearsal: promote that code
   first, split the file later, and only a rollback to code older than the
   branch needs the schema rolled back before it.
3. **The catalog shows a view, not a table.** `DESCRIBE` and
   `information_schema.columns` answer for the view (columns read nullable);
   `duckdb_tables()` does not list it, and `information_schema.tables` says
   `VIEW`.
4. **The sibling reads this file.** In `~/workspace/hylshi`, 111 of 964
   `tools/*.py` name the archive and 13 query the three tables directly (the
   rest read its own day partitions, which `tools/store_partition.py` cuts
   by a `recv_ts` day -- a filtered read). The three aggregates that looked
   unfiltered carry a venue or market predicate on the next line, so they
   are full scans today and stay so. `tools/store_inventory.py` sizes
   tables from `duckdb_tables()` and would list `_base`/`_head` and no
   `book_events`. That is a grep of one checkout, not an audit of 1,286 SQL
   sites; the sibling's files are not this lab's to edit.

## A retention by `DROP TABLE`, measured (2026-12-03 09:23Z, 09:24Z)

The proposal said a retention on a split file is `DROP TABLE` of a sealed
part and left it unmeasured. Two runs, each on a fresh reflink copy of
`hyxstream.Thu.duckdb` (484.7 GiB, 1,985,461 used blocks of 256 KiB), 6G
unit, stable venv, the branch's store (`~/scratch/tmp/split/drop.py`,
`drop1.out`, `drop2.out`; copies deleted). The file is split through a real
flush, then ALL THREE BASES are dropped in one transaction -- 24.9B rows,
the only multi-billion-row parts a copy has, so an upper bound on dropping
one sealed week (~1/8 of it). A NO-OP is a write attach that inserts one
row into a one-column table: what it holds and writes is the file's floor.

| | hold | written |
|---|---|---|
| no-op, unsplit | 1.01-1.08 s | 16.5-20.2 MB |
| no-op, split | 1.03-1.04 s | 15.5-20.5 MB |
| **drop the three bases** | **10.38 s, 10.42 s** (commit 8.19-8.25, close 2.17-2.19) | 42.4-43.1 MB |
| no-op, bases dropped | **0.21 s** | 20.8-22.9 MB |
| real flush, unsplit | 1.67-1.84 s | 140-159 MB |
| real flush, split | 1.10-1.37 s | 43-45 MB |
| real flush, bases dropped | 0.30-0.48 s | 45-49 MB |

- **The drop is cheap and bounded:** one hold of 10.4 s for the whole
  archive's history, 43 MB written, anon RSS 169-219 MB, no row read.
  `free_blocks` went 42 -> 1,968,793 and the file stayed 484.7 GiB: the
  space is reusable INSIDE the file, so the file stops growing until new
  rows have consumed it; nothing returns to the filesystem.
- **The time floor follows what the file HOLDS.** The same no-op attach is
  1.03 s with the bases present and 0.21 s without them; a real flush
  1.10-1.37 s -> 0.30-0.48 s. This is the "~1.1 s that any write attach
  pays" of 'What was measured', now measured at its other end.
- **The byte floor does not.** The no-op attach writes 15.5-20.5 MB before
  the drop and 20.8-22.9 MB AFTER it, with almost no row group left in the
  file. So the bytes are not "the pointer list of all ~198k row groups", as
  this page said: that sentence explained the seconds and was wrong about
  the megabytes. What both readings share is the file's TOTAL block count
  (1.985M, used or free; ~8-11 B a block). A second file agrees to within
  a factor of two: the same no-op attach on a reflink copy of
  `hyxlab.Thu.duckdb` (40.9 GiB, 167,430 blocks) writes 0.93-1.23 MB,
  5.6-7.3 B a block, and on the 90-block shadow ledger a constant ~0.4 MB
  (`floor.py`, `floor.out`). Two sizes are a line through two points, not a
  mechanism -- but the direction is not in doubt, and the separate head
  FILE's 2.9-3.4 MB fits it too. So no retention inside this file lowers
  the ~20 MB a flush writes for the file's sake (115 GB/day at 5,760
  flushes); only a smaller FILE does.

For the user's standing item (e): on a split file a retention is one DROP
per sealed week -- seconds of hold, no chunked delete -- and what it buys
is the hold (every reader's wait) and the file's growth, not the device
writes.

**What the split buys the DEVICE (added 2026-12-04, mistakes #273).** The
bytes column above was read as a hold and never as wear. The NVMe took
5.74 TB in the 3.43 d to 12-04 08:50Z: 1.68 TB/day, 612 TB/year, on a
drive rated for 1,200 TB over five years (digest row `HOSTWEAR`). The
unsplit daemon is 671 GB/day of that by its own counter -- 62% of
everything `user.slice` wrote -- and its per-flush rewrite grows ~12
GB/day per day of `book_events`, so unsplit it passes 1 TB/day by itself
around the end of December. At a third of the bytes it is ~220 GB/day and
stops growing with the archive (it follows the head, rolled weekly). The
36% of device bytes charged to no cgroup (btrfs metadata, DUP) is not
attributed, and a 600 s sample at 1 s (12-04 08:28-08:38Z,
`~/scratch/tmp/p1204b/wear.csv`) could only bound the daemon's part of it:
no excess in the three seconds after 35 flush onsets (31.2 MB of
no-cgroup bytes against a 32.4 MB baseline, while `user.slice` took the
flush's ~120 MB in those same seconds), so the fsync path is not it; and
in 15 / 30 / 60 s bins the daemon's term comes out at 40% / 26% / 13% of
the no-cgroup bytes -- not identified, because a writer that flushes
every 17 s is a constant at the 30 s commit's resolution, while every
other MB `user.slice` wrote carried 0.8-1.2 MB of them. **Prediction for
the first full day after the split, from the 12-04 terms (TB/day:
`user.slice` 1.08, no cgroup 0.60): `user.slice` falls ~0.45 to ~0.63; the
device reads 1.07-1.23 TB/day and the no-cgroup share 41-49%, the low end
only if 40% of those bytes were the daemon's.** A device total above 1.3
with the daemon at ~220 GB/day means another writer grew; read the row's
split before the total.

## Build order

1. **BUILT 2026-12-03 on branch `stream-head-split`** (worktree
   `../hyxrestration-headsplit`), not merged: `streamstore.table_parts`,
   `newest_recv_ts` (the newest part with a row gives a bound, one read
   through the view above the bound makes it exact) and `row_count`; the
   seven statements above go through them;
   `tests/test_stream_head_split_readers.py` holds a split file and an
   unsplit one to the same answers. Safe on today's file, but it touches
   both daemons' import sets, so it merges with the writer, not before.
2. **BUILT 2026-12-03 on the branch:** the writer. Every insert the store
   makes goes through `_load_staged`, which now resolves
   `insert_target(conn, table)` per load -- the flush, the chunked flush
   and the sidecar drain land in `T_head`; a split file with no head is
   refused rather than written into a sealed table
   (`tests/test_stream_head_split_writer.py`, including one store instance
   flushing across a split).
3. **BUILT 2026-12-03 on the branch:** `python -m collector.streamsplit
   --status | --split | --roll | --unsplit`, a BY-HAND tool for a stopped
   daemon's file or a copy. One transaction per write attach
   (`held_attach(read_only=False)`, the hold and the bytes printed);
   `--split` and `--roll` insert no row; `--unsplit` moves the later tables
   back in `recv_ts` chunks, each chunk inserted into the base AND deleted
   from its table in one transaction, then finishes -- last rows, drops,
   rename back -- in one more.
   **It takes the file's owner lock and exits 75 while the daemon runs.**
   The first cut did not: it ran between two of the daemon's flushes, on
   the argument that the writer reads its target per load. The suite
   refused it (`tests/test_owned_db_discipline.py`, EXP-1372: DuckDB's file
   lock excludes nothing between a daemon's write bursts, so nothing but
   the owner writes a daemon-owned file), and the rule was kept rather than
   given a carve-out. Two walkers learned a shape they had never been
   shown: a read-WRITE call through `connect_retry` / `held_attach` is now
   a write attach in `test_connect_discipline.py`, and a module that opens
   an owned database itself and has a `main` is now an owner in
   `test_owned_db_discipline.py`.
   `--split` also reads the tree the stream unit STARTS from (`systemctl
   show -p WorkingDirectory`) and refuses while its `streamstore.py` has no
   `insert_target`.
   **Rehearsed twice on reflink copies of the real archive with the real
   flush between the steps (03:20Z, 03:34Z; `lifecycle.py`):** `--split`
   held 1.23-1.38 s and wrote 31.8-33.3 MB; flushes after it 1.14-1.34 s
   (2.03-2.36 s the flush before); `--roll` 1.10-1.27 s / 17.8-18.0 MB,
   sealing 315,000 + 27,000 + 7,800 rows as `_w20261203`; flushes after it
   1.13-1.33 s; `--unsplit` 13.7-15.9 s in 8 attaches of 1.16-2.24 s
   (630,000 book rows in six 15 s chunks); the flush after it 1.75-1.89 s
   again. Rows through the names grew by exactly what was flushed (840,000
   / 72,000 / 20,800), no view was left, and the 10-minute window 5 d back
   counts 3,823,894 as it did before the split.
4. **BUILT 2026-12-03 (08:15Z run) on the branch: the owner keeps the
   layout up.** `StreamStore._maintain_layout(conn)`, called in
   `flush_outcome`'s own attach after the flush's rows are committed:
   - **the first split, on request.** `python -m collector.streamsplit
     --request-split` writes `<archive>.split-request` (no owner lock, no
     DDL; refused on a file already split, and unless the tree the unit
     starts from has `_maintain_layout` -- the marker would sit unread and
     fire at whatever restart first brought that code). The next flush that
     opens the file performs the split and consumes the request, whatever
     came of it: a split that cannot be made is not retried inside every
     15 s hold.
   - **the roll**, when the head's oldest `book_events` row is
     `HEAD_ROLL_AGE_S` = 7 d old. The question (one catalog read, one `min`
     folded from the head's statistics) is asked at a boot's first flush and
     then once per `LAYOUT_CHECK_S` = 1 h, not in all 5,760 holds a day.
   - **a failure never reaches the flush.** The rows are committed before
     the step runs; an exception escaping would restore the batch to the
     buffer and write it twice. Everything is caught, the layout
     transaction is rolled back whole (three tables or none) on the
     connection itself, and the failure is the outcome's `layout` line.
   The daemon journals `archive layout: ...` from the flusher and from the
   shutdown drain. The DDL (`layout_split`, `layout_roll`) moved from the
   tool into `hyxlab.streamstore` -- the kernel does not import the
   collector -- and the tool imports it; `--status` prints a pending
   request and the roll age.
   **Rehearsed twice (08:49Z, 08:51Z; `~/scratch/tmp/split/upkeep.py`,
   `upkeep1.out`, `upkeep2.out`; copy deleted)** on a reflink copy of
   `hyxstream.Thu.duckdb` (20.08B book rows), ONE store instance standing
   in for the daemon, the real flush (116,600 rows), 6G unit, stable venv:

   | flush | hold | of it the layout DDL | written |
   |---|---|---|---|
   | unsplit, before | 1.63-2.04 s | -- | 140-159 MB |
   | **the split's carrier** | 1.67-1.78 s | 0.01 s | 140-143 MB |
   | split, after (3 + 3) | 1.06-1.40 s | -- | 41-67 MB |
   | **the roll's carrier** | 1.13 s, 2.20 s | 0.01-0.04 s | 42-44 MB |
   | rolled, after (3 + 3) | 1.09-1.67 s | -- | 42-45 MB |

   The split costs the flush that carries it nothing measurable: its DDL
   is 0.01 s, and the checkpoint that makes it durable is the one that
   flush pays anyway (the first flush AFTER it wrote 67 MB once in one run,
   44 in the other). By hand the same split is a separate attach of
   1.23-1.38 s / 32-33 MB with the daemon stopped. The 2.20 s roll carrier
   is a 0.81 s COMMIT of its own insert, before the roll ran; a plain flush
   in the other run shows the same spike (0.29 s) -- the host was at 16% IO
   stall with both sweeps running. Rows through the names grew by exactly
   what ten flushes carried (1,050,000 / 90,000 / 26,000, both runs), the
   10-minute window 5 d back was unchanged, and the by-hand `--unsplit`
   inverted the owner-made layout (exit 0, 16.5 s, rows unchanged; the
   flush after it 1.73-1.87 s again).
   `tests/test_stream_head_split_upkeep.py`: 20 tests on real files; 27
   mutants, 27 killed -- 2 only after a test was added (a flush carrying no
   book row into a fresh head raised into a false `layout FAILED` line; the
   rollback on the connection was indistinguishable from the close's).
   **QA reads the archive, not the owner's word** (same run): `stream head
   sealed on schedule` in the stream section fails when a split file's
   head holds a `book_events` row older than the roll age plus 6 h. A
   detector on the `layout FAILED` journal line would see the roll that
   failed and miss the one that was never asked (a store that stopped
   checking prints nothing -- the #98 mirror), so the reading is the file's
   state against the cadence. It says `archive not split: no head to seal`
   until the migration. Five tests, 8 mutants, 8 killed. A roll can also
   ride the shutdown drain (it is a flush): 0.01-0.04 s of a 180 s stop
   budget.
5. **BUILT 2026-12-03 on the branch:** `tests/test_stream_fold_discipline.py`
   walks every SQL literal in the five source trees and fails on one that
   names a big table, aggregates, and carries no `recv_ts` comparison,
   outside three enumerated statements that are full scans today as well.
   It is a walk of TEXT (the executed half is the readers test, which
   records what the helpers issue on a split file), and it sees a table
   only where the literal names it. Run against main it finds five of the
   seven statements listed above -- the two it misses name their table
   through a placeholder -- and on the branch none.
6. After the migration: `STREAMHOLD`'s `close`, `ARCHBURN`'s ratio and
   `SHADOWHOLD`'s s/poll are the three readings that say whether the
   projection held; a week later, QA's `stream head sealed on schedule`
   and the stream journal's first `archive layout: rolled:` line.

## The order on the live file (not before the 12-10 read)

1. `git -C ../hyxrestration-headsplit merge main`, suite, merge to main,
   promote. That promote restarts the stream and the shadow
   (`daemon_imports intersect` names `hyxlab/streamstore.py` for both);
   read both restarts as any other. The file is still unsplit and nothing
   has changed for any reader.
2. The split, with no stop (build step 4): from the stable worktree,
   `python -m collector.streamsplit --request-split`, then read the stream
   journal for `archive layout: split on request ...` within one flush
   period (15 s) and `--status` for the parts. A `layout FAILED` line means
   the file is as it was and the request is spent: read the error before
   asking again. The by-hand path stays for a daemon that is down anyway:
   stop, `--split` (1.2-1.4 s; a refusal names its reason and writes
   nothing), start -- ~15 s of gap rows.
3. Read the stream's next stats line (`flush_hold`, `flush_steps`: close
   ~1.07-1.2 s, commit ~0.04), then the digest's `STREAMHOLD`, `SHADOWHOLD`
   (s/poll ~0.25 expected) and `ARCHBURN` (about a third of x63).
4. Back out: stop the daemon, `--unsplit` (3-hour chunks by default; a
   week-old head is ~56 of them), start it. Never roll the daemon's code
   back below the branch on a split file.

## Not measured

- Row order from the view WITHOUT `ORDER BY` (the probe ran out of its 512
  MiB pool). It does not have to hold: all ten statements of ours that
  return rows from the three tables carry an `ORDER BY` (the shadow's
  poll, `bookreplay`, `queuescore` x2, `prioritycheck` x2, `simui` x2,
  `run_xvenue_fed` x2 -- read 2026-12-03); the two that do not are a CTE
  and an aggregate in `collector/qa.py`.
- `hyxlab.blockscan` and the backup on a split file (both read the file,
  not the catalog; expected unchanged). The rehearsal copies were not
  block-scanned: 500 GB of read on a host already at 18% IO stall.
  **Scanned 2026-12-03 15:10-15:34Z, three states, 0 checksum mismatches
  in each** (branch ab880ef, stable venv, 6G units, reflink copies of
  `hyxstream.Thu.duckdb` -- which the 03:30Z backup had verified -- both
  deleted; `~/scratch/tmp/split/scan.sh`, `scan2.sh`): (1) after the
  by-hand `--split` (held 1.52 s, 18.6 MB written): 1,985,502 blocks in
  436.1 s; (2) the OWNER-made layout -- split on request riding a real
  flush, three flushes into the heads, a roll sealing `*_w20261203`,
  three more flushes -- 1,985,520 blocks in 396.2 s; (3) the same file
  after `--unsplit` (16.9 s, 816,200 rows moved back) and one more
  flush: 1,985,520 blocks in 439.3 s. The rehearsal's own numbers
  reproduced the 08:49Z/08:51Z ones (carrier 1.92 s against 1.88-2.00
  unsplit; 1.10-1.18 s and 43-67 MB a flush once split; roll carrier
  1.20 s; rows grew by exactly what eleven flushes carried; the
  five-days-back window unchanged). Still unscanned: a file a WEEK into
  its head. Each scan cost the live stream 32 -> 40-47 held seconds a
  period, worst flush 3.0-3.9 s.
- `--unsplit` at depth: the rehearsal moved 700k rows; a week of head is
  ~3.5B. The chunk size comes from a 55M-row `INSERT ... SELECT` (26-29 s,
  3.8 GB peak RSS in a 6G unit), not from a run of the tool at that size.
- A retention on top was measured on 2026-12-03 -- see 'A retention by
  `DROP TABLE`' below. What is still unmeasured there: one sealed WEEK
  (the copy's only multi-billion-row parts are the bases), and a file
  with HALF its blocks free rather than 99%.
