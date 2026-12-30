"""Color-aware perceptual image fingerprinting, BK-tree indexing, and verification."""

import math
import struct
from collections.abc import Callable, Iterable

from PIL import Image

from file_sift.config import (
    IMG_CHROMA_GRID_MAX_DIFF,
    IMG_CHROMA_HIST_MAX_TV,
    IMG_CHROMA_PIXEL_THRESHOLD,
    IMG_COLOR_MEAN_CHROMA_THRESHOLD,
    IMG_COLOR_PIXEL_RATIO_THRESHOLD,
    IMG_MAX_ASPECT_RATIO_DIFF,
    IMG_PHASH_TOLERANCE,
    VISUAL_HAMMING_TOLERANCE_IMG,
    VISUAL_HAMMING_TOLERANCE_IMG_SIMILAR,
)

# 7x7 centered Cb x Cr histogram over [23, 233] (bin width 30; neutral 128 sits at center of bin 3)
_HIST_BINS_PER_AXIS = 7
_HIST_SIZE = _HIST_BINS_PER_AXIS * _HIST_BINS_PER_AXIS  # 49
_HIST_MIN = 23
_HIST_BIN_WIDTH = 30

# 8x8 spatial (Cb, Cr) grid -> 64 cells * 2 channels = 128 bytes
_GRID_DIM = 8
_GRID_LEN = _GRID_DIM * _GRID_DIM * 2  # 128

# Bounded working size before color/alpha conversions (prevents full-res memory amplification)
_WORK_MAX_DIM = 256
# Hard cap when probing animated GIF / multi-page TIFF frame counts (prevents frame-count DoS)
MAX_PROBED_FRAMES = 64

_PACK_VERSION = 1
_PACK_FMT = f"<BQIIHHBHH{_HIST_SIZE}H{_GRID_LEN}B"
IMG_FEATURES_PACKED_SIZE = struct.calcsize(_PACK_FMT)

# Format families for strict/same-format image matching
_FORMAT_FAMILY_MAP: dict[str, str] = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".tif": "TIFF",
    ".tiff": "TIFF",
    ".png": "PNG",
    ".bmp": "BMP",
    ".webp": "WEBP",
    ".gif": "GIF",
    ".ico": "ICO",
}

_MODE_BIT_DEPTH: dict[str, int] = {
    "1": 1,
    "L": 8,
    "P": 8,
    "RGB": 8,
    "RGBA": 8,
    "RGBX": 8,
    "RGBa": 8,
    "CMYK": 8,
    "YCbCr": 8,
    "LAB": 8,
    "HSV": 8,
    "LA": 8,
    "La": 8,
    "PA": 8,
    "I;16": 16,
    "I;16L": 16,
    "I;16B": 16,
    "I;16N": 16,
    "I;16S": 16,
    "BGR;15": 16,
    "BGR;16": 16,
    "I": 32,
    "F": 32,
}

# Precomputed 1D DCT-II cosine table for 32-point input, first 8 frequency rows
_PHASH_RESIZE = 32
_PHASH_LOWFREQ = 8
_DCT_COS: tuple[tuple[float, ...], ...] = tuple(
    tuple(
        math.cos(((2 * x + 1) * u * math.pi) / (2.0 * _PHASH_RESIZE))
        for x in range(_PHASH_RESIZE)
    )
    for u in range(_PHASH_LOWFREQ)
)


def canonical_image_format(ext: str) -> str:
    """Map an image file extension to its canonical format family (e.g. .tif/.tiff -> TIFF)."""
    low = ext.lower()
    return _FORMAT_FAMILY_MAP.get(low, low.lstrip(".").upper() or "IMG")


def infer_image_bit_depth(mode: str) -> int:
    """Return bits per channel for a Pillow image mode."""
    if mode in _MODE_BIT_DEPTH:
        return _MODE_BIT_DEPTH[mode]
    if "16" in mode:
        return 16
    if mode.startswith(("I", "F")):
        return 32
    return 8


def safe_frame_count(img: Image.Image, max_frames: int = MAX_PROBED_FRAMES) -> int:
    """Count image frames safely with a hard upper bound against multi-frame GIF/TIFF DoS."""
    if not getattr(img, "is_animated", False):
        return 1
    fmt = (img.format or "").upper()
    if fmt not in {"GIF", "TIFF"}:
        try:
            return max(1, min(max_frames, int(getattr(img, "n_frames", 1))))
        except Exception:
            return 1

    count = 1
    try:
        for idx in range(1, max_frames):
            img.seek(idx)
            count += 1
    except (EOFError, OSError, ValueError):
        pass
    finally:
        try:
            img.seek(0)
        except Exception:
            pass
    return count


