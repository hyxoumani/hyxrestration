"""Durable buffer for a cycle that was FETCHED but could not be WRITTEN.

WHAT THIS IS NOT. It is not a retry, and it does not make the collector
wait longer for the archive: the 240 s budget in `collect.LOCK_WAIT_S` is
a budget for the whole cycle, and a cycle still running when the next
5-min firing arrives is worse than a late write.

THE DISTINCTION IT RESTS ON. `acquire_writer_lock` has said since
2026-08-02 that "a dropped cycle is an unrecoverable hole in the 5-min
tape; the collector cannot backfill a snapshot it never took" — and that
is TRUE of the cycle the old `flock -n` wrapper dropped before python
started. It is FALSE of the cycle `main` drops today: the fetch runs
first (EXP-957), so by the time the lock is refused the rows exist, are
complete, and carry the timestamp they were taken at. Measured on the
2026-09-10 07:08-07:36Z contention (7 skipped cycles, all with the daily
sweep as the recorded holder): each discarded cycle held 426 Kalshi
snapshots, 5,649 market infos and 35 NWS forecasts already in memory —
~1.8 MB per cycle (EXP-957's figure) thrown away for a lock that cleared
in minutes. Those 7 holes were recoverable and were not recovered.

NO-LOOKAHEAD IS PRESERVED BY CONSTRUCTION, NOT BY CARE. Every row a
cycle carries is stamped at FETCH time — `Snapshot.ts` is `cyc.ts`,
`Forecast.fetched_at` comes from the NWS pull — so writing it an hour
later inserts the same row it would have inserted on time. Nothing in
the archive records when a row reached the file, and nothing may: the
replayer keys on those stamps. A spooled cycle is a LATE WRITE, never a
late observation.

STRICT DECODE, AND WHY IT MATTERS HERE MORE THAN USUAL. `scripts/
promote.sh` can install new code while a spool file written by the old
code is still on disk, so the reader and the writer of these files are
routinely different versions. A tolerant decode would then drop a field
the new model gained and write a row that is quietly missing data — the
one failure mode this module exists to prevent. So a payload whose keys
do not EXACTLY match the live dataclass is quarantined as `.bad` and
reported, never partially applied.

BOUNDED, BECAUSE THE FAILURE IT COVERS IS THE UNBOUNDED ONE. Contention
lasting hours is an incident, not an overlap; the spool is capped and
drops the OLDEST beyond the cap, because the newest cycles are the ones
whose neighbours are still missing. Every drop is recorded — a silently
bounded queue is mistake #46 with a cap on it.

THE CAP IS A DISK BUDGET, AND UNTIL 2026-12-01 IT WAS SPENT 22x OVER. The
first cap was 24 files of plain JSON, "2 h (~43 MB)". On 2026-12-01 the
archive disk sat under the 1 GiB write floor from 15:29Z, every cycle was
spooled, and from 18:05Z the cap dropped one complete fetched cycle every
five minutes (26 by 20:10Z) out of a 54 MB directory. Measured on one of
those files: 2,328,988 B of JSON is 105,531 B through gzip level 6 in
0.01 s (xz 69,432 B in 0.15 s; gzip is stdlib and the margin is not worth
a dependency in the collector's unit). So payloads are written gzipped,
the cap is `MAX_FILES` = 24 h of cycles AND `MAX_BYTES` (whichever binds
first), and the same disk that held 2 h holds a day. Plain `.json` files a
previous version left are still drained, and are gzipped in place on the
next spool so they stop crowding the byte budget.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import os
import time
from dataclasses import fields as dataclass_fields
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, get_args, get_type_hints

from hyxlab.models import Forecast, MarketInfo, Snapshot, SourceResult

__all__ = [
    "DRAIN_BUDGET_S",
    "MAX_BYTES",
    "MAX_FILES",
    "ROW_MODELS",
    "SPOOL_DIR",
    "SPOOL_LOG",
    "SpoolFormatError",
    "decode_cycle",
    "drain",
    "encode_cycle",
    "note",
    "read_payload",
    "spool_cycle",
    "spooled",
]

SPOOL_DIR = "data/collect_spool"
#: One event per spool/drain/drop/quarantine — never per row. Read by
#: `collector.qa.qa_collect_spool`; per #46 the count has a consumer
#: before it has a producer.
SPOOL_LOG = "data/collect_spool.jsonl"

#: 24 h of 5-min cycles (~30 MB gzipped at the measured 105 kB a cycle).
#: See the module docstring: the cap bounds the incident, it does not
#: bound the overlap.
MAX_FILES = 288

#: The disk the spool may hold, whatever the payloads weigh: the budget the
#: 24-file plain-JSON cap actually spent on 2026-12-01 (54 MB). It binds
#: before `MAX_FILES` only if a cycle grows past ~190 kB gzipped, or while
#: plain files from the previous format are still waiting.
MAX_BYTES = 52 * 1024 * 1024

_PLAIN = ".json"
_GZ = ".json.gz"

#: Wall-clock the DRAIN may add to a cycle. The cycle it rides on already
#: costs ~20 s (fetch 14 s + write 3 s measured 2026-09-10) against a
#: 300 s period, and a drain that overran would recreate the stacking the
#: lock budget exists to prevent. One file is always attempted regardless,
#: or a full spool with a slow archive would never make progress.
DRAIN_BUDGET_S = 60.0

#: The list-valued fields of `collect.Cycle` and the model each holds.
#: `tests/test_collect_spool.py` asserts this covers `Cycle` exactly, so a
#: new field on the dataclass reddens here instead of being silently
#: dropped by the encoder.
ROW_MODELS: dict[str, type] = {
    "infos": MarketInfo,
    "kalshi_snaps": Snapshot,
    "poly_snaps": Snapshot,
    "forecasts": Forecast,
    "sources": SourceResult,
}

FORMAT_VERSION = 1


class SpoolFormatError(ValueError):
    """A spool payload does not match the live models. Never applied."""


def _encode_value(v: Any) -> Any:
    # datetime BEFORE date: datetime is a subclass, and the reverse order
    # would truncate every timestamp in the archive to a day.
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


def _decoder(hint: Any):
    """The parser for one field, chosen from the ANNOTATION's real types.

    Not from `str(hint)`: `date | None` renders as
    `typing.Optional[datetime.date]`, so a substring test for "datetime"
    matches the MODULE name and every `date` field comes back a
    `datetime` at midnight. Caught by
    `test_a_date_field_does_not_come_back_as_a_datetime` -- the arm exists
    because both orderings type-check and only one round-trips.
    """
    args = get_args(hint) or (hint,)
    # datetime BEFORE date, for the subclass reason in `_encode_value`.
    if any(a is datetime for a in args):
        return datetime.fromisoformat
    if any(a is date for a in args):
        return date.fromisoformat
    return None


def _row_codec(cls: type) -> tuple[tuple[str, ...], dict[str, Any]]:
    hints = get_type_hints(cls)
    names = tuple(f.name for f in dataclass_fields(cls))
    decoders = {n: _decoder(hints[n]) for n in names}
    return names, decoders


def encode_cycle(ts: datetime, errors: int, **rows: list) -> dict:
    """Serialize one cycle. `rows` keys must be exactly `ROW_MODELS`."""
    if set(rows) != set(ROW_MODELS):
        raise SpoolFormatError(f"cycle fields {sorted(rows)} != {sorted(ROW_MODELS)}")
    payload: dict[str, Any] = {"v": FORMAT_VERSION, "ts": ts.isoformat(), "errors": errors}
    for name, cls in ROW_MODELS.items():
        names, _ = _row_codec(cls)
        payload[name] = [{n: _encode_value(getattr(row, n)) for n in names} for row in rows[name]]
    return payload


def decode_cycle(payload: dict) -> dict:
    """Payload -> kwargs for `collect.Cycle`. Raises `SpoolFormatError`.

    Strict on purpose (see module docstring): an unknown or missing model
    field means the file was written by a different version of the code,
    and half a row is worse than no row.
    """
    if not isinstance(payload, dict) or payload.get("v") != FORMAT_VERSION:
        raise SpoolFormatError(f"unsupported spool version {payload.get('v')!r}")
    expected = {"v", "ts", "errors", *ROW_MODELS}
    if set(payload) != expected:
        raise SpoolFormatError(f"cycle keys {sorted(payload)} != {sorted(expected)}")
    try:
        out: dict[str, Any] = {
            "ts": datetime.fromisoformat(payload["ts"]),
            "errors": int(payload["errors"]),
        }
    except (TypeError, ValueError) as e:
        raise SpoolFormatError(f"bad cycle header: {e}") from e
    for name, cls in ROW_MODELS.items():
        names, decoders = _row_codec(cls)
        rows = []
        for raw in payload[name]:
            if not isinstance(raw, dict) or set(raw) != set(names):
                raise SpoolFormatError(
                    f"{name}: row keys {sorted(raw) if isinstance(raw, dict) else raw!r}"
                    f" != {sorted(names)}"
                )
            try:
                rows.append(
                    cls(
                        **{
                            n: (
                                decoders[n](raw[n])
                                if decoders[n] and raw[n] is not None
                                else raw[n]
                            )
                            for n in names
                        }
                    )
                )
            except (TypeError, ValueError) as e:
                raise SpoolFormatError(f"{name}: {type(e).__name__}: {e}") from e
        out[name] = rows
    return out


def note(event: str, path: str | None = None, **extra: Any) -> None:
    """Append one spool event to the sidecar journal.

    Beside the archive rather than in it, for `record_skip`'s reason: the
    archive is precisely what could not be opened.

    Never raises (mistakes #207). It runs AFTER the thing it records: a
    refused append inside `spool_cycle` would report a cycle that IS on disk
    as "spool failed, cycle LOST", and inside `drain` it would abort the run
    between a drained file and the live cycle's own write.
    """
    p = Path(path or SPOOL_LOG)
    rec = {"at": datetime.now(UTC).isoformat(), "event": event, **extra}
    try:
        p.parent.mkdir(exist_ok=True)
        with open(p, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        print(f"[spool] WARNING journal unwritable ({event}): {type(e).__name__}: {e}", flush=True)


def spooled(spool_dir: str | None = None) -> list[Path]:
    """Spooled cycles, OLDEST FIRST. Filenames sort chronologically."""
    d = Path(spool_dir or SPOOL_DIR)
    if not d.is_dir():
        return []
    plain = {p.name for p in d.glob("cycle-*" + _PLAIN)}
    # A compaction killed between its rename and its unlink leaves BOTH
    # forms of one cycle; the plain one is listed, so the cycle is drained
    # once and the next compaction finishes the job.
    gz = [p for p in d.glob("cycle-*" + _GZ) if p.name[: -len(".gz")] not in plain]
    return sorted([*(d / n for n in plain), *gz], key=lambda p: p.name)


def read_payload(f: Path) -> Any:
    """One spooled payload as written, gzipped or plain. Raises as the codecs do."""
    if f.name.endswith(_GZ):
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(f.read_text())


def _write_gz(target: Path, text: str) -> None:
    """tmp-then-rename; a refused write leaves no torn `.partial` behind."""
    tmp = target.with_name(target.name + ".partial")
    try:
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:
            fh.write(text)
        os.replace(tmp, target)
    except OSError:
        # A refused write leaves a torn `.partial` holding blocks on the disk
        # that just ran out of them; nothing ever names it again.
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _compact(f: Path) -> None:
    """Gzip one plain payload in place. Never raises; the plain file drains.

    The mtime is carried over: `qa_collect_spool` ages the oldest pending
    cycle by it, and a compaction is not a new observation.
    """
    try:
        st = f.stat()
        target = f.with_name(f.name + ".gz")
        _write_gz(target, f.read_text())
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        f.unlink()
    except OSError as e:
        print(f"[spool] WARNING {f.name} left uncompressed: {type(e).__name__}: {e}", flush=True)


def _size(f: Path) -> int:
    try:
        return f.stat().st_size
    except OSError:
        return 0


def spool_cycle(
    ts: datetime,
    errors: int,
    spool_dir: str | None = None,
    log_path: str | None = None,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_BYTES,
    **rows: list,
) -> Path:
    """Write one unwritable cycle to disk and prune the spool to its caps.

    The write is tmp-then-`os.replace` so a crash mid-serialize cannot
    leave a truncated payload that the next drain would quarantine — the
    partial file simply never acquires a `cycle-*` payload name.
    """
    d = Path(spool_dir or SPOOL_DIR)
    d.mkdir(parents=True, exist_ok=True)
    payload = encode_cycle(ts, errors, **rows)
    name = f"cycle-{ts.astimezone(UTC):%Y%m%dT%H%M%S%f}Z{_GZ}"
    target = d / name
    _write_gz(target, json.dumps(payload))
    n_rows = sum(len(v) for v in rows.values())
    note("spooled", path=log_path, file=name, rows=n_rows)

    # Plain payloads from the previous format: each one gzipped FREES disk,
    # so this runs before the caps are read and is safe on a full one.
    for legacy in spooled(str(d)):
        if legacy.name.endswith(_PLAIN):
            _compact(legacy)

    existing = spooled(str(d))
    sizes = [_size(f) for f in existing]
    over = max(0, len(existing) - max_files)
    held = sum(sizes[over:])
    # The cycle just written is never the one dropped: `len - 1` bounds it.
    while over < len(existing) - 1 and held > max_bytes:
        held -= sizes[over]
        over += 1
    for stale in existing[:over]:
        stale.unlink(missing_ok=True)
        # The OLDEST goes: its neighbours in the tape are the ones most
        # likely already written, and the newest cycle is the one whose
        # gap is still open.
        note("dropped", path=log_path, file=stale.name, reason="spool full")
    return target


def drain(
    write: Any,
    spool_dir: str | None = None,
    log_path: str | None = None,
    budget_s: float = DRAIN_BUDGET_S,
) -> dict:
    """Replay spooled cycles oldest-first through `write(kwargs) -> bool`.

    A file is unlinked only after `write` reports success, so an archive
    that fails mid-drain leaves the cycle for the next firing rather than
    losing it — the whole point of the file existing. A file that cannot
    be DECODED is quarantined as `.bad` and skipped: it is not transient,
    and retrying it every 5 minutes forever would bury the live cycle.
    """
    counts = {"drained": 0, "rows": 0, "failed": 0, "quarantined": 0, "remaining": 0}
    files = spooled(spool_dir)
    t0 = time.monotonic()
    for i, f in enumerate(files):
        if i and time.monotonic() - t0 >= budget_s:
            break
        try:
            kwargs = decode_cycle(read_payload(f))
        except (SpoolFormatError, ValueError, EOFError, OSError) as e:
            # ValueError covers JSONDecodeError and a non-UTF-8 payload;
            # EOFError is a gzip stream cut short.
            bad = f.with_name(f.name + ".bad")
            os.replace(f, bad)
            counts["quarantined"] += 1
            note("quarantined", path=log_path, file=f.name, error=f"{type(e).__name__}: {e}")
            print(f"[spool] {f.name} QUARANTINED: {type(e).__name__}: {e}")
            continue
        if not write(kwargs):
            counts["failed"] += 1
            break
        n_rows = sum(len(v) for k, v in kwargs.items() if k in ROW_MODELS)
        f.unlink(missing_ok=True)
        counts["drained"] += 1
        counts["rows"] += n_rows
        note(
            "drained", path=log_path, file=f.name, rows=n_rows, spooled_at=kwargs["ts"].isoformat()
        )
    counts["remaining"] = len(spooled(spool_dir))
    return counts
