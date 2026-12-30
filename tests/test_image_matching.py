"""Tests for color-aware image fingerprinting, modes, BK-tree, cache v2 migration & image whitelisting."""

import random
import sqlite3
import struct
from pathlib import Path

from PIL import Image, ImageDraw

from file_sift import cli, scanner, ui
from file_sift.cache import FingerprintCache
from file_sift.ignores import IgnoreManager
from file_sift.image_features import (
    HammingBKTree,
    extract_image_features,
    pack_img_features,
    unpack_img_features,
)


def _make_sem_like_grayscale(size: tuple[int, int] = (256, 256)) -> Image.Image:
    """Create a rich grayscale micrograph-like image with strong luminance structure."""
    w, h = size
    img = Image.new("L", (w, h), 35)
    draw = ImageDraw.Draw(img)
    # Bright crystalline polygons + dark substrate + bottom scale bar
    draw.polygon([(20, 20), (150, 10), (180, 140), (90, 210), (15, 160)], fill=175)
    draw.polygon([(50, 45), (130, 35), (140, 110), (65, 125)], fill=225)
    draw.polygon([(80, 120), (165, 105), (155, 195), (70, 185)], fill=135)
    draw.ellipse([(155, 50), (235, 155)], fill=195)
    draw.ellipse([(175, 70), (215, 125)], fill=235)
    # Bottom black SEM metadata strip + white scale bar
    draw.rectangle([0, h - 24, w, h], fill=0)
    draw.rectangle([w - 90, h - 15, w - 35, h - 9], fill=255)
    return img


def _pseudocolor_lut_gold_green(gray_img: Image.Image) -> Image.Image:
    """Apply a luminance-preserving gold/ochre/lime-green/dark-green pseudocolor LUT."""
    w, h = gray_img.size
    src = list(gray_img.getdata())
    out = []
    for y in range(h):
        row_off = y * w
        for x in range(w):
            v = src[row_off + x]
            if y >= h - 24:
                out.append((v, v, v))  # Identical bottom SEM info bar
            elif v < 60:
                # Deep green substrate
                out.append((int(v * 0.25), int(min(255, v * 1.15 + 10)), int(v * 0.35)))
            elif v > 205:
                # Bright lime-yellow highlights
                out.append((int(min(255, v * 0.95)), int(min(255, v * 1.02)), int(v * 0.10)))
            else:
                # Ochre / amber crystals
                out.append((int(min(255, v * 1.10)), int(v * 0.80), int(v * 0.20)))
    rgb = Image.new("RGB", (w, h))
    rgb.putdata(out)
    return rgb


def _pseudocolor_lut_blue_magenta(gray_img: Image.Image) -> Image.Image:
    """Apply an alternate luminance-preserving blue/cyan/magenta pseudocolor LUT."""
    w, h = gray_img.size
    src = list(gray_img.getdata())
    out = []
    for y in range(h):
        row_off = y * w
        for x in range(w):
            v = src[row_off + x]
            if y >= h - 24:
                out.append((v, v, v))
            else:
                out.append((int(v * 0.65), int(v * 0.35), int(min(255, v * 1.15 + 20))))
    rgb = Image.new("RGB", (w, h))
    rgb.putdata(out)
    return rgb


def test_grayscale_tif_vs_pseudocolor_png_not_duplicate_by_default(tmp_path: Path):
    gray = _make_sem_like_grayscale((256, 256))
    # Store grayscale TIF in RGB mode WITH a tiny colored logo in the bottom-right corner
    # (mirrors real SEM micrographs like NUESC badge where img.mode is RGB despite grayscale image)
    gray_rgb = gray.convert("RGB")
    draw = ImageDraw.Draw(gray_rgb)
    draw.rectangle([232, 236, 252, 252], fill=(220, 40, 30))  # ~0.5% colored badge

    tif_path = tmp_path / "sample_raw.tif"
    png_path = tmp_path / "sample_pseudocolor.png"
    gray_rgb.save(tif_path, format="TIFF")
    _pseudocolor_lut_gold_green(gray).save(png_path, format="PNG")

    # Verify pixel-level chroma classification handles the tiny badge cleanly
    with Image.open(tif_path) as im_tif, Image.open(png_path) as im_png:
        feat_tif = extract_image_features(im_tif)
        feat_png = extract_image_features(im_png)
        assert feat_tif["is_color"] is False
        assert feat_png["is_color"] is True

    # Default 'visual' mode must NOT mark grayscale TIF and pseudocolor PNG as duplicates
    assert scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1) == []
    assert scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="strict") == []
    assert scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="exact") == []

    # 'similar' mode surfaces them as a visual derivative (VIS-DERI), never auto-marked TRASH
    sim_groups = scanner.scan_files_multiformat(
        tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="similar"
    )
    assert len(sim_groups) == 1
    assert sim_groups[0]["code"] == "VIS-DERI"
    assert {it["path"] for it in sim_groups[0]["items"]} == {tif_path, png_path}
    for idx in range(len(sim_groups[0]["items"])):
        assert ui.default_action_for_row(sim_groups[0]["code"], idx == 0) == "KEEP"


