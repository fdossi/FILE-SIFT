"""Tests for all 5 detection tiers, VIS-COVR cover-sheet matching, Office XML & MinHash LSH."""

import time
from pathlib import Path

from conftest import (
    make_docx_zip,
    make_patterned_image,
    make_pdf,
    make_pptx_zip,
    make_xlsx_zip,
)
from file_sift.extractors import build_shingle_set, normalize_text_clean
from file_sift.minhash import MinHashLSHIndex, compute_minhash_signature
from file_sift.scanner import (
    scan_files_multiformat,
    text_containment_similarity,
    visual_pages_match,
    visual_pages_match_detail,
)


def _generate_academic_prose(topic: str, n_sentences: int = 35) -> str:
    base = [
        f"Experimental investigation of {topic} demonstrates robust convergence across multi-scale benchmarks.",
        "Detailed statistical analysis confirms significant reductions in variance under controlled perturbations.",
        "Comparative evaluation against baseline architectures reveals consistent throughput gains on real datasets.",
        "Additional ablation experiments isolate the contribution of spectral normalization and spatial filtering.",
        "Reproducibility protocols include deterministic seeding, cross-validation splits, and sensitivity audits.",
    ]
    out = []
    for i in range(n_sentences):
        out.append(f"Section {i + 1}: {base[i % len(base)]} Observation index {i * 7 + 3}.")
    return "\n".join(out)


def test_tier1_exact_binary_hash(tmp_path: Path):
    sub = tmp_path / "copy_dir"
    sub.mkdir()
    payload = b"FILE-SIFT exact binary payload " * 100
    f1 = tmp_path / "original.txt"
    f2 = sub / "original_copy.txt"
    f3 = tmp_path / "different.txt"
    f1.write_bytes(payload)
    f2.write_bytes(payload)
    f3.write_bytes(b"Completely distinct content " * 90)

    groups = scan_files_multiformat(tmp_path, {"DOC"}, use_cache=False, max_workers=1)
    assert len(groups) == 1
    assert groups[0]["code"] == "HASH-100"
    paths = {item["path"] for item in groups[0]["items"]}
    assert paths == {f1, f2}


def test_tier2_doi_match_vor_beats_preprint(tmp_path: Path):
    shared_p1 = _generate_academic_prose("quantum lattice dynamics", n_sentences=12)
    shared_p2 = _generate_academic_prose("quantum lattice dynamics", n_sentences=12)
    doi_str = "DOI: 10.1002/jcc.27042"

    preprint_p1 = (
        "Accepted Article\n"
        "This article has undergone full peer review but has not been through the copyediting.\n"
        "Running title: Quantum Lattice Preprint\n"
        f"{doi_str}\n\n{shared_p1}"
    )
    vor_p1 = (
        "Original Article\n"
        "Published online: 14 May 2024\n"
        "How to cite this article: Smith et al. (2024) 45:102-119\n"
        "© 2024 John Wiley & Sons Ltd. CrossMark\n"
        f"{doi_str}\n\n{shared_p1}\nAppendix: Final typeset journal proof tables."
    )

    p_preprint = make_pdf(tmp_path / "paper_preprint.pdf", [preprint_p1, shared_p2])
    p_vor = make_pdf(tmp_path / "paper_vor.pdf", [vor_p1, shared_p2 + "\nPublished journal column footer."])

    groups = scan_files_multiformat(tmp_path, {"PDF"}, use_cache=False, max_workers=2)
    assert len(groups) == 1
    assert groups[0]["code"] == "DOI-MATC"
    items = groups[0]["items"]
    assert len(items) == 2
    assert items[0]["path"] == p_vor
    assert items[0]["stage_label"] == "PUB-VOR"
    assert items[1]["path"] == p_preprint
    assert items[1]["stage_label"] == "PREPRNT"


