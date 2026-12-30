"""Byte formatting and timestamped audit report export (.csv and .txt)."""

import csv
import os
import re
from datetime import datetime
from pathlib import Path

from file_sift import __app_name__, __version__
from file_sift.extractors import compute_binary_hash

_SAFE_TIMESTAMP_RE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")

REPORT_COLUMNS = [
    "Group_ID",
    "Category",
    "Match_Code",
    "Stage_Info",
    "Action",
    "Size_Bytes",
    "SHA256",
    "Full_Path",
]


def format_bytes(num_bytes: int) -> str:
    """Format a byte count cleanly (B, KB, MB, GB)."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def _resolve_row_sha256(row: dict, compute_missing: bool) -> str:
    existing = row.get("b_hash")
    if existing:
        return existing
    if not compute_missing:
        return ""
    fpath = row.get("path")
    if fpath is None:
        return ""
    try:
        digest = compute_binary_hash(Path(fpath))
        row["b_hash"] = digest
        return digest
    except OSError:
        return ""


def _build_report_records(
    rows: list[dict],
    compute_missing_hashes: bool,
    progress_callback=None,
) -> list[dict]:
    out: list[dict] = []
    total = len(rows)
    for idx, r in enumerate(rows, start=1):
        fpath = Path(r["path"])
        size_bytes = r.get("size_bytes")
        if size_bytes is None:
            try:
                size_bytes = fpath.stat().st_size
            except OSError:
                size_bytes = 0
        sha = _resolve_row_sha256(r, compute_missing_hashes)
        out.append(
            {
                "Group_ID": r["grp_num"],
                "Category": r["cat"],
                "Match_Code": r["code"],
                "Stage_Info": r["stage_label"],
                "Action": r["action"],
                "Size_Bytes": int(size_bytes),
                "SHA256": sha,
                "Full_Path": str(fpath),
            }
        )
        if progress_callback is not None:
            progress_callback(idx, total, fpath.name)
    return out


def _open_exclusive_write(dest: Path, newline: str | None = None):
    """Open a new report file exclusively without following symlinks (prevents symlink overwrite)."""
    if dest.is_symlink():
        raise OSError(f"Refusing to overwrite symbolic link: {dest}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(dest), flags, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8", newline=newline)


def _write_csv(dest: Path, records: list[dict]) -> None:
    with _open_exclusive_write(dest, newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=REPORT_COLUMNS)
        writer.writeheader()
        writer.writerows(records)


def _write_txt(dest: Path, records: list[dict], ts_label: str) -> None:
    keep_count = sum(1 for r in records if r["Action"] == "KEEP")
    trash_count = sum(1 for r in records if r["Action"] == "TRASH")
    reclaim_bytes = sum(r["Size_Bytes"] for r in records if r["Action"] == "TRASH")

    lines = [
        f"{__app_name__} v{__version__} - DUPLICATE AUDIT REPORT ({ts_label})",
        "=" * 110,
        f"TOTAL RECORDS : {len(records)}  |  KEEP: {keep_count}  |  TRASH: {trash_count}  |  RECLAIMABLE: {format_bytes(reclaim_bytes)} ({reclaim_bytes} bytes)",
        "=" * 110,
        f"{'GRP':<6} {'CAT':<5} {'MATCH':<9} {'STAGE':<10} {'ACTION':<7} {'SIZE_BYTES':>12}  {'SHA256':<16}  FULL_PATH",
        "-" * 110,
    ]
    for rec in records:
        sha_short = (rec["SHA256"][:16] if rec["SHA256"] else "N/A").ljust(16)
        lines.append(
            f"{rec['Group_ID']:<6} {rec['Category']:<5} {rec['Match_Code']:<9} "
            f"{rec['Stage_Info']:<10} {rec['Action']:<7} {rec['Size_Bytes']:>12}  "
            f"{sha_short}  {rec['Full_Path']}"
        )
    lines.append("-" * 110)
    with _open_exclusive_write(dest) as fh:
        fh.write("\n".join(lines) + "\n")


def export_audit_report(
    rows: list[dict],
    output_dir: Path,
    fmt: str = "csv",
    timestamp: str | None = None,
    compute_missing_hashes: bool = True,
    progress_callback=None,
) -> list[Path]:
    """Export review-table rows to timestamped CSV and/or TXT audit report files."""
    fmt_clean = fmt.lower().strip()
    if fmt_clean not in {"csv", "txt", "both"}:
        raise ValueError(f"Unsupported report format: {fmt}")

    target_dir = Path(output_dir).resolve()
    if not target_dir.is_dir():
        raise ValueError(f"Output directory does not exist: {output_dir}")

    ts = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    if not _SAFE_TIMESTAMP_RE.match(ts):
        raise ValueError(f"Invalid report timestamp token: {ts!r}")
    records = _build_report_records(
        rows,
        compute_missing_hashes=compute_missing_hashes,
        progress_callback=progress_callback,
    )
    written: list[Path] = []

    if fmt_clean in {"csv", "both"}:
        csv_path = target_dir / f"file-sift-report-{ts}.csv"
        _write_csv(csv_path, records)
        written.append(csv_path)

    if fmt_clean in {"txt", "both"}:
        txt_path = target_dir / f"file-sift-report-{ts}.txt"
        _write_txt(txt_path, records, ts_label=ts)
        written.append(txt_path)

    return written
