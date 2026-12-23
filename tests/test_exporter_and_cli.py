"""Tests for audit report export (.csv / .txt), reclaimable byte counter, and CLI argument handling."""

import csv
from pathlib import Path

import pytest

from file_sift import cli
from file_sift.exporter import REPORT_COLUMNS, export_audit_report, format_bytes
from file_sift.extractors import compute_binary_hash
from file_sift.ui import compute_reclaimable_bytes


def test_format_bytes_and_reclaimable_counter():
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MB"
    assert format_bytes(2 * 1024 * 1024 * 1024) == "2.00 GB"

    rows = [
        {"action": "KEEP", "size_bytes": 100_000},
        {"action": "TRASH", "size_bytes": 250_000},
        {"action": "TRASH", "size_bytes": 50_000},
    ]
    assert compute_reclaimable_bytes(rows) == 300_000


def test_export_audit_report_csv_and_txt(tmp_path: Path):
    f1 = tmp_path / "doc_keep.txt"
    f2 = tmp_path / "doc_trash.txt"
    f1.write_text("Primary document content", encoding="utf-8")
    f2.write_text("Duplicate document content to trash", encoding="utf-8")

    rows = [
        {
            "grp_num": "G001",
            "cat": "DOC",
            "code": "CONT-TXT",
            "stage_label": "DOC-TXT",
            "action": "KEEP",
            "size_bytes": f1.stat().st_size,
            "b_hash": None,  # Verify on-demand SHA-256 computation
            "path": f1,
        },
        {
            "grp_num": "G001",
            "cat": "DOC",
            "code": "CONT-TXT",
            "stage_label": "DOC-TXT",
            "action": "TRASH",
            "size_bytes": f2.stat().st_size,
            "b_hash": compute_binary_hash(f2),
            "path": f2,
        },
    ]

    progress_events: list[tuple[int, int, str]] = []
    written = export_audit_report(
        rows,
        tmp_path,
        fmt="both",
        timestamp="20261127-120000",
        progress_callback=lambda curr, total, fname: progress_events.append((curr, total, fname)),
    )
    assert len(written) == 2
    assert progress_events == [(1, 2, "doc_keep.txt"), (2, 2, "doc_trash.txt")]
    csv_path = tmp_path / "file-sift-report-20261127-120000.csv"
    txt_path = tmp_path / "file-sift-report-20261127-120000.txt"
    assert csv_path in written and txt_path in written

    # Validate CSV headers, values, SHA256, and byte totals
    with open(csv_path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == REPORT_COLUMNS
        csv_rows = list(reader)

    assert len(csv_rows) == 2
    assert csv_rows[0]["Group_ID"] == "G001"
    assert csv_rows[0]["Action"] == "KEEP"
    assert int(csv_rows[0]["Size_Bytes"]) == f1.stat().st_size
    assert csv_rows[0]["SHA256"] == compute_binary_hash(f1)
    assert csv_rows[0]["Full_Path"] == str(f1)

    assert csv_rows[1]["Action"] == "TRASH"
    assert int(csv_rows[1]["Size_Bytes"]) == f2.stat().st_size
    assert csv_rows[1]["SHA256"] == compute_binary_hash(f2)

    # Validate TXT summary
    txt_body = txt_path.read_text(encoding="utf-8")
    assert "DUPLICATE AUDIT REPORT (20261127-120000)" in txt_body
    assert "KEEP: 1  |  TRASH: 1" in txt_body
    assert f"({f2.stat().st_size} bytes)" in txt_body
    assert str(f2) in txt_body


def test_cli_validation_errors(tmp_path: Path, capsys):
    with pytest.raises(SystemExit) as exc_bad_type:
        cli.entry_point([str(tmp_path), "-t", "UNKNOWN_FMT"])
    assert exc_bad_type.value.code == 1
    assert "Unknown file type(s)" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_bad_dir:
        cli.entry_point([str(tmp_path / "does_not_exist_dir")])
    assert exc_bad_dir.value.code == 1
    assert "Directory not found" in capsys.readouterr().err
