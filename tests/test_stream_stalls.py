"""How long does streamd hold the tape in RAM, and did it ever spill?

Until 2026-09-11 nothing could answer that. A failed flush printed one
journal line and nothing else: no end time (the SUCCESS that ends an
episode was never logged), no aggregate, and gone at the host's journal
retention. The backlog was the daemon's one measured-by-nobody quantity,
and it was on the status page as "a measurement to design" for four
passes running.

THE BASELINE THAT MOTIVATES THE SHAPE, read off 7 days of journal
(2026-09-04..11, 101 episodes, durations interpolated between the first
and last failure line because the journal cannot do better):

    76 episodes   a single 15 s flush
    median        15 s
    tail          1756 s, 1801 s, 1876 s
    SPILL         TWO of those three reached `StreamStore.SPILL_CAP` and
                  moved 34,691 and 286 rows to the JSONL sidecar

So the harmful end is twice a week, not hypothetical -- and the cause is
a long-lived READ-ONLY reader (`simulator.shadow` is named as the lock
holder in both), because a duckdb read-only handle takes a shared lock
the writer cannot get past.

Three groups: the producer (`streamd.FlushStalls`, the only scope that
sees both ends of an episode), the same producer driven through the real
`Daemon.flusher`, and the QA reader -- including its inert-producer arm,
since a ledger nobody witnesses is the failure mode this repo keeps
rediscovering (#43, #46, and #53 one layer up).
"""

from __future__ import annotations

import builtins
import inspect
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from collector import qa, streamd
from hyxlab import streamstore

T0 = datetime(2026, 9, 10, 20, 20, 22, tzinfo=UTC)


def _err(
    msg: str = "IO Error: Could not set lock on file\nsee also https://duckdb.org",
) -> Exception:
    return OSError(msg)


def _records(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


# --------------------------------------------------------------------------
# the producer
# --------------------------------------------------------------------------


def test_one_failed_flush_writes_exactly_one_closed_episode(tmp_path):
    """The 75% case: a blip. One record, exact duration, no heartbeat."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(3458, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))

    (rec,) = _records(log)
    assert rec["state"] == "closed"
    assert rec["duration_s"] == 15.0
    assert rec["fails"] == 1
    assert rec["peak_pending"] == 3458
    assert rec["spilled"] == 0


def test_a_short_stall_writes_no_interim_record(tmp_path):
    """The quiet case stays quiet: nothing is written until it ends."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(int(streamd.STALL_HEARTBEAT_S // streamd.FLUSH_SECS)):
        s.failed(100 * i, 0, _err(), T0 + timedelta(seconds=15 * i))
    assert not log.exists()


def test_a_long_stall_heartbeats_then_closes(tmp_path):
    """A 30-minute episode is on disk BEFORE it ends, because a daemon that
    dies mid-stall must not take the measurement with it."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    t = T0
    for i in range(120):  # 1800 s at 15 s per flush
        t = T0 + timedelta(seconds=15 * i)
        s.failed(3000 * i, 0, _err(), t)
    opens = _records(log)
    assert opens and all(r["state"] == "open" for r in opens)
    # One per heartbeat interval, not one per failed flush.
    assert len(opens) == 5, opens
    assert opens[0]["duration_s"] == pytest.approx(streamd.STALL_HEARTBEAT_S, abs=15)

    s.ok(t + timedelta(seconds=15))
    closed = _records(log)[-1]
    assert closed["state"] == "closed"
    assert closed["duration_s"] == 1800.0
    assert closed["started"] == opens[0]["started"]  # one episode, six records


def test_an_unclosed_episode_is_a_lower_bound_not_a_live_claim(tmp_path):
    """A daemon killed mid-stall leaves `open` records and no `closed` one.
    The reader must still be able to say how long it had run -- and must not
    read `open` as "running now", which would report a stall that ended
    weeks ago as live."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(60):
        s.failed(1000, 0, _err(), T0 + timedelta(seconds=15 * i))
    # Reader is given a `now` a week later; the episode is still reported,
    # with the duration it had reached, and nothing about it is "ongoing".
    eps, _ = qa.read_stall_episodes(str(log), 24.0, T0 + timedelta(seconds=900))
    (ep,) = eps
    assert ep["state"] == "open"
    assert ep["duration_s"] >= streamd.STALL_HEARTBEAT_S


def test_the_spill_is_carried_and_reset_with_the_episode(tmp_path):
    """`spilled` is the verdict input, so it must belong to ONE episode: a
    spill in Monday's stall must not condemn Tuesday's."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(400_003, 286, _err(), T0)
    s.failed(400_003, 12, _err(), T0 + timedelta(seconds=15))  # a LOWER report
    s.ok(T0 + timedelta(seconds=30))
    s.failed(500, 0, _err(), T0 + timedelta(hours=1))
    s.ok(T0 + timedelta(hours=1, seconds=15))

    first, second = _records(log)
    assert first["spilled"] == 286  # the peak, not the last sample
    assert second["spilled"] == 0
    assert second["peak_pending"] == 500


def test_a_success_with_no_open_episode_writes_nothing(tmp_path):
    """The steady state is a successful flush every 15 s, forever."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(10):
        s.ok(T0 + timedelta(seconds=15 * i))
    assert not log.exists()


def test_the_path_is_resolved_at_write_time(monkeypatch, tmp_path):
    """The default-arg trap `acquire_writer_lock` documents: a constant bound
    at construction ignores the patched value, and here that means writing
    into PRODUCTION's `data/` from the suite."""
    s = streamd.FlushStalls()
    monkeypatch.setattr(streamd, "STALL_LOG", str(tmp_path / "late" / "stalls.jsonl"))
    s.failed(1, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))
    assert _records(tmp_path / "late" / "stalls.jsonl")


def test_an_unwritable_ledger_never_takes_down_the_daemon(tmp_path, capsys):
    """The daemon's one job is not losing what it saw. Observability failing
    must not cost it that."""
    blocked = tmp_path / "file"
    blocked.write_text("")
    s = streamd.FlushStalls(str(blocked / "stalls.jsonl"))  # parent is a file
    s.failed(1, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))  # must not raise
    assert "unwritable" in capsys.readouterr().out


# --------------------------------------------------------------------------
# the producer, through the real flusher
# --------------------------------------------------------------------------


class _Store:
    """Minimal StreamStore stand-in: `flush` raises while `wedged` is set."""

    PENDING_ALARM = streamd.StreamStore.PENDING_ALARM
    SPILL_CAP = streamd.StreamStore.SPILL_CAP
    FLUSH_ROWS_PER_S = streamd.StreamStore.FLUSH_ROWS_PER_S

    # The real guard: the drain takes the store's writer lock before it
    # decides anything (tests/test_flush_concurrency.py).
    exclusive = streamd.StreamStore.exclusive
    # The real hand-over of the flush-hold counters, read by both stats
    # publishers (mistakes #211).
    take_flush_holds = streamd.StreamStore.take_flush_holds
    take_flush_steps = streamd.StreamStore.take_flush_steps

    def __init__(self) -> None:
        self._flush_lock = threading.RLock()
        self._holds = (0, 0.0, 0.0)
        self._steps = (0.0, 0.0, 0.0, 0.0)
        self.wedged = True
        self.sidecar_rows = 0
        self.pending = 1234
        self.spilled = 0
        self.spill_corrupt = 0
        self.flushes = 0
        self.spill_alls = 0
        self.sidecar_broken = False
        #: Nothing buffered -- the real `flush_outcome` then returns WITHOUT
        #: opening the file, so the tick is evidence about nothing.
        self.empty = False

    def flush_outcome(self):
        if self.empty:
            return streamstore.FlushOutcome(rows=0, touched=False)
        if self.wedged:
            raise OSError("IO Error: Could not set lock on file")
        self.flushes += 1
        return streamstore.FlushOutcome(rows=7, touched=True)

    def flush(self) -> int:
        return self.flush_outcome().rows

    def spill_all(self) -> int:
        if self.sidecar_broken:
            raise OSError("No space left on device")
        self.spill_alls += 1
        moved, self.pending = self.pending, 0
        self.spilled += moved
        return moved

    def drain_rows_estimate(self) -> int:
        return self.pending + self.sidecar_rows

    def adopt_snapshots(self) -> int:
        return 0

    def sweep_staged(self) -> tuple[int, int]:
        return 0, 0

    def mark_startup_gap(self) -> None:
        pass