def _bounded_resize(img: Image.Image, max_dim: int = _WORK_MAX_DIM) -> Image.Image:
    """Downscale oversized images before expensive color/alpha conversions."""
    w, h = img.size
    if w <= 0 or h <= 0 or (w <= max_dim and h <= max_dim):
        return img
    scale = min(max_dim / w, max_dim / h)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    # Pillow supports BOX/BILINEAR on most modes; palette/1-bit/16-bit fall back to NEAREST safely
    if img.mode in ("P", "PA", "1", "I;16", "I;16L", "I;16B", "I;16N", "I;16S"):
        try:
            return img.resize((nw, nh), Image.Resampling.NEAREST)
        except Exception:
            return img
    try:
        return img.resize((nw, nh), Image.Resampling.BOX)
    except Exception:
        return img


def _scale_float_or_int_to_l(img: Image.Image) -> Image.Image:
    """Convert mode 'I' or 'F' to 8-bit 'L' safely, guarding against NaN/Inf/overflow."""
    try:
        extrema = img.getextrema()
    except Exception:
        return Image.new("L", img.size, 0)
    if not isinstance(extrema, tuple) or len(extrema) != 2:
        return Image.new("L", img.size, 0)
    lo, hi = float(extrema[0]), float(extrema[1])
    if not (math.isfinite(lo) and math.isfinite(hi)):
        # Filter non-finite pixels element-wise only on small working images
        small = _bounded_resize(img)
        raw = list(small.getdata())
        finite = [float(v) for v in raw if math.isfinite(float(v))]
        if not finite:
            return Image.new("L", small.size, 0)
        lo, hi = min(finite), max(finite)
        span = hi - lo
        if not math.isfinite(span) or span <= 0.0:
            return Image.new("L", small.size, 0)
        out = Image.new("L", small.size)
        out.putdata(
            [
                int(max(0, min(255, round(((float(v) - lo) / span) * 255.0))))
                if math.isfinite(float(v))
                else 0
                for v in raw
            ]
        )
        return out

    span = hi - lo
    if not math.isfinite(span) or span <= 0.0:
        return Image.new("L", img.size, 0)
    scale = 255.0 / span
    offset = -lo * scale
    return img.point(lambda v: v * scale + offset).convert("L")


def normalize_image_rgb(img: Image.Image, max_dim: int = _WORK_MAX_DIM) -> Image.Image:
    """Normalize any Pillow image (16-bit signed/unsigned, float, alpha, palette, CMYK, LAB) to bounded 8-bit RGB."""
    work = _bounded_resize(img, max_dim=max_dim)
    mode = work.mode

    if mode == "I;16S":
        return work.convert("I").point(lambda v: (v + 32768) * (1.0 / 257.0)).convert("L").convert("RGB")
    if mode in ("I;16", "I;16L", "I;16B", "I;16N"):
        return work.convert("I").point(lambda v: v * (1.0 / 257.0)).convert("L").convert("RGB")
    if mode in ("I", "F"):
        return _scale_float_or_int_to_l(work).convert("RGB")
    if mode in ("RGBA", "RGBa", "PA") or (mode == "P" and "transparency" in work.info):
        rgba = work.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    if mode in ("LA", "La"):
        la = work.convert("LA")
        bg = Image.new("L", la.size, 0)
        bg.paste(la.getchannel("L"), mask=la.getchannel("A"))
        return bg.convert("RGB")
    if mode == "LAB":
        # Pillow cannot directly convert LAB -> RGB without ImageCms; use L channel luminance safely
        l_chan = work.getchannel("L")
        return l_chan.convert("RGB")
    return work.convert("RGB")


def to_grayscale_8bit(img: Image.Image) -> Image.Image:
    """Convert any Pillow image (including alpha, palette transparency, 16-bit signed/unsigned, CMYK, I/F) to 8-bit 'L'."""
    mode = img.mode
    if mode == "L":
        return img
    if mode == "I;16S":
        work = _bounded_resize(img)
        return work.convert("I").point(lambda v: (v + 32768) * (1.0 / 257.0)).convert("L")
    if mode in ("I;16", "I;16L", "I;16B", "I;16N"):
        work = _bounded_resize(img)
        return work.convert("I").point(lambda v: v * (1.0 / 257.0)).convert("L")
    if mode in ("I", "F"):
        work = _bounded_resize(img)
        return _scale_float_or_int_to_l(work)
    if mode in ("RGBA", "RGBa", "PA", "LA", "La", "CMYK", "LAB") or (
        mode == "P" and "transparency" in img.info
    ):
        return normalize_image_rgb(img).convert("L")
    return _bounded_resize(img).convert("L")


