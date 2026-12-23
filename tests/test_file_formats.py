"""Tests for Markdown (.md/.markdown/.mdx/.mkd) and expanded multi-format support."""

from pathlib import Path
from unittest.mock import MagicMock

from conftest import make_patterned_image, make_pptx_zip
from file_sift import cli, ui
from file_sift.config import EXT_TO_CAT, FILE_CATEGORIES
from file_sift.scanner import scan_files_multiformat


def _markdown_draft(topic: str, sections: int = 32) -> str:
    templates = [
        f"## {topic} Architecture\nStructured overview of modular pipelines and deterministic caching layers.",
        "Detailed evaluation confirms reproducible deduplication across heterogeneous document collections.",
        "Comparative benchmarks verify linear-time indexing behavior under realistic directory hierarchies.",
        "Operational safeguards enforce trash-only deletion and strict path containment during triage.",
    ]
    blocks = [f"# {topic} Notes\n"]
    for i in range(sections):
        blocks.append(f"### Section {i + 1}\n{templates[i % len(templates)]} Reference token {i * 13 + 5}.\n")
    return "\n".join(blocks)


def test_file_categories_registry_integrity_and_new_extensions():
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    seen_exts: set[str] = set()

    for idx, cat in enumerate(FILE_CATEGORIES, start=1):
        assert cat["key"] == str(idx)
        assert cat["key"] not in seen_keys
        assert cat["id"] not in seen_ids
        seen_keys.add(cat["key"])
        seen_ids.add(cat["id"])

        for ext in cat["exts"]:
            assert ext.startswith(".") and ext == ext.lower()
            assert ext not in seen_exts, f"Duplicate extension {ext!r} across categories"
            seen_exts.add(ext)
            assert EXT_TO_CAT[ext] == cat["id"]

    assert {"PDF", "IMG", "DOC", "XLS", "PPT", "MED", "ARC", "DAT"} == seen_ids

    # Spot-check Markdown & newly added extensions across categories
    expected_mappings = {
        ".md": "DOC",
        ".markdown": "DOC",
        ".mdx": "DOC",
        ".mkd": "DOC",
        ".rst": "DOC",
        ".tex": "DOC",
        ".org": "DOC",
        ".adoc": "DOC",
        ".bib": "DOC",
        ".ris": "DOC",
        ".tsv": "XLS",
        ".pps": "PPT",
        ".ppsx": "PPT",
        ".jfif": "IMG",
        ".ico": "IMG",
        ".webm": "MED",
        ".ogg": "MED",
        ".opus": "MED",
        ".m4v": "MED",
        ".zst": "ARC",
        ".bz2": "ARC",
        ".xz": "ARC",
        ".iso": "ARC",
        ".cbz": "ARC",
        ".azw3": "ARC",
        ".json": "DAT",
        ".jsonl": "DAT",
        ".yaml": "DAT",
        ".yml": "DAT",
        ".toml": "DAT",
        ".xml": "DAT",
        ".ini": "DAT",
        ".cfg": "DAT",
        ".sql": "DAT",
    }
    for ext, expected_cat in expected_mappings.items():
        assert EXT_TO_CAT.get(ext) == expected_cat


