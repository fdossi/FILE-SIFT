"""Tests for .filesiftignore, persistent whitelists, [K] directory rule, mocked send2trash & security."""

import os
import re
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from file_sift import cli, ui
from file_sift.exporter import export_audit_report
from file_sift.extractors import _extract_docx_text_safe, extract_xml_zip_text
from file_sift.ignores import IgnoreManager
from file_sift.scanner import scan_files_multiformat


def test_filesiftignore_and_default_dir_exclusions(tmp_path: Path):
    # Ignored by default: .git, node_modules, __pycache__, .venv
    for dname in (".git", "node_modules", "__pycache__", ".venv"):
        d = tmp_path / dname
        d.mkdir()
        (d / "dup.txt").write_text("identical duplicate payload " * 10, encoding="utf-8")

    # Local .filesiftignore rules
    (tmp_path / ".filesiftignore").write_text(
        "# Comment line\nignored_dir/\n*.draft.txt\n",
        encoding="utf-8",
    )
    ign_dir = tmp_path / "ignored_dir"
    ign_dir.mkdir()
    (ign_dir / "dup.txt").write_text("identical duplicate payload " * 10, encoding="utf-8")
    (tmp_path / "skip.draft.txt").write_text("identical duplicate payload " * 10, encoding="utf-8")

    # Active files
    f1 = tmp_path / "keep1.txt"
    f2 = tmp_path / "keep2.txt"
    f1.write_text("identical duplicate payload " * 10, encoding="utf-8")
    f2.write_text("identical duplicate payload " * 10, encoding="utf-8")

    ign = IgnoreManager(target_folder=tmp_path, global_path=tmp_path / "global_ignore.json")
    groups = scan_files_multiformat(tmp_path, {"DOC"}, use_cache=False, ignore_manager=ign, max_workers=1)
    assert len(groups) == 1
    assert {it["path"] for it in groups[0]["items"]} == {f1, f2}


def test_persistent_pair_whitelist_and_reset_ignores(tmp_path: Path, monkeypatch, capsys):
    global_ignore = tmp_path / "ignore.json"
    scan_dir = tmp_path / "files"
    scan_dir.mkdir()

    f1 = scan_dir / "a.txt"
    f2 = scan_dir / "b.txt"
    f1.write_text("Duplicate test content for whitelisting " * 5, encoding="utf-8")
    f2.write_text("Duplicate test content for whitelisting " * 5, encoding="utf-8")

    ign = IgnoreManager(target_folder=scan_dir, global_path=global_ignore)
    groups = scan_files_multiformat(scan_dir, {"DOC"}, use_cache=False, ignore_manager=ign, max_workers=1)
    assert len(groups) == 1

    # Whitelist the group permanently
    added = ign.add_whitelisted_group(groups[0]["items"])
    assert added == 1

    # Reload IgnoreManager from disk -> group must NOT appear
    ign_reloaded = IgnoreManager(target_folder=scan_dir, global_path=global_ignore)
    groups_after = scan_files_multiformat(
        scan_dir, {"DOC"}, use_cache=False, ignore_manager=ign_reloaded, max_workers=1
    )
    assert groups_after == []

    # Reset via CLI flag --reset-ignores
    monkeypatch.setattr(cli, "IgnoreManager", lambda: IgnoreManager(global_path=global_ignore))
    cli.entry_point(["--reset-ignores"])
    assert "Reset" in capsys.readouterr().out

    # Reload -> duplicate is detected again
    ign_final = IgnoreManager(target_folder=scan_dir, global_path=global_ignore)
    groups_final = scan_files_multiformat(
        scan_dir, {"DOC"}, use_cache=False, ignore_manager=ign_final, max_workers=1
    )
    assert len(groups_final) == 1