def compute_phash_int(img: Image.Image, hash_size: int = _PHASH_LOWFREQ) -> int:
    """Compute a 64-bit DCT perceptual hash (pure Python + Pillow, no NumPy required)."""
    if hash_size != _PHASH_LOWFREQ:
        raise ValueError(f"Unsupported pHash size {hash_size}; expected {_PHASH_LOWFREQ}")

    gray = to_grayscale_8bit(img).resize((_PHASH_RESIZE, _PHASH_RESIZE), Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())

    # Horizontal 1D DCT (32 rows -> 8 low-freq columns each)
    horiz: list[list[float]] = []
    for y in range(_PHASH_RESIZE):
        row = pixels[y * _PHASH_RESIZE : (y + 1) * _PHASH_RESIZE]
        h_row = []
        for u in range(_PHASH_LOWFREQ):
            cos_u = _DCT_COS[u]
            total = 0.0
            for x in range(_PHASH_RESIZE):
                total += row[x] * cos_u[x]
            h_row.append(total)
        horiz.append(h_row)

    # Vertical 1D DCT on the 8 horizontal frequency columns (first 8 vertical rows)
    dct_low: list[float] = []
    for v in range(_PHASH_LOWFREQ):
        cos_v = _DCT_COS[v]
        for u in range(_PHASH_LOWFREQ):
            total = 0.0
            for y in range(_PHASH_RESIZE):
                total += horiz[y][u] * cos_v[y]
            dct_low.append(total)

    # Median over the 63 AC coefficients (exclude DC component at index 0)
    ac_sorted = sorted(dct_low[1:])
    median = ac_sorted[len(ac_sorted) // 2]

    bits = 0
    for val in dct_low:
        bits = (bits << 1) | (1 if val > median else 0)
    return bits


def extract_image_features(
    img: Image.Image,
    return_normalized_rgb: bool = False,
) -> dict | tuple[dict, Image.Image]:
    """Extract pHash, chroma/colorfulness stats, 7x7 Cb/Cr histogram, 8x8 chroma grid, and metadata."""
    width, height = img.size
    mode = img.mode
    bit_depth = infer_image_bit_depth(mode)
    n_frames = safe_frame_count(img)

    # Use draft mode for oversized JPEGs before decoding full resolution
    if (img.format or "").upper() == "JPEG" and max(width, height) > _WORK_MAX_DIM * 2:
        try:
            img.draft("RGB", (_WORK_MAX_DIM, _WORK_MAX_DIM))
        except Exception:
            pass

    rgb_work = normalize_image_rgb(img, max_dim=_WORK_MAX_DIM)
    phash = compute_phash_int(rgb_work)

    # Single 64x64 YCbCr thumbnail drives both the 7x7 histogram and 8x8 spatial chroma grid
    ycbcr_64 = rgb_work.resize((64, 64), Image.Resampling.LANCZOS).convert("YCbCr")
    px_64 = list(ycbcr_64.getdata())

    hist = [0] * _HIST_SIZE
    colored_pixels = 0
    chroma_sum = 0

    for _y, cb, cr in px_64:
        c = abs(cb - 128) + abs(cr - 128)
        chroma_sum += c
        if c > IMG_CHROMA_PIXEL_THRESHOLD:
            colored_pixels += 1

        # Quantize into 7x7 bins centered around neutral (128, 128)
        b_cb = (cb - _HIST_MIN) // _HIST_BIN_WIDTH
        if b_cb < 0:
            b_cb = 0
        elif b_cb >= _HIST_BINS_PER_AXIS:
            b_cb = _HIST_BINS_PER_AXIS - 1

        b_cr = (cr - _HIST_MIN) // _HIST_BIN_WIDTH
        if b_cr < 0:
            b_cr = 0
        elif b_cr >= _HIST_BINS_PER_AXIS:
            b_cr = _HIST_BINS_PER_AXIS - 1

        hist[b_cb * _HIST_BINS_PER_AXIS + b_cr] += 1

    total_px = len(px_64) or 1
    chroma_ratio = colored_pixels / total_px
    mean_chroma = chroma_sum / total_px
    is_color = (
        chroma_ratio >= IMG_COLOR_PIXEL_RATIO_THRESHOLD
        and mean_chroma >= IMG_COLOR_MEAN_CHROMA_THRESHOLD
    )

    # Derive 8x8 spatial chroma grid from ycbcr_64 (no second full-res conversion)
    ycbcr_8 = ycbcr_64.resize((_GRID_DIM, _GRID_DIM), Image.Resampling.LANCZOS)
    chroma_grid: list[int] = []
    for _y, cb, cr in ycbcr_8.getdata():
        chroma_grid.append(int(cb))
        chroma_grid.append(int(cr))

    features = {
        "phash": phash,
        "width": int(width),
        "height": int(height),
        "mode": mode,
        "bit_depth": int(bit_depth),
        "n_frames": int(n_frames),
        "is_color": bool(is_color),
        "chroma_ratio": float(chroma_ratio),
        "mean_chroma": float(mean_chroma),
        "cbcr_hist": tuple(hist),
        "chroma_grid": tuple(chroma_grid),
    }
    if return_normalized_rgb:
        return features, rgb_work
    return features


def format_image_stage_label(features: dict) -> str:
    """Build a compact <=9 char COBOL INFO column label (e.g. COL-8b, GRY-16b, GRY8b*3)."""
    color_tag = "COL" if features.get("is_color") else "GRY"
    bit_depth = int(features.get("bit_depth", 8))
    n_frames = int(features.get("n_frames", 1))
    if n_frames > 1:
        frame_tag = f"{n_frames}+" if n_frames >= MAX_PROBED_FRAMES else str(n_frames)
        label = f"{color_tag}{bit_depth}b*{frame_tag}"
        if len(label) > 9:
            label = f"{color_tag}{bit_depth}*{frame_tag}"
        return label[:9]
    return f"{color_tag}-{bit_depth}b"[:9]


def format_image_preview_text(features: dict, ext: str) -> str:
    """Build a rich multi-line preview block for the COBOL inspection modal."""
    w = features.get("width", 0)
    h = features.get("height", 0)
    color_str = "COLOR" if features.get("is_color") else "GRAYSCALE"
    bit_depth = features.get("bit_depth", 8)
    n_frames = int(features.get("n_frames", 1))
    frames_str = f"{n_frames}+" if n_frames >= MAX_PROBED_FRAMES else str(n_frames)
    mode = features.get("mode") or "N/A"
    chroma_pct = features.get("chroma_ratio", 0.0) * 100.0
    mean_chroma = features.get("mean_chroma", 0.0)
    return (
        f"[IMAGE {w}x{h} {ext.lstrip('.').upper()} | {color_str} | {bit_depth}-bit | {frames_str} frame(s)]\n"
        f"MODE: {mode}  |  CHROMA PIXELS: {chroma_pct:.1f}%  |  MEAN CHROMA: {mean_chroma:.1f}"
    )


def pack_img_features(features: dict | None) -> bytes:
    """Serialize image features into a compact pickle-free 252-byte binary struct."""
    if not features:
        return b""
    hist = features.get("cbcr_hist")
    grid = features.get("chroma_grid")
    if not hist or len(hist) != _HIST_SIZE or not grid or len(grid) != _GRID_LEN:
        return b""

    flags = 1 if features.get("is_color") else 0
    chroma_ratio_scaled = max(0, min(10000, int(round(float(features.get("chroma_ratio", 0.0)) * 10000))))
    mean_chroma_scaled = max(0, min(25600, int(round(float(features.get("mean_chroma", 0.0)) * 100))))

    return struct.pack(
        _PACK_FMT,
        _PACK_VERSION,
        int(features.get("phash", 0)) & ((1 << 64) - 1),
        max(0, min(0xFFFFFFFF, int(features.get("width", 0)))),
        max(0, min(0xFFFFFFFF, int(features.get("height", 0)))),
        max(1, min(65535, int(features.get("bit_depth", 8)))),
        max(1, min(MAX_PROBED_FRAMES, int(features.get("n_frames", 1)))),
        flags,
        chroma_ratio_scaled,
        mean_chroma_scaled,
        *(max(0, min(65535, int(v))) for v in hist),
        *(max(0, min(255, int(v))) for v in grid),
    )


def unpack_img_features(blob: bytes | bytearray | memoryview | None) -> dict | None:
    """Deserialize a 252-byte binary image features blob safely with strict bounds checks."""
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != IMG_FEATURES_PACKED_SIZE:
        return None
    try:
        vals = struct.unpack(_PACK_FMT, blob)
    except (struct.error, TypeError, ValueError):
        return None

    version, phash, width, height, bit_depth, n_frames, flags, cr_scaled, mc_scaled = vals[:9]
    if version != _PACK_VERSION:
        return None
    if bit_depth < 1 or n_frames < 1 or (flags & ~1) != 0:
        return None
    if cr_scaled > 10000 or mc_scaled > 25600:
        return None

    hist_start = 9
    grid_start = hist_start + _HIST_SIZE
    return {
        "phash": phash,
        "width": width,
        "height": height,
        # Note: Pillow mode string is not stored in the fixed binary struct (preview_text is cached separately)
        "mode": "",
        "bit_depth": bit_depth,
        "n_frames": n_frames,
        "is_color": bool(flags & 1),
        "chroma_ratio": cr_scaled / 10000.0,
        "mean_chroma": mc_scaled / 100.0,
        "cbcr_hist": vals[hist_start:grid_start],
        "chroma_grid": vals[grid_start:],
    }


def histogram_tv_distance(hist_a: tuple[int, ...], hist_b: tuple[int, ...]) -> float:
    """Compute Total Variation distance in [0, 1] between two normalized Cb/Cr histograms."""
    if not hist_a or not hist_b or len(hist_a) != len(hist_b):
        return 1.0
    sum_a = sum(hist_a)
    sum_b = sum(hist_b)
    if sum_a <= 0 or sum_b <= 0:
        return 1.0
    inv_a = 1.0 / sum_a
    inv_b = 1.0 / sum_b
    diff = 0.0
    for a, b in zip(hist_a, hist_b):
        diff += abs(a * inv_a - b * inv_b)
    return 0.5 * diff


def spatial_chroma_grid_distance(grid_a: tuple[int, ...], grid_b: tuple[int, ...]) -> float:
    """Mean per-cell L1 chroma difference |Cb_a - Cb_b| + |Cr_a - Cr_b| over the 8x8 grid."""
    if not grid_a or not grid_b or len(grid_a) != len(grid_b):
        return 255.0
    cells = len(grid_a) // 2
    if cells <= 0:
        return 255.0
    total = 0
    for i in range(0, len(grid_a), 2):
        total += abs(grid_a[i] - grid_b[i]) + abs(grid_a[i + 1] - grid_b[i + 1])
    return total / cells


def compare_image_records(
    rec_a: dict,
    rec_b: dict,
    image_mode: str = "visual",
    max_dhash_diff: int = VISUAL_HAMMING_TOLERANCE_IMG,
) -> tuple[bool, str]:
    """Compare two IMG fingerprint records under ``image_mode``.

    Modes:
    - ``"exact"``: never matches visually (Tier 1 SHA-256 only).
    - ``"strict"``: same canonical format + luminance dHash/pHash + color/chroma + bit-depth + frames + aspect ratio.
    - ``"visual"``: cross-format luminance dHash/pHash + color/chroma + bit-depth + frames + aspect ratio.
    - ``"similar"``: luminance dHash/pHash + aspect ratio; matches failing color/bit-depth/frame checks
      are tagged ``"VIS-DERI"`` (visual derivative) instead of ``"VIS-HAMM"``.

    Returns ``(matched, match_code)``.
    """
    mode = (image_mode or "visual").lower()
    if mode == "exact":
        return False, ""

    dhashes_a = rec_a.get("page_dhashes") or []
    dhashes_b = rec_b.get("page_dhashes") or []
    if not dhashes_a or not dhashes_b:
        return False, ""

    dhash_dist = (dhashes_a[0] ^ dhashes_b[0]).bit_count()
    effective_dhash_tol = (
        max(max_dhash_diff, VISUAL_HAMMING_TOLERANCE_IMG_SIMILAR)
        if mode == "similar"
        else max_dhash_diff
    )
    if dhash_dist > effective_dhash_tol:
        return False, ""

    feat_a = rec_a.get("img_features")
    feat_b = rec_b.get("img_features")

    # Fallback if synthetic test records lack img_features
    if not feat_a or not feat_b:
        if mode == "strict":
            ext_a = canonical_image_format(rec_a.get("ext") or "")
            ext_b = canonical_image_format(rec_b.get("ext") or "")
            if ext_a != ext_b:
                return False, ""
        if mode == "similar" and dhash_dist > max_dhash_diff:
            return True, "VIS-DERI"
        return True, "VIS-HAMM"

    # Aspect ratio check (reject cropped/stretched variants)
    wa, ha = feat_a.get("width", 0), feat_a.get("height", 0)
    wb, hb = feat_b.get("width", 0), feat_b.get("height", 0)
    if wa > 0 and ha > 0 and wb > 0 and hb > 0:
        ratio_a = wa / ha
        ratio_b = wb / hb
        ratio_diff = max(ratio_a / ratio_b, ratio_b / ratio_a)
        if ratio_diff > IMG_MAX_ASPECT_RATIO_DIFF:
            return False, ""

    # Confirm with 64-bit DCT pHash to filter single-axis gradient collisions
    phash_dist = (int(feat_a["phash"]) ^ int(feat_b["phash"])).bit_count()
    if phash_dist > IMG_PHASH_TOLERANCE:
        return False, ""

    # Check scientific/technical and color equivalence
    same_frames = int(feat_a.get("n_frames", 1)) == int(feat_b.get("n_frames", 1))
    same_bit_depth = int(feat_a.get("bit_depth", 8)) == int(feat_b.get("bit_depth", 8))
    same_color_class = bool(feat_a.get("is_color")) == bool(feat_b.get("is_color"))

    hist_tv = histogram_tv_distance(feat_a["cbcr_hist"], feat_b["cbcr_hist"])
    grid_diff = spatial_chroma_grid_distance(feat_a["chroma_grid"], feat_b["chroma_grid"])
    colors_match = (
        same_color_class
        and hist_tv <= IMG_CHROMA_HIST_MAX_TV
        and grid_diff <= IMG_CHROMA_GRID_MAX_DIFF
    )

    ext_a = canonical_image_format(rec_a.get("ext") or "")
    ext_b = canonical_image_format(rec_b.get("ext") or "")
    same_format = ext_a == ext_b

    if mode == "strict":
        if same_format and same_frames and same_bit_depth and colors_match:
            return True, "VIS-HAMM"
        return False, ""

    if mode == "visual":
        if same_frames and same_bit_depth and colors_match:
            return True, "VIS-HAMM"
        return False, ""

    if mode == "similar":
        if dhash_dist <= max_dhash_diff and same_frames and same_bit_depth and colors_match:
            return True, "VIS-HAMM"
        return True, "VIS-DERI"

    return False, ""


class HammingBKTree:
    """Iterative Burkhard-Keller tree for exact sub-linear Hamming distance search."""

    __slots__ = ("_root",)

    def __init__(self) -> None:
        # Node layout: [hash_int, list_of_item_ids, dict[distance -> child_node]]
        self._root: list | None = None

    def add(self, item_id: int, hash_val: int) -> None:
        if self._root is None:
            self._root = [hash_val, [item_id], {}]
            return

        node = self._root
        while True:
            dist = (hash_val ^ node[0]).bit_count()
            if dist == 0:
                node[1].append(item_id)
                return
            child = node[2].get(dist)
            if child is None:
                node[2][dist] = [hash_val, [item_id], {}]
                return
            node = child

    def query(self, hash_val: int, max_dist: int) -> list[int]:
        """Return all item_ids whose stored hash is within ``max_dist`` bits of ``hash_val``."""
        if self._root is None or max_dist < 0:
            return []

        results: list[int] = []
        stack = [self._root]
        while stack:
            node = stack.pop()
            dist = (hash_val ^ node[0]).bit_count()
            if dist <= max_dist:
                results.extend(node[1])
            low = dist - max_dist
            high = dist + max_dist
            for edge_d, child in node[2].items():
                if low <= edge_d <= high:
                    stack.append(child)
        return results

    def candidate_pairs(
        self,
        items: Iterable[tuple[int, int]],
        max_dist: int,
        component_fn: Callable[[int], int] | None = None,
    ) -> list[tuple[int, int]]:
        """Insert ``(item_id, hash_val)`` entries and return unique candidate pairs (i < j).

        When ``component_fn`` (e.g. ``uf.find``) is provided, skips duplicate entries belonging
        to an already-indexed component to avoid O(K^2) blowups on Tier-1 merged clusters.
        """
        pairs: list[tuple[int, int]] = []
        seen_roots: set[int] = set()
        for item_id, hash_val in items:
            if component_fn is not None:
                root = component_fn(item_id)
                if root in seen_roots:
                    continue
                seen_roots.add(root)
            if self._root is not None:
                for match_id in self.query(hash_val, max_dist):
                    pairs.append((match_id, item_id) if match_id < item_id else (item_id, match_id))
            self.add(item_id, hash_val)
        return pairs