def test_markdown_exact_normalized_fuzzy_and_triage(tmp_path: Path):
    master = tmp_path / "vault"
    backup = tmp_path / "backup"
    master.mkdir()
    backup.mkdir()

    # 1) Exact binary duplicate (.md)
    exact_text = "# Daily Log\n\nExact identical markdown content for binary hash verification.\n"
    md_exact_a = master / "log.md"
    md_exact_b = backup / "log_copy.md"
    md_exact_a.write_text(exact_text, encoding="utf-8")
    md_exact_b.write_text(exact_text, encoding="utf-8")

    # 2) Normalized text match across .md and .markdown (different whitespace & punctuation)
    md_norm_a = master / "guide.md"
    md_norm_b = backup / "guide.markdown"
    md_norm_a.write_text(
        "# Installation Guide\n\nRun `pip install file-sift`, then invoke `file-sift` on your workspace.\n",
        encoding="utf-8",
    )
    md_norm_b.write_text(
        "Installation Guide\n\n\nRun pip install file sift then invoke file sift on your workspace!!!   \n",
        encoding="utf-8",
    )

    # 3) Fuzzy MinHash LSH match between .md and .mdx revised drafts
    draft_v1 = _markdown_draft("Hydrology Specification", sections=34)
    lines = draft_v1.splitlines()
    lines[4] = "Updated component notes describing asynchronous worker pools and cache pruning."
    lines[18] = "Revised appendix summarizing cross-platform terminal rendering guarantees."
    draft_v2 = "\n".join(lines) + "\n\n<Callout>Revision 2 published.</Callout>\n"

    md_fuzzy_a = master / "spec_v1.md"
    mdx_fuzzy_b = backup / "spec_v2.mdx"
    md_fuzzy_a.write_text(draft_v1, encoding="utf-8")
    mdx_fuzzy_b.write_text(draft_v2, encoding="utf-8")

    # 4) Unrelated .mkd file must not match anything
    unrelated = master / "recipes.mkd"
    unrelated.write_text(
        "# Sourdough Bread\n\nMix flour, water, salt, and starter. Ferment overnight in a cool pantry.\n" * 6,
        encoding="utf-8",
    )

    groups = scan_files_multiformat(tmp_path, {"DOC"}, use_cache=False, max_workers=1)
    assert len(groups) == 3

    groups_by_paths = {frozenset(it["path"] for it in g["items"]): g for g in groups}

    # Verify exact .md match
    g_exact = groups_by_paths[frozenset({md_exact_a, md_exact_b})]
    assert g_exact["code"] == "HASH-100"
    assert "# Daily Log" in g_exact["items"][0]["preview_text"]

    # Verify .md <-> .markdown CONT-TXT match
    g_norm = groups_by_paths[frozenset({md_norm_a, md_norm_b})]
    assert g_norm["code"] == "CONT-TXT"

    # Verify .md <-> .mdx fuzzy MinHash LSH match
    g_fuzzy = groups_by_paths[frozenset({md_fuzzy_a, mdx_fuzzy_b})]
    assert g_fuzzy["code"].startswith("SIM-")

    # Verify directory keep rule + mocked trash triage on Markdown rows
    rows = []
    for idx, g in enumerate(groups, start=1):
        for f_idx, item in enumerate(g["items"]):
            rows.append(
                {
                    "grp_num": f"G{idx:03d}",
                    "path": item["path"],
                    "action": "KEEP" if f_idx == 0 else "TRASH",
                    "size_bytes": item["size"],
                }
            )

    updated = ui.apply_directory_keep_rule(rows, master)
    assert updated == 3
    for r in rows:
        if r["path"].parent == master:
            assert r["action"] == "KEEP"
        else:
            assert r["action"] == "TRASH"

    mock_trash = MagicMock()
    deleted, errors, remaining = ui.trash_marked_files(rows, trash_fn=mock_trash)
    assert deleted == 3
    assert errors == 0
    assert {r["path"] for r in remaining} == {md_exact_a, md_norm_a, md_fuzzy_a}


def test_expanded_doc_xls_ppt_img_formats(tmp_path: Path):
    # DOC: .tex normalized text match
    t1 = tmp_path / "paper_a.tex"
    t2 = tmp_path / "paper_b.tex"
    t1.write_text(r"\section{Introduction} Experimental results confirm strong convergence across trials.", encoding="utf-8")
    t2.write_text(r"\section{Introduction}   Experimental results confirm strong convergence across trials!  ", encoding="utf-8")

    # XLS: .tsv <-> .csv CONT-TXT match
    x1 = tmp_path / "metrics.csv"
    x2 = tmp_path / "metrics.tsv"
    x1.write_text("region,quarter,revenue,growth\nnorth,q1,125000,14.5\nsouth,q1,98000,11.2\n", encoding="utf-8")
    x2.write_text("region\tquarter\trevenue\tgrowth\nnorth\tq1\t125000\t14.5\nsouth\tq1\t98000\t11.2\n", encoding="utf-8")

    # PPT: .ppsx slide XML extraction match
    p1 = make_pptx_zip(
        tmp_path / "show_a.ppsx",
        ["Keynote Summary Slide", "Multi-format Deduplication Pipeline Overview"],
        extra_comment="c1",
    )
    p2 = make_pptx_zip(
        tmp_path / "show_b.pptx",
        ["Keynote Summary Slide", "Multi-format Deduplication Pipeline Overview"],
        extra_comment="c2-different",
    )

    # IMG: .jfif and .ico Pillow visual dHash match against PNG
    img_png = make_patterned_image(tmp_path / "icon_src.png", size=(128, 128), seed_variant=0, fmt="PNG")
    img_jfif = make_patterned_image(tmp_path / "icon_copy.jfif", size=(128, 128), seed_variant=0, fmt="JPEG", quality=85)
    img_ico = make_patterned_image(tmp_path / "icon_copy.ico", size=(128, 128), seed_variant=0, fmt="ICO")

    groups = scan_files_multiformat(tmp_path, {"DOC", "XLS", "PPT", "IMG"}, use_cache=False, max_workers=1)
    assert len(groups) == 4

    by_cat = {g["items"][0]["cat"]: g for g in groups}
    assert {it["path"] for it in by_cat["DOC"]["items"]} == {t1, t2}
    assert by_cat["DOC"]["code"] == "CONT-TXT"

    assert {it["path"] for it in by_cat["XLS"]["items"]} == {x1, x2}
    assert by_cat["XLS"]["code"] == "CONT-TXT"

    assert {it["path"] for it in by_cat["PPT"]["items"]} == {p1, p2}
    assert by_cat["PPT"]["code"] == "CONT-TXT"

    assert {it["path"] for it in by_cat["IMG"]["items"]} == {img_png, img_jfif, img_ico}
    assert by_cat["IMG"]["code"] == "VIS-HAMM"


