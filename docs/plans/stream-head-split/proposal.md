# Stream archive: a head table behind a view

Status: **measured 2026-12-03 02:17-02:41Z, designed, NOT built.** Build on a
branch; migrate the live file only after the cross-venue window's read
(12-10), because the migration restarts the stream daemon.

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
T_w<YYYYMMDD> sealed weeks, each a former head, named by its first day.
T_head        the only table a flush inserts into.
T             a VIEW:  SELECT * FROM T_base
                       UNION ALL SELECT * FROM T_w...   (oldest first)
                       UNION ALL SELECT * FROM T_head
```

No row is copied, ever: the migration and every roll are renames.

## What was measured

Reflink copy of `hyxstream.Wed.duckdb` (474 GiB, the 12-02 03:30Z slot), 6G
transient unit, stable venv, DuckDB 1.5.2. Scripts and outputs:
`~/scratch/tmp/split/` (`bench.py`, `edge.py`, `*.out`); the copy is deleted.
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
  write attach to this file pays whatever it touched (the pointer list of
  all ~198k row groups). A separate head file removes that too (3 MB,
  under 0.44 s) and is what would move every reader; the in-file split takes
  108 of the 125 MB without it. The floor shrinks only with the file's
  row-group count -- a retention, the user's standing item (e).

Projected onto production, not measured there: device writes per flush 139
MB -> 29-43 MB with a weekly roll (12 WAL + 17 floor + 0.5 KB per head row
group, 0 to ~28k groups over the week), so ~686 GB/day -> ~145-210; the
flush hold 1.85 s -> ~1.3 s (close 1.37 -> ~0.8, scaled from the bench's
2.0 -> 1.15); the shadow's poll 0.93 s -> ~0.25 s.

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
2. **Old writer code on the new schema fails every flush.** `CREATE TABLE IF
   NOT EXISTS book_events` over the view is a silent no-op, and `INSERT INTO
   book_events` raises `CatalogException: book_events is not an table`. The
   rows stay buffered and die at the cgroup cap (the #174 class). So the
   schema and the writer move in one promote, and a code rollback is a
   schema rollback first.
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

## Build order

1. `hyxlab/streamstore.py`: one function that answers "newest `recv_ts` of
   `T`" and one for "rows of `T`" on either layout (head first, then sealed
   newest-first, then base), and the seven statements above go through them.
   Safe on today's file; ships alone.
2. The writer: flush targets `T_head` when the file is split; the roll, in
   the flush's own transaction at a week boundary; the spill drain and
   snapshot adoption (every path that inserts) through the same target.
3. The migration, at daemon boot, guarded by the owner lock; and its
   inverse as a by-hand tool (`DROP VIEW`, chunked `INSERT INTO T_base
   SELECT` from the later tables, drop them, rename back) -- written and
   run on a reflink copy before the migration is.
4. A test that fails on any new unfiltered aggregate over the three names
   outside (1), executed against a split file rather than scraped from
   source.
5. After the migration: `STREAMHOLD`'s `close`, `ARCHBURN`'s ratio and
   `SHADOWHOLD`'s s/poll are the three readings that say whether the
   projection held.

## Not measured

- Row order from the view WITHOUT `ORDER BY` (the probe ran out of its 512
  MiB pool). Our replay readers order explicitly; check each before (2).
- The production flush shape (CSV load, not `INSERT ... SELECT`): the close
  is the same statement, the body is not.
- `hyxlab.blockscan` and the backup on a split file (both read the file,
  not the catalog; expected unchanged).
- A retention on top: with sealed weeks it becomes `DROP TABLE`, no chunked
  delete -- one more reason the two levers compose rather than compete.
