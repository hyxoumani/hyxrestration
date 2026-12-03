"""Stream archive: WS book events, trade prints, and coverage gaps.

Lives in its OWN DuckDB file (default data/hyxstream.duckdb), separate
from the polled archive. Rationale: DuckDB is single-writer (a held write
connection blocks even read_only connects), and the 5-min collector +
daily sweep own `data/hyxlab.duckdb`. A long-lived stream daemon writing
there would deadlock the timers; giving the stream its own file makes the
daemon its sole writer. The daemon buffers in memory and flushes in
short open→write→close bursts, so the file is attachable for reads
between flushes.

Row semantics differ per venue and are recorded as-received (durability
over convenience — replay logic interprets):
- kalshi book_events: kind='snap' rows carry absolute level qty (a full
  book image re-sent on every (re)subscribe); kind='delta' rows carry a
  SIGNED qty change. side is 'yes'/'no'; prices in dollars.
- polymarket book_events: kind='snap' rows are absolute level sizes;
  kind='delta' (price_change) rows carry the NEW ABSOLUTE size at that
  price (not a signed change). side is 'bid'/'ask'; market_id is the
  CLOB token (asset) id. kind='void' rows record a frame that archived
  no level, with `side` = the frame's event_type (same device, and same
  rationale, as kalshi's).
  **2026-07-08 -> 2026-09-24 HOLDS NO POLYMARKET DELTAS AT ALL.** The
  parser read the venue's documented list key, not the one on the wire,
  so 242,828,734 poly book rows in that span are ALL reconnect/refresh
  `book` seeds -- roughly 35 per token per day, a sampled image and not
  a stream. Measured: only 13.6% of poly trades in the last 14 days have
  a book frame within 2s of them (median 26s, p90 23 min). Nothing
  downstream consumed it (`simulator.capabilities` already declares
  polymarket INDEPENDENT_NO_BOOK), so no verdict rests on it -- but any
  analysis reaching back past 09-24 must treat poly L2 as absent, not
  thin. See mistakes #82.
- stream_gaps: closed intervals where coverage is broken (reconnects,
  seq gaps, daemon downtime). Replay must treat books as unknown inside
  a gap until the next snapshot re-seeds them.
- kalshi book `sid` is the WIRE sid PLUS `shard * SHARD_SID_STRIDE` since the
  2026-10-20 coverage expansion: the books channel is sharded across several
  connections, and Kalshi numbers each connection's subscriptions from 1, so
  without the offset two shards' (sid, seq) streams interleave into one and
  QA's seq-hole check (partitioned by sid) reads every row as a hole. Shard 0
  keeps the raw wire sid, so every row written before the expansion and every
  row from the first shard after it read exactly as they always did. Gap rows
  from every shard still say channel='books': an outage on one shard marks the
  whole channel blind, which over-excuses (books unknown where they were in
  fact known) and never under-excuses.
- stream_ticker (since 2026-10-20): the exchange-wide `ticker` channel -- top
  of book, last price, volume and open interest per market, one row per
  frame, prices in dollars. KXMVE* combos are excluded at the daemon unless
  the watchlist opts in. The channel carries no `seq` (documented: type, sid,
  msg), so its only detectable gaps are reconnects and dead air.
- stream_lifecycle (since 2026-10-20): every SEQUENCED frame of the
  exchange-wide `market_lifecycle_v2` channel -- market created / activated /
  deactivated / close_date_updated / determined / settled / metadata, plus
  `event_lifecycle` and `event_fee_update` -- with the parsed fields AND the
  frame's raw JSON, so a field this schema does not name is still on disk.
  `market_id` is the market ticker, or the EVENT ticker for event-level types.
- stream_heartbeats (EXP-2007): one row per daemon CONNECTION per UTC minute,
  written whether or not a frame arrived -- seconds connected, frames,
  control frames, keepalives, subscription probes, last sid/seq, and a
  tri-state `alive` (TRUE = subscription evidenced, FALSE = disconnected or a
  probe found it dead, NULL = socket up and nothing more known). A minute with
  NO heartbeat row for a connection the daemon owned (process down, archive
  older than the table) is UNKNOWN, never quiet. See `StreamHeartbeat` and
  `collector.heartbeat`.
- stream_subscriptions (EXP-2007): one row per subscription-state change
  (connect, subscribed, disconnect + reason, update_add/update_delete,
  closed, token_set, probe_dropped, probe_unanswered).
"""

from __future__ import annotations

import contextlib
import csv
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from pathlib import Path

import duckdb

from hyxlab.diskfloor import FLOOR_B, refuse_below_floor
from hyxlab.store import duck_connect

_SCHEMA = """
CREATE TABLE IF NOT EXISTS book_events (
    venue     VARCHAR NOT NULL,
    market_id VARCHAR NOT NULL,
    recv_ts   TIMESTAMP NOT NULL,
    src_ts    TIMESTAMP,
    sid       BIGINT,
    seq       BIGINT,
    kind      VARCHAR NOT NULL,
    side      VARCHAR NOT NULL,
    price     DOUBLE NOT NULL,
    qty       DOUBLE NOT NULL
);
CREATE TABLE IF NOT EXISTS stream_trades (
    venue      VARCHAR NOT NULL,
    market_id  VARCHAR NOT NULL,
    recv_ts    TIMESTAMP NOT NULL,
    src_ts     TIMESTAMP,
    price      DOUBLE NOT NULL,
    qty        DOUBLE NOT NULL,
    taker_side VARCHAR,
    seq        BIGINT
);
CREATE TABLE IF NOT EXISTS stream_gaps (
    venue      VARCHAR NOT NULL,
    channel    VARCHAR NOT NULL,
    started_at TIMESTAMP NOT NULL,
    ended_at   TIMESTAMP NOT NULL,
    reason     VARCHAR,
    shard      INTEGER
);
CREATE TABLE IF NOT EXISTS stream_ticker (
    venue                VARCHAR NOT NULL,
    market_id            VARCHAR NOT NULL,
    recv_ts              TIMESTAMP NOT NULL,
    src_ts               TIMESTAMP,
    sid                  BIGINT,
    seq                  BIGINT,
    price                DOUBLE,
    yes_bid              DOUBLE,
    yes_ask              DOUBLE,
    yes_bid_size         DOUBLE,
    yes_ask_size         DOUBLE,
    last_trade_size      DOUBLE,
    volume               DOUBLE,
    open_interest        DOUBLE,
    dollar_volume        BIGINT,
    dollar_open_interest BIGINT
);
CREATE TABLE IF NOT EXISTS stream_lifecycle (
    venue            VARCHAR NOT NULL,
    market_id        VARCHAR NOT NULL,
    recv_ts          TIMESTAMP NOT NULL,
    src_ts           TIMESTAMP,
    sid              BIGINT,
    seq              BIGINT,
    msg_type         VARCHAR NOT NULL,
    event_type       VARCHAR,
    event_ticker     VARCHAR,
    series_ticker    VARCHAR,
    open_ts          TIMESTAMP,
    close_ts         TIMESTAMP,
    determination_ts TIMESTAMP,
    settled_ts       TIMESTAMP,
    result           VARCHAR,
    settlement_value DOUBLE,
    is_deactivated   BOOLEAN,
    raw              VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS stream_heartbeats (
    venue           VARCHAR NOT NULL,
    channel         VARCHAR NOT NULL,
    conn            VARCHAR NOT NULL,
    shard           INTEGER,
    minute          TIMESTAMP NOT NULL,
    emitted_ts      TIMESTAMP NOT NULL,
    connected_s     DOUBLE NOT NULL,
    alive           BOOLEAN,
    evidence        VARCHAR NOT NULL,
    sid             BIGINT,
    last_seq        BIGINT,
    frames          INTEGER NOT NULL,
    control_frames  INTEGER NOT NULL,
    keepalives      INTEGER NOT NULL,
    probes_sent     INTEGER NOT NULL,
    probes_ok       INTEGER NOT NULL,
    probes_dropped  INTEGER NOT NULL,
    n_markets       INTEGER,
    last_frame_ts   TIMESTAMP
);
CREATE TABLE IF NOT EXISTS stream_subscriptions (
    venue      VARCHAR NOT NULL,
    channel    VARCHAR NOT NULL,
    conn       VARCHAR NOT NULL,
    shard      INTEGER,
    ts         TIMESTAMP NOT NULL,
    action     VARCHAR NOT NULL,
    reason     VARCHAR,
    sid        BIGINT,
    n_markets  INTEGER,
    detail     VARCHAR
);
"""

#: Added to a kalshi books shard's wire sid before it is stored (see the
#: module docstring). A connection opens ONE subscription, so its wire sids
#: stay single-digit; the stride only has to clear that by a wide margin.
SHARD_SID_STRIDE = 1_000_000