def test_tier4_cover_sheet_pdf_unit_and_integration(tmp_path: Path):
    # Unit checks for visual_pages_match / visual_pages_match_detail
    base_hashes = [0x1111, 0x2222, 0x3333, 0x4444]
    with_cover = [0xFFFF, 0x1111, 0x2222, 0x3333, 0x4444]

    assert visual_pages_match(with_cover, base_hashes, max_bit_diff=4) is True
    matched, is_cover, side = visual_pages_match_detail(with_cover, base_hashes, max_bit_diff=4)
    assert (matched, is_cover, side) == (True, True, 1)

    matched2, is_cover2, side2 = visual_pages_match_detail(base_hashes, with_cover, max_bit_diff=4)
    assert (matched2, is_cover2, side2) == (True, True, 2)

    # Reject cover-sheet tolerance when min(N_a, N_b) < 3
    assert visual_pages_match([0xAAAA, 0x1111, 0x2222], [0x1111, 0x2222], max_bit_diff=4) is False

    # Long PDF (12 vs 13 pages) using explicit page counts
    long_12 = [0x1000 + i for i in range(12)]
    long_13 = [0xDEAD] + long_12  # 13 dHashes
    m_long, c_long, s_long = visual_pages_match_detail(
        long_12, long_13, max_bit_diff=2, allow_cover_sheet=True, pages_a=12, pages_b=13
    )
    assert (m_long, c_long, s_long) == (True, True, 2)

    # Integration test: real 4-page PDF vs 5-page PDF with prepended cover sheet
    # Use distinct visual shapes per page and minimal text (<40 chars) so matching happens via Tier 4 VIS-COVR
    shapes = [
        (40, 40, 500, 200, (0.1, 0.2, 0.7)),
        (100, 300, 520, 600, (0.7, 0.1, 0.2)),
        (60, 100, 300, 700, (0.1, 0.6, 0.3)),
        (200, 200, 550, 750, (0.4, 0.2, 0.5)),
    ]
    cover_shape = (20, 700, 570, 820, (0.05, 0.05, 0.05))

    clean_pdf = make_pdf(
        tmp_path / "article_clean.pdf",
        ["P1", "P2", "P3", "P4"],
        page_shapes=shapes,
    )
    cover_pdf = make_pdf(
        tmp_path / "article_jstor_cover.pdf",
        ["Downloaded from JSTOR Cover Sheet", "P1", "P2", "P3", "P4"],
        page_shapes=[cover_shape, *shapes],
    )

    groups = scan_files_multiformat(tmp_path, {"PDF"}, use_cache=False, max_workers=1)
    assert len(groups) == 1
    assert groups[0]["code"] == "VIS-COVR"
    # Cleaner non-cover-sheet copy must be prioritized first (KEEP)
    assert groups[0]["items"][0]["path"] == clean_pdf
    assert groups[0]["items"][1]["path"] == cover_pdf


def test_tier4_image_visual_dhash_resized_and_recompressed(tmp_path: Path):
    hi_png = make_patterned_image(tmp_path / "photo.png", size=(320, 320), seed_variant=0, fmt="PNG")
    lo_jpg = make_patterned_image(tmp_path / "photo_small.jpg", size=(160, 160), seed_variant=0, fmt="JPEG", quality=60)
    other = make_patterned_image(tmp_path / "different.png", size=(320, 320), seed_variant=1, fmt="PNG")

    groups = scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1)
    assert len(groups) == 1
    assert groups[0]["code"] == "VIS-HAMM"
    items = groups[0]["items"]
    assert {it["path"] for it in items} == {hi_png, lo_jpg}
    assert other not in {it["path"] for it in items}
    # Higher resolution lossless PNG must rank first
    assert items[0]["path"] == hi_png


