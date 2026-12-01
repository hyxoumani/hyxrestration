"""Verify every block checksum of a DuckDB file by raw read: no attach, no lock.

    hyxrestration-stable/.venv/bin/python -m hyxlab.blockscan FILE [FIRST [LAST]]
    ... -m hyxlab.blockscan FILE --fix-checksum BLOCK_ID --expect-stored N
    (`scripts/blockscan.py` is a shim for the same thing)

A DuckDB 1.5 file is three 4096-byte headers and then 262,144-byte blocks; a
block's first 8 bytes are its checksum: 5381 XOR the XOR over the remaining
little-endian uint64 words of `word * 0xbf58476d1ce4e5b9` (mod 2^64). The
reference reading is the 2026-11-30 06:18:27Z tear in `data/hyxlab.duckdb`
(mistakes #257): DuckDB printed `computed checksum 2767247705185126581 does not
match stored checksum 18306778661653617443 in block at location 9743118336`
and this file reproduces both numbers for block 37167 from the bytes alone
(`location = 12288 + block_id * 262144`).

Read-only by default: plain `pread`, page cache dropped behind itself, 42.8 GB
in 43 s and 500 GB in 7.4 min (numpy; the stable venv has it, the dev one may
not). It holds nothing a daemon needs. A FREE block keeps the valid bytes of
its last use, so on a healthy file the count is 0 -- but a trailing partial
block (`tail_bytes`) or blocks past the header's block count are an
interrupted append and are not referenced.

`--fix-checksum` rewrites ONE block's stored checksum to the one its bytes
have. That is a repair only for a METADATA block whose in-use sub-blocks are
intact (a checkpoint rewrites the whole 256 KiB block to fill its free 4,088-
byte sub-blocks; torn, the live sub-blocks beside them fail the block's
checksum untouched). Prove that first on a reflink clone: byte-compare the
block against a backup slot outside the sub-blocks `pragma_metadata_info()`
lists as free, fix the clone, full-read every table of the clone. Take
`data/writer.lock` around the live write. `--expect-stored` refuses a block
that is not the one diagnosed.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time

import numpy as np

BLOCK = 262144
HEADERS = 12288
MULT = np.uint64(0xBF58476D1CE4E5B9)
SEED = np.uint64(5381)
BATCH = 256


def checksums(buf: bytes) -> tuple[np.ndarray, np.ndarray]:
    """(stored, computed) for each whole block in `buf`."""
    k = len(buf) // BLOCK
    words = np.frombuffer(buf[: k * BLOCK], dtype="<u8").reshape(k, BLOCK // 8)
    with np.errstate(over="ignore"):
        calc = np.bitwise_xor.reduce(words[:, 1:] * MULT, axis=1) ^ SEED
    return words[:, 0], calc


def scan(path: str, first: int = 0, last: int | None = None) -> dict:
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        blocks = (size - HEADERS) // BLOCK
        last = blocks if last is None else min(last, blocks)
        bad = []
        t0 = time.monotonic()
        for b0 in range(first, last, BATCH):
            off = HEADERS + b0 * BLOCK
            buf = os.pread(fd, min(BATCH, last - b0) * BLOCK, off)
            stored, calc = checksums(buf)
            for i in np.nonzero(stored != calc)[0]:
                bad.append((b0 + int(i), int(stored[i]), int(calc[i])))
            os.posix_fadvise(fd, off, len(buf), os.POSIX_FADV_DONTNEED)
        return {
            "size": size,
            "blocks": blocks,
            "tail_bytes": (size - HEADERS) % BLOCK,
            "scanned": (first, last),
            "wall_s": round(time.monotonic() - t0, 1),
            "bad": bad,
        }
    finally:
        os.close(fd)


def fix_checksum(path: str, block_id: int, expect_stored: int) -> int:
    """Set block `block_id`'s stored checksum to its bytes'; returns it."""
    off = HEADERS + block_id * BLOCK
    fd = os.open(path, os.O_RDWR)
    try:
        stored, calc = checksums(os.pread(fd, BLOCK, off))
        if int(stored[0]) != expect_stored:
            raise SystemExit(
                f"block {block_id} stores {int(stored[0])}, not {expect_stored}: not the block diagnosed"
            )
        if int(stored[0]) == int(calc[0]):
            raise SystemExit(f"block {block_id} already verifies")
        os.pwrite(fd, struct.pack("<Q", int(calc[0])), off)
        os.fsync(fd)
        return int(calc[0])
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("path")
    ap.add_argument("first", nargs="?", type=int, default=0)
    ap.add_argument("last", nargs="?", type=int)
    ap.add_argument("--fix-checksum", type=int, metavar="BLOCK_ID")
    ap.add_argument("--expect-stored", type=int)
    a = ap.parse_args(argv)
    if a.fix_checksum is not None:
        if a.expect_stored is None:
            ap.error("--fix-checksum needs --expect-stored")
        new = fix_checksum(a.path, a.fix_checksum, a.expect_stored)
        print(
            f"[blockscan] {a.path}: block {a.fix_checksum} stored checksum {a.expect_stored} -> {new}"
        )
        return 0
    r = scan(a.path, a.first, a.last)
    print(
        f"[blockscan] {a.path}: {r['size']} B, {r['blocks']} blocks + {r['tail_bytes']} tail bytes, "
        f"scanned {r['scanned'][0]}..{r['scanned'][1]} in {r['wall_s']} s: {len(r['bad'])} checksum mismatch(es)"
    )
    for bid, stored, calc in r["bad"]:
        print(
            f"[blockscan]   block {bid} at location {HEADERS + bid * BLOCK}: stored {stored}, computed {calc}"
        )
    return 1 if r["bad"] else 0


if __name__ == "__main__":
    sys.exit(main())
