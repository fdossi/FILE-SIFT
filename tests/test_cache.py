"""Tests for SQLite fingerprint cache integrity, invalidation, pruning, and --clear-cache."""

import os
import zlib
from pathlib import Path

from file_sift import cli, scanner
from file_sift.cache import (
    FingerprintCache,
    pack_dhashes,
    pack_minhash,
    pack_shingles,
    unpack_dhashes,
    unpack_minhash,
    unpack_shingles,
)
from file_sift.minhash import NUM_PERMUTATIONS


def test_cache_binary_serialization_roundtrip_and_bomb_guard():
    shingles = {10, 42, 999999999, (1 << 60) + 7}
    assert unpack_shingles(pack_shingles(shingles)) == shingles
    assert unpack_shingles(b"") == set()
    assert unpack_shingles(b"not-valid-zlib") == set()

    # Simulated zlib decompression bomb (compresses 1 MiB of zeros into tiny blob)
    bomb_blob = zlib.compress(b"\x00" * (1024 * 1024))
    assert unpack_shingles(bomb_blob) == set()

    sig = tuple(range(1, NUM_PERMUTATIONS + 1))
    assert unpack_minhash(pack_minhash(sig)) == sig
    assert unpack_minhash(b"short") == ()

    dhashes = [(1 << 255) | 0xCAFEBABE, 0x123456789ABCDEF0]
    assert unpack_dhashes(pack_dhashes(dhashes)) == dhashes
    assert unpack_dhashes(b"\x00" * 31) == []


def test_cache_hit_avoids_reextraction_and_invalidates_on_change(tmp_path: Path, monkeypatch):
    scan_dir = tmp_path / "docs"
    scan_dir.mkdir()
    db_path = tmp_path / "cache.db"

    content = "Alpha beta gamma delta epsilon zeta eta theta iota kappa. " * 20
    f1 = scan_dir / "a.txt"
    f2 = scan_dir / "b.txt"
    f1.write_text(content, encoding="utf-8")
    f2.write_text(content, encoding="utf-8")

    call_count = 0
    real_extract = scanner.extract_file_fingerprint

    def counting_extract(task):
        nonlocal call_count
        call_count += 1
        return real_extract(task)

    monkeypatch.setattr(scanner, "extract_file_fingerprint", counting_extract)

    with FingerprintCache(db_path=db_path) as cache:
        # First scan: cold cache -> extracts both files
        groups1 = scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert len(groups1) == 1
        assert call_count == 2
        assert cache.count() == 2

        # Second scan: warm cache -> 0 calls to extract_file_fingerprint!
        groups2 = scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert len(groups2) == 1
        assert call_count == 2

        # Modify f2 mtime -> invalidates ONLY f2
        st = f2.stat()
        os.utime(f2, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        groups3 = scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert len(groups3) == 1
        assert call_count == 3

        # Modify f1 size -> invalidates ONLY f1
        f1.write_text(content + " extra unique tail bytes", encoding="utf-8")
        scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert call_count == 4

        # Delete f2 and verify prune_missing removes it
        f2.unlink()
        pruned = cache.prune_missing()
        assert pruned == 1
        assert cache.count() == 1


def test_cache_backfills_bhash_when_duplicate_size_appears(tmp_path: Path):
    scan_dir = tmp_path / "bin"
    scan_dir.mkdir()
    db_path = tmp_path / "cache.db"

    f1 = scan_dir / "one.txt"
    f2 = scan_dir / "other.txt"
    f1.write_text("Unique size file number one content", encoding="utf-8")
    f2.write_text("Different length file content here for initial scan!", encoding="utf-8")

    with FingerprintCache(db_path=db_path) as cache:
        # Initial scan: unique sizes so b_hash is None in cache
        g1 = scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert g1 == []

        # Add exact duplicate of f1 -> f1 is cached with b_hash=None and must be backfilled
        f3 = scan_dir / "one_copy.txt"
        f3.write_text("Unique size file number one content", encoding="utf-8")
        g2 = scanner.scan_files_multiformat(scan_dir, {"DOC"}, cache=cache, max_workers=1)
        assert len(g2) == 1
        assert g2[0]["code"] == "HASH-100"
        assert {it["path"] for it in g2[0]["items"]} == {f1, f3}


def test_cli_clear_cache_flag(tmp_path: Path, monkeypatch, capsys):
    db_path = tmp_path / "cache.db"
    with FingerprintCache(db_path=db_path) as cache:
        cache.put_batch(
            [
                {
                    "path": tmp_path / "x.txt",
                    "canonical_path": str(tmp_path / "x.txt"),
                    "size": 10,
                    "mtime_ns": 12345,
                    "cat": "DOC",
                    "ext": ".txt",
                    "stage_label": "DOC-TXT",
                    "preview_text": "hello",
                }
            ]
        )
        assert cache.count() == 1

    monkeypatch.setattr(cli, "FingerprintCache", lambda: FingerprintCache(db_path=db_path))
    cli.entry_point(["--clear-cache"])
    out = capsys.readouterr().out
    assert "Cleared 1 cached fingerprint(s)" in out
    with FingerprintCache(db_path=db_path) as cache:
        assert cache.count() == 0