# Column order and SQL type of every table, as `_insert` writes it (the CSV
# it stages is read back with exactly these types -- see `_insert_frame`).
_COLS = {
    "book_events": (
        ("venue", "VARCHAR"),
        ("market_id", "VARCHAR"),
        ("recv_ts", "TIMESTAMP"),
        ("src_ts", "TIMESTAMP"),
        ("sid", "BIGINT"),
        ("seq", "BIGINT"),
        ("kind", "VARCHAR"),
        ("side", "VARCHAR"),
        ("price", "DOUBLE"),
        ("qty", "DOUBLE"),
    ),
    "stream_trades": (
        ("venue", "VARCHAR"),
        ("market_id", "VARCHAR"),
        ("recv_ts", "TIMESTAMP"),
        ("src_ts", "TIMESTAMP"),
        ("price", "DOUBLE"),
        ("qty", "DOUBLE"),
        ("taker_side", "VARCHAR"),
        ("seq", "BIGINT"),
    ),
    "stream_gaps": (
        ("venue", "VARCHAR"),
        ("channel", "VARCHAR"),
        ("started_at", "TIMESTAMP"),
        ("ended_at", "TIMESTAMP"),
        ("reason", "VARCHAR"),
        ("shard", "INTEGER"),
    ),
    "stream_ticker": (
        ("venue", "VARCHAR"),
        ("market_id", "VARCHAR"),
        ("recv_ts", "TIMESTAMP"),
        ("src_ts", "TIMESTAMP"),
        ("sid", "BIGINT"),
        ("seq", "BIGINT"),
        ("price", "DOUBLE"),
        ("yes_bid", "DOUBLE"),
        ("yes_ask", "DOUBLE"),
        ("yes_bid_size", "DOUBLE"),
        ("yes_ask_size", "DOUBLE"),
        ("last_trade_size", "DOUBLE"),
        ("volume", "DOUBLE"),
        ("open_interest", "DOUBLE"),
        ("dollar_volume", "BIGINT"),
        ("dollar_open_interest", "BIGINT"),
    ),
    "stream_lifecycle": (
        ("venue", "VARCHAR"),
        ("market_id", "VARCHAR"),
        ("recv_ts", "TIMESTAMP"),
        ("src_ts", "TIMESTAMP"),
        ("sid", "BIGINT"),
        ("seq", "BIGINT"),
        ("msg_type", "VARCHAR"),
        ("event_type", "VARCHAR"),
        ("event_ticker", "VARCHAR"),
        ("series_ticker", "VARCHAR"),
        ("open_ts", "TIMESTAMP"),
        ("close_ts", "TIMESTAMP"),
        ("determination_ts", "TIMESTAMP"),
        ("settled_ts", "TIMESTAMP"),
        ("result", "VARCHAR"),
        ("settlement_value", "DOUBLE"),
        ("is_deactivated", "BOOLEAN"),
        ("raw", "VARCHAR"),
    ),
    # EXP-2007. `conn` is column 2 in BOTH tables ON PURPOSE: a daemon from
    # before these tables (a rollback) decodes an unknown sidecar tag as a gap
    # row and parses column 2 as an ISO timestamp -- a connection label fails
    # that parse, so the old decoder SKIPS the record (counted in
    # `spill_corrupt`, loud) instead of inserting a heartbeat as a gap.
    "stream_heartbeats": (
        ("venue", "VARCHAR"),
        ("channel", "VARCHAR"),
        ("conn", "VARCHAR"),
        ("shard", "INTEGER"),
        ("minute", "TIMESTAMP"),
        ("emitted_ts", "TIMESTAMP"),
        ("connected_s", "DOUBLE"),
        ("alive", "BOOLEAN"),
        ("evidence", "VARCHAR"),
        ("sid", "BIGINT"),
        ("last_seq", "BIGINT"),
        ("frames", "INTEGER"),
        ("control_frames", "INTEGER"),
        ("keepalives", "INTEGER"),
        ("probes_sent", "INTEGER"),
        ("probes_ok", "INTEGER"),
        ("probes_dropped", "INTEGER"),
        ("n_markets", "INTEGER"),
        ("last_frame_ts", "TIMESTAMP"),
    ),
    "stream_subscriptions": (
        ("venue", "VARCHAR"),
        ("channel", "VARCHAR"),
        ("conn", "VARCHAR"),
        ("shard", "INTEGER"),
        ("ts", "TIMESTAMP"),
        ("action", "VARCHAR"),
        ("reason", "VARCHAR"),
        ("sid", "BIGINT"),
        ("n_markets", "INTEGER"),
        ("detail", "VARCHAR"),
    ),
}

#: Every table the archive holds, in the order `counts()` reports them.
TABLES = tuple(_COLS)

#: The three tables a head split divides (`docs/plans/stream-head-split/`):
#: on a split file each NAME is a `UNION ALL` view over `<name>_base`, the
#: sealed `<name>_w<YYYYMMDD>` tables and `<name>_head`.
SPLIT_TABLES = ("book_events", "stream_ticker", "stream_trades")
_PART_SUFFIX = re.compile(r"_(base|w\d{8}|head)$")