def test_the_flusher_records_the_episode_it_lives_through(monkeypatch, tmp_path):
    """Wired end to end: the ledger call has to be on BOTH paths of the real
    try/except, because the failure and the recovery are what bound an
    episode and they are in different branches."""
    import asyncio

    store = _Store()
    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = store
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))

    rounds = {"n": 0}

    async def fake_sleep(_secs):
        rounds["n"] += 1
        if rounds["n"] == 3:
            store.wedged = False  # the reader lets go
        if rounds["n"] > 4:
            raise asyncio.CancelledError
        return None

    monkeypatch.setattr(streamd.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(d.flusher())

    assert store.flushes >= 1  # the recovery really happened
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "closed"
    assert rec["fails"] == 2
    assert rec["peak_pending"] == 1234
    assert "OSError" in rec["error"]


def _daemon(tmp_path, store):
    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = store
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))
    return d


def test_the_shutdown_drain_closes_an_open_episode(tmp_path):
    """`run()`'s final drain ends a stall outside the flusher. Without it, a
    daemon restarted DURING an episode leaves it open forever and its true
    duration is never written down."""
    store = _Store()
    d = _daemon(tmp_path, store)
    d.stalls.failed(1234, 0, _err(), T0)
    store.wedged = False  # the reader let go before the restart landed

    d._final_drain()

    assert store.flushes == 1
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "closed"


def test_a_shutdown_whose_drain_fails_spills_the_buffer_instead_of_dropping_it(tmp_path):
    """The archive being unreachable is the LIKELY shutdown, not the odd one:
    a wedged archive is the usual reason a restart is happening. The overflow
    path keeps SPILL_CAP rows in memory because a next flush is coming; at
    shutdown there is no next flush, so every row left in the buffer is lost.
    Before 2026-09-12 the final drain simply raised and 1,234 rows (up to
    SPILL_CAP) died with the process."""
    store = _Store()  # wedged
    d = _daemon(tmp_path, store)

    d._final_drain()  # must not raise

    assert store.spill_alls == 1, "the buffer was dropped, not spilled"
    assert store.pending == 0
    assert store.spilled == 1234


def test_a_shutdown_whose_drain_fails_records_the_episode_it_interrupted(tmp_path):
    """`ok()` is unreachable exactly when the record matters most: the drain
    that would have ended the stall is the thing that failed. The episode is
    written `open` -- the stall outlived this process, so the duration is a
    lower bound, never a closed measurement."""
    store = _Store()
    d = _daemon(tmp_path, store)
    d.stalls.failed(1234, 0, _err(), T0)  # the flusher had already opened one

    d._final_drain()

    recs = _records(tmp_path / "stalls.jsonl")
    assert [r["state"] for r in recs] == ["open"], "one episode, one record"
    assert recs[0]["started"] == T0.isoformat()
    assert recs[0]["peak_pending"] == 1234
    assert recs[0]["spilled"] == 1234, "the shutdown spill belongs on the record"
    assert recs[0]["handoff"] == 1234, "and it has to be separable from a cap spill"


def test_an_interrupted_episode_is_written_even_below_the_heartbeat(tmp_path):
    """A 20s stall that ate a restart is precisely the one no heartbeat would
    ever have reached, so the shutdown record is forced rather than paced."""
    s = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))
    s.failed(10, 0, _err(), T0)
    s.interrupted(T0 + timedelta(seconds=20), handoff=10)
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "open" and rec["duration_s"] == 20.0


def test_a_long_stall_interrupted_by_a_restart_writes_one_record_not_two(tmp_path):
    """The heartbeat and the shutdown record would land at the same instant
    with the same duration, and the reader keeps the LONGEST per episode --
    so a tie would let it keep the one WITHOUT the handoff count. The
    shutdown path accounts without writing (`observe`) for exactly that."""
    store = _Store()
    d = _daemon(tmp_path, store)
    d.stalls.failed(1234, 0, _err(), T0)
    d.stalls._last_written = None
    d.stalls.started = datetime.now(UTC) - timedelta(hours=1)  # long past the heartbeat

    d._final_drain()

    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["handoff"] == 1234


def test_a_shutdown_with_no_stall_writes_no_episode(tmp_path):
    """Every restart must not manufacture an episode; only a failed drain does."""
    store = _Store()
    store.wedged = False
    d = _daemon(tmp_path, store)
    d._final_drain()
    assert not (tmp_path / "stalls.jsonl").exists()


def test_a_sidecar_that_also_refuses_is_logged_not_raised(tmp_path, capsys):
    """`_final_drain` runs inside `run()`'s finally: a raise there masks the
    exception that ended the daemon and skips the shutdown line."""
    store = _Store()
    store.sidecar_broken = True
    d = _daemon(tmp_path, store)

    d._final_drain()  # must not raise

    out = capsys.readouterr().out
    assert "CRITICAL final drain failed" in out and "1234 row(s) lost" in out


def test_sigterm_reaches_the_drain_instead_of_killing_the_process():
    """MEASURED 2026-09-12 on the live box: 14 days of `hyxlab-stream` journal
    hold 4 `starting (db=` lines and ZERO `shutdown; stats` lines. Python's
    default SIGTERM disposition is the OS one -- terminate, no `finally` -- so
    the drain that exists so the daemon never loses what it saw was reachable
    only from Ctrl-C and `--smoke`, and every `systemctl restart` dropped the
    buffer. The handler is what makes the two tests above run in production."""
    import asyncio
    import os
    import signal

    store = _Store()
    store.wedged = False
    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = store
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(None)
    d.loop_lag = streamd.LoopLagWatch()
    d.watchlist = {}
    d.key_id, d.pem = "", b""

    async def forever():
        await asyncio.Event().wait()

    async def drive():
        for name in ("kalshi_trades", "kalshi_books", "poly_books", "flusher"):
            setattr(d, name, forever)
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM))
        await asyncio.wait_for(d.run(), timeout=5)

    drained = []
    d._final_drain = lambda: drained.append(True)
    asyncio.run(drive())
    assert drained == [True], "SIGTERM bypassed the shutdown drain"


def test_the_witness_marker_matches_the_line_the_daemon_prints():
    """One definition: a reword of the daemon's log must not silently turn
    the QA witness into a permanent zero."""
    src = inspect.getsource(streamd.Daemon.flusher)
    assert qa.STREAM_FLUSH_FAIL_MARK in src


# --------------------------------------------------------------------------
# the QA reader
# --------------------------------------------------------------------------


