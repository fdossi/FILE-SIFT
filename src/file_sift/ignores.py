"""Persistent exclusions (.filesiftignore / ~/.file-sift/ignore.json) and pair whitelisting."""

import fnmatch
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from file_sift.config import (
    DEFAULT_IGNORE_PATTERNS,
    LOCAL_IGNORE_FILENAME,
    MAX_IGNORE_FILE_BYTES,
    get_app_data_dir,
)

MAX_IGNORE_PATTERNS = 500
MAX_IGNORE_PATTERN_LEN = 256
MAX_IGNORE_WILDCARDS = 6
_MULTI_STAR_RE = re.compile(r"\*{2,}")


def canonicalize_path(path: Path) -> str:
    """Return a normalized canonical string key for a file path."""
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = os.path.abspath(str(path))
    return os.path.normcase(os.path.normpath(resolved))


def _normalize_pattern(raw: str) -> str:
    pat = _MULTI_STAR_RE.sub("*", raw.strip().replace("\\", "/"))
    if not pat or len(pat) > MAX_IGNORE_PATTERN_LEN or pat.count("*") > MAX_IGNORE_WILDCARDS:
        return ""
    return pat


def _matches_pattern(rel_posix: str, name: str, parts: tuple[str, ...], pattern: str, is_dir: bool) -> bool:
    if not pattern:
        return False
    dir_only = pattern.endswith("/")
    pat = pattern.rstrip("/")
    if not pat:
        return False
    if dir_only and not is_dir:
        # Also ignore files nested inside a directory matching the pattern
        return any(fnmatch.fnmatch(part, pat) for part in parts[:-1])

    if "/" in pat:
        pat_clean = pat.lstrip("/")
        return fnmatch.fnmatch(rel_posix, pat_clean) or fnmatch.fnmatch(f"/{rel_posix}", pat)

    # Pattern without slash matches basename or any parent path component
    if fnmatch.fnmatch(name, pat):
        return True
    return any(fnmatch.fnmatch(part, pat) for part in parts)


