"""A write to the archive is refused BEFORE it starts when the disk is under
the floor (mistakes #257): the kernel's own ENOSPC lands mid-checkpoint and
tore a metadata block of `hyxlab.duckdb` on 2026-11-30 06:18:27Z."""

from __future__ import annotations

import fcntl

import pytest

from collector import poly_sweep, sweep
from hyxlab import diskfloor
from hyxlab.diskfloor import DiskFloorRefused, refuse_below_floor


def test_refuses_under_the_floor_and_reads_as_a_full_disk():
    with pytest.raises(DiskFloorRefused) as ei:
        refuse_below_floor("data/x.duckdb", free=lambda _db: diskfloor.FLOOR_B - 1)
    # The text every existing full-disk reader keys on.
    assert sweep.is_disk_full(ei.value)
    assert "BEFORE the write" in str(ei.value)


def test_passes_at_the_floor_and_returns_what_it_read():
    assert refuse_below_floor("x", free=lambda _db: diskfloor.FLOOR_B) == diskfloor.FLOOR_B


def test_an_unreadable_filesystem_refuses_nothing():
    def boom(_db):
        raise OSError("statvfs failed")

    assert refuse_below_floor("x", free=boom) == -1


def test_the_floor_sits_under_the_resume_mark():
    # A sweep that waited for DISK_FULL_RESUME_B must not refuse at once.
    assert diskfloor.FLOOR_B < sweep.DISK_FULL_RESUME_B


def test_writer_burst_refuses_before_the_attach_and_drops_the_flock(tmp_path, monkeypatch):
    db, lock = str(tmp_path / "a.duckdb"), str(tmp_path / "writer.lock")
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 0)
    with pytest.raises(DiskFloorRefused), sweep.writer_burst(db, lock_file=lock):
        pytest.fail("the burst body ran on a disk under the floor")
    assert not (tmp_path / "a.duckdb").exists()  # never attached, nothing created
    with open(lock, "a") as fh:  # the refusal released the writer lock
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_writer_burst_still_writes_above_the_floor(tmp_path):
    db, lock = str(tmp_path / "a.duckdb"), str(tmp_path / "writer.lock")
    with sweep.writer_burst(db, lock_file=lock) as store:
        assert store is not None
    assert (tmp_path / "a.duckdb").exists()


def test_poly_flush_refuses_before_the_attach_and_keeps_the_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(poly_sweep, "LOCK_FILE", str(tmp_path / "writer.lock"))
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 0)
    monkeypatch.setattr(poly_sweep, "_open", lambda _db: pytest.fail("attached under the floor"))
    batch = {"infos": [1], "stats": [], "prices": [("p",)], "trades": [("t",)]}
    batch |= {"tail_stops": [], "swept": [], "n_prices": 0, "n_trades": 0, "n_tail_stops": 0}
    with pytest.raises(DiskFloorRefused):
        poly_sweep._flush(str(tmp_path / "a.duckdb"), batch)
    assert batch["prices"] == [("p",)] and batch["trades"] == [("t",)]  # held, not dropped


def test_poly_stop_continues_when_space_comes_back(capsys):
    totals: dict = {}
    poly_sweep.disk_full_stop("x", totals, 1, wait=lambda _db: (True, 30.0, 3 * 1024**3))
    assert totals == {"disk_full_skips": 1, "disk_full_wait_s": 30.0}
    assert "continuing" in capsys.readouterr().out


def test_poly_stop_ends_the_run_when_space_does_not_come_back(capsys):
    totals: dict = {}
    with pytest.raises(SystemExit) as ei:
        poly_sweep.disk_full_stop("x", totals, 1, wait=lambda _db: (False, 1500.0, 0))
    assert ei.value.code == 75
    out = capsys.readouterr().out
    assert "ABORT: the archive's disk is FULL" in out and "no space back after 1500s" in out


def test_poly_stop_ends_the_run_on_refusals_that_keep_reading_free():
    with pytest.raises(SystemExit):
        poly_sweep.disk_full_stop(
            "x", {}, sweep.ABORT_CONSEC_DISK_FULL, wait=lambda _db: (True, 0.0, 9 * 1024**3)
        )


def test_the_sweep_loop_stops_on_a_flush_the_disk_refused(monkeypatch, capsys, tmp_path):
    """End to end through `sweep`: on 2026-11-30 the loop enumerated for 3.6 h
    past 1,358 refused flushes. One refusal with no space back ends it."""
    ps = poly_sweep
    markets = [{"conditionId": f"0x{i:04d}"} for i in range(3 * ps.FLUSH_MARKETS)]
    flushes = [0]

    def full(db, batch):
        flushes[0] += 1
        raise DiskFloorRefused(28, "No space left on device (refused BEFORE the write)", db)

    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        ps.poly, "iter_markets_by_volume", lambda *a, **k: [] if k.get("closed") else list(markets)
    )
    monkeypatch.setattr(ps.poly, "token_pair", lambda m: ("yes-token", "no-token"))
    monkeypatch.setattr(ps.poly, "gamma_market_info", lambda m: (m["conditionId"],))
    monkeypatch.setattr(ps.poly, "prices_history_range", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "price_rows", lambda *a, **k: [])
    monkeypatch.setattr(ps.poly, "trades_tail", lambda cond, session=None: [])
    monkeypatch.setattr(ps.poly, "take_tail_stops", lambda: [])
    monkeypatch.setattr(ps, "_flush", full)

    class _Store:
        def poly_price_watermarks(self):
            return {}

        def close(self):
            pass

    monkeypatch.setattr(ps, "_open", lambda db: _Store())
    monkeypatch.setattr(ps, "note_holder", lambda path: None)
    monkeypatch.setattr(ps, "LOCK_FILE", str(tmp_path / "writer.lock"))
    monkeypatch.setattr(ps, "wait_for_space", lambda db: (False, 1500.0, 0))
    with pytest.raises(SystemExit) as ei:
        ps.sweep("unused.duckdb", min_volume=0.0)
    assert ei.value.code == 75
    assert flushes[0] == 1
    assert "ABORT: the archive's disk is FULL" in capsys.readouterr().out