def table_parts(conn: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    """The base tables that hold `table`'s rows, OLDEST first.

    `[table]` on a file that is not split (and for every table a split
    never divides); `<table>_base`, the sealed weeks in date order, then
    `<table>_head` on one that is. Read from the catalog, so a reader
    needs no flag to know which file it was handed -- a backup slot taken
    before a migration and the live file after it answer alike."""
    # One row, `fetchone`: the shadow's seed poll runs under a guard that
    # refuses `fetchall` on its connection, and a catalog read has no
    # business being the exception to it.
    names = (
        conn.execute(
            "SELECT list(table_name) FROM duckdb_tables() WHERE starts_with(table_name, ?)",
            [table],
        ).fetchone()[0]
        or []
    )
    if table in names:
        return [table]
    parts = [n for n in names if _PART_SUFFIX.fullmatch(n[len(table) :])]
    rank = {"base": 0, "head": 2}
    return sorted(parts, key=lambda n: (rank.get(n.rsplit("_", 1)[1], 1), n))


def newest_recv_ts(conn: duckdb.DuckDBPyConnection, table: str) -> datetime | None:
    """`max(recv_ts)` of `table`, exact, on either layout.

    Bare `SELECT max(recv_ts) FROM t` is folded from statistics on a
    table and is a FULL SCAN through a `UNION ALL` view: measured
    2026-12-03 on a split copy of the 19.6B-row archive, 75-79 s against
    1.1 s (and `count(*)` 52-55 s against 0.29 s), every second of it a
    hold on the daemon's file. So on a split file ask the tables: the
    newest part that has any row gives a lower bound (the head, 0.001 s),
    and one read through the view ABOVE that bound makes it exact --
    DuckDB drops every part whose table-level maximum is under the bound
    without loading its row groups (0.003 s over 54 parts). The second
    step is not decoration: a spill drained after a roll puts OLD rows in
    a fresh head while the sealed table before it holds newer ones."""
    parts = table_parts(conn, table)
    if parts == [table]:
        return conn.execute(f"SELECT max(recv_ts) FROM {table}").fetchone()[0]
    for part in reversed(parts):
        bound = conn.execute(f"SELECT max(recv_ts) FROM {part}").fetchone()[0]
        if bound is not None:
            return conn.execute(
                f"SELECT max(recv_ts) FROM {table} WHERE recv_ts >= ?", [bound]
            ).fetchone()[0]
    return None


def insert_target(conn: duckdb.DuckDBPyConnection, table: str) -> str:
    """The table a flush INSERTs `table`'s rows into: the table itself, or
    `<table>_head` on a head-split file.

    Read from the catalog on every load rather than remembered at boot: the
    name is a VIEW on a split file, an `INSERT` into it raises
    (`CatalogException: book_events is not an table`, measured 2026-12-03)
    and a daemon that cached "unsplit" would fail every flush from the
    migration on, its buffer dying at the cgroup cap. Asked each time, the
    same process keeps flushing across a migration with no restart. A split
    file with no head is refused: the last part would then be a SEALED
    table, and a row written there is one no reader's pruning expects."""
    if table not in SPLIT_TABLES:
        return table
    parts = table_parts(conn, table)
    if parts == [table]:
        return table
    if not parts or parts[-1] != f"{table}_head":
        raise RuntimeError(
            f"{table}: the archive is split but has no {table}_head to write into"
            f" (parts: {parts or 'none'}); refusing to write a sealed table"
        )
    return parts[-1]


def row_count(conn: duckdb.DuckDBPyConnection, table: str) -> int:
    """`count(*)` of `table`, as the sum over its parts (see
    `newest_recv_ts` for why never through the view)."""
    return sum(
        conn.execute(f"SELECT count(*) FROM {part}").fetchone()[0]
        for part in table_parts(conn, table)
    )


# --- the layout's own DDL ---------------------------------------------------
# Here, in the kernel, and not in `collector.streamsplit` where it was first
# written: the OWNER performs the weekly roll (and a requested first split)
# inside its own flush attach (`StreamStore._maintain_layout`), and the
# kernel does not import the collector. The by-hand tool imports these.

#: A head whose oldest `book_events` row is this old is sealed at the next
#: check. A week: ~28k row groups in the head, ~14 MB a flush by its end
#: against 16-21 MB at its start (the proposal's 'What was measured').
HEAD_ROLL_AGE_S = 7 * 86400.0

#: How often a flush asks whether the head is due. The question is one
#: catalog read and one `min` folded from a table's statistics (~0.01 s),
#: but it is asked INSIDE the hold every reader waits on, 5,760 flushes a
#: day, for an answer that changes once a week.
LAYOUT_CHECK_S = 3600.0

#: `<archive><suffix>` beside the archive asks the owner for the first split
#: at its next flush (`collector.streamsplit --request-split` writes it).
#: Consumed by one attempt, whatever its outcome.
SPLIT_REQUEST_SUFFIX = ".split-request"


class SplitRefused(RuntimeError):
    """The file is not in the state the action needs. Nothing was written."""


def _ddl(conn, table: str) -> str:
    return conn.execute("SELECT sql FROM duckdb_tables() WHERE table_name = ?", [table]).fetchone()[
        0
    ]


def _create_like(conn, src: str, dst: str) -> None:
    """`dst` with `src`'s exact definition (types AND `NOT NULL`s, which
    `CREATE TABLE ... AS` and `LIKE` do not both keep), from the catalog."""
    ddl = _ddl(conn, src)
    made = ddl.replace(f"TABLE {src}", f"TABLE {dst}", 1)
    if made == ddl:
        raise SplitRefused(f"cannot derive {dst}'s definition from {src}'s: {ddl[:80]!r}")
    conn.execute(made)


def _set_view(conn, table: str, parts: list[str]) -> None:
    conn.execute(f"DROP VIEW IF EXISTS {table}")
    conn.execute(
        f"CREATE VIEW {table} AS " + " UNION ALL ".join(f"SELECT * FROM {p}" for p in parts)
    )


def is_split(conn, table: str) -> bool:
    return table_parts(conn, table) != [table]


def layout_split(conn) -> list[str]:
    """Rename each big table to `_base`, create its `_head`, keep the name
    as a view. All three or none: the caller's transaction."""
    done = [t for t in SPLIT_TABLES if is_split(conn, t)]
    if done:
        raise SplitRefused(f"already split: {', '.join(done)}")
    for t in SPLIT_TABLES:
        conn.execute(f"ALTER TABLE {t} RENAME TO {t}_base")
        _create_like(conn, f"{t}_base", f"{t}_head")
        _set_view(conn, t, [f"{t}_base", f"{t}_head"])
    return list(SPLIT_TABLES)


def layout_roll(conn, day: datetime | None = None) -> dict[str, str]:
    """Seal each non-empty head as `T_w<YYYYMMDD>` (the UTC day of the
    roll), give `T` a new empty head and rebuild its view. Returns
    {table: sealed name}. An empty head is left as it is: an empty sealed
    table is a view branch that buys nothing.

    Named by the day it was SEALED, not by what it holds: the names then
    sort in the order the tables were written, which is the order
    `table_parts` and every reader's pruning assume, whatever a late spill
    drain put inside one."""
    stamp = (day or datetime.now(UTC)).strftime("%Y%m%d")
    missing = [t for t in SPLIT_TABLES if not is_split(conn, t)]
    if missing:
        raise SplitRefused(f"not split: {', '.join(missing)} -- nothing to roll")
    sealed: dict[str, str] = {}
    for t in SPLIT_TABLES:
        parts = table_parts(conn, t)
        head = f"{t}_head"
        if parts[-1] != head:
            raise SplitRefused(f"{t} has no head (parts: {parts})")
        if conn.execute(f"SELECT count(*) FROM {head}").fetchone()[0] == 0:
            continue
        name = f"{t}_w{stamp}"
        if name in parts:
            raise SplitRefused(f"{name} exists: a head was already sealed on that day")
        conn.execute(f"DROP VIEW {t}")
        conn.execute(f"ALTER TABLE {head} RENAME TO {name}")
        _create_like(conn, name, head)
        _set_view(conn, t, [*parts[:-1], name, head])
        sealed[t] = name
    return sealed


def oldest_head_recv_ts(conn: duckdb.DuckDBPyConnection, table: str) -> datetime | None:
    """The oldest `recv_ts` in `table`'s head: one base table, so the `min`
    folds from its statistics. None for an empty head. The caller has
    established that the file is split."""
    return conn.execute(f"SELECT min(recv_ts) FROM {table}_head").fetchone()[0]


def _naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


# -- sidecar (spill) serialization: one JSON line per row, tagged by table.
# ISO timestamps round-trip tz-awareness exactly, so rows drained from the
# sidecar store the ORIGINAL event timestamps, never a drain-time restamp.


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.isoformat()


def _from_iso(s: str | None) -> datetime | None:
    return None if s is None else datetime.fromisoformat(s)


def _enc_event(e: BookEvent) -> str:
    row = [
        e.venue,
        e.market_id,
        _iso(e.recv_ts),
        _iso(e.src_ts),
        e.sid,
        e.seq,
        e.kind,
        e.side,
        e.price,
        e.qty,
    ]
    return json.dumps({"t": "e", "r": row}) + "\n"


def _enc_trade(t: StreamTrade) -> str:
    row = [
        t.venue,
        t.market_id,
        _iso(t.recv_ts),
        _iso(t.src_ts),
        t.price,
        t.qty,
        t.taker_side,
        t.seq,
    ]
    return json.dumps({"t": "t", "r": row}) + "\n"


def _enc_gap(g: tuple) -> str:
    return json.dumps({"t": "g", "r": [g[0], g[1], _iso(g[2]), _iso(g[3]), g[4], g[5]]}) + "\n"


def _row(obj) -> tuple:
    """A row dataclass as a flat tuple in field order (its `_COLS` order).
    `dataclasses.astuple` deep-copies every value; this is one C call."""
    getter = _GETTERS.get(type(obj))
    if getter is None:
        getter = _GETTERS[type(obj)] = attrgetter(*obj.__dataclass_fields__)
    return getter(obj)


_GETTERS: dict[type, attrgetter] = {}


def _ts_cols(table: str) -> frozenset[int]:
    return frozenset(i for i, (_, dt) in enumerate(_COLS[table]) if dt == "TIMESTAMP")


def _enc_generic(tag: str, table: str, row) -> str:
    """The two 2026-10-20 tables, one encoder: every timestamp column to ISO
    (tz-awareness round-trips, as for the original three), everything else
    as-is."""
    ts = _ts_cols(table)
    vals = [_iso(v) if i in ts else v for i, v in enumerate(_row(row))]
    return json.dumps({"t": tag, "r": vals}) + "\n"


def _dec_generic(cls, table: str, r: list):
    ts = _ts_cols(table)
    if len(r) != len(_COLS[table]):
        raise ValueError(f"{table} sidecar row has {len(r)} fields")
    return cls(*[_from_iso(v) if i in ts else v for i, v in enumerate(r)])


@dataclass(frozen=True)
class _Staged:
    """One table's rows of one flush, already written to a CSV file (`path`
    is None for an empty batch: nothing was created, nothing is loaded).
    `len()` is the row count, so a staged batch reads like the list it
    replaces to anything that only counts rows."""

    table: str
    path: str | None
    n: int

    def __len__(self) -> int:
        return self.n


def _same(row):
    return row


def _book_row(e: BookEvent) -> tuple:
    return (
        e.venue,
        e.market_id,
        _naive_utc(e.recv_ts),
        _naive_utc(e.src_ts),
        e.sid,
        e.seq,
        e.kind,
        e.side,
        e.price,
        e.qty,
    )


def _trade_row(t: StreamTrade) -> tuple:
    return (
        t.venue,
        t.market_id,
        _naive_utc(t.recv_ts),
        _naive_utc(t.src_ts),
        t.price,
        t.qty,
        t.taker_side,
        t.seq,
    )


def _generic_rower(table: str) -> Callable[[object], tuple]:
    ts = _ts_cols(table)
    return lambda r: tuple(_naive_utc(v) if i in ts else v for i, v in enumerate(_row(r)))


#: The seven tables of one flush, in `StreamStore._insert`'s argument order.
_FLUSH_TABLES = (
    "book_events",
    "stream_trades",
    "stream_gaps",
    "stream_ticker",
    "stream_lifecycle",
    "stream_heartbeats",
    "stream_subscriptions",
)


def _rower(table: str) -> Callable[[object], tuple]:
    if table == "book_events":
        return _book_row
    if table == "stream_trades":
        return _trade_row
    if table == "stream_gaps":
        return _same
    return _generic_rower(table)


#: Rows `_stage_frame` converts and writes between two yields of the GIL.
#: One `writerows` call is a single C call: it never reaches the eval loop,
#: so the interpreter's 5 ms switch interval cannot preempt it, and the
#: tuple-building around it is pure Python that an I/O thread must wait a
#: whole switch interval to interrupt after EVERY syscall it returns from.
#: MEASURED 2026-11-19 (`~/scratch/prio1119/convoy2.py`, 300,000 book
#: events, a loop doing one socket recv + `json.loads` per iteration):
#: unchunked the loop runs at 9.8% of its solo rate for the 0.94 s the
#: staging takes; 500 rows + a 0.2 ms sleep 41.6% for 1.45 s; 100 rows +
#: sleep(0) 54.2% for 2.75 s; 2,000 rows + 0.5 ms 21.8% for 0.98 s. The
#: receive loop's lag tail was this convoy: 99.3% of the 02Z hour's 26,711
#: prints lagged > 300 ms sat in one-second bursts 17-18 s apart (11-19).
STAGE_CHUNK_ROWS = 500
STAGE_YIELD_S = 0.0002

#: Rows `_stage_frame` converts at a time when it does NOT yield (staging
#: inside the hold: the first flush after a failed one, and every sidecar
#: chunk). Until 2026-12-02 that path built the row tuples of the WHOLE batch
#: before writing any: ~230 B a row on top of the buffer itself, MEASURED on
#: the stable venv (`~/scratch/tmp/flushmem/bench.py`) as +241 MB at 1.0M book
#: events and +1,453 MB at 6.3M. A normal flush is ~105k rows and never
#: noticed; the flush that ENDS an outage carries the whole outage, and on
#: 2026-12-02 01:06Z the first flush after eleven minutes under the disk floor
#: staged 964.6 MB of CSV for ~6.3M rows and the cgroup killed the daemon at
#: its 4G cap inside it -- the rows lost at the moment they could land
#: (mistakes #264; #112's rule: a recovery whose cost grows with the outage).
#: A block is ~12 MB whatever the batch is.
STAGE_BLOCK_ROWS = 50_000


def _stage_frame(
    table: str,
    items,
    tmpdir: str | Path,
    *,
    to_row: Callable[[object], tuple] = _same,
    yield_s: float | None = None,
) -> _Staged:
    """Write `items` (converted by `to_row` to tuples in `_COLS[table]`
    order, timestamps naive UTC) to a CSV file beside the archive. With
    `yield_s` the GIL is given up every `STAGE_CHUNK_ROWS` rows -- only
    worth it OUTSIDE the archive hold, where the extra wall costs no reader
    anything. A failure removes the partial file before it propagates.

    Why a file: `executemany` runs one prepared INSERT per row, and until
    2026-11-18 the stable venv carried nothing DuckDB can scan in memory.
    The CSV is lossless for every type here: QUOTE_NOTNULL
    quotes every non-None value, so an unquoted empty field is NULL and a
    quoted one is the empty string (`allow_quoted_nulls=false`); str() of a
    naive datetime is DuckDB's timestamp text and of a float its repr; quotes
    and newlines inside VARCHARs (the lifecycle `raw` frame) are escaped by
    the csv module. `tests/test_stream_coverage.py` pins the round trip
    against `executemany` as an oracle, NULLs and empty strings included."""
    n = len(items)
    if not n:
        return _Staged(table, None, 0)
    fd, path = tempfile.mkstemp(prefix=f".{table}-", suffix=".csv", dir=str(tmpdir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, quoting=csv.QUOTE_NOTNULL, lineterminator="\n")
            if yield_s is None:
                for i in range(0, n, STAGE_BLOCK_ROWS):
                    block = items[i : i + STAGE_BLOCK_ROWS]
                    w.writerows(block if to_row is _same else [to_row(x) for x in block])
            else:
                for i in range(0, n, STAGE_CHUNK_ROWS):
                    w.writerows([to_row(x) for x in items[i : i + STAGE_CHUNK_ROWS]])
                    time.sleep(yield_s)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return _Staged(table, path, n)


def _load_staged(conn: duckdb.DuckDBPyConnection, staged: _Staged) -> None:
    """One `read_csv` scan of a staged file into its table; a no-op for an
    empty batch."""
    if staged.path is None:
        return
    cols = _COLS[staged.table]
    names = ", ".join(n for n, _ in cols)
    target = insert_target(conn, staged.table)
    conn.execute(
        f"INSERT INTO {target} ({names}) SELECT {names} FROM read_csv(?, header=false,"
        " columns=?, auto_detect=false, quote='\"', escape='\"', nullstr='',"
        " allow_quoted_nulls=false)",
        [staged.path, dict(cols)],
    )


def _unlink_staged(staged) -> None:
    for st in staged:
        if st.path is not None:
            with contextlib.suppress(OSError):
                os.unlink(st.path)


def _insert_frame(
    conn: duckdb.DuckDBPyConnection, table: str, rows: list[tuple], tmpdir: str | Path
) -> None:
    """Insert `rows` (tuples in `_COLS[table]` order, timestamps already naive
    UTC) through a staged CSV file and one `read_csv` scan (`_stage_frame`,
    `_load_staged`). A no-op for an empty batch."""
    staged = _stage_frame(table, rows, tmpdir)
    try:
        _load_staged(conn, staged)
    finally:
        _unlink_staged([staged])


def _enc_ticker(t: StreamTicker) -> str:
    return _enc_generic("k", "stream_ticker", t)


def _enc_lifecycle(lc: StreamLifecycle) -> str:
    return _enc_generic("l", "stream_lifecycle", lc)


def _enc_heartbeat(h: StreamHeartbeat) -> str:
    return _enc_generic("h", "stream_heartbeats", h)


def _enc_subevent(e: StreamSubEvent) -> str:
    return _enc_generic("s", "stream_subscriptions", e)


@dataclass
class BookEvent:
    venue: str
    market_id: str
    recv_ts: datetime
    src_ts: datetime | None
    sid: int | None
    seq: int | None
    kind: str  # 'snap' | 'delta' | 'void' (kalshi: frame archived no level)
    side: str  # 'yes' | 'no'; for kind='void' the frame's `type` instead
    price: float
    qty: float


def _book_order(events: list[BookEvent]) -> list[BookEvent]:
    """One flush's book events grouped by connection, arrival order kept
    inside each group. Returns a NEW list -- the caller's is what a failed
    flush puts back in the buffer.

    Why: the shards interleave on arrival, so in arrival order `sid` never
    runs, `seq` is a sawtooth across 18 streams and `market_id` alternates
    row by row -- and a flush is about one DuckDB row group (122,880 rows),
    the unit compression is chosen over. MEASURED 2026-11-11 on a real
    10-minute slice (13:00-13:10Z, 2,870,280 rows) rebuilt in production-
    shaped batches: 19.5-19.9 B/row in arrival order, 13.1-14.0 grouped by
    sid, -29% at 72k-row flushes to -34% at 122,880 and 180k. Refuted on
    the same slice: grouping by market (-14%), by sid then market (-17%),
    and any order at all for `stream_ticker` at its real ~9k-row flush
    (-6%, and nothing at 5k) or `stream_trades` (0%).

    The key is the connection ALONE and the sort is stable, so no row moves
    relative to another row of its own connection: `seq` order per `sid` is
    arrival order already, and the levels of one snapshot frame (same
    `recv_ts`, same `seq`) stay as they were sent. Rows with no `sid`
    (polymarket) form one group, first. Every reader orders by `recv_ts`
    explicitly; none may read physical order (mistakes #178)."""
    return sorted(events, key=_book_group)


def _book_group(e: BookEvent) -> int:
    return -1 if e.sid is None else e.sid


def _ticker_order(rows: list[StreamTicker]) -> list[StreamTicker]:
    """One flush's ticker rows grouped by market, arrival order kept inside
    each market. Returns a NEW list, for `_book_order`'s reason.

    Why: a ticker row repeats its market's last price, quote and volume
    with one field moved, and in arrival order 90k markets interleave so no
    column runs. The 2026-11-11 measurement above refuted this at the
    ~9k-row flush of that week; the channel has since doubled (11-07) and
    the answer moved with the flush size. MEASURED 2026-11-19 on two real
    40-minute slices of the Thu backup slot, rebuilt one INSERT and one
    checkpoint per 15 s window as production writes them: 49.9 -> 44.4
    B/row at 14,273 rows a flush (-11%, 11-18 15:00Z) and 51.8 -> 41.1 at
    33,006 (-21%, 11-19 02:00Z). The table is the archive's most expensive
    per row (~49 B against ~14 for a book event) and 94.5M rows a day.
    The ceiling a flush cannot reach is the sort window, not the key: the
    same rows sorted by market inside 1 / 5 / 20 min buckets store at 26.5
    / 20.9 / 19.4 B/row (bulk-loaded, 01-03Z 11-19).

    The sort is stable and the key is the market alone, so one market's
    rows keep their arrival (and `seq`) order. No reader may read physical
    order (mistakes #178)."""
    return sorted(rows, key=_ticker_group)


def _ticker_group(t: StreamTicker) -> str:
    return t.market_id


@dataclass
class StreamTrade:
    venue: str
    market_id: str
    recv_ts: datetime
    src_ts: datetime | None
    price: float
    qty: float
    taker_side: str | None
    seq: int | None


@dataclass
class StreamTicker:
    """One `ticker` frame. Fields follow `_COLS['stream_ticker']` exactly
    (the sidecar codec and `_insert` both rely on that order)."""

    venue: str
    market_id: str
    recv_ts: datetime
    src_ts: datetime | None
    sid: int | None
    seq: int | None
    price: float | None
    yes_bid: float | None
    yes_ask: float | None
    yes_bid_size: float | None
    yes_ask_size: float | None
    last_trade_size: float | None
    volume: float | None
    open_interest: float | None
    dollar_volume: int | None
    dollar_open_interest: int | None


@dataclass
class StreamLifecycle:
    """One sequenced `market_lifecycle_v2`-channel frame. Field order is
    `_COLS['stream_lifecycle']`."""

    venue: str
    market_id: str
    recv_ts: datetime
    src_ts: datetime | None
    sid: int | None
    seq: int | None
    msg_type: str
    event_type: str | None
    event_ticker: str | None
    series_ticker: str | None
    open_ts: datetime | None
    close_ts: datetime | None
    determination_ts: datetime | None
    settled_ts: datetime | None
    result: str | None
    settlement_value: float | None
    is_deactivated: bool | None
    raw: str


@dataclass
class StreamHeartbeat:
    """One connection's minute (EXP-2007): written for every connection the
    daemon owns, every UTC minute, WHETHER OR NOT a frame arrived -- the row
    is what turns a zero-frame minute from "quiet or dead?" into evidence.
    Field order is `_COLS['stream_heartbeats']`.

    `alive` is tri-state, and NULL is not a soft TRUE:
    - TRUE  -- connected the whole minute AND the SUBSCRIPTION showed life:
      a data frame (`evidence='frames'`) or a subscription probe the venue
      answered with "still subscribed" (`evidence='probe'`).
    - FALSE -- not connected for part of the minute (`evidence='disconnected'`),
      or a probe found the subscription gone (`'probe_dropped'`) or went
      unanswered (`'probe_unanswered'`).
    - NULL  -- connected, no frame, no probe answer (`'transport'`): the socket
      was up, nothing says whether the subscription was. A silent Kalshi
      firehose minute is this (no subscription probe exists there yet).
    `minute` and `emitted_ts` are HOST-clock (the recv_ts clock)."""

    venue: str
    channel: str
    conn: str
    shard: int | None
    minute: datetime
    emitted_ts: datetime
    connected_s: float
    alive: bool | None
    evidence: str
    sid: int | None
    last_seq: int | None
    frames: int
    control_frames: int
    keepalives: int
    probes_sent: int
    probes_ok: int
    probes_dropped: int
    n_markets: int | None
    last_frame_ts: datetime | None


@dataclass
class StreamSubEvent:
    """One subscription-state change on one connection (EXP-2007): connect,
    subscribed (venue ack), disconnect, update_add, update_delete, closed,
    probe_dropped, token_set. `reason` says why (e.g. 'dead_air', 'seq_gap',
    'token_set', the exception class). Field order is
    `_COLS['stream_subscriptions']`."""

    venue: str
    channel: str
    conn: str
    shard: int | None
    ts: datetime
    action: str
    reason: str | None
    sid: int | None
    n_markets: int | None
    detail: str | None


@dataclass(frozen=True)
class FlushOutcome:
    """What one `StreamStore.flush_outcome` did.

    `rows` is what it wrote. `touched` is whether it OPENED THE ARCHIVE,
    which is the only thing that makes a non-raising flush evidence that
    the file was writable -- see `flush_outcome`.
    """

    rows: int
    touched: bool
    #: Seconds the archive was held by this flush, from the moment the
    #: connection existed to the moment it was closed. None when the file
    #: was never opened -- an unmeasured hold is never 0.0 (mistakes #91).
    held_s: float | None = None
    #: What the flush's attach did to the archive's LAYOUT after its rows
    #: were committed -- a requested split, a weekly roll, or the failure of
    #: one -- as one line for the owner's journal. None on every other flush
    #: (see `StreamStore._maintain_layout`).
    layout: str | None = None


#: How far back `announced_opens` reads `stream_lifecycle` for `created`
#: frames. The 15-minute series are created ~24-30h ahead (measured
#: 2026-10-27 20:01Z for opens through 10-29 02:15Z); 7 days covers any
#: series announced a week out without scanning the whole table.
ANNOUNCED_LOOKBACK_S = 7 * 86400.0

#: `last_recv_ts` tries these lookbacks behind the table's newest row, in
#: order, before the unbounded scan. Measured 2026-11-18 on `book_events`
#: (13.4B rows): 1 h 0.69 s, 24 h 2.27 s, unbounded 43.57 s.
LAST_RECV_LOOKBACKS_H = (1.0, 24.0)


class StreamStore:
    """Buffered writer. append_*() only buffers; flush() opens a
    connection, writes everything, and closes it again."""

    def __init__(self, path: str | Path = "data/hyxstream.duckdb") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._events: list[BookEvent] = []
        self._trades: list[StreamTrade] = []
        self._gaps: list[tuple] = []
        self._tickers: list[StreamTicker] = []
        self._lifecycles: list[StreamLifecycle] = []
        self._heartbeats: list[StreamHeartbeat] = []
        self._subevents: list[StreamSubEvent] = []
        # Rows moved to the sidecar by _spill_overflow since the last good
        # flush — observability only (`pending` plateaus at SPILL_CAP during
        # a wedge). Approximate across restarts: starts at 0 even if a
        # crashed daemon left a sidecar on disk (the file itself survives
        # and is drained on the first good flush regardless).
        self.spilled = 0
        # Sidecar records that could not be decoded on drain — i.e. actual
        # archive holes. Cumulative for the daemon's lifetime and NOT reset
        # with `spilled`: a lost row does not become un-lost once the file
        # drains, and the operator needs to see it after the fact.
        self.spill_corrupt = 0
        # The OWNER's holds on its own file, which nothing measured until
        # 2026-11-18 (mistakes #211): every reader of `hyxstream.duckdb`
        # ledgers what it held, and the writer that holds it most -- one
        # write attach every flush period, for the daemon's whole life --
        # published only the rows it wrote. Counted per flush that OPENED
        # the file, failed inserts included (the lock was held either way),
        # and handed out by `take_flush_holds`, which resets them: a
        # lifetime maximum would be the cold boot's forever.
        self._holds: tuple[int, float, float] = (0, 0.0, 0.0)
        # Where inside those holds the seconds went, same period, same
        # hand-over (`take_flush_steps`): staging done INSIDE the hold (the
        # open-first order after a failed flush, and every sidecar chunk),
        # the `read_csv` loads, the COMMIT, and the close (DuckDB's
        # checkpoint). 2026-11-19: with the staging moved out, 1.35 s a
        # flush was left and nothing said which statement carried it.
        self._steps: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        # One writer at a time, across THREADS -- not a DuckDB lock, which
        # excludes nothing here because both racers are this same process.
        # `streamd.flusher()` runs `flush()` on an `asyncio.to_thread`
        # worker, and cancelling a task awaiting `to_thread` returns in
        # 0.00s while that worker keeps running (measured 2026-09-18; the
        # thread is joined only at interpreter exit). So the shutdown
        # drain's write overlaps a periodic flush's write, on one buffer and
        # one sidecar, and three silent holes open: both flushes parse the
        # SAME sidecar and insert it twice (400 rows in, 800 archived --
        # measured); a `spill_all` lands in the sidecar that the in-flight
        # flush then unlinks post-commit, deleting rows it never read (60
        # rows, gone from archive, file and buffer alike -- measured); and
        # the three-statement buffer swap splits one recv-ordered batch
        # across two transactions. Re-entrant because the drain holds it
        # across its decision and then calls `flush`/`spill_all` under it;
        # see `exclusive` and `streamd.DRAIN_LOCK_WAIT_S`.
        self._flush_lock = threading.RLock()
        # `time.monotonic()` of the last layout check (`_maintain_layout`);
        # None until the first flush that opens the file, so a boot asks once.
        self._layout_checked: float | None = None
        # True from a failed flush until the next one that lands: see the
        # staging order in `flush_outcome`. Read and written under the lock.
        self._stage_in_hold = False
        # `last_recv_ts_once`: its own lock, never the flush lock -- a boot
        # read must not queue behind (or hold up) a flush.
        self._last_recv_lock = threading.Lock()
        self._last_recv_memo: dict[tuple[str, str], datetime | None] = {}
        # Create schema up front so readers see the tables immediately.
        with duck_connect(str(self.path)) as conn:
            conn.execute(_SCHEMA)
            # Archives created before 2026-11-02 carry no `shard` column;
            # `CREATE TABLE IF NOT EXISTS` leaves an existing table alone.
            conn.execute("ALTER TABLE stream_gaps ADD COLUMN IF NOT EXISTS shard INTEGER")

    # -- buffering --------------------------------------------------------

    def append_events(self, events: list[BookEvent]) -> None:
        self._events.extend(events)

    def append_trades(self, trades: list[StreamTrade]) -> None:
        self._trades.extend(trades)

    def append_tickers(self, tickers: list[StreamTicker]) -> None:
        self._tickers.extend(tickers)

    def append_lifecycles(self, rows: list[StreamLifecycle]) -> None:
        self._lifecycles.extend(rows)

    def append_heartbeats(self, rows: list[StreamHeartbeat]) -> None:
        self._heartbeats.extend(rows)

    def append_subevents(self, rows: list[StreamSubEvent]) -> None:
        self._subevents.extend(rows)

    def append_gap(
        self,
        venue: str,
        channel: str,
        started_at: datetime,
        ended_at: datetime,
        reason: str,
        shard: int | None = None,
    ) -> None:
        """`shard` is the books connection the break was observed on (its
        `Shard.idx`, the prefix every sid it archives carries, see
        `SHARD_SID_STRIDE`); None means the whole channel -- daemon
        downtime, a trades reconnect, and every row written before
        2026-11-02, when one shard's reconnect wiped the other 13 shards'
        replayed books until each of them happened to reconnect."""
        self._gaps.append(
            (venue, channel, _naive_utc(started_at), _naive_utc(ended_at), reason, shard)
        )

    #: Rows per second the BUFFER fills at. Not a channel rate: `pending`
    #: counts events + trades + gaps, so every sizing below must use the
    #: SUM over the subscribed channels. Sizing these two constants off
    #: "~105 ev/s" -- the kalshi-trades figure quoted in `streamd`,
    #: `kalshi_ws` and venues.md -- understated them by 2.4x, because the
    #: book channel fills the same buffer and was never added in.
    #:
    #: MEASURED 2026-09-18, three independent instruments agreeing:
    #:   1. `hyxstream.duckdb` hourly counts, 174h to 09-18: book_events
    #:      median 96.1/s, stream_trades median 136.0/s, COMBINED median
    #:      249.0/s (p90 320.1, busiest hour 433.4, quietest 13.3).
    #:   2. The stall ledger's one long episode (09-13 01:20Z): 145,176
    #:      rows held over 599.7s = 242/s.
    #:   3. The pre-ledger journal tail: the 09-09/09-10 episodes reached
    #:      SPILL_CAP at 1756s and 1801s, i.e. 400_000/1756 = 228/s.
    #: Trades outnumber book events here, so the channel most likely to be
    #: quoted alone is also the one that is not the majority of the buffer.
    #:
    #: RE-MEASURED 2026-10-23 for the coverage expansion: a 10-minute staging
    #: run of the branch (Fri 11:52Z, scratch DB) archived ~3,400 book rows/s
    #: (per-minute range ~1,400-5,000; the 15-minute series roll at :00/:15
    #: moves it most) and ~650 ticker rows/s; trades stay ~136/s and
    #: lifecycle is ~7/s. Sum ~4,200/s -- 17x the 250 above, which is kept
    #: in this history, not in the constant. One 10-minute window: re-measure
    #: from a day of production once promoted.
    BUFFER_ROWS_PER_S = 4_200

    # ~4 min of firehose at the measured BUFFER_ROWS_PER_S. Exceeding this
    # means a reader has wedged the file far beyond a flush burst — the
    # flusher escalates its log so the journal shows it clearly (review M3).
    # Until 2026-10-23 this was 200,000 rows = ~13 min at 250/s, and memory
    # was the loose bound. It no longer is: a buffered row is MEASURED
    # (2026-10-23, tracemalloc, one market string per row as on the wire) at
    # ~425 B/BookEvent and ~613 B/StreamTicker, ~460 B at the expansion's
    # mix, so minutes of buffer now cost real fractions of the 4G unit cap.
    # The two constants are therefore sized by MEMORY and their minutes
    # follow; at the old 13/27 min they would have been ~1.5/3.1 GB.
    PENDING_ALARM = 1_000_000

    # 2x the alarm: ~8 min of firehose at BUFFER_ROWS_PER_S, ~0.9 GB
    # resident -- under a quarter of the unit's 4G cap, leaving the rest to
    # DuckDB's flush (hyxlab.memcap), the raw-frame queue and page cache.
    # (It was 400,000 = ~27 min at the pre-expansion 250/s; it once claimed
    # "~1 h" off the trade-channel rate, which let `streamd._final_drain`
    # carry the false "a sub-hour stall never reaches SPILL_CAP".) A stall
    # past ~8 min now reaches the sidecar, which is lossless and drains at
    # FLUSH_ROWS_PER_S. Past this, a failed
    # flush moves the OLDEST pending rows to a JSONL sidecar next to the DB,
    # so a multi-hour reader wedge (poly sweep runs ~7 h) bounds daemon
    # memory instead of growing without limit. The sidecar is drained
    # ahead of the in-memory buffer on the next good flush — recv order
    # preserved — and survives a daemon restart.
    SPILL_CAP = 2_000_000

    #: Free bytes under which a flush is refused before it stages or attaches
    #: (`hyxlab.diskfloor`, mistakes #257). An attribute so the real-ENOSPC
    #: rehearsal on a 24 MB tmpfs can still reach the kernel's own refusal.
    DISK_FLOOR_B = FLOOR_B

    #: Rows/s one `flush()` sustains end to end — sidecar parse, the insert
    #: into every table, commit. This is the rate a SHUTDOWN drain is
    #: racing; it is not the rate rows ARRIVE at (`BUFFER_ROWS_PER_S`), and
    #: the two are not interchangeable.
    #:
    #: HISTORY: 7,100 until 2026-10-23 -- MEASURED 2026-09-18 on the live
    #: box over the `executemany` path, linear within 0.7% from 50k to 1M
    #: rows. The coverage expansion replaced that path with a staged-CSV
    #: `read_csv` (`_insert_frame`); MEASURED 2026-10-23 on a temp database
    #: under the STABLE venv, observed channel mix plus ticker rows: buffer
    #: flushes 313k-396k rows/s (50k / 200k / 1M rows), and the slowest path,
    #: a 400k-row SIDECAR drain (JSON parse dominates), 189,584 rows/s.
    #: Set to ~half that slowest reading, not to it: the benchmark file was
    #: empty and uncontended, the live one is tens of GB under a memory cap
    #: shared with page cache. Re-measure on the box once promoted.
    #:
    #: Its consumer is `collector.streamd.DRAIN_BUDGET_S`: systemd stops
    #: the daemon with SIGTERM and SIGKILLs it `TimeoutStopSec` later, so
    #: the final drain has a row budget, and a flush that cannot finish
    #: inside it must not be STARTED — a SIGKILL lands mid-transaction,
    #: after `flush()` has already moved the buffers into locals, where no
    #: `except BaseException` will restore them and no gap row marks the
    #: hole.
    FLUSH_ROWS_PER_S = 100_000

    #: Bytes one sidecar JSONL record occupies. MEASURED 2026-09-18:
    #: 167 B/event, 150 B/trade, ~160 weighted by the observed channel mix
    #: (49.3 MB for 400,000 rows, 247.4 MB for 2,000,000). Lets
    #: `drain_rows_estimate` size the sidecar from a `stat()` instead of
    #: the parse the drain is deciding whether it can afford.
    SPILL_BYTES_PER_ROW = 160

    #: Most sidecar rows one drain transaction parses and inserts. The drain
    #: costs ~750 B/row resident (MEASURED 2026-10-07 on the box, parse +
    #: `executemany`: 279 MB peak at 200k rows, 730 MB at 800k, 116 MB
    #: base), so a drain that took the whole sidecar at once needed ~1.6 GB
    #: for the 1.69M rows one 3750s QA hold spilled, under a 2G cap -- and
    #: since the sidecar survives a restart by design, every boot re-ran the
    #: same OOM: 189 kills in 1h53m (mistakes #112). At this size a chunk is
    #: ~75 MB whatever the wedge was, and the checkpoint below lets a killed
    #: drain resume instead of starting over.
    DRAIN_CHUNK_ROWS = 100_000

    #: Most buffered rows one flush TRANSACTION carries. A flush is ~105k rows
    #: and is one transaction, as it always was; the flush that ends an outage
    #: carries the whole outage, and DuckDB holds an uncommitted insert in
    #: memory in proportion to it. MEASURED 2026-12-02 on the stable venv
    #: (`~/scratch/tmp/flushmem/bench.py`, book events, anon RSS above the
    #: buffer's own): one transaction +240 MB at 1.0M rows and +1,064 MB at
    #: 6.3M, 1,020 MB of that inside the `read_csv` load -- against a buffer
    #: that is itself most of the unit's 4G cap by then. That was the kill at
    #: 2026-12-02 01:06:18Z, 12 s into the first flush after the disk came
    #: back (mistakes #264). In chunks the extra is a chunk's, whatever the
    #: outage was, and a kill part-way keeps what was committed (#112's rule).
    FLUSH_CHUNK_ROWS = 500_000

    @property
    def pending(self) -> int:
        return (
            len(self._events)
            + len(self._trades)
            + len(self._gaps)
            + len(self._tickers)
            + len(self._lifecycles)
            + len(self._heartbeats)
            + len(self._subevents)
        )

    def _buffers(self) -> tuple[tuple[list, Callable[[object], str]], ...]:
        """Every buffer with its sidecar encoder, OLDEST-TABLE-FIRST in the
        fixed order the sidecar has always been written in (events, trades,
        gaps), the two 2026-10-20 tables after them."""
        return (
            (self._events, _enc_event),
            (self._trades, _enc_trade),
            (self._gaps, _enc_gap),
            (self._tickers, _enc_ticker),
            (self._lifecycles, _enc_lifecycle),
            (self._heartbeats, _enc_heartbeat),
            (self._subevents, _enc_subevent),
        )

    @contextlib.contextmanager
    def exclusive(self, timeout: float):
        """Hold the store's writer lock for a decision AND the write it
        leads to; yields whether it was acquired within `timeout`.

        For the shutdown drain, which cannot use a plain `with`: it reads
        `drain_rows_estimate()`, chooses flush or spill, and then performs
        it, and all three have to see the same buffer. It also cannot wait
        forever -- SIGKILL arrives `TimeoutStopSec` after SIGTERM whether or
        not the flusher's worker thread has finished -- so the refusal is
        reported to the caller rather than raised: a `False` here means the
        only safe action left is none, and saying so in the journal beats
        racing. Never blocks the FLUSHER, which takes the lock plainly; a
        drain that loses this wait is a drain whose rows a still-running
        flush is in many cases already writing.
        """
        got = self._flush_lock.acquire(timeout=timeout)
        try:
            yield got
        finally:
            if got:
                self._flush_lock.release()

    def drain_rows_estimate(self) -> int:
        """Rows the NEXT `flush()` would write: the buffer plus whatever
        the sidecar still holds.

        The sidecar is sized from its BYTE length over
        `SPILL_BYTES_PER_ROW`, never by parsing it. The one caller is the
        shutdown drain deciding whether it can afford the parse, so an
        estimate that pays for it first answers nothing; and the estimate
        only has to be good enough to separate "a few thousand rows" from
        "a multi-hour wedge", which are four orders of magnitude apart.
        An unreadable sidecar counts as zero: the drain then attempts the
        flush, which is the pre-existing behaviour for a sidecar it
        cannot stat.
        """
        with self._flush_lock:
            n = self.pending
            with contextlib.suppress(OSError):
                left = self._spill_path.stat().st_size - self._spill_done()
                n += max(0, left) // self.SPILL_BYTES_PER_ROW
            return n

    @property
    def _spill_path(self) -> Path:
        return self.path.parent / (self.path.name + ".spill.jsonl")

    @property
    def _spill_done_path(self) -> Path:
        """Byte offset of the sidecar's last COMMITTED drain chunk.

        Meaningful only beside the sidecar it was written for: it is removed
        BEFORE the sidecar (a crash between the two re-drains the whole file
        -- duplicates, never holes), and a spill that starts a fresh sidecar
        removes any orphan first, so an old offset can never skip new rows.
        """
        return self.path.parent / (self._spill_path.name + ".done")

    def _spill_done(self) -> int:
        try:
            return int(self._spill_done_path.read_text())
        except (OSError, ValueError):
            return 0

    def _mark_spill_done(self, offset: int) -> None:
        tmp = self._spill_done_path.with_name(self._spill_done_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(str(offset))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._spill_done_path)

    def _drain_spill(self, conn: duckdb.DuckDBPyConnection) -> int:
        """Insert the sidecar oldest-first, one committed chunk at a time,
        checkpointing after each; returns rows drained. A failure part-way
        leaves the committed chunks committed and the rest for next time."""
        offset, drained = self._spill_done(), 0
        while True:
            *tables, end = self._read_spill(offset, self.DRAIN_CHUNK_ROWS)
            if end == offset:
                return drained
            self._insert(conn, *tables)
            drained += sum(len(rows) for rows in tables)
            offset = end
            self._mark_spill_done(offset)

    # -- persistence ------------------------------------------------------

    def flush(self) -> int:
        """Rows written by `flush_outcome`; see there. Kept because most
        callers want the count and nothing else."""
        return self.flush_outcome().rows

    def flush_outcome(self) -> FlushOutcome:
        """Write all buffered rows in one transaction; returns the outcome.

        On any failure (e.g. a reader briefly holds the file lock) the
        batch is restored to the buffer front — recv order preserved —
        so the next flush retries it. Losing it would leave a silent,
        unmarked hole in the archive. If a wedge holds past SPILL_CAP
        pending rows, the oldest rows spill to the sidecar; it is
        written FIRST here (older than anything in memory), then
        removed only after the transaction commits — a crash between
        commit and unlink re-drains it (duplicates over holes).

        `touched` IS THE POINT OF THIS RETURN TYPE, AND `rows` CANNOT
        STAND IN FOR IT. There is nothing to write far more often than
        one would guess, and this method then returns WITHOUT OPENING
        THE FILE — so a caller reading "did not raise" as "the archive
        is writable" is reading a claim about the buffer. `streamd`'s
        stall ledger did exactly that and closed an open stall episode
        on an empty tick, mid-hold, with the lock still held by someone
        else (EXP-1390, mistakes #103). A flush that touched nothing is
        evidence about nothing. `rows == 0` does NOT imply it: a drain
        of an empty sidecar opens the file and writes no rows.
        """
        with self._flush_lock:
            n = self.pending
            if n == 0 and not self._spill_path.exists():
                return FlushOutcome(rows=0, touched=False)
            # Refused BEFORE the buffers move and before anything is staged
            # or attached when the disk is under the floor: the kernel's own
            # refusal lands mid-checkpoint and can tear the file (mistakes
            # #257). Nothing to restore -- the rows never left the buffer --
            # and NO spill: the sidecar is on the same disk, and at ~0.5M
            # rows a minute it would spend the last GiB in about three.
            refuse_below_floor(str(self.path), floor_b=self.DISK_FLOOR_B)
            events, self._events = self._events, []
            trades, self._trades = self._trades, []
            gaps, self._gaps = self._gaps, []
            tickers, self._tickers = self._tickers, []
            lifecycles, self._lifecycles = self._lifecycles, []
            heartbeats, self._heartbeats = self._heartbeats, []
            subevents, self._subevents = self._subevents, []
            # Timed from when the CONNECTION EXISTS (the open takes the
            # lock, not the first statement) to after the `with` has closed
            # it (the close is the checkpoint, and is part of the hold), and
            # recorded in `finally`: a flush whose insert raised held the
            # file exactly as long as one that committed.
            t_open: float | None = None
            t_body: float | None = None
            held_s: float | None = None
            batch: tuple = (events, trades, gaps, tickers, lifecycles, heartbeats, subevents)
            staged: tuple[_Staged, ...] = ()
            layout: str | None = None
            try:
                try:
                    # STAGE BEFORE THE OPEN: the CSV files are ~1.1 s of pure
                    # Python per 300k events and need nothing from the
                    # archive, so written first they are outside the hold
                    # (every reader's wait) and can afford to yield the GIL to
                    # the receive loop, which a yield inside the hold could
                    # not (`STAGE_CHUNK_ROWS`). NOT after a flush that failed:
                    # a refused open learns nothing from the files, and a
                    # long outside hold would re-stage the whole growing
                    # buffer on every tick -- so until one flush lands, the
                    # order is the old one (open, then stage inside the hold),
                    # and a refusal costs one wasted staging, not one a tick.
                    # NOR a batch past `FLUSH_CHUNK_ROWS`: that one is an
                    # outage's worth, and lands in bounded transactions below.
                    if not self._stage_in_hold and n <= self.FLUSH_CHUNK_ROWS:
                        staged = self._stage(batch, yield_s=STAGE_YIELD_S)
                        batch = staged
                    with duck_connect(str(self.path)) as conn:
                        t_open = time.monotonic()
                        # Parse the sidecar only once the write lock is held:
                        # in a wedge it can hold hours of rows, and a flush
                        # that is about to fail on connect must not pay to
                        # load it. It drains in its own chunked transactions,
                        # ahead of the buffer -- recv order kept, memory
                        # bounded by a chunk.
                        n += self._drain_spill(conn)
                        if staged:
                            self._insert(conn, *batch)
                        else:
                            self._insert_chunked(conn, batch)
                        # AFTER the rows are committed and before `t_body`:
                        # its seconds are in the hold and in none of the four
                        # steps, so a roll reads as `other` on STREAMHOLD.
                        layout = self._maintain_layout(conn)
                        t_body = time.monotonic()
                finally:
                    _unlink_staged(staged)
                    if t_open is not None:
                        t_end = time.monotonic()
                        held_s = t_end - t_open
                        if t_body is not None:
                            self._add_steps(0.0, 0.0, 0.0, t_end - t_body)
                        h_n, h_s, h_max = self._holds
                        self._holds = (h_n + 1, h_s + held_s, max(h_max, held_s))
            except BaseException:
                self._stage_in_hold = True
                self._events[:0] = events
                self._trades[:0] = trades
                self._gaps[:0] = gaps
                self._tickers[:0] = tickers
                self._lifecycles[:0] = lifecycles
                self._heartbeats[:0] = heartbeats
                self._subevents[:0] = subevents
                self._spill_overflow()
                raise
            self._stage_in_hold = False
            self._spill_done_path.unlink(missing_ok=True)
            self._spill_path.unlink(missing_ok=True)
            self.spilled = 0
            return FlushOutcome(rows=n, touched=True, held_s=held_s, layout=layout)

    @property
    def split_request_path(self) -> Path:
        return self.path.with_name(self.path.name + SPLIT_REQUEST_SUFFIX)

    def _maintain_layout(self, conn: duckdb.DuckDBPyConnection) -> str | None:
        """The head split's upkeep, by the owner, in the attach a flush
        already holds: the first split when one was requested, and the roll
        when the head's oldest row is `HEAD_ROLL_AGE_S` old. Returns one
        line when it did (or failed to do) something, else None.

        WHY HERE (`docs/plans/stream-head-split/proposal.md`, build step 4).
        Both are renames plus a view -- about a second, no row copied -- but
        this file has one writer, and DuckDB's file lock excludes nothing
        between that writer's bursts (EXP-1372), so no other process may do
        them while the daemon runs. Done by hand they cost a stop/start of
        the daemon: every shard reconnecting, ~15 s of gap rows, once a week,
        for a rename. Done here they cost the flush that carries them ~1.2 s
        of extra hold.

        A FAILURE HERE MUST NOT FAIL THE FLUSH. The rows are already
        committed; an exception escaping to `flush_outcome` would restore
        the batch to the buffer and the next flush would write it a second
        time. So everything is caught, the layout transaction is rolled
        back (it is all-or-nothing: three tables or none), and the failure
        is the returned line. A roll that failed is asked again at the next
        check, `LAYOUT_CHECK_S` later, not at every flush. A REQUEST is
        consumed by one attempt whatever came of it -- a split that cannot
        be made must not be retried inside every 15 s hold -- and is left
        standing only if the process dies before the attempt ends.
        """
        requested = self.split_request_path.exists()
        now_m = time.monotonic()
        due = self._layout_checked is None or now_m - self._layout_checked >= LAYOUT_CHECK_S
        if not (requested or due):
            return None
        self._layout_checked = now_m
        clock = SPLIT_TABLES[0]
        try:
            split_now = is_split(conn, clock)
            if requested:
                try:
                    if split_now:
                        return "split request dropped: the archive is already split"
                    conn.execute("BEGIN")
                    done = layout_split(conn)
                    conn.execute("COMMIT")
                    return (
                        f"split on request: {', '.join(done)} are now views over"
                        " <name>_base + <name>_head; this store's next flush lands in the heads"
                    )
                finally:
                    self.split_request_path.unlink(missing_ok=True)
            if not split_now:
                return None
            oldest = oldest_head_recv_ts(conn, clock)
            now = datetime.now(UTC)
            if oldest is None:
                return None
            age_s = (now.replace(tzinfo=None) - oldest).total_seconds()
            if age_s < HEAD_ROLL_AGE_S:
                return None
            conn.execute("BEGIN")
            sealed = layout_roll(conn, day=now)
            conn.execute("COMMIT")
            return (
                f"rolled: the head's oldest {clock} row was {age_s / 86400.0:.1f} d old;"
                f" sealed {', '.join(sealed.values())}"
            )
        except Exception as exc:
            # Raises when no transaction was open (the failure came before
            # BEGIN): nothing to undo then.
            with contextlib.suppress(duckdb.Error):
                conn.execute("ROLLBACK")
            return (
                f"layout FAILED ({type(exc).__name__}: {str(exc)[:200]}); rolled back -- the"
                " flush that carried it is committed and unaffected"
            )

    def take_flush_holds(self) -> tuple[int, float, float]:
        """`(flushes that opened the archive, seconds held in total, longest
        single hold)` since the last call, and reset. The stats line's
        period is the caller's, so the counters are handed over rather than
        read: two readers would each see half a period.

        Takes NO lock: the shutdown publisher calls this after a drain that
        may have been refused because a flush still holds `_flush_lock` on
        its worker thread, and a shutdown path must not be able to block.
        The price is that a flush finishing in the same instant can have its
        one sample land on either side of the reset, or be dropped."""
        out, self._holds = self._holds, (0, 0.0, 0.0)
        return out

    def spill_all(self) -> int:
        """Move EVERY pending row to the sidecar; returns rows moved.

        The overflow path below keeps SPILL_CAP rows in memory because it is
        protecting a daemon that will flush again in FLUSH_SECS. At shutdown
        neither is true: there is no next flush, so a row left in the buffer
        is a row lost, and the cap is 0. Called only when the final drain
        itself failed — the sidecar is the one place left that can hold the
        tape until the next boot drains it.
        """
        return self._spill_overflow(cap=0)

    # -- shutdown snapshot: a sidecar no in-flight flush knows about ---------
    # The drain's REFUSED branch (streamd.DRAIN_LOCK_WAIT_S): a periodic
    # flush still holds `_flush_lock`, so `spill_all` would append to the
    # sidecar that flush unlinks post-commit (mistakes #62, measured). Until
    # 2026-10-14 the drain therefore declined and the buffer died with the
    # process: measured that day, a poweroff landed inside an outside hold
    # and 143,520 rows were "left in memory" -- gone. A snapshot to a FRESH
    # file closes that: the in-flight flush never learns the file's name, so
    # it can neither parse it twice nor unlink it, and the next boot adopts
    # it into the sidecar before any flush runs. The buffers are NOT trimmed
    # (the flush's failure path restores and overflow-spills them, and a
    # trim would race that), so the worst case is a duplicate, never a hole.

    def sweep_staged(self) -> tuple[int, int]:
        """Remove staged CSV files a KILLED process left beside the archive;
        returns `(files, bytes)`.

        `_stage_frame` removes its file on any exception and `flush_outcome`
        unlinks every staged file in a `finally`, and SIGKILL runs neither:
        the cgroup kills of 2026-11-30 left one `.book_events-*.csv` each, 20
        by the next day (0 bytes there -- the kill landed in the row
        conversion before the first write -- but a kill later in a staging is
        a file of tens of MB on the disk whose fullness caused it). Nothing
        else names these files, so only the OWNER may call this, at boot,
        before its first flush: a second store staging into the same
        directory would lose a file it is about to load.
        """
        files = size = 0
        for table in TABLES:
            for path in self.path.parent.glob(f".{table}-*.csv"):
                try:
                    n = path.stat().st_size
                    path.unlink()
                except OSError:
                    continue
                files += 1
                size += n
        return files, size

    @property
    def _snapshot_glob(self) -> str:
        return self.path.name + ".spill.snap-*.jsonl"

    def _snapshot_path(self, now: datetime | None = None) -> Path:
        ts = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%f")
        return self.path.parent / f"{self.path.name}.spill.snap-{ts}-{os.getpid()}.jsonl"

    def spill_snapshot(self, now: datetime | None = None) -> tuple[int, Path | None]:
        """Copy EVERY pending row to a fresh, uniquely named sidecar WITHOUT
        taking the writer lock or trimming the buffers; returns rows written
        and the file, or (0, None) when there was nothing to write.

        Deliberately lock-free: it exists for the one moment the lock is
        held by a flush this process cannot wait for (SIGKILL is
        `TimeoutStopSec` away). Each buffer is copied in ONE list operation,
        which under the GIL is atomic against the flush worker's restore
        (`buf[:0] = batch`) and overflow trim (`del buf[:take]`), so the copy
        is a consistent instant of the buffer -- either side of the restore,
        never half of it. All-or-nothing on disk: a partial file is removed
        rather than left for the next boot to parse a torn tail from.
        """
        copies = [(list(buf), enc) for buf, enc in self._buffers()]
        n = sum(len(rows) for rows, _ in copies)
        if n == 0:
            return 0, None
        path = self._snapshot_path(now)
        try:
            with path.open("x", encoding="utf-8") as f:
                for rows, enc in copies:
                    f.writelines(enc(r) for r in rows)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self.spilled += n
        return n, path

    def adopt_snapshots(self) -> int:
        """Fold every shutdown snapshot into the sidecar, oldest first;
        returns rows adopted. Call at BOOT, before the first flush: the
        snapshot's rows are newer than anything the sidecar held at the
        shutdown that wrote it, so they are appended, and the `.done`
        offset (a prefix of the existing file) stays valid. With no sidecar
        on disk the snapshot BECOMES it, and a stale `.done` is removed
        first so an orphaned offset cannot skip the adopted rows."""
        with self._flush_lock:
            adopted = 0
            for snap in sorted(self.path.parent.glob(self._snapshot_glob)):
                data = snap.read_bytes()
                rows = sum(1 for line in data.splitlines() if line.strip())
                if self._spill_path.exists() and self._spill_path.stat().st_size > 0:
                    with self._spill_path.open("ab") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                    snap.unlink()
                else:
                    self._spill_done_path.unlink(missing_ok=True)
                    os.replace(snap, self._spill_path)
                adopted += rows
            return adopted

    def _spill_overflow(self, cap: int | None = None) -> int:
        """Move the oldest pending rows to the sidecar until the buffer
        is back at `cap` (SPILL_CAP by default); returns rows moved.
        Append-only, oldest-first from each buffer front, so the sidecar
        always holds rows older than anything still in memory. Sidecar
        write lands BEFORE the buffers are trimmed — a failed disk write
        must not drop rows (mistakes #12: recovery claims get tested, not
        assumed)."""
        with self._flush_lock:
            return self._spill_locked(cap)

    def _spill_locked(self, cap: int | None) -> int:
        over = self.pending - (self.SPILL_CAP if cap is None else cap)
        if over <= 0:
            return 0
        lines: list[str] = []
        takes: list[tuple[list, int]] = []
        for buf, enc in self._buffers():
            take = min(over, len(buf))
            lines.extend(enc(row) for row in buf[:take])
            takes.append((buf, take))
            over -= take
        # Append all-or-nothing. A partial append (ENOSPC part-way through a
        # multi-hour wedge — the sidecar runs ~160 B/row (measured
        # 2026-09-18: 167 B/event, 150 B/trade, weighted by the observed
        # channel mix), so a 7 h poly-sweep wedge is 6.3M rows and ~1.0 GB,
        # not the ~430 MB this said while it used the trade-channel rate for
        # a buffer that also holds books; disk-full is a live possibility)
        # would leave a
        # torn record mid-file that the drain can only skip: a hole. Rewinding
        # to the last record boundary keeps that loss at zero, since the
        # buffers below are trimmed only once the bytes are down (EXP-936).
        before = self._spill_path.stat().st_size if self._spill_path.exists() else 0
        if before == 0:
            # A fresh sidecar: an orphaned checkpoint would skip its rows.
            self._spill_done_path.unlink(missing_ok=True)
        try:
            with self._spill_path.open("a", encoding="utf-8") as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            try:
                with self._spill_path.open("r+b") as f:
                    f.truncate(before)
            except OSError:
                pass
            raise
        for buf, take in takes:
            del buf[:take]
        self.spilled += len(lines)
        return len(lines)

    def _read_spill(
        self, start: int = 0, limit: int | None = None
    ) -> tuple[
        list[BookEvent],
        list[StreamTrade],
        list[tuple],
        list[StreamTicker],
        list[StreamLifecycle],
        list[StreamHeartbeat],
        list[StreamSubEvent],
        int,
    ]:
        """Decode up to `limit` sidecar records from byte `start`, skipping
        records it cannot parse; returns them and the byte offset reached.

        Skipping loses that row — the one thing this module otherwise refuses
        to do — but the alternative measured in EXP-936 is far worse: raising
        here aborts every future flush, so ONE torn trailing record (host
        crash mid-append, or a pre-fix ENOSPC) permanently stops ALL
        archiving and funnels live ingest into the same poisoned file. Bounded
        hole beats unbounded stall; `spill_corrupt` counts it so the hole is
        never silent."""
        events: list[BookEvent] = []
        trades: list[StreamTrade] = []
        gaps: list[tuple] = []
        tickers: list[StreamTicker] = []
        lifecycles: list[StreamLifecycle] = []
        heartbeats: list[StreamHeartbeat] = []
        subevents: list[StreamSubEvent] = []
        if not self._spill_path.exists():
            return events, trades, gaps, tickers, lifecycles, heartbeats, subevents, start
        offset, taken = start, 0
        with self._spill_path.open("rb") as f:
            f.seek(start)
            for raw in f:
                if limit is not None and taken >= limit:
                    break
                offset += len(raw)
                taken += 1
                line = raw.decode("utf-8", errors="replace")
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                    r = rec["r"]
                    if rec["t"] == "e":
                        events.append(
                            BookEvent(
                                r[0],
                                r[1],
                                _from_iso(r[2]),
                                _from_iso(r[3]),
                                r[4],
                                r[5],
                                r[6],
                                r[7],
                                r[8],
                                r[9],
                            )
                        )
                    elif rec["t"] == "t":
                        trades.append(
                            StreamTrade(
                                r[0], r[1], _from_iso(r[2]), _from_iso(r[3]), r[4], r[5], r[6], r[7]
                            )
                        )
                    elif rec["t"] == "k":
                        tickers.append(_dec_generic(StreamTicker, "stream_ticker", r))
                    elif rec["t"] == "l":
                        lifecycles.append(_dec_generic(StreamLifecycle, "stream_lifecycle", r))
                    elif rec["t"] == "h":
                        heartbeats.append(_dec_generic(StreamHeartbeat, "stream_heartbeats", r))
                    elif rec["t"] == "s":
                        subevents.append(_dec_generic(StreamSubEvent, "stream_subscriptions", r))
                    else:
                        # Sidecar lines written before the `shard` column
                        # carry five fields; they decode as channel-wide.
                        gaps.append(
                            (
                                r[0],
                                r[1],
                                _from_iso(r[2]),
                                _from_iso(r[3]),
                                r[4],
                                r[5] if len(r) > 5 else None,
                            )
                        )
                except (ValueError, KeyError, TypeError, IndexError):
                    self.spill_corrupt += 1
                    continue
        return events, trades, gaps, tickers, lifecycles, heartbeats, subevents, offset

    def _insert(
        self,
        conn: duckdb.DuckDBPyConnection,
        events: list[BookEvent],
        trades: list[StreamTrade],
        gaps: list[tuple],
        tickers: list[StreamTicker] = (),  # type: ignore[assignment]
        lifecycles: list[StreamLifecycle] = (),  # type: ignore[assignment]
        heartbeats: list[StreamHeartbeat] = (),  # type: ignore[assignment]
        subevents: list[StreamSubEvent] = (),  # type: ignore[assignment]
    ) -> None:
        """All seven tables in ONE transaction, each as one staged-CSV scan.

        Until 2026-10-20 this was `executemany`, which DuckDB runs as one
        prepared INSERT per row: 7,100 rows/s end to end on this box
        (`FLUSH_ROWS_PER_S` before the change). The coverage expansion
        multiplies the arrival rate several-fold, and at that path a
        15 s flush of a busy minute would have needed most of the 15 s.
        `_insert_frame` loads the same rows in one vectorised `read_csv` --
        measured on a temp database 2026-10-23, see `FLUSH_ROWS_PER_S`."""
        given = (events, trades, gaps, tickers, lifecycles, heartbeats, subevents)
        t0 = time.monotonic()
        staged = self._stage(given)
        t1 = t2 = t3 = time.monotonic()
        try:
            conn.execute("BEGIN")
            for st in staged:
                _load_staged(conn, st)
                # Gone as soon as it is loaded, whoever staged it: a file
                # kept to the end of the flush sits on the disk through the
                # COMMIT and the checkpoint at close, and on a full
                # filesystem that is the room the commit needed
                # (`tests/test_stream_enospc.py` moved its first failure
                # from the CSV to the commit when this was left to the end).
                _unlink_staged([st])
            t2 = t3 = time.monotonic()
            conn.execute("COMMIT")
            t3 = time.monotonic()
        finally:
            # Recorded on a failure too, with what was reached: the hold it
            # is a share of is counted either way.
            staged_here = any(not isinstance(g, _Staged) for g in given)
            self._add_steps(t1 - t0 if staged_here else 0.0, t2 - t1, t3 - t2, 0.0)
            # What a failure left unloaded, of the files staged HERE: a batch
            # that arrived staged is `flush_outcome`'s to remove.
            _unlink_staged([st for st, g in zip(staged, given, strict=True) if st is not g])

    def _insert_chunked(self, conn: duckdb.DuckDBPyConnection, lists: tuple) -> None:
        """`lists` (the flush's own seven, in `_insert`'s order) in committed
        transactions of at most `FLUSH_CHUNK_ROWS` rows, oldest first within
        each table. A batch that fits in one is exactly one `_insert`.

        Every committed chunk is DELETED FROM ITS LIST IN PLACE: the caller
        restores those same lists to the buffer front when this raises, and a
        row that is both in the archive and back in the buffer is written
        twice by the next flush."""
        cap = self.FLUSH_CHUNK_ROWS
        if sum(len(rows) for rows in lists) <= cap:
            self._insert(conn, *lists)
            return
        for i, rows in enumerate(lists):
            while rows:
                chunk: list[list] = [[] for _ in lists]
                chunk[i] = rows[:cap]
                self._insert(conn, *chunk)
                del rows[:cap]

    def _add_steps(self, stage: float, load: float, commit: float, close: float) -> None:
        a, b, c, d = self._steps
        self._steps = (a + stage, b + load, c + commit, d + close)

    def take_flush_steps(self) -> tuple[float, float, float, float]:
        """`(staging inside the hold, loads, COMMIT, close)` seconds since the
        last call, and reset -- the parts of `take_flush_holds`'s total, for
        the same period. What the four do not add up to is the time between
        the open and the first insert (the sidecar's parse, when there is
        one). Lock-free for the same reason as `take_flush_holds`."""
        out, self._steps = self._steps, (0.0, 0.0, 0.0, 0.0)
        return out

    def _stage(self, tables, *, yield_s: float | None = None) -> tuple[_Staged, ...]:
        """Each of the seven tables' rows as a staged CSV beside the archive,
        in `_FLUSH_TABLES` order; an entry that is already `_Staged` passes
        through. A failure part-way removes the files this call created."""
        out: list[_Staged] = []
        try:
            for table, rows in zip(_FLUSH_TABLES, tables, strict=True):
                if isinstance(rows, _Staged):
                    out.append(rows)
                    continue
                if table == "book_events":
                    rows = _book_order(rows)
                elif table == "stream_ticker":
                    rows = _ticker_order(rows)
                out.append(
                    _stage_frame(
                        table, rows, self.path.parent, to_row=_rower(table), yield_s=yield_s
                    )
                )
        except BaseException:
            _unlink_staged([st for st, g in zip(out, tables, strict=False) if st is not g])
            raise
        return tuple(out)

    def last_recv_ts(self, venue: str, channel: str) -> datetime | None:
        """Last persisted recv_ts for one venue/channel (the trades
        firehose lands in stream_trades; every book channel in
        book_events). The daemon uses it to bound a `seq_reset` gap when
        its in-process `last_recv` is gone (fresh process): the
        venue='*' daemon_start row starts at the max across BOTH tables,
        so the channel that died earlier keeps an uncovered tail without
        this (S-188 loss class 3). Returns naive UTC (as stored). The
        2026-10-20 channels read their own tables: `ticker` from
        stream_ticker, `lifecycle` from stream_lifecycle -- reading
        book_events for them would bound their seq_reset row by the BOOK
        channel's last frame, a different stream entirely."""
        table = {
            "trades": "stream_trades",
            "ticker": "stream_ticker",
            "lifecycle": "stream_lifecycle",
        }.get(channel, "book_events")
        # BOUNDED BY THE TABLE'S OWN TAIL (mistakes #211). The venue filter
        # makes `max` a scan -- the table-level statistics that answer an
        # unfiltered `max(recv_ts)` cannot -- and the unbounded form reads
        # all of `book_events`: 43.6 s on the 13.4B-row archive (measured
        # 2026-11-18 on a backup slot), run once per books shard at boot,
        # which is what locked every reader out for minutes after each
        # restart and held each shard back from connecting. The table is
        # written in recv order, so a `recv_ts >` bound prunes by zone map:
        # 0.69 s for the last hour, the same answer. A venue silent for
        # longer than the widest lookback still gets the full scan -- the
        # answer must not change, only its price.
        bounded = f"SELECT max(recv_ts) FROM {table} WHERE venue = ? AND recv_ts > ?"
        with duck_connect(str(self.path)) as conn:
            top = newest_recv_ts(conn, table)
            if top is None:
                return None
            for hours in LAST_RECV_LOOKBACKS_H:
                got = conn.execute(bounded, [venue, top - timedelta(hours=hours)]).fetchone()[0]
                if got is not None:
                    return got
            return conn.execute(
                f"SELECT max(recv_ts) FROM {table} WHERE venue = ?", [venue]
            ).fetchone()[0]

    def last_recv_ts_once(self, venue: str, channel: str) -> datetime | None:
        """`last_recv_ts`, read at most once per (venue, channel) for this
        store's life. For the daemon's boot, where every books shard asks
        the same question of the same table in the same second: eighteen
        answers are one attach. A failed read is not remembered."""
        key = (venue, channel)
        with self._last_recv_lock:
            if key not in self._last_recv_memo:
                self._last_recv_memo[key] = self.last_recv_ts(venue, channel)
            return self._last_recv_memo[key]

    def announced_opens(
        self, now: datetime | None = None, lookback_s: float = ANNOUNCED_LOOKBACK_S
    ) -> dict[str, datetime]:
        """`{market_id: open_ts}` (aware UTC) for every market the lifecycle
        channel announced (`created` with an `open_ts`) inside `lookback_s`
        that no later frame determined, settled or deactivated -- whether
        or not it has opened yet. The daemon seeds `BookCoverage.pending_open`
        from this at boot: that queue lived only in memory, and the 15-minute
        series are created in one daily batch 24-30h ahead, so a restart
        forgot every market of the next day and each reached the book set
        only through the reconcile walk, ~4m45s after opening (measured
        2026-10-29: 7 of 8 KXBTC15M markets, 18-28% of each one's prints
        with no book). Empty when the archive does not exist yet.

        The attach is the owner's read-WRITE configuration, like `flush`:
        DuckDB serves every same-process attach from one instance and
        refuses a second configuration while the first is open, and the
        flusher thread may be mid-write when the book set boots. The first
        production boot (2026-10-29 14:59:39Z) asked read-only and got
        `Can't open a connection to same database file with a different
        configuration` -- the backstop logged it and the fix was inert."""
        if not self.path.exists():
            return {}
        now = now or datetime.now(UTC)
        since = (now - timedelta(seconds=lookback_s)).replace(tzinfo=None)
        with duck_connect(str(self.path)) as conn:
            rows = conn.execute(
                "WITH c AS (SELECT market_id, max(open_ts) AS open_ts FROM stream_lifecycle"
                " WHERE msg_type = 'market_lifecycle_v2' AND event_type = 'created'"
                " AND open_ts IS NOT NULL AND recv_ts > ? GROUP BY market_id)"
                " SELECT c.market_id, c.open_ts FROM c WHERE NOT EXISTS ("
                "   SELECT 1 FROM stream_lifecycle x WHERE x.market_id = c.market_id"
                "   AND x.recv_ts > ? AND (x.event_type IN ('determined', 'settled')"
                "        OR x.is_deactivated IS TRUE))",
                [since, since],
            ).fetchall()
        return {m: ts.replace(tzinfo=UTC) for m, ts in rows}

    def mark_startup_gap(self, now: datetime | None = None) -> None:
        """Record daemon downtime: everything between the last archived
        event and this start is unknown coverage. No-op on an empty DB
        (nothing was being covered yet)."""
        now = now or datetime.now(UTC)
        with duck_connect(str(self.path)) as conn:
            tops = [
                newest_recv_ts(conn, t)
                for t in ("book_events", "stream_trades", "stream_ticker", "stream_lifecycle")
            ]
        last = max((t for t in tops if t is not None), default=None)
        if last is None:
            return
        self.append_gap("*", "*", last, now, "daemon_start")

    def counts(self) -> dict[str, int]:
        with duck_connect(str(self.path), read_only=True) as conn:
            return {t: row_count(conn, t) for t in TABLES}
