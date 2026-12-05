"""A busy archive skips one series; it does not kill the sweep (2026-09-10).

The 09-10 06:10Z run died at series ~600 of 3,656 with a bare
`duckdb.IOException` out of `writer_burst`: a reader held
data/hyxlab.duckdb past the 300s open budget, `open_retry` re-raised,
and the traceback went straight through `run_sweep` and `main`. Nothing
was corrupt and nothing was lost -- `sweep_series` advances the
watermark only in its final burst -- but 3,000 untouched series waited a
day for a contention that cleared in minutes, and the unit went red.

The loop already had a graceful story for the FAR less recoverable
failure (venue degradation: count, log, break at ABORT_CONSEC_ERRORS,
exit 75, resume tomorrow) and none at all for the local one.
`hyxlab-collect` meets the identical condition and treats it as a skip.
These tests hold the two writers to the same rule, and hold the shorter
fuse: each skip has already spent the full 300s budget waiting, so an
unbroken run of them is a held file, not contention.
"""

from contextlib import contextmanager

import duckdb
import pytest
import requests

from collector import sweep as sweep_mod


@pytest.fixture(autouse=True)
def _no_audit_step(monkeypatch):
    """`main` as a standing run ends with the late-settler audit; these
    tests are about the loop before it (tests/test_sweep_settled_step.py
    is the step's)."""
    monkeypatch.setattr(sweep_mod, "SETTLED_AUDIT_STEP", False)


class _FakeLock:
    """main() only ever close()s the instance lock."""

    def close(self):
        pass


class _StubStore:
    def __init__(self):
        self.logged = []

    def log_sweep(self, *args):
        self.logged.append(args)

    def counts(self):
        return {"markets": 0}

    def close(self):
        pass


def _wire(monkeypatch, sweep_series_fn, n=100):
    store = _StubStore()

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield store

    targets = [{"ticker": f"S{i:03d}", "category": "Test"} for i in range(n)]
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", lambda sess: [])
    monkeypatch.setattr(sweep_mod, "refresh_series", lambda store, sess, series=None: targets)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "sweep_series", sweep_series_fn)
    return store


def _busy():
    return duckdb.IOException(
        'IO Error: Could not set lock on file "data/hyxlab.duckdb":'
        " Conflicting lock is held in /usr/bin/python3.14 (PID 2608548)"
    )


def test_one_busy_series_is_skipped_and_the_rest_still_run(monkeypatch):
    # The regression itself: series 7 loses the open, and the remaining
    # 92 must still be swept rather than dying with it.
    attempted = []

    def busy_once(db, ticker, days, sess, max_markets):
        attempted.append(ticker)
        if ticker == "S007":
            raise _busy()
        return 1, 1, False

    _wire(monkeypatch, busy_once)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is False
    assert totals["lock_skips"] == 1
    assert len(attempted) == 100
    assert totals["markets"] == 99
    # A busy archive is not a venue error: the breaker must not see it.
    assert totals["errors"] == 0


def test_scattered_busy_opens_never_trip_the_short_fuse(monkeypatch):
    # Alternating busy/success is the densest still-organic contention
    # pattern: far more skips than the threshold, no unbroken run.
    calls = {"n": 0}

    def flaky(db, ticker, days, sess, max_markets):
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            raise _busy()
        return 1, 1, False

    _wire(monkeypatch, flaky)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is False
    assert totals["lock_skips"] == 50
    assert totals["lock_skips"] > sweep_mod.ABORT_CONSEC_LOCK_SKIPS
    assert calls["n"] == 100


def test_an_unbroken_busy_run_aborts_rather_than_waiting_out_the_list(monkeypatch):
    # A permanently held file is not contention. Each skip has already
    # burned the 300s budget, so walking all 3,656 series would spend ~12
    # days waiting; the fuse stops it and exit 75 makes systemd say so.
    attempted = []

    def always_busy(db, ticker, days, sess, max_markets):
        attempted.append(ticker)
        raise _busy()

    _wire(monkeypatch, always_busy)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is True
    assert totals["lock_skips"] == sweep_mod.ABORT_CONSEC_LOCK_SKIPS
    assert len(attempted) == sweep_mod.ABORT_CONSEC_LOCK_SKIPS