def test_different_pseudocolor_palettes_rejected_in_visual_mode(tmp_path: Path):
    gray = _make_sem_like_grayscale((256, 256))
    p_gold = tmp_path / "map_gold.png"
    p_blue = tmp_path / "map_blue.png"
    _pseudocolor_lut_gold_green(gray).save(p_gold, format="PNG")
    _pseudocolor_lut_blue_magenta(gray).save(p_blue, format="PNG")

    assert scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="visual") == []

    sim = scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="similar")
    assert len(sim) == 1
    assert sim[0]["code"] == "VIS-DERI"


def test_image_modes_strict_vs_visual_vs_exact(tmp_path: Path):
    gray = _make_sem_like_grayscale((256, 256))
    color = _pseudocolor_lut_gold_green(gray)

    p_png = tmp_path / "figure.png"
    p_jpg = tmp_path / "figure_recompressed.jpg"
    p_jpeg = tmp_path / "figure_small.jpeg"
    color.save(p_png, format="PNG")
    color.save(p_jpg, format="JPEG", quality=75)
    color.resize((160, 160), Image.Resampling.LANCZOS).save(p_jpeg, format="JPEG", quality=70)

    # 'visual': groups all 3 (cross-format recompressed/resized color copies)
    g_visual = scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="visual")
    assert len(g_visual) == 1
    assert g_visual[0]["code"] == "VIS-HAMM"
    assert {it["path"] for it in g_visual[0]["items"]} == {p_png, p_jpg, p_jpeg}

    # 'strict': separates PNG from JPEG family, still groups .jpg <-> .jpeg
    g_strict = scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="strict")
    assert len(g_strict) == 1
    assert g_strict[0]["code"] == "VIS-HAMM"
    assert {it["path"] for it in g_strict[0]["items"]} == {p_jpg, p_jpeg}

    # 'exact': skips visual matching; only byte-identical copies match
    assert scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="exact") == []
    p_png_copy = tmp_path / "figure_exact_copy.png"
    p_png_copy.write_bytes(p_png.read_bytes())
    g_exact = scanner.scan_files_multiformat(tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="exact")
    assert len(g_exact) == 1
    assert g_exact[0]["code"] == "HASH-100"
    assert {it["path"] for it in g_exact[0]["items"]} == {p_png, p_png_copy}