class IgnoreManager:
    """Manages global ignore rules, folder-local .filesiftignore, and pair whitelists."""

    def __init__(
        self,
        target_folder: Path | None = None,
        global_path: Path | None = None,
    ):
        self.global_path = (
            Path(global_path) if global_path is not None else get_app_data_dir() / "ignore.json"
        )
        self.target_folder = Path(target_folder) if target_folder is not None else None

        self.global_patterns: list[str] = list(DEFAULT_IGNORE_PATTERNS)
        self.local_patterns: list[str] = []
        self.whitelisted_path_pairs: set[tuple[str, str]] = set()
        self.whitelisted_hash_pairs: set[tuple[str, str]] = set()

        self._load_global()
        if self.target_folder is not None:
            self._load_local(self.target_folder)

    def _load_global(self) -> None:
        if not self.global_path.exists() or self.global_path.is_symlink():
            return
        try:
            if self.global_path.stat().st_size > MAX_IGNORE_FILE_BYTES:
                return
            data = json.loads(self.global_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            patterns = data.get("ignore_patterns")
            if isinstance(patterns, list):
                cleaned = [
                    _normalize_pattern(p) for p in patterns[:MAX_IGNORE_PATTERNS] if isinstance(p, str)
                ]
                self.global_patterns = [p for p in cleaned if p]
            for pair in data.get("whitelisted_path_pairs", []):
                if isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair):
                    a, b = sorted((os.path.normcase(os.path.normpath(pair[0])), os.path.normcase(os.path.normpath(pair[1]))))
                    self.whitelisted_path_pairs.add((a, b))
            for pair in data.get("whitelisted_hash_pairs", []):
                if isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair):
                    a, b = sorted((pair[0], pair[1]))
                    if a != b:
                        self.whitelisted_hash_pairs.add((a, b))
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    def _load_local(self, folder: Path) -> None:
        local_file = folder / LOCAL_IGNORE_FILENAME
        if not local_file.is_file() or local_file.is_symlink():
            return
        try:
            with open(local_file, "rb") as fh:
                raw = fh.read(MAX_IGNORE_FILE_BYTES)
            lines = raw.decode("utf-8", errors="ignore").splitlines()
            for line in lines:
                if len(self.local_patterns) >= MAX_IGNORE_PATTERNS:
                    break
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                norm = _normalize_pattern(stripped)
                if norm:
                    self.local_patterns.append(norm)
        except OSError:
            pass

    @property
    def all_patterns(self) -> list[str]:
        return self.global_patterns + self.local_patterns

    def save_global(self) -> None:
        if self.global_path.parent.is_symlink() or self.global_path.is_symlink():
            return
        self.global_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "ignore_patterns": self.global_patterns,
            "whitelisted_path_pairs": [list(p) for p in sorted(self.whitelisted_path_pairs)],
            "whitelisted_hash_pairs": [list(p) for p in sorted(self.whitelisted_hash_pairs)],
        }
        tmp_fd = None
        tmp_path = None
        try:
            tmp_fd, tmp_name = tempfile.mkstemp(
                prefix="ignore_", suffix=".tmp", dir=str(self.global_path.parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                tmp_fd = None
                json.dump(payload, fh, indent=2, sort_keys=True)
            os.replace(tmp_path, self.global_path)
            if os.name != "nt":
                try:
                    os.chmod(self.global_path, 0o600)
                except OSError:
                    pass
        except OSError:
            if tmp_fd is not None:
                try:
                    os.close(tmp_fd)
                except OSError:
                    pass
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def should_ignore(self, path: Path, base_folder: Path, is_dir: bool = False) -> bool:
        try:
            rel = path.relative_to(base_folder)
        except ValueError:
            rel = Path(path.name)
        rel_posix = rel.as_posix()
        parts = rel.parts
        name = path.name
        for pat in self.all_patterns:
            if _matches_pattern(rel_posix, name, parts, pat, is_dir=is_dir):
                return True
        return False

    def should_ignore_dir(self, dir_path: Path, base_folder: Path) -> bool:
        return self.should_ignore(dir_path, base_folder, is_dir=True)

    def should_ignore_file(self, file_path: Path, base_folder: Path) -> bool:
        return self.should_ignore(file_path, base_folder, is_dir=False)

    def _compute_sha256_safe(self, path: Path) -> str | None:
        try:
            if path.is_symlink():
                return None
            resolved = path.resolve(strict=True)
            if self.target_folder is not None:
                base_resolved = self.target_folder.resolve(strict=True)
                if not resolved.is_relative_to(base_resolved):
                    return None
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(resolved), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None
                hasher = hashlib.sha256()
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    for chunk in iter(lambda: fh.read(65536), b""):
                        hasher.update(chunk)
                return hasher.hexdigest()
            finally:
                if fd >= 0:
                    os.close(fd)
        except (OSError, RuntimeError, ValueError):
            return None

    def _record_binary_hash(self, rec: dict, compute_if_missing: bool = False) -> str | None:
        b_hash = rec.get("b_hash")
        if b_hash or not compute_if_missing:
            return b_hash
        fpath = rec.get("path")
        if not fpath:
            return None
        b_hash = self._compute_sha256_safe(Path(fpath))
        if b_hash:
            rec["b_hash"] = b_hash
        return b_hash

    def is_pair_whitelisted(self, rec_a: dict, rec_b: dict) -> bool:
        if not self.whitelisted_path_pairs and not self.whitelisted_hash_pairs:
            return False
        pa = canonicalize_path(rec_a["path"])
        pb = canonicalize_path(rec_b["path"])
        path_pair = (pa, pb) if pa <= pb else (pb, pa)
        if path_pair in self.whitelisted_path_pairs:
            return True

        if not self.whitelisted_hash_pairs:
            return False

        # Check both text_hash pairs (legacy / document whitelists) and binary SHA-256 pairs
        ta, tb = rec_a.get("text_hash"), rec_b.get("text_hash")
        if ta and tb and ta != tb:
            t_pair = (ta, tb) if ta <= tb else (tb, ta)
            if t_pair in self.whitelisted_hash_pairs:
                return True

        ba = self._record_binary_hash(rec_a, compute_if_missing=True)
        bb = self._record_binary_hash(rec_b, compute_if_missing=True)
        if ba and bb and ba != bb:
            b_pair = (ba, bb) if ba <= bb else (bb, ba)
            if b_pair in self.whitelisted_hash_pairs:
                return True
        return False

    def add_whitelisted_group(self, items: list[dict]) -> int:
        """Persist all pairwise combinations in a group as whitelisted false positives."""
        added = 0
        n = len(items)
        b_keys = [self._record_binary_hash(item, compute_if_missing=True) for item in items]
        t_keys = [item.get("text_hash") for item in items]
        for i in range(n):
            pa = canonicalize_path(items[i]["path"])
            ba, ta = b_keys[i], t_keys[i]
            for j in range(i + 1, n):
                pb = canonicalize_path(items[j]["path"])
                path_pair = (pa, pb) if pa <= pb else (pb, pa)
                if path_pair not in self.whitelisted_path_pairs:
                    self.whitelisted_path_pairs.add(path_pair)
                    added += 1
                bb, tb = b_keys[j], t_keys[j]
                if ba and bb and ba != bb:
                    b_pair = (ba, bb) if ba <= bb else (bb, ba)
                    self.whitelisted_hash_pairs.add(b_pair)
                if ta and tb and ta != tb:
                    t_pair = (ta, tb) if ta <= tb else (tb, ta)
                    self.whitelisted_hash_pairs.add(t_pair)
        self.save_global()
        return added

    def reset_whitelists(self) -> int:
        """Clear saved pair whitelists while keeping ignore patterns intact."""
        cleared = len(self.whitelisted_path_pairs) + len(self.whitelisted_hash_pairs)
        self.whitelisted_path_pairs.clear()
        self.whitelisted_hash_pairs.clear()
        self.save_global()
        return cleared