def test_expanded_med_arc_and_dat_category(tmp_path: Path, monkeypatch):
    # MED: .webm exact binary match + unique .opus ignored
    media_bytes = b"\x1a\x45\xdf\xa3" + b"synthetic-webm-stream-payload" * 40
    m1 = tmp_path / "clip1.webm"
    m2 = tmp_path / "clip2.webm"
    m_uniq = tmp_path / "unique.opus"
    m1.write_bytes(media_bytes)
    m2.write_bytes(media_bytes)
    m_uniq.write_bytes(b"OggS-unique-audio")

    # ARC: .zst exact binary match
    arc_bytes = b"\x28\xb5\x2f\xfd" + b"compressed-archive-block" * 35
    a1 = tmp_path / "backup_a.zst"
    a2 = tmp_path / "backup_b.zst"
    a1.write_bytes(arc_bytes)
    a2.write_bytes(arc_bytes)

    # DAT: reformatted JSON matched via CONT-TXT (different byte sizes)
    j1 = tmp_path / "config_pretty.json"
    j2 = tmp_path / "config_compact.json"
    j1.write_text(
        '{\n  "service": "file-sift",\n  "workers": 8,\n  "features": ["cache", "lsh", "preview"]\n}\n',
        encoding="utf-8",
    )
    j2.write_text(
        '{"service":"file-sift","workers":8,"features":["cache","lsh","preview"]}',
        encoding="utf-8",
    )

    # DAT: YAML exact match
    y1 = tmp_path / "pipeline.yaml"
    y2 = tmp_path / "pipeline_copy.yml"
    yaml_body = "pipeline:\n  name: release\n  python_version: '3.12'\n  steps:\n    - test\n    - build\n"
    y1.write_text(yaml_body, encoding="utf-8")
    y2.write_text(yaml_body, encoding="utf-8")

    # Confirm DAT is excluded when scanning only DOC
    assert scan_files_multiformat(tmp_path, {"DOC"}, use_cache=False, max_workers=1) == []

    # Scan MED, ARC, DAT together
    groups = scan_files_multiformat(tmp_path, {"MED", "ARC", "DAT"}, use_cache=False, max_workers=1)
    assert len(groups) == 4

    by_paths = {frozenset(it["path"] for it in g["items"]): g for g in groups}
    assert by_paths[frozenset({m1, m2})]["code"] == "HASH-100"
    assert by_paths[frozenset({a1, a2})]["code"] == "HASH-100"
    assert by_paths[frozenset({j1, j2})]["code"] == "CONT-TXT"
    assert '"service"' in by_paths[frozenset({j1, j2})]["items"][0]["preview_text"]
    assert by_paths[frozenset({y1, y2})]["code"] == "HASH-100"

    # Verify CLI accepts -t DAT and passes {"DAT"} to run_tui
    captured: dict = {}

    def fake_wrapper(fn, folder, cats):
        captured["fn"] = fn
        captured["folder"] = folder
        captured["cats"] = cats

    monkeypatch.setattr(cli.curses, "wrapper", fake_wrapper)
    cli.entry_point([str(tmp_path), "-t", "DOC,DAT"])
    assert captured["folder"] == tmp_path.resolve()
    assert captured["cats"] == {"DOC", "DAT"}
