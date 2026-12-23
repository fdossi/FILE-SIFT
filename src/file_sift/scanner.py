"""Multi-format duplicate scanning engine with SQLite cache, cover-sheet matching & MinHash LSH."""

import concurrent.futures
import os
import re
from collections import defaultdict
from pathlib import Path

from file_sift.cache import FingerprintCache
from file_sift.config import (
    DOI_SIMILARITY_THRESHOLD,
    EXT_TO_CAT,
    FILE_CATEGORIES,
    MIN_COVER_SHEET_PAGES,
    MIN_SHINGLES_FOR_SIM,
    SHINGLE_SIMILARITY_THRESHOLD,
    VISUAL_HAMMING_TOLERANCE_IMG,
    VISUAL_HAMMING_TOLERANCE_PDF,
)
from file_sift.extractors import compute_binary_hash, extract_file_fingerprint
from file_sift.ignores import IgnoreManager, canonicalize_path
from file_sift.minhash import MinHashLSHIndex, compute_minhash_signature


def _hashes_within_tolerance(seq_a: list[int], seq_b: list[int], max_bit_diff: int) -> bool:
    if not seq_a or len(seq_a) != len(seq_b):
        return False
    for ha, hb in zip(seq_a, seq_b):
        if (ha ^ hb).bit_count() > max_bit_diff:
            return False
    return True


def visual_pages_match_detail(
    dhashes_a: list[int],
    dhashes_b: list[int],
    max_bit_diff: int = 20,
    allow_cover_sheet: bool = True,
    pages_a: int | None = None,
    pages_b: int | None = None,
) -> tuple[bool, bool, int]:
    """Compare two visual dHash sequences with optional cover-sheet (N vs N+1) tolerance.

    Returns ``(matched, is_cover_sheet, cover_side)`` where ``cover_side`` is:
    - ``0``: exact page-count visual match (no cover sheet)
    - ``1``: ``a`` has the extra cover page (``dhashes_a[1:]`` matches ``dhashes_b``)
    - ``2``: ``b`` has the extra cover page (``dhashes_a`` matches ``dhashes_b[1:]``)
    """
    if not dhashes_a or not dhashes_b:
        return False, False, 0

    # Exact page-count comparison
    same_page_count = (
        pages_a == pages_b
        if (pages_a is not None and pages_b is not None and pages_a > 0 and pages_b > 0)
        else len(dhashes_a) == len(dhashes_b)
    )
    if same_page_count and len(dhashes_a) == len(dhashes_b):
        if _hashes_within_tolerance(dhashes_a, dhashes_b, max_bit_diff):
            return True, False, 0
        return False, False, 0

    if not allow_cover_sheet:
        return False, False, 0

    # Cover-sheet tolerance (N vs N+1 pages, min >= 3)
    if pages_a is not None and pages_b is not None and pages_a > 0 and pages_b > 0:
        if min(pages_a, pages_b) < MIN_COVER_SHEET_PAGES:
            return False, False, 0
        if pages_a == pages_b + 1:
            cmp_len = min(len(dhashes_a) - 1, len(dhashes_b))
            if cmp_len >= MIN_COVER_SHEET_PAGES and _hashes_within_tolerance(
                dhashes_a[1 : 1 + cmp_len], dhashes_b[:cmp_len], max_bit_diff
            ):
                return True, True, 1
        elif pages_b == pages_a + 1:
            cmp_len = min(len(dhashes_a), len(dhashes_b) - 1)
            if cmp_len >= MIN_COVER_SHEET_PAGES and _hashes_within_tolerance(
                dhashes_a[:cmp_len], dhashes_b[1 : 1 + cmp_len], max_bit_diff
            ):
                return True, True, 2
        return False, False, 0

    # Fallback when only dhash lists are provided (no explicit page counts)
    la, lb = len(dhashes_a), len(dhashes_b)
    if min(la, lb) < MIN_COVER_SHEET_PAGES:
        return False, False, 0
    if la == lb + 1:
        if _hashes_within_tolerance(dhashes_a[1:], dhashes_b, max_bit_diff):
            return True, True, 1
    elif lb == la + 1:
        if _hashes_within_tolerance(dhashes_a, dhashes_b[1:], max_bit_diff):
            return True, True, 2
    return False, False, 0


def visual_pages_match(
    dhashes_a: list[int],
    dhashes_b: list[int],
    max_bit_diff: int = 20,
    allow_cover_sheet: bool = True,
) -> bool:
    """Return True if visual dHash sequences match (including cover-sheet tolerance when enabled)."""
    matched, _, _ = visual_pages_match_detail(
        dhashes_a,
        dhashes_b,
        max_bit_diff=max_bit_diff,
        allow_cover_sheet=allow_cover_sheet,
    )
    return matched