def test_directory_level_keep_rule_k_key(tmp_path: Path):
    dir_master = tmp_path / "master"
    dir_backup = tmp_path / "backup"
    dir_other = tmp_path / "other"
    for d in (dir_master, dir_backup, dir_other):
        d.mkdir()

    rows = [
        # Group G001: has master + backup -> should keep master, trash backup
        {"grp_num": "G001", "path": dir_backup / "doc1.pdf", "action": "KEEP"},
        {"grp_num": "G001", "path": dir_master / "doc1.pdf", "action": "TRASH"},
        # Group G002: ignored group -> must remain untouched
        {"grp_num": "G002", "path": dir_backup / "doc2.pdf", "action": "KEEP"},
        {"grp_num": "G002", "path": dir_master / "doc2.pdf", "action": "KEEP"},
        # Group G003: no member in master -> must remain untouched
        {"grp_num": "G003", "path": dir_backup / "doc3.pdf", "action": "KEEP"},
        {"grp_num": "G003", "path": dir_other / "doc3.pdf", "action": "TRASH"},
        # Group G004: two copies in master + one in other -> keep both in master, trash other
        {"grp_num": "G004", "path": dir_other / "doc4.pdf", "action": "KEEP"},
        {"grp_num": "G004", "path": dir_master / "doc4_a.pdf", "action": "TRASH"},
        {"grp_num": "G004", "path": dir_master / "doc4_b.pdf", "action": "TRASH"},
    ]

    updated = ui.apply_directory_keep_rule(rows, dir_master, ignored_groups={"G002"})
    assert updated == 2

    # G001 flipped to keep master
    assert rows[0]["action"] == "TRASH"
    assert rows[1]["action"] == "KEEP"
    # G002 ignored -> unchanged
    assert rows[2]["action"] == "KEEP"
    assert rows[3]["action"] == "KEEP"
    # G003 unaffected -> unchanged
    assert rows[4]["action"] == "KEEP"
    assert rows[5]["action"] == "TRASH"
    # G004 flipped to keep master copies and trash other
    assert rows[6]["action"] == "TRASH"
    assert rows[7]["action"] == "KEEP"
    assert rows[8]["action"] == "KEEP"


def test_mocked_send2trash_never_deletes_keep_files(tmp_path: Path):
    keep_f = tmp_path / "keep_me.pdf"
    trash_f1 = tmp_path / "trash_1.pdf"
    trash_f2 = tmp_path / "trash_2.pdf"
    for f in (keep_f, trash_f1, trash_f2):
        f.write_text("data", encoding="utf-8")

    rows = [
        {"grp_num": "G001", "path": keep_f, "action": "KEEP", "size_bytes": 4},
        {"grp_num": "G001", "path": trash_f1, "action": "TRASH", "size_bytes": 4},
        {"grp_num": "G002", "path": trash_f2, "action": "TRASH", "size_bytes": 4},
    ]

    mock_trash = MagicMock()
    deleted, errors, remaining = ui.trash_marked_files(rows, trash_fn=mock_trash)

    assert deleted == 2
    assert errors == 0
    assert len(remaining) == 1
    assert remaining[0]["path"] == keep_f

    called_paths = [call.args[0] for call in mock_trash.call_args_list]
    assert os.path.normpath(str(trash_f1)) in called_paths
    assert os.path.normpath(str(trash_f2)) in called_paths
    assert os.path.normpath(str(keep_f)) not in called_paths


def test_format_progress_bar_and_trash_progress_callback(tmp_path: Path):
    assert ui.format_progress_bar(0, 10, width=10) == "[----------]   0.0%"
    assert ui.format_progress_bar(5, 10, width=10) == "[#####-----]  50.0%"
    assert ui.format_progress_bar(10, 10, width=10) == "[##########] 100.0%"
    assert ui.format_progress_bar(0, 0, width=10) == "[----------]   0.0%"
    assert ui.format_progress_bar(15, 10, width=10) == "[##########] 100.0%"

    keep_f = tmp_path / "keep.md"
    f1 = tmp_path / "dup1.md"
    f2 = tmp_path / "dup2_fail.md"
    f3 = tmp_path / "dup3.md"
    for f in (keep_f, f1, f2, f3):
        f.write_text("payload", encoding="utf-8")

    rows = [
        {"grp_num": "G001", "path": keep_f, "action": "KEEP", "size_bytes": 100},
        {"grp_num": "G001", "path": f1, "action": "TRASH", "size_bytes": 1000},
        {"grp_num": "G002", "path": f2, "action": "TRASH", "size_bytes": 2000},
        {"grp_num": "G002", "path": f3, "action": "TRASH", "size_bytes": 3000},
    ]

    def flaky_trash(path_str: str) -> None:
        if path_str.endswith("dup2_fail.md"):
            raise OSError("locked file")

    events: list[tuple[int, int, str, int, int, int]] = []
    deleted, errors, remaining = ui.trash_marked_files(
        rows,
        trash_fn=flaky_trash,
        progress_callback=lambda *args: events.append(args),
    )

    assert deleted == 2
    assert errors == 1
    assert [r["path"] for r in remaining] == [keep_f, f2]
    # Before and after each of the 3 TRASH files (KEEP is skipped)
    assert events == [
        (0, 3, "dup1.md", 0, 0, 0),
        (1, 3, "dup1.md", 1, 0, 1000),
        (1, 3, "dup2_fail.md", 1, 0, 1000),
        (2, 3, "dup2_fail.md", 1, 1, 1000),
        (2, 3, "dup3.md", 1, 1, 1000),
        (3, 3, "dup3.md", 2, 1, 4000),
    ]