def test_tier3_office_xml_extraction_docx_xlsx_pptx(tmp_path: Path):
    # DOCX pair with identical extracted text but different zip comments (different SHA-256)
    d1 = make_docx_zip(
        tmp_path / "report_a.docx",
        ["Quarterly Financial Summary", "Revenue increased by twenty percent across all regions."],
        extra_comment="rev1",
    )
    d2 = make_docx_zip(
        tmp_path / "report_b.docx",
        ["Quarterly Financial Summary", "Revenue increased by twenty percent across all regions."],
        extra_comment="rev2-extra-bytes",
    )

    # XLSX pair
    x1 = make_xlsx_zip(
        tmp_path / "budget_a.xlsx",
        ["Department Operations", "Infrastructure Cost Forecast 2026", "Total Allocation"],
        extra_comment="v1",
    )
    x2 = make_xlsx_zip(
        tmp_path / "budget_b.xlsx",
        ["Department Operations", "Infrastructure Cost Forecast 2026", "Total Allocation"],
        extra_comment="v2-different-binary",
    )

    # PPTX pair
    p1 = make_pptx_zip(
        tmp_path / "deck_a.pptx",
        ["Architecture Overview Slide", "Distributed Cache and Deduplication Engine"],
        extra_comment="s1",
    )
    p2 = make_pptx_zip(
        tmp_path / "deck_b.pptx",
        ["Architecture Overview Slide", "Distributed Cache and Deduplication Engine"],
        extra_comment="s2-different-binary",
    )

    groups = scan_files_multiformat(tmp_path, {"DOC", "XLS", "PPT"}, use_cache=False, max_workers=1)
    assert len(groups) == 3
    by_cat = {g["items"][0]["cat"]: g for g in groups}
    assert set(by_cat.keys()) == {"DOC", "XLS", "PPT"}
    for cat_id, expected_pair in [("DOC", {d1, d2}), ("XLS", {x1, x2}), ("PPT", {p1, p2})]:
        assert by_cat[cat_id]["code"] == "CONT-TXT"
        assert {it["path"] for it in by_cat[cat_id]["items"]} == expected_pair


def test_tier5_minhash_lsh_fuzzy_matching_and_scaling(tmp_path: Path):
    draft_v1 = _generate_academic_prose("coastal hydrology modeling", n_sentences=40)
    # Edit ~10% of sentences so binary & text hashes differ, but shingle containment > 0.80
    lines = draft_v1.splitlines()
    lines[2] = "Revised introductory paragraph discussing additional estuary gauges and tidal harmonics."
    lines[15] = "Updated methodology note clarifying sensor calibration intervals and drift correction."
    draft_v2 = "\n".join(lines) + "\nFinal postscript acknowledging funding agencies."
    unrelated_lines = [
        f"Chronicle entry {i}: Medieval bakers fermented wild sourdough starters in terracotta crocks near alpine monasteries."
        f" Guild ledgers recorded barley harvests, cedar barrels, honey mead cellars, and winter spice routes across Burgundy {i * 11}."
        for i in range(1, 25)
    ]
    unrelated = "\n".join(unrelated_lines)

    f1 = tmp_path / "manuscript_v1.txt"
    f2 = tmp_path / "manuscript_v2.txt"
    f3 = tmp_path / "unrelated_essay.txt"
    f1.write_text(draft_v1, encoding="utf-8")
    f2.write_text(draft_v2, encoding="utf-8")
    f3.write_text(unrelated, encoding="utf-8")

    # Verify shingle containment and MinHash LSH directly
    s1 = build_shingle_set(normalize_text_clean(draft_v1))
    s2 = build_shingle_set(normalize_text_clean(draft_v2))
    assert text_containment_similarity(s1, s2) >= 0.68

    groups = scan_files_multiformat(tmp_path, {"DOC"}, use_cache=False, max_workers=1)
    assert len(groups) == 1
    assert groups[0]["code"].startswith("SIM-")
    assert {it["path"] for it in groups[0]["items"]} == {f1, f2}

    # Scaling sanity check: 200 distinct documents + 1 near-duplicate pair indexed quickly via LSH
    lsh = MinHashLSHIndex()
    t0 = time.perf_counter()
    for doc_id in range(200):
        sh = {doc_id * 10_000 + k for k in range(80)}
        lsh.add(doc_id, compute_minhash_signature(sh))
    # Near-duplicate of doc 0 sharing 75/80 shingles
    near_sh = set(range(75)) | {999_001, 999_002, 999_003, 999_004, 999_005}
    lsh.add(200, compute_minhash_signature(near_sh))
    cands = lsh.candidate_pairs()
    elapsed = time.perf_counter() - t0
    assert (0, 200) in cands
    assert elapsed < 3.0