def test_the_busy_fuse_is_shorter_than_the_venue_one_in_wall_clock():
    # Not a style preference: a venue error returns in HTTP time, a busy
    # open only after the full budget. Equal counts are not equal waits,
    # so the busy fuse must be strictly shorter, and short enough that an
    # abort is minutes rather than hours.
    budget_s = sweep_mod.BURST_OPEN_RETRIES * sweep_mod.BURST_OPEN_DELAY_S
    assert sweep_mod.ABORT_CONSEC_LOCK_SKIPS < sweep_mod.ABORT_CONSEC_ERRORS
    assert sweep_mod.ABORT_CONSEC_LOCK_SKIPS * budget_s <= 30 * 60


def test_a_success_rearms_the_busy_fuse(monkeypatch):
    # One good series must reset the count, or a long run accumulates
    # scattered skips into a false abort.
    seq = iter([True] * (sweep_mod.ABORT_CONSEC_LOCK_SKIPS - 1) + [False] * 96)

    def scripted(db, ticker, days, sess, max_markets):
        if next(seq):
            raise _busy()
        return 1, 1, False

    _wire(monkeypatch, scripted)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is False


def test_a_busy_audit_write_does_not_kill_the_run_either(monkeypatch):
    # The venue-error branch opens its OWN burst to log the failure. That
    # open can lose the same race, and used to escape from inside the
    # handler -- a venue outage plus a reader was still a fatal sweep.
    class _BusyLogStore(_StubStore):
        def log_sweep(self, *args):
            raise _busy()

    store = _BusyLogStore()

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield store

    targets = [{"ticker": f"S{i:03d}", "category": "Test"} for i in range(100)]
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", lambda sess: [])
    monkeypatch.setattr(sweep_mod, "refresh_series", lambda store, sess, series=None: targets)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)

    calls = {"n": 0}

    def flaky(db, ticker, days, sess, max_markets):
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            raise requests.RequestException("503")
        return 1, 1, False

    monkeypatch.setattr(sweep_mod, "sweep_series", flaky)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert calls["n"] == 100
    assert totals["errors"] == 50


def test_a_busy_closing_census_does_not_retitle_a_finished_run(monkeypatch, capsys):
    # Every series is persisted by the time main takes its census burst.
    # Losing THAT open used to exit 1 on a run that did all of its work.
    monkeypatch.setattr(sweep_mod, "run_sweep", lambda *a, **k: {"series": 3, "aborted": False})

    @contextmanager
    def busy_burst(db, lock_file=None):
        raise _busy()
        yield  # pragma: no cover

    monkeypatch.setattr(sweep_mod, "writer_burst", busy_burst)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr("sys.argv", ["sweep"])

    sweep_mod.main()  # must not raise and must not SystemExit

    out = capsys.readouterr().out
    assert "db=busy" in out


def test_an_aborted_run_still_exits_temp_fail(monkeypatch):
    # The exit contract the new abort path rides on.
    monkeypatch.setattr(sweep_mod, "run_sweep", lambda *a, **k: {"series": 3, "aborted": True})

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield _StubStore()

    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr("sys.argv", ["sweep"])

    with pytest.raises(SystemExit) as e:
        sweep_mod.main()
    assert e.value.code == 75


def test_the_skips_land_in_sweep_log_so_an_instrument_can_see_them(monkeypatch):
    # The #46 rule: a partial sweep that reports green must leave a trace
    # something other than a human reading the journal can find. The skip
    # itself cannot write one -- the burst it needs is the burst that
    # failed -- so main replays them into the closing burst, where
    # `doctor`'s "sweep_log (48h)" by-status census picks them up.
    store = _StubStore()

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield store

    def busy_two(db, ticker, days, sess, max_markets):
        if ticker in ("S003", "S011"):
            raise _busy()
        return 1, 1, False

    targets = [{"ticker": f"S{i:03d}", "category": "Test"} for i in range(20)]
    monkeypatch.setattr(sweep_mod.kalshi, "get_series_list", lambda sess: [])
    monkeypatch.setattr(sweep_mod, "refresh_series", lambda store, sess, series=None: targets)
    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "sweep_series", busy_two)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr("sys.argv", ["sweep", "--categories", "Test"])

    sweep_mod.main()

    busy_rows = [r for r in store.logged if r[5] == "busy"]
    assert [r[0] for r in busy_rows] == ["S003", "S011"]
    assert all("Conflicting lock" in r[6] for r in busy_rows)