def test_16bit_tiff_and_multiframe_tiff_and_aspect_ratio_guards(tmp_path: Path):
    gray_8 = _make_sem_like_grayscale((256, 256))

    # 1) 16-bit scientific TIFF vs 8-bit grayscale PNG
    d1 = tmp_path / "bitdepth"
    d1.mkdir()
    gray_16 = Image.new("I;16", gray_8.size)
    gray_16.putdata([v * 257 for v in gray_8.getdata()])
    f_16 = d1 / "raw_16bit.tif"
    f_8 = d1 / "export_8bit.png"
    gray_16.save(f_16, format="TIFF")
    gray_8.save(f_8, format="PNG")

    assert scanner.scan_files_multiformat(d1, {"IMG"}, use_cache=False, max_workers=1, image_mode="visual") == []
    g_depth = scanner.scan_files_multiformat(d1, {"IMG"}, use_cache=False, max_workers=1, image_mode="similar")
    assert len(g_depth) == 1
    assert g_depth[0]["code"] == "VIS-DERI"
    # 16-bit TIF ranks higher than 8-bit PNG
    assert g_depth[0]["items"][0]["path"] == f_16
    assert "16b" in g_depth[0]["items"][0]["stage_label"]

    # 2) Multi-frame TIFF (3-slice z-stack) vs single-frame PNG of slice 0
    d2 = tmp_path / "multiframe"
    d2.mkdir()
    frame1 = gray_8
    frame2 = gray_8.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    frame3 = gray_8.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    f_stack = d2 / "zstack.tif"
    f_single = d2 / "slice0.png"
    frame1.save(f_stack, format="TIFF", save_all=True, append_images=[frame2, frame3])
    frame1.save(f_single, format="PNG")

    assert scanner.scan_files_multiformat(d2, {"IMG"}, use_cache=False, max_workers=1, image_mode="visual") == []
    g_stack = scanner.scan_files_multiformat(d2, {"IMG"}, use_cache=False, max_workers=1, image_mode="similar")
    assert len(g_stack) == 1
    assert g_stack[0]["code"] == "VIS-DERI"
    assert "*3" in g_stack[0]["items"][0]["stage_label"]

    # 3) Aspect-ratio mismatch guard (256x256 vs stretched 256x160)
    d3 = tmp_path / "aspect"
    d3.mkdir()
    f_sq = d3 / "square.png"
    f_wide = d3 / "stretched.png"
    gray_8.save(f_sq, format="PNG")
    gray_8.resize((256, 160), Image.Resampling.LANCZOS).save(f_wide, format="PNG")
    assert scanner.scan_files_multiformat(d3, {"IMG"}, use_cache=False, max_workers=1, image_mode="visual") == []


def test_bk_tree_matches_brute_force_exact_recall():
    rng = random.Random(2026)
    items: list[tuple[int, int]] = []
    # 60 random 256-bit hashes + 20 near-duplicates perturbed by 1..14 bits
    bases = [rng.getrandbits(256) for _ in range(60)]
    for idx, h in enumerate(bases):
        items.append((idx, h))
    for k in range(20):
        base = bases[k]
        mask = 0
        for bit_pos in rng.sample(range(256), (k % 14) + 1):
            mask |= 1 << bit_pos
        items.append((60 + k, base ^ mask))

    max_dist = 14
    bk = HammingBKTree()
    bk_pairs = set(bk.candidate_pairs(items, max_dist=max_dist))

    brute_pairs = set()
    for a in range(len(items)):
        ia, ha = items[a]
        for b in range(a + 1, len(items)):
            ib, hb = items[b]
            if (ha ^ hb).bit_count() <= max_dist:
                brute_pairs.add((ia, ib) if ia < ib else (ib, ia))

    assert bk_pairs == brute_pairs
    assert len(bk_pairs) >= 20


def test_img_features_pack_roundtrip_and_v1_cache_migration(tmp_path: Path, monkeypatch):
    gray = _make_sem_like_grayscale((128, 128))
    color = _pseudocolor_lut_gold_green(gray)
    feat = extract_image_features(color)

    packed = pack_img_features(feat)
    unpacked = unpack_img_features(packed)
    assert unpacked is not None
    assert unpacked["phash"] == feat["phash"]
    assert unpacked["width"] == feat["width"]
    assert unpacked["height"] == feat["height"]
    assert unpacked["bit_depth"] == feat["bit_depth"]
    assert unpacked["n_frames"] == feat["n_frames"]
    assert unpacked["is_color"] == feat["is_color"]
    assert unpacked["cbcr_hist"] == feat["cbcr_hist"]
    assert unpacked["chroma_grid"] == feat["chroma_grid"]
    assert unpack_img_features(b"corrupt") is None

    # Create a legacy v1 cache.db (no img_features_blob column) and verify migration
    db_path = tmp_path / "legacy_cache.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE fingerprints (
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
            quality_score INTEGER NOT NULL,
            stage_label TEXT NOT NULL,
            preview_text TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    scan_dir = tmp_path / "imgs"
    scan_dir.mkdir()
    p1 = scan_dir / "a.png"
    p2 = scan_dir / "b.jpg"
    color.save(p1, format="PNG")
    color.save(p2, format="JPEG", quality=80)

    calls = 0
    real_extract = scanner.extract_file_fingerprint

    def counting_extract(task):
        nonlocal calls
        calls += 1
        return real_extract(task)

    monkeypatch.setattr(scanner, "extract_file_fingerprint", counting_extract)

    with FingerprintCache(db_path=db_path) as cache:
        g1 = scanner.scan_files_multiformat(scan_dir, {"IMG"}, cache=cache, max_workers=1)
        assert len(g1) == 1
        assert calls == 2

        # Second scan hits v2 cache with img_features preserved -> 0 extractions
        g2 = scanner.scan_files_multiformat(scan_dir, {"IMG"}, cache=cache, max_workers=1)
        assert len(g2) == 1
        assert calls == 2