# --- the stream daemon's flush -------------------------------------------------


def _book_event(i: int):
    from datetime import datetime, timedelta

    from hyxlab.streamstore import BookEvent

    return BookEvent(
        venue="kalshi",
        market_id="M",
        recv_ts=datetime(2026, 12, 1, 8, 0) + timedelta(microseconds=i),
        src_ts=None,
        sid=1,
        seq=i,
        kind="delta",
        side="yes",
        price=0.5,
        qty=1.0,
    )


def test_stream_flush_refuses_before_it_stages_or_attaches_and_keeps_every_row(
    tmp_path, monkeypatch
):
    from hyxlab import streamstore

    store = streamstore.StreamStore(tmp_path / "s.duckdb")
    store.append_events([_book_event(i) for i in range(50)])
    assert store.flush_outcome().rows == 50  # vacuity: above the floor it writes
    store.append_events([_book_event(i) for i in range(50, 80)])
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: diskfloor.FLOOR_B - 1)
    monkeypatch.setattr(streamstore, "duck_connect", lambda *a, **k: pytest.fail("attached"))
    monkeypatch.setattr(
        streamstore.StreamStore, "_stage", lambda *a, **k: pytest.fail("staged a CSV")
    )
    with pytest.raises(DiskFloorRefused) as ei:
        store.flush_outcome()
    assert "No space left on device" in str(ei.value)
    assert store.pending == 30  # nothing left the buffer
    assert store.spilled == 0  # and nothing was spilled onto the full disk
    assert not list(tmp_path.glob("*.spill*"))


def test_stream_flush_with_nothing_to_write_does_not_ask_the_disk(tmp_path, monkeypatch):
    """An empty tick returns `touched=False` as before: the floor is a refusal
    of a WRITE, and a refusal on an idle tick would open a stall episode about
    an archive nobody tried to write (#103's rule, from the other side)."""
    from hyxlab import streamstore

    store = streamstore.StreamStore(tmp_path / "s.duckdb")
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: 0)
    out = store.flush_outcome()
    assert (out.rows, out.touched) == (0, False)


# --- the 5-minute collector ------------------------------------------------------


def _collect_once_under_the_floor(monkeypatch, tmp_path, free_b: int):
    from datetime import UTC, datetime

    from collector import collect
    from hyxlab.models import Snapshot

    ts = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(collect, "load_watchlist", lambda p: {})
    monkeypatch.setattr(
        collect,
        "fetch_cycle",
        lambda wl, session=None: collect.Cycle(
            ts=ts, kalshi_snaps=[Snapshot(venue="kalshi", market_id="LIVE", ts=ts)]
        ),
    )
    monkeypatch.setattr(
        collect, "acquire_writer_lock", lambda **kw: pytest.fail("took the writer lock")
    )
    monkeypatch.setattr(collect, "_open_archive", lambda *a, **k: pytest.fail("attached"))
    monkeypatch.setattr(collect, "fs_free_bytes", lambda _db: free_b)
    monkeypatch.setattr(collect, "io_full_us", lambda: 777)
    monkeypatch.setattr(collect, "net_counters", lambda: "enp7s0/1/2/3/4/5/6/7")
    monkeypatch.setattr(diskfloor, "fs_free_b", lambda _db: free_b)
    monkeypatch.setattr(collect.sys, "argv", ["collect", "--once"])
    with pytest.raises(SystemExit) as ei:
        collect.main()
    return ei.value.code


def test_collector_under_the_floor_spools_the_cycle_and_never_attaches(
    monkeypatch, tmp_path, capsys
):
    import json

    from collector import collect, spool

    code = _collect_once_under_the_floor(monkeypatch, tmp_path, 500_000_000)
    assert code == 75  # a skip like any other: qa_collect_skips counts it
    files = spool.spooled(str(tmp_path / "data/collect_spool"))
    assert len(files) == 1
    got = spool.decode_cycle(json.loads(files[0].read_text()))
    assert [s.market_id for s in got["kalshi_snaps"]] == ["LIVE"]
    rec = json.loads((tmp_path / "data/collect_skips.jsonl").read_text().splitlines()[-1])
    assert rec["reason"] == collect.DISK_FULL_REASON
    assert rec["holder"] == {"disk_free_b": 500_000_000}
    out = capsys.readouterr().out
    assert "skipped: archive disk full for 0s by nobody: 0.50 GB free" in out


def test_the_skip_line_still_feeds_the_three_host_rows(monkeypatch, tmp_path, capsys):
    """HOSTFS, HOSTIO and HOSTTCP read these fields from this unit's journal
    with the digest's own regexes; a full disk is when they are needed."""
    from collector import health

    _collect_once_under_the_floor(monkeypatch, tmp_path, 500_000_000)
    line = next(
        ln for ln in capsys.readouterr().out.splitlines() if "SKIPPED: archive disk FULL" in ln
    )
    assert health._FS_FREE_RE.search(line).group(1) == "500000000"
    assert health._IO_FULL_RE.search(line).group(1) == "777"
    assert health._NET_RE.search(line).group(1) == "enp7s0"