def test_security_no_unsafe_deserialization_or_permanent_delete():
    src_dir = Path(__file__).resolve().parent.parent / "src" / "file_sift"
    forbidden_patterns = [
        re.compile(r"\bimport\s+pickle\b"),
        re.compile(r"\bimport\s+marshal\b"),
        re.compile(r"\byaml\.load\b"),
        re.compile(r"\beval\s*\("),
        re.compile(r"\bexec\s*\("),
        re.compile(r"\bos\.remove\s*\("),
        re.compile(r"\bshutil\.rmtree\s*\("),
        re.compile(r"shell\s*=\s*True"),
    ]
    py_files = list(src_dir.glob("*.py"))
    assert len(py_files) >= 8
    for pyf in py_files:
        text = pyf.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert not pat.search(text), f"Forbidden pattern {pat.pattern!r} found in {pyf.name}"


def test_security_open_in_os_viewer_guards_and_subprocess_args(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    outside = tmp_path / "outside"
    base.mkdir()
    outside.mkdir()

    safe_doc = base / "notes.txt"
    safe_doc.write_text("ok", encoding="utf-8")
    evil_exe = base / "payload.exe"
    evil_exe.write_bytes(b"MZ")
    escaped_doc = outside / "secret.txt"
    escaped_doc.write_text("secret", encoding="utf-8")

    # Reject outside-base path traversal
    ok, _ = ui.open_in_os_viewer(escaped_doc, base_folder=base)
    assert ok is False

    # Reject executable extension (.exe not in EXT_TO_CAT)
    ok, _ = ui.open_in_os_viewer(evil_exe, base_folder=base)
    assert ok is False

    # Verify Linux subprocess uses shell=False, list args, DEVNULL
    mock_popen = MagicMock()
    monkeypatch.setattr(ui.platform, "system", lambda: "Linux")
    monkeypatch.setattr(ui.subprocess, "Popen", mock_popen)
    ok, _ = ui.open_in_os_viewer(safe_doc, base_folder=base)
    assert ok is True
    args, kwargs = mock_popen.call_args
    assert args[0] == ["xdg-open", str(safe_doc.resolve())]
    assert kwargs["shell"] is False
    assert kwargs["stdout"] == ui.subprocess.DEVNULL
    assert kwargs["stderr"] == ui.subprocess.DEVNULL


def test_security_zip_bomb_and_xml_entity_rejected(tmp_path: Path):
    # XML entity expansion payload inside .docx
    entity_docx = tmp_path / "entity_bomb.docx"
    with zipfile.ZipFile(entity_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><root>&lol;</root>',
        )
    assert _extract_docx_text_safe(entity_docx) == ""
    assert extract_xml_zip_text(entity_docx, ("word/document",)) == ""

    # Oversized XML member exceeding defensive limit
    big_zip = tmp_path / "oversized.xlsx"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", "<sst>" + ("A" * 2048) + "</sst>")
    assert extract_xml_zip_text(big_zip, ("xl/sharedStrings",), max_single_bytes=512) == ""


def test_security_exporter_rejects_path_traversal_timestamp(tmp_path: Path):
    with pytest.raises(ValueError, match="Invalid report timestamp"):
        export_audit_report([], tmp_path, fmt="csv", timestamp="../../evil")
