"""SQLite fingerprint cache with pickle-free binary serialization."""

import os
import sqlite3
import struct
import time
import zlib
from pathlib import Path

from file_sift.config import (
    CACHE_SCHEMA_VERSION,
    MAX_PDF_DHASH_PAGES,
    MAX_SHINGLES_UNCOMPRESSED_BYTES,
    get_app_data_dir,
)
from file_sift.image_features import pack_img_features, unpack_img_features
from file_sift.minhash import NUM_PERMUTATIONS

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS fingerprints (
    canonical_path TEXT PRIMARY KEY,
    file_size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    cat TEXT NOT NULL,
    ext TEXT NOT NULL,
    b_hash TEXT,
    doi TEXT,
    pages INTEGER NOT NULL,
    text_hash TEXT,
    shingles_blob BLOB,
    minhash_blob BLOB,
    dhashes_blob BLOB,
    img_features_blob BLOB,
    quality_score INTEGER NOT NULL,
    stage_label TEXT NOT NULL,
    preview_text TEXT NOT NULL,
    updated_at INTEGER NOT NULL
)
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_fingerprints_updated_at
ON fingerprints (updated_at)
"""


def pack_shingles(shingles: set[int]) -> bytes:
    """Compactly serialize a set of unsigned 64-bit shingle ints (no pickle)."""
    if not shingles:
        return b""
    ordered = sorted(shingles)
    raw = struct.pack(f"<{len(ordered)}Q", *ordered)
    return zlib.compress(raw, level=1)


def unpack_shingles(blob: bytes | bytearray | memoryview | None) -> set[int]:
    """Deserialize a compressed blob of unsigned 64-bit shingle ints with decompression ceiling."""
    if not isinstance(blob, (bytes, bytearray, memoryview)) or not blob:
        return set()
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(bytes(blob), MAX_SHINGLES_UNCOMPRESSED_BYTES + 1)
        if len(raw) > MAX_SHINGLES_UNCOMPRESSED_BYTES or not decomp.eof:
            return set()
    except (zlib.error, TypeError, ValueError):
        return set()
    if len(raw) % 8 != 0:
        return set()
    count = len(raw) // 8
    if count == 0:
        return set()
    try:
        return set(struct.unpack(f"<{count}Q", raw))
    except struct.error:
        return set()


def pack_minhash(sig: tuple[int, ...] | list[int]) -> bytes:
    """Serialize a 64-element unsigned 64-bit MinHash signature."""
    if not sig:
        return b""
    return struct.pack(f"<{len(sig)}Q", *sig)


def unpack_minhash(blob: bytes | bytearray | memoryview | None) -> tuple[int, ...]:
    """Deserialize a packed unsigned 64-bit MinHash signature."""
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != NUM_PERMUTATIONS * 8:
        return ()
    try:
        return struct.unpack(f"<{NUM_PERMUTATIONS}Q", blob)
    except (struct.error, TypeError, ValueError):
        return ()


def pack_dhashes(dhashes: list[int]) -> bytes:
    """Serialize a list of 256-bit dHash integers as fixed 32-byte chunks."""
    if not dhashes:
        return b""
    return b"".join(h.to_bytes(32, "big") for h in dhashes)


def unpack_dhashes(blob: bytes | bytearray | memoryview | None) -> list[int]:
    """Deserialize fixed 32-byte chunks into 256-bit dHash integers."""
    if (
        not isinstance(blob, (bytes, bytearray, memoryview))
        or not blob
        or len(blob) % 32 != 0
        or len(blob) > (MAX_PDF_DHASH_PAGES + 4) * 32
    ):
        return []
    raw = bytes(blob)
    return [int.from_bytes(raw[i : i + 32], "big") for i in range(0, len(raw), 32)]


class FingerprintCache:
    """Main-process SQLite cache for file fingerprints.

    All reads and writes execute in batch in the main process before/after
    ``ProcessPoolExecutor`` runs, avoiding cross-process SQLite lock contention.
    """

    def __init__(self, db_path: Path | None = None):
        if db_path is None:
            self.db_path = get_app_data_dir() / "cache.db"
        else:
            self.db_path = Path(db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _init_db(self) -> None:
        try:
            if self.db_path.is_symlink() or self.db_path.parent.is_symlink():
                self._conn = None
                return
            for sidecar_suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.db_path}{sidecar_suffix}")
                if sidecar.is_symlink():
                    self._conn = None
                    return
            self._conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            if os.name != "nt":
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(_CREATE_TABLE_SQL)
            # Migrate existing v1 databases safely (tolerating concurrent ALTER TABLE races)
            cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(fingerprints)").fetchall()
            }
            if "img_features_blob" not in cols:
                try:
                    self._conn.execute("ALTER TABLE fingerprints ADD COLUMN img_features_blob BLOB")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            self._conn.execute(_CREATE_INDEX_SQL)
            self._conn.commit()
        except (sqlite3.Error, OSError):
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
            self._conn = None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def __enter__(self) -> "FingerprintCache":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def get_batch(
        self,
        entries: list[tuple[str, int, int]],
        schema_version: int = CACHE_SCHEMA_VERSION,
    ) -> dict[str, dict]:
        """Fetch valid cached records matching (canonical_path, file_size_bytes, mtime_ns, schema_version)."""
        if self._conn is None or not entries:
            return {}

        expected = {cpath: (sz, mtime_ns) for cpath, sz, mtime_ns in entries}
        all_paths = list(expected.keys())
        hits: dict[str, dict] = {}
        chunk_size = 450  # Well below SQLite's 999 parameter limit

        try:
            cur = self._conn.cursor()
            for i in range(0, len(all_paths), chunk_size):
                chunk = all_paths[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT canonical_path, file_size_bytes, mtime_ns, schema_version, "
                    "cat, ext, b_hash, doi, pages, text_hash, shingles_blob, minhash_blob, "
                    "dhashes_blob, img_features_blob, quality_score, stage_label, preview_text "
                    f"FROM fingerprints WHERE schema_version = ? AND canonical_path IN ({placeholders})"
                )
                params = [schema_version, *chunk]
                for row in cur.execute(query, params):
                    try:
                        cpath, sz, mtime_ns = row[0], row[1], row[2]
                        exp_sz, exp_mtime = expected.get(cpath, (-1, -1))
                        if sz != exp_sz or mtime_ns != exp_mtime:
                            continue
                        hits[cpath] = {
                            "path": Path(cpath),
                            "canonical_path": cpath,
                            "size": sz,
                            "mtime_ns": mtime_ns,
                            "cat": row[4],
                            "ext": row[5],
                            "b_hash": row[6],
                            "doi": row[7],
                            "pages": row[8],
                            "text_hash": row[9],
                            "shingles": unpack_shingles(row[10]),
                            "minhash_sig": unpack_minhash(row[11]),
                            "page_dhashes": unpack_dhashes(row[12]),
                            "img_features": unpack_img_features(row[13]),
                            "quality_score": row[14],
                            "stage_label": row[15],
                            "preview_text": row[16],
                        }
                    except (TypeError, ValueError, struct.error):
                        continue
        except sqlite3.Error:
            return {}

        return hits

    def put_batch(
        self,
        records: list[dict],
        schema_version: int = CACHE_SCHEMA_VERSION,
    ) -> None:
        """Batch-upsert computed fingerprint records in a single transaction."""
        if self._conn is None or not records:
            return
        now_ts = int(time.time())
        rows = []
        for rec in records:
            try:
                cpath = rec.get("canonical_path") or str(rec["path"])
                rows.append(
                    (
                        cpath,
                        int(rec["size"]),
                        int(rec["mtime_ns"]),
                        int(schema_version),
                        rec["cat"],
                        rec["ext"],
                        rec.get("b_hash"),
                        rec.get("doi"),
                        int(rec.get("pages", -1)),
                        rec.get("text_hash"),
                        pack_shingles(rec.get("shingles") or set()),
                        pack_minhash(rec.get("minhash_sig") or ()),
                        pack_dhashes(rec.get("page_dhashes") or []),
                        pack_img_features(rec.get("img_features")),
                        int(rec.get("quality_score", 0)),
                        rec.get("stage_label", ""),
                        rec.get("preview_text", ""),
                        now_ts,
                    )
                )
            except (TypeError, ValueError, OverflowError, struct.error):
                continue
        if not rows:
            return
        sql = (
            "INSERT OR REPLACE INTO fingerprints ("
            "canonical_path, file_size_bytes, mtime_ns, schema_version, "
            "cat, ext, b_hash, doi, pages, text_hash, shingles_blob, minhash_blob, "
            "dhashes_blob, img_features_blob, quality_score, stage_label, preview_text, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        try:
            with self._conn:
                self._conn.executemany(sql, rows)
        except sqlite3.Error:
            pass

    def prune_missing(self, max_check: int = 2000) -> int:
        """Delete stale entries whose files no longer exist on disk."""
        if self._conn is None:
            return 0
        removed: list[tuple[str]] = []
        try:
            cur = self._conn.cursor()
            rows = cur.execute(
                "SELECT canonical_path FROM fingerprints ORDER BY updated_at ASC LIMIT ?",
                (int(max_check),),
            ).fetchall()
            for (cpath,) in rows:
                if os.name == "nt" and cpath.startswith("\\\\"):
                    continue
                if not os.path.exists(cpath):
                    removed.append((cpath,))
            if removed:
                with self._conn:
                    self._conn.executemany(
                        "DELETE FROM fingerprints WHERE canonical_path = ?",
                        removed,
                    )
        except sqlite3.Error:
            return 0
        return len(removed)

    def clear(self) -> int:
        """Delete all cached entries and reclaim SQLite space."""
        if self._conn is None:
            return 0
        try:
            cur = self._conn.cursor()
            count = cur.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]
            with self._conn:
                self._conn.execute("DELETE FROM fingerprints")
            self._conn.execute("VACUUM")
            return int(count)
        except sqlite3.Error:
            return 0

    def count(self) -> int:
        if self._conn is None:
            return 0
        try:
            return int(self._conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0])
        except sqlite3.Error:
            return 0