def test_whitelist_resilience_for_renamed_different_size_images(tmp_path: Path):
    gray = _make_sem_like_grayscale((160, 160))
    color = _pseudocolor_lut_gold_green(gray)

    scan_dir = tmp_path / "photos"
    scan_dir.mkdir()
    p_png = scan_dir / "orig.png"
    p_jpg = scan_dir / "export.jpg"
    color.save(p_png, format="PNG")
    color.save(p_jpg, format="JPEG", quality=75)
    assert p_png.stat().st_size != p_jpg.stat().st_size

    ign_file = tmp_path / "ignore.json"
    ign = IgnoreManager(target_folder=scan_dir, global_path=ign_file)
    groups = scanner.scan_files_multiformat(scan_dir, {"IMG"}, use_cache=False, ignore_manager=ign, max_workers=1)
    assert len(groups) == 1
    # Confirm b_hash was not precomputed for unique sizes
    assert groups[0]["items"][0]["b_hash"] is None

    # Whitelisting computes SHA-256 on demand so hash pair is saved
    ign.add_whitelisted_group(groups[0]["items"])
    assert len(ign.whitelisted_hash_pairs) == 1

    # Rename both files so path-based whitelist no longer matches
    p_png_moved = scan_dir / "renamed_master.png"
    p_jpg_moved = scan_dir / "renamed_copy.jpg"
    p_png.rename(p_png_moved)
    p_jpg.rename(p_jpg_moved)

    ign_reloaded = IgnoreManager(target_folder=scan_dir, global_path=ign_file)
    groups_after = scanner.scan_files_multiformat(
        scan_dir, {"IMG"}, use_cache=False, ignore_manager=ign_reloaded, max_workers=1
    )
    assert groups_after == []


def test_cli_image_mode_and_same_format_flags(tmp_path: Path, monkeypatch):
    calls: list[tuple] = []

    def fake_wrapper(*args):
        calls.append(args)

    monkeypatch.setattr(cli.curses, "wrapper", fake_wrapper)

    cli.entry_point([str(tmp_path), "-t", "IMG", "--same-format"])
    assert calls[-1] == (cli.run_tui, tmp_path.resolve(), {"IMG"}, "strict")

    cli.entry_point([str(tmp_path), "-t", "IMG", "--image-mode", "similar"])
    assert calls[-1] == (cli.run_tui, tmp_path.resolve(), {"IMG"}, "similar")

    # --same-format combined with --image-mode exact keeps 'exact'
    cli.entry_point([str(tmp_path), "-t", "IMG", "--image-mode", "exact", "--same-format"])
    assert calls[-1] == (cli.run_tui, tmp_path.resolve(), {"IMG"}, "exact")


def test_apply_directory_keep_rule_never_trashes_vis_deri_groups(tmp_path: Path):
    dir_raw = tmp_path / "raw"
    dir_pub = tmp_path / "figures"
    dir_raw.mkdir()
    dir_pub.mkdir()

    rows = [
        # VIS-DERI group: must remain KEEP even when KEEP-DIR targets dir_raw
        {"grp_num": "G001", "code": "VIS-DERI", "path": dir_raw / "sem.tif", "action": "KEEP"},
        {"grp_num": "G001", "code": "VIS-DERI", "path": dir_pub / "sem_color.png", "action": "KEEP"},
        # Normal VIS-HAMM group: updated by KEEP-DIR as usual
        {"grp_num": "G002", "code": "VIS-HAMM", "path": dir_raw / "photo.png", "action": "TRASH"},
        {"grp_num": "G002", "code": "VIS-HAMM", "path": dir_pub / "photo.jpg", "action": "KEEP"},
    ]
    updated = ui.apply_directory_keep_rule(rows, dir_raw)
    assert updated == 1
    assert rows[0]["action"] == "KEEP"
    assert rows[1]["action"] == "KEEP"
    assert rows[2]["action"] == "KEEP"
    assert rows[3]["action"] == "TRASH"


