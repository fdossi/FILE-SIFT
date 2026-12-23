"""CLI entry point for FILE-SIFT (preserves file_sift.cli:entry_point and public exports)."""

import argparse
import curses
import multiprocessing
import os
import sys
from pathlib import Path

from file_sift import __app_name__, __version__
from file_sift.cache import FingerprintCache
from file_sift.config import EXT_TO_CAT, FILE_CATEGORIES, get_platform_banner_tag
from file_sift.extractors import (
    build_shingle_set,
    classify_pdf_stage,
    compute_binary_hash,
    compute_dhash_int,
    extract_doi,
    extract_file_fingerprint,
    normalize_text_clean,
)
from file_sift.ignores import IgnoreManager
from file_sift.scanner import (
    UnionFind,
    scan_files_multiformat,
    text_containment_similarity,
    visual_pages_match,
)
from file_sift.ui import (
    FileSiftReviewScreen,
    prompt_directory_cobol,
    prompt_filetypes_cobol,
    run_tui,
    show_no_duplicates_screen,
)

__all__ = [
    "EXT_TO_CAT",
    "FILE_CATEGORIES",
    "FileSiftReviewScreen",
    "UnionFind",
    "build_shingle_set",
    "classify_pdf_stage",
    "compute_binary_hash",
    "compute_dhash_int",
    "entry_point",
    "extract_doi",
    "extract_file_fingerprint",
    "get_platform_banner_tag",
    "normalize_text_clean",
    "prompt_directory_cobol",
    "prompt_filetypes_cobol",
    "run_tui",
    "scan_files_multiformat",
    "show_no_duplicates_screen",
    "text_containment_similarity",
    "visual_pages_match",
]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="file-sift",
        description=f"{__app_name__}: Cross-Platform COBOL-Style Intelligent Duplicate File Finder",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Optional directory path to pre-fill or scan immediately",
    )
    parser.add_argument(
        "-t",
        "--types",
        default=None,
        help="Comma-separated file categories to scan immediately (e.g. PDF,IMG,DOC,XLS,PPT,MED,ARC,DAT or ALL)",
    )
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="Clear the persistent SQLite fingerprint cache (~/.file-sift/cache.db)",
    )
    parser.add_argument(
        "--reset-ignores",
        action="store_true",
        help="Clear saved false-positive pair whitelists in ~/.file-sift/ignore.json",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def entry_point(argv: list[str] | None = None) -> None:
    # Required for PyInstaller Windows .exe when using ProcessPoolExecutor
    multiprocessing.freeze_support()

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    ran_maintenance = False
    if args.clear_cache:
        with FingerprintCache() as cache:
            removed = cache.clear()
        print(f"FILE-SIFT: Cleared {removed} cached fingerprint(s) from {cache.db_path}")
        ran_maintenance = True

    if args.reset_ignores:
        mgr = IgnoreManager()
        cleared = mgr.reset_whitelists()
        print(f"FILE-SIFT: Reset {cleared} saved whitelist pair(s) in {mgr.global_path}")
        ran_maintenance = True

    if ran_maintenance and args.path is None and args.types is None:
        return

    initial_folder = None
    if args.path:
        p = Path(os.path.expanduser(args.path)).resolve()
        if p.is_dir():
            initial_folder = p
        else:
            print(f"ERR: Directory not found -> {args.path}", file=sys.stderr)
            sys.exit(1)

    initial_cats = None
    if args.types:
        valid_ids = {c["id"] for c in FILE_CATEGORIES}
        tokens = {tok.strip().upper() for tok in args.types.split(",") if tok.strip()}
        if "ALL" in tokens:
            initial_cats = valid_ids
        else:
            invalid = tokens - valid_ids
            if invalid:
                print(
                    f"ERR: Unknown file type(s): {', '.join(sorted(invalid))}. Valid: {', '.join(sorted(valid_ids))}",
                    file=sys.stderr,
                )
                sys.exit(1)
            initial_cats = tokens

    curses.wrapper(run_tui, initial_folder, initial_cats)