def test_the_ticker_list_never_reaches_the_journal_line(monkeypatch, capsys):
    # 3,000 skipped tickers inline would bury the totals line that the
    # digest and every past pass read. The list is popped before the print.
    monkeypatch.setattr(
        sweep_mod,
        "run_sweep",
        lambda *a, **k: {
            "series": 3,
            "lock_skips": 2,
            "lock_skipped": [("S001", "x")],
            "aborted": False,
        },
    )

    @contextmanager
    def fake_burst(db, lock_file=None):
        yield _StubStore()

    monkeypatch.setattr(sweep_mod, "writer_burst", fake_burst)
    monkeypatch.setattr(sweep_mod, "instance_lock_or_reason", lambda name: (_FakeLock(), None))
    monkeypatch.setattr("sys.argv", ["sweep"])

    sweep_mod.main()

    done = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[sweep] done:")]
    assert len(done) == 1
    assert "lock_skips" in done[0]  # the COUNT stays
    assert "S001" not in done[0]  # the LIST does not


# --- a full disk is not a held file (mistakes #223) -------------------------
#
# The lock fuse above is sized on "each skip has already waited 300 s". A
# commit refused by a FULL DISK raises the same `duckdb.Error` in
# milliseconds, so five of them are a minute -- and the shared disk's full
# moments are a neighbour's spill, gone and back inside 5-15 min. On the lock
# fuse that dip aborts a 12 h run under "the DB is held, not contended".


def _full():
    # DuckDB 1.5.2's own text, measured on a real full filesystem (#174).
    return duckdb.TransactionException(
        'TransactionContext Error: Failed to commit: Could not write file "data/hyxlab.duckdb.wal":'
        " No space left on device"
    )


def test_a_lock_refusal_is_not_read_as_a_full_disk():
    # Vacuity guard for everything below: the two errors must classify apart.
    assert sweep_mod.is_disk_full(_full()) is True
    assert sweep_mod.is_disk_full(_busy()) is False


def test_a_disk_dip_longer_than_the_lock_fuse_does_not_abort_the_sweep(monkeypatch):
    # Twelve series in a row meet the full disk -- more than twice the lock
    # fuse -- but space comes back after each wait, as a dip does.
    waits = []

    def full_for_a_while(db, ticker, days, sess, max_markets):
        if 10 <= int(ticker[1:]) < 22 and ticker not in seen:
            seen.add(ticker)
            raise _full()
        return 1, 1, False

    seen: set[str] = set()
    # Space is back after every wait, and a good series lands between the
    # refusals only from S022 on: S010..S021 are an UNBROKEN run of twelve.

    def back(db, **kw):
        waits.append(db)
        return True, 60.0, 9 * 1024**3

    monkeypatch.setattr(sweep_mod, "wait_for_space", back)
    monkeypatch.setattr(sweep_mod, "ABORT_CONSEC_DISK_FULL", 99)
    _wire(monkeypatch, full_for_a_while)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is False
    assert totals["disk_full_skips"] == 12
    assert totals["disk_full_skips"] > sweep_mod.ABORT_CONSEC_LOCK_SKIPS
    assert totals["lock_skips"] == 0
    assert totals["disk_full_wait_s"] == 720.0
    assert len(waits) == 12
    assert totals["markets"] == 88
    assert [t for t, _ in totals["lock_skipped"]] == [f"S{i:03d}" for i in range(10, 22)]


def test_a_disk_that_stays_full_aborts_after_one_wait_and_says_so(monkeypatch, capsys):
    attempted = []

    def always_full(db, ticker, days, sess, max_markets):
        attempted.append(ticker)
        raise _full()

    monkeypatch.setattr(sweep_mod, "wait_for_space", lambda db, **kw: (False, 1500.0, 0))
    _wire(monkeypatch, always_full)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is True
    assert attempted == ["S000"]
    assert totals["lock_skips"] == 0
    out = capsys.readouterr().out
    assert "disk is FULL" in out and "no space back after 1500s" in out
    assert "the DB is held" not in out