def test_similar_mode_keeps_exact_duplicates_disjoint_from_vis_deri(tmp_path: Path):
    gray = _make_sem_like_grayscale((256, 256))
    a1 = tmp_path / "sem_a.tif"
    a2 = tmp_path / "sem_a_copy.tif"
    b_color = tmp_path / "sem_pseudocolor.png"
    gray.save(a1, format="TIFF")
    a2.write_bytes(a1.read_bytes())
    _pseudocolor_lut_gold_green(gray).save(b_color, format="PNG")

    groups = scanner.scan_files_multiformat(
        tmp_path, {"IMG"}, use_cache=False, max_workers=1, image_mode="similar"
    )
    by_code = {g["code"]: g for g in groups}
    assert set(by_code.keys()) == {"HASH-100", "VIS-DERI"}
    assert {it["path"] for it in by_code["HASH-100"]["items"]} == {a1, a2}
    # VIS-DERI pairs the cluster's best representative (a1) with the pseudocolor derivative (b_color)
    assert b_color in {it["path"] for it in by_code["VIS-DERI"]["items"]}
    assert len(by_code["VIS-DERI"]["items"]) == 2


def test_alpha_consistency_and_exotic_image_modes_and_corrupt_files(tmp_path: Path):
    # 1) RGBA hidden RGB under alpha=0 must match identically after alpha compositing
    rgba_dir = tmp_path / "rgba"
    rgba_dir.mkdir()
    im_black_bg = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    im_white_bg = Image.new("RGBA", (128, 128), (255, 255, 255, 0))
    for im in (im_black_bg, im_white_bg):
        d = ImageDraw.Draw(im)
        d.rectangle([16, 16, 96, 64], fill=(200, 80, 40, 255))
        d.ellipse([40, 40, 112, 112], fill=(40, 160, 90, 255))
    p_a = rgba_dir / "icon_a.png"
    p_b = rgba_dir / "icon_b.png"
    im_black_bg.save(p_a, format="PNG")
    im_white_bg.save(p_b, format="PNG")

    groups = scanner.scan_files_multiformat(rgba_dir, {"IMG"}, use_cache=False, max_workers=1)
    assert len(groups) == 1
    assert groups[0]["code"] == "VIS-HAMM"

    # 2) Exotic modes + tiny 1x1 + float NaN/Inf + signed 16-bit + transparent P + corrupt 0-byte file
    exotic_dir = tmp_path / "exotic"
    exotic_dir.mkdir()

    # Palette PNG-8 with transparency (chroma-key index 0 is bright magenta, visible index 1 is gray)
    p_pal = Image.new("P", (64, 64), 0)
    p_pal.putpalette([255, 0, 255, 120, 120, 120] + [0, 0, 0] * 254)
    ImageDraw.Draw(p_pal).rectangle([10, 10, 50, 50], fill=1)
    pal_path = exotic_dir / "pal_trans.png"
    p_pal.save(pal_path, format="PNG", transparency=0)
    with Image.open(pal_path) as im_pal:
        # Transparent magenta background must be composited away -> grayscale, not color
        assert extract_image_features(im_pal)["is_color"] is False

    # LA, CMYK, bilevel 1, 1x1, Float with NaN/Inf
    Image.new("LA", (64, 64), (180, 200)).save(exotic_dir / "la.png", format="PNG")
    Image.new("CMYK", (64, 64), (10, 40, 80, 5)).save(exotic_dir / "cmyk.jpg", format="JPEG")
    Image.new("1", (64, 64), 1).save(exotic_dir / "bilevel.png", format="PNG")
    Image.new("RGB", (1, 1), (42, 42, 42)).save(exotic_dir / "tiny.png", format="PNG")

    f_nan = Image.new("F", (32, 32), 1.0)
    f_nan.putpixel((0, 0), float("nan"))
    f_nan.putpixel((1, 0), float("inf"))
    f_nan.save(exotic_dir / "float_nan.tif", format="TIFF")

    # Corrupt 0-byte PNG must be skipped gracefully
    (exotic_dir / "corrupt.png").write_bytes(b"")

    # Direct extraction on signed 16-bit decoded to Pillow 'I' mode (negative + positive values)
    raw_i16s = struct.pack("<1024h", *([-16000] * 512 + [16000] * 512))
    signed_img = Image.frombytes("I", (32, 32), raw_i16s, "raw", "I;16S")
    feat_signed = extract_image_features(signed_img)
    assert feat_signed["bit_depth"] == 32
    assert feat_signed["is_color"] is False

    # Scanning the entire exotic folder must succeed without exceptions
    res = scanner.scan_files_multiformat(exotic_dir, {"IMG"}, use_cache=False, max_workers=1)
    assert isinstance(res, list)