def text_containment_similarity(shingles_a: set[int], shingles_b: set[int]) -> float:
    if not shingles_a or not shingles_b:
        return 0.0
    smaller = min(len(shingles_a), len(shingles_b))
    if smaller < MIN_SHINGLES_FOR_SIM:
        return 0.0
    return len(shingles_a & shingles_b) / smaller


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, x: int, y: int) -> bool:
        rx, ry = self.find(x), self.find(y)
        if rx != ry:
            self.parent[ry] = rx
            return True
        return False


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
    except OSError:
        return True
    return False


def _discover_candidate_files(
    folder: Path,
    allowed_exts: set[str],
    ignore_manager: IgnoreManager | None,
) -> tuple[list[tuple[Path, str, str, int, int]], dict[int, int]]:
    """Safely walk ``folder`` without following symlinks/junctions, pruning ignored dirs early."""
    candidate_files: list[tuple[Path, str, str, int, int]] = []
    size_counts: dict[int, int] = defaultdict(int)
    root_resolved = folder.resolve()
    seen_dirs: set[tuple[int, int]] = set()

    for dirpath, dirnames, filenames in os.walk(folder, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        try:
            dir_st = current_dir.stat()
            dir_key = (dir_st.st_dev, dir_st.st_ino)
            if dir_key != (0, 0) and dir_key in seen_dirs:
                dirnames[:] = []
                continue
            if dir_key != (0, 0):
                seen_dirs.add(dir_key)
        except OSError:
            dirnames[:] = []
            continue

        # Prune symlinked/junction directories and ignored directories in-place
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = current_dir / dname
            if _is_reparse_or_symlink(dpath):
                continue
            try:
                if not dpath.resolve().is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            if ignore_manager is not None and ignore_manager.should_ignore_dir(dpath, folder):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = current_dir / fname
            ext = fpath.suffix.lower()
            if ext not in allowed_exts:
                continue
            try:
                if _is_reparse_or_symlink(fpath):
                    continue
                resolved = fpath.resolve()
                if not resolved.is_relative_to(root_resolved):
                    continue
                if ignore_manager is not None and ignore_manager.should_ignore_file(fpath, folder):
                    continue
                st = fpath.stat()
                if not os.path.isfile(fpath):
                    continue
                sz = st.st_size
                mtime_ns = st.st_mtime_ns
                cpath = canonicalize_path(fpath)
                cat_id = EXT_TO_CAT[ext]
                candidate_files.append((fpath, cpath, cat_id, sz, mtime_ns))
                size_counts[sz] += 1
            except OSError:
                continue

    return candidate_files, size_counts


def scan_files_multiformat(
    folder: Path,
    selected_cat_ids: set[str],
    progress_callback=None,
    cache: FingerprintCache | None = None,
    ignore_manager: IgnoreManager | None = None,
    use_cache: bool = True,
    max_workers: int | None = None,
) -> list[dict]:
    """Scan ``folder`` for duplicate files across selected categories."""
    allowed_exts: set[str] = set()
    for cat in FILE_CATEGORIES:
        if cat["id"] in selected_cat_ids:
            allowed_exts.update(cat["exts"])

    if not allowed_exts:
        return []

    if ignore_manager is None:
        ignore_manager = IgnoreManager(target_folder=folder)

    candidate_files, size_counts = _discover_candidate_files(folder, allowed_exts, ignore_manager)

    eligible: list[tuple[Path, str, str, int, int, bool]] = []
    for fpath, cpath, cat_id, sz, mtime_ns in candidate_files:
        if cat_id in {"MED", "ARC"} and size_counts[sz] < 2:
            continue
        need_bhash = size_counts[sz] > 1
        eligible.append((fpath, cpath, cat_id, sz, mtime_ns, need_bhash))

    total = len(eligible)
    if total < 2:
        return []

    owns_cache = False
    active_cache: FingerprintCache | None = cache
    if active_cache is None and use_cache:
        active_cache = FingerprintCache()
        owns_cache = True

    records: list[dict] = []
    newly_computed: list[dict] = []
    tasks_to_run: list[tuple[str, str, bool, int, int]] = []

    try:
        cached_map: dict[str, dict] = {}
        if active_cache is not None:
            lookup_keys = [(cpath, sz, mtime_ns) for _, cpath, _, sz, mtime_ns, _ in eligible]
            cached_map = active_cache.get_batch(lookup_keys)

        completed_count = 0
        for fpath, cpath, cat_id, sz, mtime_ns, need_bhash in eligible:
            hit = cached_map.get(cpath)
            if hit is not None and hit.get("cat") == cat_id:
                hit["path"] = fpath  # Preserve path relative to target folder
                needs_cache_update = False
                if need_bhash and not hit.get("b_hash"):
                    try:
                        hit["b_hash"] = compute_binary_hash(fpath)
                        needs_cache_update = True
                    except OSError:
                        tasks_to_run.append((str(fpath), cat_id, need_bhash, sz, mtime_ns))
                        continue
                if len(hit.get("shingles") or set()) >= MIN_SHINGLES_FOR_SIM and not hit.get("minhash_sig"):
                    hit["minhash_sig"] = compute_minhash_signature(hit["shingles"])
                    needs_cache_update = True
                records.append(hit)
                if needs_cache_update:
                    newly_computed.append(hit)
                completed_count += 1
            else:
                tasks_to_run.append((str(fpath), cat_id, need_bhash, sz, mtime_ns))

        if progress_callback:
            progress_callback(completed_count, total)

        if tasks_to_run:
            workers = max_workers if max_workers is not None else min(8, os.cpu_count() or 4)
            update_step = 1 if total <= 25 else 5
            if workers <= 1 or len(tasks_to_run) == 1:
                for t in tasks_to_run:
                    res = extract_file_fingerprint(t)
                    completed_count += 1
                    if progress_callback and (
                        completed_count == 1
                        or completed_count % update_step == 0
                        or completed_count == total
                    ):
                        progress_callback(completed_count, total)
                    if res:
                        records.append(res)
                        newly_computed.append(res)
            else:
                with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as executor:
                    futures = [executor.submit(extract_file_fingerprint, t) for t in tasks_to_run]
                    for fut in concurrent.futures.as_completed(futures):
                        completed_count += 1
                        if progress_callback and (
                            completed_count == 1
                            or completed_count % update_step == 0
                            or completed_count == total
                        ):
                            progress_callback(completed_count, total)
                        res = fut.result()
                        if res:
                            records.append(res)
                            newly_computed.append(res)

        if active_cache is not None:
            if newly_computed:
                active_cache.put_batch(newly_computed)
            active_cache.prune_missing(max_check=500)
    finally:
        if owns_cache and active_cache is not None:
            active_cache.close()

    return cluster_duplicate_records(records, ignore_manager=ignore_manager)


def cluster_duplicate_records(
    records: list[dict],
    ignore_manager: IgnoreManager | None = None,
) -> list[dict]:
    """Run the 5-tier deduplication engine on extracted fingerprint records."""
    n = len(records)
    if n < 2:
        return []

    uf = UnionFind(n)
    pair_reasons: dict[tuple[int, int], str] = {}
    cover_sheet_indices: set[int] = set()

    def link(i: int, j: int, code: str) -> bool:
        if ignore_manager is not None and ignore_manager.is_pair_whitelisted(records[i], records[j]):
            return False
        if uf.union(i, j):
            pair_reasons[(min(i, j), max(i, j))] = code
            return True
        return False

    # Tier 1: Exact Binary Hash
    by_bhash: dict[str, list[int]] = defaultdict(list)
    for idx, r in enumerate(records):
        if r.get("b_hash"):
            by_bhash[r["b_hash"]].append(idx)
    for idxs in by_bhash.values():
        if len(idxs) < 2:
            continue
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    link(i, j, "HASH-100")

    # Tier 2: Canonical DOI Match
    by_doi: dict[str, list[int]] = defaultdict(list)
    for idx, r in enumerate(records):
        if r.get("doi"):
            by_doi[r["doi"]].append(idx)
    for idxs in by_doi.values():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    sim = text_containment_similarity(records[i]["shingles"], records[j]["shingles"])
                    if sim >= DOI_SIMILARITY_THRESHOLD or (
                        not records[i]["shingles"] and not records[j]["shingles"]
                    ):
                        link(i, j, "DOI-MATC")

    # Tier 3: Normalized Text Content Hash
    by_thash: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, r in enumerate(records):
        if r.get("text_hash"):
            by_thash[(r["cat"], r["text_hash"])].append(idx)
    for idxs in by_thash.values():
        if len(idxs) < 2:
            continue
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    link(i, j, "CONT-TXT")

    # Tier 4: Visual Perceptual Hamming Match (including PDF VIS-COVR cover-sheet tolerance)
    img_idxs: list[int] = []
    pdf_by_pages: dict[int, list[int]] = defaultdict(list)
    for idx, r in enumerate(records):
        if not r.get("page_dhashes"):
            continue
        if r["cat"] == "IMG":
            img_idxs.append(idx)
        elif r["cat"] == "PDF":
            pcount = r.get("pages", len(r["page_dhashes"]))
            if pcount <= 0:
                pcount = len(r["page_dhashes"])
            pdf_by_pages[pcount].append(idx)

    # 4a: Images (exact 1-frame dHash)
    for a in range(len(img_idxs)):
        for b in range(a + 1, len(img_idxs)):
            i, j = img_idxs[a], img_idxs[b]
            if uf.find(i) != uf.find(j):
                matched, _, _ = visual_pages_match_detail(
                    records[i]["page_dhashes"],
                    records[j]["page_dhashes"],
                    max_bit_diff=VISUAL_HAMMING_TOLERANCE_IMG,
                    allow_cover_sheet=False,
                )
                if matched:
                    link(i, j, "VIS-HAMM")

    # 4b: PDFs with identical page counts
    for pcount, idxs in pdf_by_pages.items():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    matched, _, _ = visual_pages_match_detail(
                        records[i]["page_dhashes"],
                        records[j]["page_dhashes"],
                        max_bit_diff=VISUAL_HAMMING_TOLERANCE_PDF,
                        allow_cover_sheet=False,
                        pages_a=pcount,
                        pages_b=pcount,
                    )
                    if matched:
                        link(i, j, "VIS-HAMM")

    # 4c: PDFs differing by 1 page (cover-sheet tolerance: N vs N+1, min >= 3)
    for pcount in sorted(pdf_by_pages.keys()):
        if pcount < MIN_COVER_SHEET_PAGES or (pcount + 1) not in pdf_by_pages:
            continue
        shorter_idxs = pdf_by_pages[pcount]
        longer_idxs = pdf_by_pages[pcount + 1]
        for i in shorter_idxs:
            for j in longer_idxs:
                if uf.find(i) != uf.find(j):
                    matched, is_cover, cover_side = visual_pages_match_detail(
                        records[i]["page_dhashes"],
                        records[j]["page_dhashes"],
                        max_bit_diff=VISUAL_HAMMING_TOLERANCE_PDF,
                        allow_cover_sheet=True,
                        pages_a=pcount,
                        pages_b=pcount + 1,
                    )
                    if matched and is_cover:
                        if link(i, j, "VIS-COVR"):
                            cover_sheet_indices.add(j if cover_side == 2 else i)

    # Tier 5: O(N) MinHash LSH Fuzzy N-Gram Text Containment
    by_cat_shingles: dict[str, list[int]] = defaultdict(list)
    for idx, r in enumerate(records):
        if len(r.get("shingles") or set()) >= MIN_SHINGLES_FOR_SIM:
            by_cat_shingles[r["cat"]].append(idx)

    for idxs in by_cat_shingles.values():
        if len(idxs) < 2:
            continue
        lsh = MinHashLSHIndex()
        for idx in idxs:
            sig = records[idx].get("minhash_sig")
            if not sig:
                sig = compute_minhash_signature(records[idx]["shingles"])
                records[idx]["minhash_sig"] = sig
            lsh.add(idx, sig)

        for i, j in lsh.candidate_pairs(component_fn=uf.find):
            if uf.find(i) != uf.find(j):
                sim = text_containment_similarity(records[i]["shingles"], records[j]["shingles"])
                if sim >= SHINGLE_SIMILARITY_THRESHOLD:
                    link(i, j, f"SIM-{int(sim * 100):02d}%")

    clusters: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        clusters[uf.find(idx)].append(idx)

    duplicate_groups: list[dict] = []
    for root_idx, member_idxs in clusters.items():
        if len(member_idxs) <= 1:
            continue
        member_idxs.sort(
            key=lambda idx: (
                -records[idx]["quality_score"],
                idx in cover_sheet_indices,
                bool(re.search(r"(_\d+|\(\d+\)|copy)", records[idx]["path"].stem, re.I)),
                len(records[idx]["path"].name),
                records[idx].get("mtime_ns", 0),
            )
        )
        codes = [code for (x, _y), code in pair_reasons.items() if uf.find(x) == root_idx]
        best_code = codes[0] if codes else "DUP-FILE"
        duplicate_groups.append(
            {
                "code": best_code,
                "items": [
                    {
                        "path": records[i]["path"],
                        "canonical_path": records[i].get("canonical_path") or canonicalize_path(records[i]["path"]),
                        "cat": records[i]["cat"],
                        "ext": records[i].get("ext", records[i]["path"].suffix.lower()),
                        "size": records[i]["size"],
                        "mtime_ns": records[i].get("mtime_ns", 0),
                        "b_hash": records[i].get("b_hash"),
                        "text_hash": records[i].get("text_hash"),
                        "doi": records[i].get("doi"),
                        "pages": records[i].get("pages", -1),
                        "quality_score": records[i].get("quality_score", 0),
                        "stage_label": records[i]["stage_label"],
                        "preview_text": records[i].get("preview_text", ""),
                    }
                    for i in member_idxs
                ],
            }
        )

    return duplicate_groups
