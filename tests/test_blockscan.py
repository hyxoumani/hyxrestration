"""The raw checksum scan (mistakes #257) and the backup that runs it before
replacing a slot: a torn archive must not overwrite the last good copy."""

from __future__ import annotations

import struct

import duckdb
import pytest

from collector import backup
from hyxlab import blockscan


def _archive(path, rows=200_000):
    con = duckdb.connect(str(path))
    con.execute(f"CREATE TABLE t AS SELECT i, hash(i) AS h FROM range({rows}) r(i)")
    con.execute("CHECKPOINT")
    con.close()
    return path


def _corrupt(path, block_id, word=100):
    off = blockscan.HEADERS + block_id * blockscan.BLOCK + 8 * word
    with open(path, "r+b") as fh:
        fh.seek(off)
        (old,) = struct.unpack("<Q", fh.read(8))
        fh.seek(off)
        fh.write(struct.pack("<Q", old ^ 0xFFFF))


def test_a_healthy_file_scans_clean(tmp_path):
    r = blockscan.scan(str(_archive(tmp_path / "a.duckdb")))
    assert r["blocks"] >= 2 and r["tail_bytes"] == 0
    assert r["bad"] == []


def test_one_changed_word_is_found_in_its_block(tmp_path):
    p = _archive(tmp_path / "a.duckdb")
    _corrupt(p, 1)
    bad = blockscan.scan(str(p))["bad"]
    assert [b[0] for b in bad] == [1]
    assert bad[0][1] != bad[0][2]


def test_the_scan_agrees_with_duckdb_about_the_block(tmp_path):
    """The numbers DuckDB prints for the block are the numbers the scan reads."""
    p = _archive(tmp_path / "a.duckdb")
    _corrupt(p, 1)
    bid, stored, calc = blockscan.scan(str(p))["bad"][0]
    with pytest.raises(duckdb.Error) as ei:
        con = duckdb.connect(str(p), read_only=True)
        try:
            con.execute("SELECT bit_xor(hash(i)), bit_xor(h) FROM t").fetchall()
        finally:
            con.close()
    msg = str(ei.value)
    assert str(calc) in msg and str(stored) in msg
    assert str(blockscan.HEADERS + bid * blockscan.BLOCK) in msg


def test_fix_checksum_refuses_a_block_that_is_not_the_one_diagnosed(tmp_path):
    p = _archive(tmp_path / "a.duckdb")
    _corrupt(p, 1)
    with pytest.raises(SystemExit):
        blockscan.fix_checksum(str(p), 1, expect_stored=12345)
    assert len(blockscan.scan(str(p))["bad"]) == 1


def test_fix_checksum_refuses_a_block_that_verifies(tmp_path):
    p = _archive(tmp_path / "a.duckdb")
    stored = int(blockscan.checksums(p.read_bytes()[blockscan.HEADERS :])[0][0])
    with pytest.raises(SystemExit):
        blockscan.fix_checksum(str(p), 0, expect_stored=stored)


def test_fix_checksum_makes_the_block_verify(tmp_path):
    p = _archive(tmp_path / "a.duckdb")
    _corrupt(p, 1)
    bid, stored, calc = blockscan.scan(str(p))["bad"][0]
    assert blockscan.fix_checksum(str(p), bid, expect_stored=stored) == calc
    assert blockscan.scan(str(p))["bad"] == []


def _verify(stage):
    return blockscan.scan(str(stage))["bad"]


def test_a_torn_source_does_not_replace_the_good_slot(tmp_path):
    src = _archive(tmp_path / "live.duckdb")
    dest = tmp_path / "slots"
    dest.mkdir()
    good = backup.backup_one(src, dest, verify=_verify)
    before = good.path.read_bytes()
    _corrupt(src, 1)
    with pytest.raises(backup.TornSource) as ei:
        backup.backup_one(src, dest, verify=_verify)
    assert [b[0] for b in ei.value.bad] == [1]
    assert good.path.read_bytes() == before  # the last good copy is still the slot
    assert blockscan.scan(str(good.path))["bad"] == []
    assert not list(tmp_path.glob(".*backup-stage*"))  # and no stage left on the disk


def test_without_a_verifier_the_torn_copy_is_published(tmp_path):
    """The behaviour until 2026-12-01, kept for `qa`'s scratch snapshot: this
    is the arm that makes the test above mean something."""
    src = _archive(tmp_path / "live.duckdb")
    dest = tmp_path / "slots"
    dest.mkdir()
    _corrupt(src, 1)
    res = backup.backup_one(src, dest)
    assert len(blockscan.scan(str(res.path))["bad"]) == 1


def test_main_reports_the_tear_and_fails_the_unit(tmp_path, monkeypatch, capsys):
    src = _archive(tmp_path / "live.duckdb")
    ok = _archive(tmp_path / "other.duckdb", rows=10)
    _corrupt(src, 1)
    monkeypatch.setattr(backup, "DBS", [str(src), str(ok)])
    monkeypatch.setattr("sys.argv", ["backup", "--dest", str(tmp_path / "slots")])
    with pytest.raises(SystemExit) as ei:
        backup.main()
    assert ei.value.code == 1
    out = capsys.readouterr().out
    assert "NOT PUBLISHED -- 1 block(s)" in out
    assert "every block checksum verified" in out  # the healthy archive still got its slot
    assert len(list((tmp_path / "slots").glob("*.duckdb"))) == 1