def test_security_hardening_cache_corrupt_blob_redos_and_trash_boundary(tmp_path: Path):
    # 1) Corrupt TEXT value in BLOB column of SQLite cache must not crash get_batch()
    db_path = tmp_path / "corrupt_cache.db"
    with FingerprintCache(db_path=db_path) as cache:
        f1 = tmp_path / "ok.txt"
        f1.write_text("hello world", encoding="utf-8")
        st = f1.stat()
        cache._conn.execute(
            "INSERT INTO fingerprints VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(f1),
                st.st_size,
                st.st_mtime_ns,
                2,
                "DOC",
                ".txt",
                None,
                None,
                -1,
                None,
                "not-bytes-shingles",
                "not-bytes-minhash",
                "not-bytes-dhashes",
                "not-bytes-img",
                0,
                "DOC-TXT",
                "hi",
                0,
            ),
        )
        cache._conn.commit()
        hits = cache.get_batch([(str(f1), st.st_size, st.st_mtime_ns)])
        assert str(f1) in hits
        assert hits[str(f1)]["img_features"] is None

    # 2) ReDoS wildcard pattern in .filesiftignore is dropped safely
    scan_dir = tmp_path / "redos_dir"
    scan_dir.mkdir()
    (scan_dir / ".filesiftignore").write_text("*a*a*a*a*a*a*a*a*b\n*.bak\n", encoding="utf-8")
    ign = IgnoreManager(target_folder=scan_dir, global_path=tmp_path / "ign.json")
    assert "*.bak" in ign.local_patterns
    assert all(p.count("*") <= 6 for p in ign.local_patterns)

    # 3) Whitelist survives when b_hash becomes populated on a text_hash-whitelisted document pair
    d1 = scan_dir / "doc1.txt"
    d2 = scan_dir / "doc2.txt"
    d1.write_text("Document alpha content " * 10, encoding="utf-8")
    d2.write_text("Document beta content " * 11, encoding="utf-8")
    rec_a = {"path": d1, "b_hash": None, "text_hash": "th_aaa"}
    rec_b = {"path": d2, "b_hash": None, "text_hash": "th_bbb"}
    ign.add_whitelisted_group([rec_a, rec_b])
    # Reload and test with different paths + populated b_hash (legacy text_hash pair must still match)
    ign2 = IgnoreManager(target_folder=scan_dir, global_path=tmp_path / "ign.json")
    assert ign2.is_pair_whitelisted(
        {"path": scan_dir / "moved1.txt", "b_hash": "different_b1", "text_hash": "th_aaa"},
        {"path": scan_dir / "moved2.txt", "b_hash": "different_b2", "text_hash": "th_bbb"},
    )

    # 4) trash_marked_files refuses out-of-tree paths when base_folder is specified
    outside = tmp_path / "outside.txt"
    outside.write_text("do not trash", encoding="utf-8")
    called: list[str] = []
    deleted, errors, remaining = ui.trash_marked_files(
        [{"grp_num": "G001", "path": outside, "action": "TRASH", "size_bytes": 12}],
        trash_fn=lambda p: called.append(p),
        base_folder=scan_dir,
    )
    assert deleted == 0
    assert errors == 1
    assert len(remaining) == 1
    assert called == []