def test_a_disk_that_reads_free_and_still_refuses_is_fused(monkeypatch, capsys):
    # btrfs metadata exhaustion: statvfs says there is room, every commit is
    # refused. The wait returns at once, so this arm needs its own count.
    attempted = []

    def always_full(db, ticker, days, sess, max_markets):
        attempted.append(ticker)
        raise _full()

    monkeypatch.setattr(sweep_mod, "wait_for_space", lambda db, **kw: (True, 0.0, 30 * 1024**3))
    _wire(monkeypatch, always_full)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])

    assert totals["aborted"] is True
    assert len(attempted) == sweep_mod.ABORT_CONSEC_DISK_FULL
    assert "reading free" in capsys.readouterr().out


def test_wait_for_space_returns_when_the_floor_is_back_and_not_before():
    now = {"t": 0.0}
    readings = iter([0, 500 * 1024**2, 3 * 1024**3])

    def sleep(s):
        now["t"] += s

    back, waited, free_b = sweep_mod.wait_for_space(
        "x.duckdb", free=lambda db: next(readings), sleep=sleep, clock=lambda: now["t"]
    )
    assert (back, waited, free_b) == (True, 2 * sweep_mod.DISK_FULL_POLL_S, 3 * 1024**3)


def test_wait_for_space_gives_up_at_its_budget():
    now = {"t": 0.0}

    def sleep(s):
        now["t"] += s

    back, waited, _ = sweep_mod.wait_for_space(
        "x.duckdb", free=lambda db: 0, sleep=sleep, clock=lambda: now["t"]
    )
    assert back is False
    assert (
        sweep_mod.DISK_FULL_WAIT_S
        <= waited
        < sweep_mod.DISK_FULL_WAIT_S + 2 * sweep_mod.DISK_FULL_POLL_S
    )


def test_the_full_disk_wait_stands_for_the_same_minutes_as_the_lock_fuse():
    budget_s = sweep_mod.BURST_OPEN_RETRIES * sweep_mod.BURST_OPEN_DELAY_S
    assert sweep_mod.ABORT_CONSEC_LOCK_SKIPS * budget_s == sweep_mod.DISK_FULL_WAIT_S


# ---- the disk FLOOR's refusal rides the same branch (mistakes #262) ----------
#
# `hyxlab.diskfloor` raises an OSError before the attach. The loop caught
# `duckdb.Error` only, so in production (2026-12-01 15:31Z) the refusal went
# through it and ended a 9 h 21 min run with a traceback, exit 1.


def _floor():
    from hyxlab.diskfloor import DiskFloorRefused

    return DiskFloorRefused(
        28,
        "No space left on device (refused BEFORE the write: 1.07 GB free is under"
        " the 1.07 GB floor)",
        "data/hyxlab.duckdb",
    )


def test_the_floors_refusal_is_not_a_duckdb_error_and_reads_as_a_full_disk():
    # Vacuity guard: if it ever becomes a duckdb.Error the tests below prove nothing.
    assert not isinstance(_floor(), duckdb.Error)
    assert sweep_mod.is_disk_full(_floor()) is True


def test_a_floor_refusal_waits_for_space_and_the_sweep_goes_on(monkeypatch):
    seen: set[str] = set()

    def refused_once(db, ticker, days, sess, max_markets):
        if ticker == "S010" and ticker not in seen:
            seen.add(ticker)
            raise _floor()
        return 1, 1, False

    monkeypatch.setattr(sweep_mod, "wait_for_space", lambda db, **kw: (True, 135.0, 3 * 1024**3))
    _wire(monkeypatch, refused_once)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])
    assert totals["aborted"] is False
    assert totals["disk_full_skips"] == 1 and totals["disk_full_wait_s"] == 135.0
    assert totals["markets"] == 99


def test_a_floor_refusal_with_no_space_back_aborts_cleanly_not_with_a_traceback(
    monkeypatch, capsys
):
    def always(db, ticker, days, sess, max_markets):
        raise _floor()

    monkeypatch.setattr(sweep_mod, "wait_for_space", lambda db, **kw: (False, 1500.0, 0))
    _wire(monkeypatch, always)
    totals = sweep_mod.run_sweep("unused.duckdb", 2, ["Test"])
    assert totals["aborted"] is True
    out = capsys.readouterr().out
    assert "S000 SKIPPED: archive disk FULL (DiskFloorRefused" in out
    assert "ABORT at S000: the archive's disk is FULL" in out