def _run_check(**kw) -> tuple[set, list, str]:
    qa._failures.clear()
    qa._skipped.clear()
    printed: list[str] = []
    real = builtins.print
    builtins.print = lambda *a, **k: printed.append(" ".join(str(x) for x in a))
    try:
        qa.qa_stream_stalls(**kw)
    finally:
        builtins.print = real
    failed, skipped = set(qa._failures), list(qa._skipped)
    qa._failures.clear()
    qa._skipped.clear()
    return failed, skipped, "\n".join(printed)


NOW = T0 + timedelta(hours=2)


def _ledger(tmp_path, *episodes) -> str:
    p = tmp_path / "stalls.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in episodes))
    return str(p)


def _ep(
    started: datetime,
    duration: float,
    *,
    state="closed",
    spilled=0,
    peak=1000,
    handoff=None,
    holders=None,
    sample_gap=None,
) -> dict:
    rec = {
        "at": (started + timedelta(seconds=duration)).isoformat(),
        "state": state,
        "started": started.isoformat(),
        "duration_s": duration,
        "fails": max(1, int(duration // 15)),
        "peak_pending": peak,
        "spilled": spilled,
        "error": "OSError: IO Error",
        "holders": list(holders or []),
        "period_s": 15.0,
        "hold_lower_s": round(max(0.0, (max(1, int(duration // 15)) - 1) * 15.0), 1),
    }
    # Left out by default so the default fixture is a PRE-2026-09-29 record:
    # the reader has to keep saying "nominal" for the ~300 episodes already
    # in the live ledger that carry only the constant.
    if sample_gap is not None:
        rec["sample_gap_max_s"] = sample_gap
    if handoff is not None:
        rec.update(interrupted=True, handoff=handoff)
    return rec


def test_stalls_inside_the_buffer_pass_and_report_the_shape(tmp_path):
    """Duration alone is NOT a failure: the box has legitimate multi-hour
    readers and a stall inside the buffer loses nothing. It is reported so
    the distribution stays visible as it drifts."""
    path = _ledger(
        tmp_path,
        _ep(T0, 15.0),
        _ep(T0 + timedelta(minutes=30), 1756.0, peak=180_000),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=140, now=NOW)
    assert not failed and not skipped, out
    assert "2 episode(s)" in out
    assert "longest 1756s" in out
    assert "peak 180000 rows held" in out
    assert "1 over 600s" in out


def test_a_spill_fails_because_the_daemons_own_cap_was_reached(tmp_path):
    """The threshold is not invented here: past SPILL_CAP rows leave memory
    for a file whose torn-append path is a real archive-hole class."""
    path = _ledger(tmp_path, _ep(T0, 1801.0, spilled=34_691, peak=400_041))
    failed, _, out = _run_check(path=path, journal_fails=120, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}
    assert "34691 row(s) out of memory" in out


def test_an_empty_ledger_with_a_journalled_failure_is_an_inert_producer(tmp_path):
    """The arm that makes the green line mean something. Without it a ledger
    that stopped being written reads exactly like a quiet week."""
    path = _ledger(tmp_path)
    failed, _, out = _run_check(path=path, journal_fails=17, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}
    assert "PRODUCER INERT" in out


def test_a_quiet_window_is_unverified_not_a_pass(tmp_path):
    """Neither witness saw anything, so nothing was measured. EXP-943's
    lesson, applied to the second sidecar."""
    failed, skipped, out = _run_check(path=_ledger(tmp_path), journal_fails=0, now=NOW)
    assert not failed
    assert skipped == [qa._STREAM_STALL_SECTION]
    assert "UNVERIFIED" in out and "production is untested" in out


def test_an_unreadable_journal_is_unverified_not_a_pass(tmp_path):
    """None is not zero: an unreadable journal cannot testify that the
    producer is alive, so the empty ledger stays undecided."""
    failed, skipped, out = _run_check(path=_ledger(tmp_path), journal_fails=None, now=NOW)
    assert not failed
    assert skipped == [qa._STREAM_STALL_SECTION]
    assert "neither proven alive nor proven dead" in out


def test_the_two_counts_are_never_compared_by_size(tmp_path):
    """One 30-minute episode is 120 journal lines. Only the zero/non-zero
    split carries across the two namespaces -- comparing magnitudes is the
    #53 mistake with different nouns."""
    path = _ledger(tmp_path, _ep(T0, 1756.0))
    failed, _, out = _run_check(path=path, journal_fails=117, now=NOW)
    assert not failed, out


def test_heartbeats_and_their_close_are_one_episode(tmp_path):
    """Six records, one stall. Counting records would report a 30-minute
    outage as six outages and inflate every rate built on it."""
    started = T0
    path = _ledger(
        tmp_path,
        _ep(started, 300.0, state="open"),
        _ep(started, 600.0, state="open"),
        _ep(started, 1756.0),
    )
    failed, _, out = _run_check(path=path, journal_fails=117, now=NOW)
    assert not failed
    assert "1 episode(s)" in out
    assert "longest 1756s" in out


def test_the_episodes_length_does_not_depend_on_line_order(tmp_path):
    """`read_stall_episodes` takes the LONGEST record for an episode, not the
    last one. In a healthy file those coincide (records are appended as the
    stall grows), which is exactly why the distinction has to be pinned here:
    nothing in production would ever fail if the reader quietly became
    order-dependent, and then one truncated tail would shorten an outage on
    the report instead of losing it visibly."""
    path = _ledger(
        tmp_path,
        _ep(T0, 1756.0),
        _ep(T0, 300.0, state="open"),
    )
    (ep,), malformed = qa.read_stall_episodes(path, 24.0, NOW)
    assert not malformed
    assert ep["duration_s"] == 1756.0


def test_an_episode_outside_the_window_is_not_counted(tmp_path):
    path = _ledger(tmp_path, _ep(T0 - timedelta(days=3), 15.0))
    failed, skipped, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert skipped == [qa._STREAM_STALL_SECTION], out


def test_malformed_rows_are_reported_not_swallowed(tmp_path):
    p = tmp_path / "stalls.jsonl"
    p.write_text(json.dumps(_ep(T0, 15.0)) + "\n{not json\n" + '{"at": "x"}\n')
    failed, _, out = _run_check(path=str(p), journal_fails=3, now=NOW)
    assert not failed
    assert "2 malformed rows" in out


def test_the_witness_window_ends_early_so_a_live_stall_is_not_inert(monkeypatch):
    """An episode in progress HAS journalled its failures and cannot yet have
    written a closed record. Without the grace, the check's own timing would
    manufacture an INERT verdict on a healthy daemon."""
    seen = {}

    def fake_journal(unit, since, until):
        seen.update(unit=unit, since=since, until=until)
        return "flush FAILED x\nflush FAILED y\n"

    monkeypatch.setattr(qa, "_journal", fake_journal)
    now = NOW
    since = now - timedelta(hours=24)
    assert qa.journal_stream_flush_fails(since, now) == 2
    assert seen["unit"] == qa.STREAM_UNIT
    assert (now - seen["until"]).total_seconds() == qa.STREAM_STALL_GRACE_S
    assert qa.STREAM_STALL_GRACE_S > streamd.STALL_HEARTBEAT_S
    assert seen["since"] == since


def test_an_unreadable_journal_is_none_not_zero(monkeypatch):
    monkeypatch.setattr(qa, "_journal", lambda *a, **k: None)
    assert qa.journal_stream_flush_fails(NOW - timedelta(hours=24), NOW) is None


def test_a_daemon_restart_does_not_indict_the_producer_that_followed_it(tmp_path, monkeypatch):
    """THE DEPLOYMENT ARM. The journal remembers failures from before the
    daemon was restarted onto the code that writes this ledger. Counting them
    makes the first QA run after every promote read INERT on a healthy box --
    the alarm a liveness check exists to make believable, spent on nothing."""
    armed = NOW - timedelta(minutes=20)
    p = tmp_path / "stalls.jsonl"
    p.write_text(json.dumps({"at": armed.isoformat(), "state": "armed"}) + "\n")

    seen = {}

    def fake_journal(unit, since, until):
        seen["since"] = since
        return ""  # nothing failed since the daemon armed

    monkeypatch.setattr(qa, "_journal", fake_journal)
    failed, skipped, out = _run_check(path=str(p), now=NOW)
    assert not failed, out
    assert skipped == [qa._STREAM_STALL_SECTION]
    assert seen["since"] == armed  # the epoch, not 24h ago


def test_a_ledger_that_was_never_armed_is_an_inert_producer(tmp_path):
    """The other half: a promote that installed the check but left the old
    daemon running writes no epoch at all, and that IS the inert case."""
    path = _ledger(tmp_path)
    failed, _, out = _run_check(path=path, journal_fails=17, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}
    assert "never been armed" in out


def test_an_armed_record_is_an_epoch_not_an_episode(tmp_path):
    """It has no duration, so a reader that counted it would report a
    zero-second stall on every daemon start."""
    p = tmp_path / "stalls.jsonl"
    p.write_text(
        json.dumps({"at": (NOW - timedelta(hours=1)).isoformat(), "state": "armed"}) + "\n"
    )
    eps, malformed = qa.read_stall_episodes(str(p), 24.0, NOW)
    assert eps == [] and malformed == 0
    assert qa.stall_epoch(str(p)) == NOW - timedelta(hours=1)


def test_the_epoch_survives_a_daemon_older_than_the_window(tmp_path):
    """streamd has run 60h+ without a restart in production. A windowed
    lookup would lose its epoch and fall back to the full window -- which is
    right, but only by accident; this pins that the epoch itself is found."""
    old = NOW - timedelta(days=30)
    p = tmp_path / "stalls.jsonl"
    p.write_text(json.dumps({"at": old.isoformat(), "state": "armed"}) + "\n")
    assert qa.stall_epoch(str(p)) == old


def test_an_absent_ledger_is_not_a_crash(tmp_path):
    failed, skipped, out = _run_check(path=str(tmp_path / "nope.jsonl"), journal_fails=0, now=NOW)
    assert not failed and skipped == [qa._STREAM_STALL_SECTION], out


def test_a_shutdown_handoff_is_reported_but_never_failed_on(tmp_path):
    """The handoff is the safety net HOLDING: those rows would have died with
    the process before 2026-09-12. Failing here would raise the alarm exactly
    when the design worked, and the sidecar is drained on the next boot."""
    path = _ledger(tmp_path, _ep(T0, 19.0, state="open", spilled=7094, handoff=7094))
    failed, skipped, out = _run_check(path=path, journal_fails=3, now=NOW)
    assert not failed and not skipped, out
    assert "1 shutdown handoff(s) carrying 7094 row(s)" in out
    assert "rescued, not lost" in out


def _armed(at: datetime) -> dict:
    return {"at": at.isoformat(), "state": "armed"}


def test_a_handoff_the_next_boot_armed_past_is_still_reported(tmp_path):
    """THE PRODUCTION SHAPE, which the test above does not have: a handoff is
    written at SIGTERM and the restart's `armed` record lands seconds later,
    so every handoff ever written sits BEFORE the epoch. Until 2026-10-14
    the episode list was cut at the epoch and the "rescued, not lost" clause
    had never printed in production (mistakes #120)."""
    path = _ledger(
        tmp_path,
        _ep(T0, 19.0, state="open", spilled=7094, handoff=7094),
        _armed(T0 + timedelta(seconds=30)),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert not failed and not skipped, out
    assert "1 shutdown handoff(s) carrying 7094 row(s)" in out


def test_a_capped_episode_before_a_restart_still_fails(tmp_path):
    """What the archive lost is a fact about the archive, whichever daemon
    incarnation lost it: a restart must not launder a cap spill."""
    path = _ledger(
        tmp_path,
        _ep(T0, 3600.0, spilled=34_691),
        _armed(T0 + timedelta(hours=1, minutes=1)),
    )
    failed, _, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}, out
    assert "moved 34691 row(s)" in out


def test_the_epoch_still_bounds_the_liveness_arm(tmp_path):
    """Journalled failures since the epoch with no episode since the epoch
    is INERT, even when an older incarnation's episodes are in the window:
    the producer question is about the daemon running NOW."""
    path = _ledger(
        tmp_path,
        _ep(T0, 19.0),
        _armed(T0 + timedelta(minutes=5)),
    )
    failed, _, out = _run_check(path=path, journal_fails=4, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}, out
    assert "PRODUCER INERT" in out


def test_a_capped_episode_a_restart_interrupted_still_fails(tmp_path):
    """`handoff` is SUBTRACTED from `spilled`, not substituted for it: an
    episode that hit SPILL_CAP and was then interrupted by a restart is still
    a capped episode, and hiding it behind the handoff arm would be a way to
    launder the failure this check exists for."""
    path = _ledger(tmp_path, _ep(T0, 3600.0, state="open", spilled=34_691, handoff=291))
    failed, skipped, out = _run_check(path=path, journal_fails=240, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}, out
    assert "moved 34400 row(s)" in out


# --------------------------------------------------------------------------
# the buffer that died with the daemon (2026-12-02, mistakes #266)
#
# A killed daemon writes nothing: no `closed`, no handoff. What is on disk is
# its newest 300 s heartbeat and then the next boot's `armed`. The verdict was
# on `spilled` alone, so the 2026-12-01 full-disk outage -- 26 cgroup kills,
# 5.2M-7.7M rows held at each last heartbeat, `spilled` 0 throughout because
# under the disk floor the buffer is deliberately not spilled -- printed PASS.
# --------------------------------------------------------------------------


# The witness is 0 in the death fixtures on purpose: it counts failed flushes
# SINCE THE EPOCH, and the epoch is the boot that followed the kill.


def _heartbeats(started: datetime, *peaks: int) -> list[dict]:
    """The records a stall of `len(peaks) * 300` s leaves when nothing ends
    it: one plain `open` heartbeat per 300 s, the buffer growing under each."""
    return [_ep(started, 300.0 * (i + 1), state="open", peak=peak) for i, peak in enumerate(peaks)]


def test_an_episode_the_daemon_died_inside_fails_with_the_rows_it_held(tmp_path):
    path = _ledger(
        tmp_path,
        *_heartbeats(T0, 1_700_000, 4_000_000, 6_600_000),
        _armed(T0 + timedelta(minutes=18)),
    )
    failed, _, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}, out
    assert "1 episode(s) ended in the daemon's DEATH with no handoff" in out
    # The LAST heartbeat's count, once -- not the sum of the heartbeats.
    assert "at least 6600000 buffered row(s) died with it" in out


def test_every_death_in_the_window_is_counted_and_the_rows_summed(tmp_path):
    """The outage's shape: kill, boot, stall again, kill."""
    second = T0 + timedelta(minutes=20)
    path = _ledger(
        tmp_path,
        *_heartbeats(T0, 2_000_000, 5_000_000),
        _armed(T0 + timedelta(minutes=19)),
        *_heartbeats(second, 3_000_000, 7_000_000),
        _armed(second + timedelta(minutes=19)),
    )
    failed, _, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert failed, out
    assert "2 episode(s) ended in the daemon's DEATH" in out
    assert "at least 12000000 buffered row(s)" in out
    assert f"{T0.isoformat()[:16]}Z..{second.isoformat()[:16]}Z" in out


def test_an_open_episode_with_no_restart_after_it_is_not_a_death(tmp_path):
    """A plain heartbeat with no later start is a stall that may simply still
    be running: the daemon that wrote it has not been replaced."""
    path = _ledger(
        tmp_path,
        _armed(T0 - timedelta(hours=1)),
        *_heartbeats(T0, 100_000, 180_000),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=41, now=NOW)
    assert not failed and not skipped, out
    assert "1 never recorded an end (0 with the daemon dead inside it" in out
    assert "1 with no restart after it)" in out


def test_a_stall_that_closed_before_the_restart_is_not_a_death(tmp_path):
    """Heartbeats, then the flush landed, then a restart: the reader keeps the
    longest record per episode and that one is `closed`."""
    path = _ledger(
        tmp_path,
        *_heartbeats(T0, 100_000, 180_000),
        _ep(T0, 700.0, peak=200_000),
        _armed(T0 + timedelta(minutes=30)),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert not failed and not skipped, out
    assert "never recorded an end" not in out


def test_a_shutdown_that_wrote_its_handoff_is_not_a_death(tmp_path):
    """SIGTERM reaches `_final_drain`, which writes `interrupted` + the
    handoff count: the rows are in the sidecar and the next boot drains them."""
    path = _ledger(
        tmp_path,
        _ep(T0, 19.0, state="open", spilled=7094, handoff=7094, peak=7094),
        _armed(T0 + timedelta(seconds=30)),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert not failed and not skipped, out
    assert "(0 with the daemon dead inside it, 1 at a shutdown that wrote its handoff" in out


def test_a_death_and_a_cap_spill_in_one_window_are_both_named(tmp_path):
    path = _ledger(
        tmp_path,
        _ep(T0 - timedelta(hours=2), 1801.0, spilled=34_691, peak=400_041),
        *_heartbeats(T0, 2_000_000),
        _armed(T0 + timedelta(minutes=9)),
    )
    failed, _, out = _run_check(path=path, journal_fails=0, now=NOW)
    assert failed, out
    assert "ended in the daemon's DEATH" in out
    assert "moved 34691 row(s) out of memory" in out


def test_the_unclosed_counts_partition_the_unclosed_episodes(tmp_path):
    """One of each way an episode goes unclosed; the three counts must sum to
    the number printed in front of them."""
    path = _ledger(
        tmp_path,
        *_heartbeats(T0 - timedelta(hours=3), 2_000_000),
        _armed(T0 - timedelta(hours=2, minutes=50)),
        _ep(T0 - timedelta(hours=2), 19.0, state="open", spilled=50, handoff=50),
        _armed(T0 - timedelta(hours=1, minutes=59)),
        *_heartbeats(T0, 90_000),
    )
    _, _, out = _run_check(path=path, journal_fails=20, now=NOW)
    assert (
        "3 never recorded an end (1 with the daemon dead inside it, "
        "1 at a shutdown that wrote its handoff, 1 with no restart after it)"
    ) in out


def test_the_arm_times_are_every_start_oldest_first(tmp_path):
    a, b = T0 + timedelta(hours=1), T0 - timedelta(hours=30)
    path = _ledger(tmp_path, _armed(a), _ep(T0, 15.0), _armed(b))
    assert qa.stall_arm_times(path) == [b, a]
    assert qa.stall_epoch(path) == a


# --------------------------------------------------------------------------
# who held the lock (2026-09-25)
#
# The ledger measured a 3,057 s stall that spilled 387,856 rows and recorded
# `/usr/bin/python3.14` against it -- the string every holder on this box
# produces. The unit lives in `/proc/<pid>/cgroup` and evaporates with the
# process, so it is resolved at the failed flush or never; see
# tests/test_lock_holder_attribution.py for the resolver itself.
# --------------------------------------------------------------------------


def _held(monkeypatch, *names):
    """Make `lock_holder` answer `names` in order, then repeat the last."""
    seq = list(names)
    monkeypatch.setattr(streamd, "lock_holder", lambda exc: seq.pop(0) if len(seq) > 1 else seq[0])


def test_the_episode_names_the_unit_that_held_the_lock(monkeypatch, tmp_path):
    """The finding, in one record. `duration_s` and `spilled` were always
    there; the name of the process that caused them was not, and a pass had
    to reconstruct it from which timers had fired."""
    _held(monkeypatch, "hyxlab-divergence.service pid 3026564")
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(400_000, 387_856, _err(), T0)
    s.ok(T0 + timedelta(seconds=3057))

    (rec,) = _records(log)
    assert rec["holders"] == ["hyxlab-divergence.service pid 3026564"]


def test_a_holder_that_changes_mid_episode_is_kept_as_a_list(monkeypatch, tmp_path):
    """Measured, not hypothetical: the 09-20 20:19Z episode was held by PID
    2828640 at its 300 s heartbeat and by 2830076 at its 600 s one. A
    single-valued field would report whichever end of the stall the reader
    happened to open."""
    _held(monkeypatch, "a.service pid 1", "b.service pid 2")
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(10, 0, _err(), T0)
    s.failed(20, 0, _err(), T0 + timedelta(seconds=15))
    s.ok(T0 + timedelta(seconds=30))

    (rec,) = _records(log)
    assert rec["holders"] == ["a.service pid 1", "b.service pid 2"]


def test_one_holder_across_a_long_stall_is_recorded_once(monkeypatch, tmp_path):
    """A stall is ~200 failed flushes; the holder is one fact, not 200."""
    _held(monkeypatch, "hyxlab-shadow.service pid 7")
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(50):
        s.failed(10, 0, _err(), T0 + timedelta(seconds=15 * i))
    s.ok(T0 + timedelta(seconds=800))

    assert _records(log)[-1]["holders"] == ["hyxlab-shadow.service pid 7"]


def test_the_holder_list_is_bounded(monkeypatch, tmp_path):
    """One record per heartbeat for the length of the stall: the record's size
    must not grow with the stall's duration, which is precisely the quantity
    the pathological case maximises."""
    seq = iter(f"u{i}.service pid {i}" for i in range(500))
    monkeypatch.setattr(streamd, "lock_holder", lambda exc: next(seq))
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(200):
        s.failed(10, 0, _err(), T0 + timedelta(seconds=15 * i))
    s.ok(T0 + timedelta(seconds=3100))

    assert len(_records(log)[-1]["holders"]) == streamd.FlushStalls.HOLDERS_MAX


def test_an_unnamed_holder_writes_an_empty_list_not_a_missing_key(tmp_path):
    """`lock_holder` returns None for a disk error and for a lock left behind
    by a DEAD process -- both real, and both a reading. A key that vanished
    there would be indistinguishable from a record written before the field
    existed, which is the one thing a reader must be able to tell apart."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(10, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))

    assert _records(log)[0]["holders"] == []


def test_the_holders_reset_with_the_episode(monkeypatch, tmp_path):
    """Same reason `spilled` and `peak_pending` reset: carrying one episode's
    holder into the next indicts a unit that was not running."""
    _held(monkeypatch, "a.service pid 1", "b.service pid 2")
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(10, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))
    s.failed(10, 0, _err(), T0 + timedelta(seconds=60))
    s.ok(T0 + timedelta(seconds=75))

    first, second = _records(log)
    assert first["holders"] == ["a.service pid 1"]
    assert second["holders"] == ["b.service pid 2"]


def test_a_resolver_that_raises_never_takes_down_the_daemon(monkeypatch, tmp_path):
    """The holder lookup reads a filesystem that is racing the holder's exit.
    It sits in the flush-failure path of the daemon whose one job is not
    losing what it saw, so it may cost an episode its name and nothing more."""
    monkeypatch.setattr(streamd, "lock_holder", lambda exc: 1 / 0)
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(10, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=15))

    assert _records(log)[0]["holders"] == []


def test_the_spill_failure_names_the_holder(tmp_path):
    """The read side. The 2026-09-25 FAIL line said 387,856 rows and not who,
    and that gap is what cost a pass of archaeology.

    THE CAPPED EPISODE IS DELIBERATELY NOT THE LONGEST ONE. Written the
    obvious way -- one episode, both the longest and the spiller -- this test
    passed with the spill arm's holder text deleted, because the shape line
    embedded in the same message names the LONGEST episode's holder and the
    two were the same record. That is #85's shape: a test satisfied by a
    mechanism other than the one it names. Duration and spill are
    independent (a short burst at a high row rate reaches SPILL_CAP; a long
    stall at a quiet hour does not), so separating them is also the truthful
    case."""
    path = _ledger(
        tmp_path,
        _ep(T0, 3057.0, peak=180_000, holders=["hyxlab-shadow.service pid 9"]),
        _ep(
            T0 + timedelta(hours=1),
            600.0,
            spilled=387_856,
            peak=400_154,
            holders=["hyxlab-divergence.service pid 3"],
        ),
    )
    failed, _, out = _run_check(path=path, journal_fails=200, now=NOW)
    assert failed == {"streamd flush stalls stay inside the buffer"}
    assert "to the sidecar — held by hyxlab-divergence.service pid 3" in out


def test_the_passing_shape_names_the_longest_episodes_holder(tmp_path):
    """A stall inside the buffer is not a failure and IS the drift signal, so
    the green line has to carry the name too -- a holder that starts appearing
    on the longest episode is the thing a reader is watching for."""
    path = _ledger(
        tmp_path,
        _ep(T0, 15.0),
        _ep(
            T0 + timedelta(minutes=30),
            1756.0,
            peak=180_000,
            holders=["hyxlab-shadow.service pid 9"],
        ),
    )
    failed, skipped, out = _run_check(path=path, journal_fails=140, now=NOW)
    assert not failed and not skipped, out
    assert "held by hyxlab-shadow.service pid 9" in out


def test_an_episode_with_no_holder_says_nothing_rather_than_unknown(tmp_path):
    """Absence of evidence about the holder is not a finding about the holder.
    Every episode written before 2026-09-25 is in this state, and a line
    reading "held by unknown" would make each of them look like a defect."""
    path = _ledger(tmp_path, _ep(T0, 1756.0, peak=180_000))
    failed, skipped, out = _run_check(path=path, journal_fails=140, now=NOW)
    assert not failed and not skipped, out
    assert "held by" not in out


# -- the ledger's RESOLUTION (mistakes #92) --------------------------------
#
# `duration_s` is the span between the failed flush that opened an episode and
# the success that closed it. streamd learns the archive is unwritable only by
# ATTEMPTING a flush, every FLUSH_SECS, so that span is the hold rounded up to
# the next sampling point -- and at the short end the rounding IS the number.
# Measured 2026-09-27 over the live ledger: 254 of 275 closed episodes have
# `fails == 1` and span 18.56s +/- 1.63s, a constant; three holds that morning
# of ~0.1s, 7.141s and ~0.1s all logged ~19.3s. The wiki had recorded that this
# ledger "measures the hold exactly and always did". It does not, for 92% of it.


def test_a_single_failed_flush_proves_no_hold_at_all(tmp_path):
    """The 92% case, and the whole finding: one failed attempt bounds the hold
    ABOVE (one sampling period) and says NOTHING below. So the bound it
    publishes is 0.0 -- not its own 15s span, which is the instrument."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    s.failed(3458, 0, _err(), T0)
    s.ok(T0 + timedelta(seconds=19.3))

    (rec,) = _records(log)
    assert rec["fails"] == 1
    assert rec["duration_s"] == 19.3
    assert rec["hold_lower_s"] == 0.0
    assert rec["period_s"] == streamd.FLUSH_SECS


def test_the_hold_bound_grows_one_flush_period_per_extra_failed_flush(tmp_path):
    """`fails` attempts are spaced `period_s` apart and the archive was
    unwritable at the first and the last, so the hold spanned at least
    `(fails - 1) * period_s`. That is the only hold this ledger can prove."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(4):
        s.failed(1000 * (i + 1), 0, _err(), T0 + timedelta(seconds=15 * i))
    s.ok(T0 + timedelta(seconds=62.0))

    (rec,) = _records(log)
    assert rec["fails"] == 4
    assert rec["hold_lower_s"] == 45.0  # 3 whole periods, not the 62s span
    assert rec["duration_s"] == 62.0


def test_the_recorded_period_is_the_flushers_own_not_todays_constant(tmp_path):
    """A record's resolution is whatever the flusher ran at when the episode
    happened. Bound to the module constant at write time instead, every
    archived record would silently re-scale the day FLUSH_SECS is retuned --
    and the old spans would not move with it."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log), period_s=2.0)
    s.failed(10, 0, _err(), T0)
    s.failed(20, 0, _err(), T0 + timedelta(seconds=2))
    s.ok(T0 + timedelta(seconds=5))

    (rec,) = _records(log)
    assert rec["period_s"] == 2.0
    assert rec["hold_lower_s"] == 2.0


def test_an_interim_open_record_carries_the_bound_too(tmp_path):
    """The long-stall record is the one an operator reads while it is still
    running, so it is the one that most needs to say which part is measured."""
    log = tmp_path / "stalls.jsonl"
    s = streamd.FlushStalls(str(log))
    for i in range(40):
        s.failed(1000, 0, _err(), T0 + timedelta(seconds=15 * i))

    opens = [r for r in _records(log) if r["state"] == "open"]
    assert opens, _records(log)
    assert opens[-1]["hold_lower_s"] > 0
    assert opens[-1]["period_s"] == streamd.FLUSH_SECS


def test_the_check_refuses_to_call_a_one_flush_span_a_hold(tmp_path):
    """ "longest 19s" reads as "the archive was unwritable for 19 seconds", and
    for a single-fail episode that is the sampling period talking."""
    path = _ledger(tmp_path, _ep(T0, 19.0))
    failed, skipped, out = _run_check(path=path, journal_fails=3, now=NOW)
    assert not failed, out
    assert "19s span" in out
    assert "unresolved below the 15s nominal flush period" in out


def test_the_check_publishes_the_hold_a_long_episode_does_prove(tmp_path):
    """The tail is where the span and the hold nearly agree, and the check must
    still say which it is printing."""
    path = _ledger(tmp_path, _ep(T0, 3002.8, peak=400_057))
    failed, skipped, out = _run_check(path=path, journal_fails=182, now=NOW)
    assert not failed, out
    assert "hold >= 2985s" in out


def test_a_record_written_before_the_bound_says_so_instead_of_zero(tmp_path):
    """Absent is unknown, never 0.0 -- mistakes #91 one ledger over. Deriving
    the bound from `fails` for these would need the period they do not carry,
    so the check declines instead of guessing 15s."""
    legacy = _ep(T0, 3002.8, peak=400_057)
    del legacy["hold_lower_s"], legacy["period_s"]
    path = _ledger(tmp_path, legacy)
    failed, skipped, out = _run_check(path=path, journal_fails=182, now=NOW)
    assert not failed, out
    assert "hold unresolved (record predates the bound)" in out
    assert "hold >=" not in out


# ---------------------------------------------------------------------------
# EXP-1390 -- a flush that never opened the file is evidence about nothing.
#
# The 2026-09-29 02:29Z QA run held `hyxstream.duckdb` for 819.0s by its own
# clock (`charge_hold`, mistakes #102) and this ledger recorded a 592.5s
# span that began about five minutes late. #92 had written down that an
# episode's span is the hold ROUNDED UP, so the two arms disagreed in the
# direction that was supposed to be impossible, and several instruments rest
# on which one is right.
#
# The holder is right, and it was proven from outside the process, both arms
# (`test_a_read_only_attach_excludes_the_writer_from_the_open` below): a
# read-only attach refuses a writer 21ms after the OPEN with no query yet,
# and admits it 59ms after the CLOSE.
#
# So the victim under-reports, and here is the mechanism: `flush_outcome`
# returns without attaching when the buffer is empty, and the flusher used
# to call `stalls.ok()` on that return -- closing an open episode, and
# refusing to open one, while somebody else still held the lock.
# ---------------------------------------------------------------------------


def test_an_empty_flush_does_not_close_an_episode_the_lock_still_holds(monkeypatch, tmp_path):
    """The defect, at the flusher. A tick with nothing to write never opens
    the archive, so it cannot witness a recovery -- and an episode closed on
    it reports one that never happened, mid-hold."""
    import asyncio

    store = _Store()
    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = store
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))

    rounds = {"n": 0}

    async def fake_sleep(_secs):
        rounds["n"] += 1
        # fail, fail, then a tick with an empty buffer WHILE STILL WEDGED,
        # then fail again: one episode, four rounds, no recovery anywhere.
        store.empty = rounds["n"] == 3
        if rounds["n"] > 4:
            raise asyncio.CancelledError
        return None

    monkeypatch.setattr(streamd.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(d.flusher())

    assert store.flushes == 0  # nothing ever wrote; the lock never let go
    assert not (tmp_path / "stalls.jsonl").exists()  # and nothing closed
    assert d.stalls.started is not None  # the episode is still open
    assert d.stalls.fails == 3  # the empty tick is not a failure either


def test_a_flush_that_opened_the_file_still_closes_the_episode(monkeypatch, tmp_path):
    """The other arm, or the fix above is just "never close". A real flush
    -- one that attached -- ends the episode exactly as before."""
    import asyncio

    store = _Store()
    d = streamd.Daemon.__new__(streamd.Daemon)
    d.store = store
    d.stats = {}
    d._spill_corrupt_seen = 0
    d.stalls = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"))

    rounds = {"n": 0}

    async def fake_sleep(_secs):
        rounds["n"] += 1
        if rounds["n"] == 3:
            store.wedged = False
        if rounds["n"] > 4:
            raise asyncio.CancelledError
        return None

    monkeypatch.setattr(streamd.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(d.flusher())

    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "closed"
    assert store.flushes >= 1


def test_an_empty_buffer_returns_without_opening_the_archive(tmp_path):
    """The premise the flusher now relies on, at the store: `touched` is
    False exactly when the file was not attached, and `rows == 0` cannot
    stand in for it -- a drain of an empty sidecar opens the file and
    writes nothing."""
    store = streamstore.StreamStore(tmp_path / "s.duckdb")
    assert store.flush_outcome() == streamstore.FlushOutcome(rows=0, touched=False)

    store._spill_path.write_text("")  # an empty sidecar: 0 rows, but a real open
    out = store.flush_outcome()
    assert out.rows == 0 and out.touched is True
    assert not store._spill_path.exists()  # and it was drained


def test_the_hold_bound_is_the_measured_span_between_the_first_and_last_failure(tmp_path):
    """`hold_lower_s` used to be `(fails - 1) * period_s`, and the flusher
    does not run at `period_s`: it sleeps that and THEN attempts. Measured
    2026-09-29 over the 21 failures of the 02:34:45Z episode, the spacings
    ran 15.2s to 93.0s. The constant read 300.0s against a measured 483.1s.
    So the bound is now the span between two timestamps this ledger holds.
    """
    log = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"), period_s=15.0)
    t0 = datetime(2026, 9, 29, 2, 34, 45, tzinfo=UTC)
    # Three failures 15s, then 93s apart -- (fails - 1) * 15.0 would say 30.0.
    for offset in (0, 15, 108):
        log.failed(10, 0, _err(), t0 + timedelta(seconds=offset))
    log.ok(t0 + timedelta(seconds=120))

    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["hold_lower_s"] == 108.0  # measured, not 30.0
    assert rec["sample_gap_max_s"] == 93.0  # the resolution, measured
    assert rec["period_s"] == 15.0  # still published, still nominal
    assert rec["duration_s"] == 120.0  # the span is unchanged and still a span


def test_a_single_failure_proves_no_hold_at_all(tmp_path):
    """The 92% case. One failed attempt bounds nothing from below, and the
    measured bound must not invent a number where the derived one said 0.0.
    """
    log = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"), period_s=15.0)
    t0 = datetime(2026, 9, 29, 2, 34, 45, tzinfo=UTC)
    log.failed(10, 0, _err(), t0)
    log.ok(t0 + timedelta(seconds=18.6))

    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["hold_lower_s"] == 0.0
    assert rec["sample_gap_max_s"] == 0.0


def test_a_second_episode_does_not_inherit_the_first_ones_spacing(tmp_path):
    """Both new fields are per-episode state and `ok()` ends an episode, so
    they have to be re-armed with it -- a stale `last_fail_at` would make the
    next episode's bound span the gap BETWEEN episodes."""
    log = streamd.FlushStalls(str(tmp_path / "stalls.jsonl"), period_s=15.0)
    t0 = datetime(2026, 9, 29, 2, 0, 0, tzinfo=UTC)
    log.failed(10, 0, _err(), t0)
    log.failed(10, 0, _err(), t0 + timedelta(seconds=40))
    log.ok(t0 + timedelta(seconds=60))
    log.failed(10, 0, _err(), t0 + timedelta(hours=3))
    log.ok(t0 + timedelta(hours=3, seconds=18))

    first, second = _records(tmp_path / "stalls.jsonl")
    assert first["hold_lower_s"] == 40.0 and first["sample_gap_max_s"] == 40.0
    assert second["hold_lower_s"] == 0.0 and second["sample_gap_max_s"] == 0.0


def test_the_check_prefers_the_measured_sampling_gap_over_the_constant(tmp_path):
    """A record written after EXP-1390 carries what the spacing ACTUALLY was,
    and that -- not `FLUSH_SECS` -- is the resolution a reader may difference
    against. Measured 2026-09-29: 15.2s to 93.0s against a 15.0s constant."""
    path = _ledger(tmp_path, _ep(T0, 19.0, sample_gap=93.0))
    failed, skipped, out = _run_check(path=path, journal_fails=3, now=NOW)
    assert not failed, out
    assert "unresolved below the 93s measured sampling gap" in out
    assert "nominal" not in out


def test_a_shutdown_drain_that_never_opened_the_archive_does_not_close_an_episode(tmp_path):
    """mistakes #103, one level down (#97: the same shape is part of the fix,
    not a note for next pass).

    The flusher was taught that only a flush which OPENED the archive may end
    a stall; `_drain_locked` kept calling the count-only `flush()` and
    reported `ok` unconditionally. That is the same false recovery in the
    worse place: the drain runs while the daemon is dying, so its record is
    the LAST thing the ledger ever says about that episode, and a `closed`
    written there is the number a reader differences forever.
    """
    store = _Store()
    store.empty = True  # nothing buffered: the real flush returns untouched
    d = _daemon(tmp_path, store)
    d.stalls.failed(1234, 0, _err(), T0)

    d._final_drain()

    assert store.flushes == 0, "nothing was written, so nothing was proven"
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "open", "an untouched drain reported a recovery"


def test_an_untouched_drain_with_no_open_episode_writes_nothing(tmp_path):
    """The overwhelmingly common shutdown: an idle daemon, an empty buffer,
    no stall. `interrupted` must stay a no-op there -- manufacturing an
    episode per restart is the mirror failure of closing a real one."""
    store = _Store()
    store.empty = True
    d = _daemon(tmp_path, store)

    d._final_drain()

    assert not (tmp_path / "stalls.jsonl").exists()


def test_only_a_flush_with_something_to_write_can_open_an_episode(tmp_path):
    """The invariant that makes the branch above LATENT rather than live, at
    the real store rather than in prose.

    An episode opens only from a flush that RAISED, and `flush_outcome`
    raises only past its early return -- so there were rows or a sidecar, and
    both survive the failure (the `except` restores the batch). The drain's
    own flush therefore opens the file. Asserted rather than trusted:
    `drain_rows_estimate` reads an unstattable sidecar as zero, so the
    arithmetic guarding that line is one suppressed OSError wide.
    """
    store = streamstore.StreamStore(tmp_path / "s.duckdb")
    store.path = tmp_path / "nope" / "s.duckdb"  # unopenable: every flush raises

    store.append_gap("kalshi", "books", T0, T0, "probe")
    assert store.pending > 0
    with pytest.raises(Exception):
        store.flush_outcome()

    # What the ledger saw as a failure leaves work behind, so the next
    # attempt cannot take the early return.
    assert store.pending > 0 or store._spill_path.exists()
    store.path = tmp_path / "s.duckdb"
    assert store.flush_outcome().touched is True


# --------------------------------------------------------------------------
# EXP-1391: one early retry after a holder's refusal
# --------------------------------------------------------------------------

_REFUSAL = (
    'IO Error: Could not set lock on file "/x/hyxstream.duckdb": Conflicting lock'
    " is held in /usr/bin/python3.14 (PID 4242) by user devs."
)


class _RefusingStore(_Store):
    """`_Store`, but the failure is DuckDB's lock refusal, naming a holder."""

    def flush_outcome(self):
        if self.empty:
            return streamstore.FlushOutcome(rows=0, touched=False)
        if self.wedged:
            raise OSError(_REFUSAL)
        self.flushes += 1
        return streamstore.FlushOutcome(rows=7, touched=True)


def _drive(monkeypatch, d, store, *, release_on_round: int | None, rounds_max: int):
    """Run the flusher, recording what it slept; release the lock on the
    given round (counted at the sleep that FOLLOWS the failure)."""
    import asyncio

    slept: list[float] = []

    async def fake_sleep(secs):
        slept.append(secs)
        if release_on_round is not None and len(slept) == release_on_round:
            store.wedged = False
        if len(slept) > rounds_max:
            raise asyncio.CancelledError
        return None

    monkeypatch.setattr(streamd.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(d.flusher())
    return slept


def test_a_holders_refusal_is_retried_once_early_then_at_the_period(monkeypatch, tmp_path):
    """The whole cost of a collision with a 0.17s reader was the 15s the
    flusher waited behind it. After the FIRST refusal of an episode it comes
    back in LOCK_RETRY_SECS; a holder that outlasts that puts the loop back
    on FLUSH_SECS -- one extra attempt, never a second regime."""
    store = _RefusingStore()
    d = _daemon(tmp_path, store)
    # sleep#1 (period) -> fail#1 -> sleep#2 (QUICK) -> fail#2 -> sleep#3
    # (period) -> fail#3 -> sleep#4 (period, lock released) -> ok -> sleep#5
    slept = _drive(monkeypatch, d, store, release_on_round=4, rounds_max=5)
    assert slept[:5] == [
        streamd.FLUSH_SECS,
        streamd.LOCK_RETRY_SECS,
        streamd.FLUSH_SECS,
        streamd.FLUSH_SECS,
        streamd.FLUSH_SECS,
    ]
    assert streamd.LOCK_RETRY_SECS < streamd.FLUSH_SECS / 5
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["state"] == "closed" and rec["fails"] == 3
    assert rec["retry_s"] == streamd.LOCK_RETRY_SECS
    assert rec["period_s"] == streamd.FLUSH_SECS  # the nominal cadence, unchanged


def test_the_quick_retry_closes_the_common_episode_and_says_so(monkeypatch, tmp_path):
    """The 96% case: the holder is gone by the retry. One failure, one early
    success, and the record names the floor its ~2s span sits on."""
    store = _RefusingStore()
    d = _daemon(tmp_path, store)
    slept = _drive(monkeypatch, d, store, release_on_round=2, rounds_max=3)
    assert slept[:3] == [streamd.FLUSH_SECS, streamd.LOCK_RETRY_SECS, streamd.FLUSH_SECS]
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["fails"] == 1 and rec["retry_s"] == streamd.LOCK_RETRY_SECS
    assert d.stalls.retry_s is None  # cleared with the episode


def test_an_error_that_names_no_holder_keeps_the_period(monkeypatch, tmp_path):
    """A disk error, a corrupt sidecar: nothing says those clear in two
    seconds, and the retry is for a REFUSAL only. `_Store` raises the lock
    message with no holder in it, which is also what a dead-lock-file looks
    like."""
    store = _Store()
    d = _daemon(tmp_path, store)
    slept = _drive(monkeypatch, d, store, release_on_round=3, rounds_max=4)
    assert slept[:4] == [streamd.FLUSH_SECS] * 4
    (rec,) = _records(tmp_path / "stalls.jsonl")
    assert rec["retry_s"] is None


def test_the_reader_names_the_retry_floor_under_a_short_span(tmp_path):
    """A 2.3s single-fail span differenced against the 15s period would read
    as a hold the period cannot resolve; the floor under it is the retry."""
    ep = _ep(T0, 2.3)
    ep["retry_s"] = 2.0
    path = _ledger(tmp_path, ep)
    failed, skipped, out = _run_check(path=path, journal_fails=3, now=NOW)
    assert not failed, out
    assert "unresolved below the 2s lock retry" in out
    # and a record without the field reads exactly as before
    path = _ledger(tmp_path, _ep(T0, 19.0))
    _, _, out = _run_check(path=path, journal_fails=3, now=NOW)
    assert "unresolved below the 15s nominal flush period" in out


def test_lock_refused_is_the_textual_fact_only():
    from hyxlab.store import lock_refused

    assert lock_refused(OSError(_REFUSAL))  # PID 4242 need not be alive
    assert not lock_refused(OSError("IO Error: Could not set lock on file"))
    assert not lock_refused(OSError("No space left on device"))
