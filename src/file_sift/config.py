"""Shared configuration, file-type registry, thresholds, and safety limits."""

import os
import platform
from pathlib import Path

# ==============================================================================
# FILETYPE CATEGORIES CONFIGURATION (Single Source of Truth)
# ==============================================================================
FILE_CATEGORIES = [
    {
        "key": "1",
        "id": "PDF",
        "label": "PDF Documents",
        "exts": {".pdf"},
        "default": True,
        "desc": "Binary, DOI, Text, Visual Page/Cover Hash & Preprint vs. VoR",
    },
    {
        "key": "2",
        "id": "IMG",
        "label": "Images & Photos",
        "exts": {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".gif", ".jfif", ".ico"},
        "default": True,
        "desc": "Binary + Color-Aware Perceptual Hash (dHash/pHash + Chroma/Bit-Depth)",
    },
    {
        "key": "3",
        "id": "DOC",
        "label": "Word & Text Docs",
        "exts": {
            ".doc",
            ".docx",
            ".odt",
            ".rtf",
            ".txt",
            ".md",
            ".markdown",
            ".mdx",
            ".mkd",
            ".rst",
            ".tex",
            ".org",
            ".adoc",
            ".bib",
            ".ris",
        },
        "default": True,
        "desc": "Binary + Extracted Text & MinHash LSH Fuzzy Similarity",
    },
    {
        "key": "4",
        "id": "XLS",
        "label": "Spreadsheets",
        "exts": {".xls", ".xlsx", ".xlsm", ".ods", ".csv", ".tsv"},
        "default": False,
        "desc": "Binary + Sheet Cell Text Hash",
    },
    {
        "key": "5",
        "id": "PPT",
        "label": "Presentations",
        "exts": {".ppt", ".pptx", ".pps", ".ppsx", ".odp"},
        "default": False,
        "desc": "Binary + Slide Text Content Hash & Fuzzy Similarity",
    },
    {
        "key": "6",
        "id": "MED",
        "label": "Audio & Video",
        "exts": {
            ".mp3",
            ".wav",
            ".flac",
            ".m4a",
            ".aac",
            ".ogg",
            ".opus",
            ".wma",
            ".aiff",
            ".mp4",
            ".mkv",
            ".avi",
            ".mov",
            ".wmv",
            ".webm",
            ".m4v",
            ".mpeg",
            ".mpg",
            ".flv",
            ".3gp",
        },
        "default": False,
        "desc": "Exact Byte-Size + SHA-256 Binary Hash",
    },
    {
        "key": "7",
        "id": "ARC",
        "label": "Archives & E-Books",
        "exts": {
            ".zip",
            ".rar",
            ".7z",
            ".tar",
            ".gz",
            ".bz2",
            ".xz",
            ".tgz",
            ".zst",
            ".iso",
            ".dmg",
            ".epub",
            ".mobi",
            ".azw3",
            ".djvu",
            ".cbz",
            ".cbr",
        },
        "default": False,
        "desc": "Exact Byte-Size + SHA-256 Binary Hash",
    },
    {
        "key": "8",
        "id": "DAT",
        "label": "Data & Config",
        "exts": {".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ".ini", ".cfg", ".sql"},
        "default": False,
        "desc": "Binary + Normalized Structured Text Content Hash",
    },
]

EXT_TO_CAT: dict[str, str] = {}
for _cat in FILE_CATEGORIES:
    for _ext in _cat["exts"]:
        EXT_TO_CAT[_ext] = _cat["id"]


# ==============================================================================
# DETECTION & EXTRACTION THRESHOLDS
# ==============================================================================
DOI_SIMILARITY_THRESHOLD = 0.20
VISUAL_HAMMING_TOLERANCE_IMG = 14
VISUAL_HAMMING_TOLERANCE_IMG_SIMILAR = 22
VISUAL_HAMMING_TOLERANCE_PDF = 22
IMG_PHASH_TOLERANCE = 12
IMG_CHROMA_PIXEL_THRESHOLD = 12          # |Cb - 128| + |Cr - 128| above JPEG noise floor
IMG_COLOR_PIXEL_RATIO_THRESHOLD = 0.06   # >=6% chromatic pixels -> COLOR (tolerates tiny logos)
IMG_COLOR_MEAN_CHROMA_THRESHOLD = 6.0    # Mean |Cb-128|+|Cr-128| floor for COLOR classification
IMG_CHROMA_HIST_MAX_TV = 0.28            # Max Total Variation distance on 7x7 Cb/Cr histogram
IMG_CHROMA_GRID_MAX_DIFF = 18.0          # Max mean L1 (Cb,Cr) diff on 8x8 spatial chroma grid
IMG_MAX_ASPECT_RATIO_DIFF = 1.12         # Reject >12% aspect ratio divergence
IMAGE_MATCH_MODES = ("visual", "strict", "exact", "similar")
DEFAULT_IMAGE_MATCH_MODE = "visual"
IMAGE_MATCH_MODE_LABELS = {
    "visual": "VISUAL  (Cross-Format + Color/BitDepth/Frame Guards)",
    "strict": "STRICT  (Same-Format + Color/BitDepth/Frame Guards)",
    "exact": "EXACT   (SHA-256 Binary Match Only for Images)",
    "similar": "SIMILAR (Include Color/Format Derivatives as [KEEP])",
}
SHINGLE_SIMILARITY_THRESHOLD = 0.68
MIN_SHINGLES_FOR_SIM = 25
SHINGLE_K = 5
MAX_SHINGLE_WORDS = 2500
MAX_PDF_DHASH_PAGES = 13  # Supports 12-page vs 13-page cover-sheet comparisons
MIN_COVER_SHEET_PAGES = 3

# ==============================================================================
# CACHE, IGNORE & PREVIEW CONFIGURATION
# ==============================================================================
CACHE_SCHEMA_VERSION = 2
APP_CONFIG_DIR_NAME = ".file-sift"
LOCAL_IGNORE_FILENAME = ".filesiftignore"
DEFAULT_IGNORE_PATTERNS = [
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
]

PREVIEW_MAX_LINES = 8
PREVIEW_MAX_LINE_LEN = 160

# ==============================================================================
# DEFENSIVE RESOURCE LIMITS (DoS / ZIP-BOMB / DECOMPRESSION-BOMB PROTECTION)
# ==============================================================================
MAX_ZIP_ENTRIES = 500
MAX_ZIP_SINGLE_XML_BYTES = 10 * 1024 * 1024  # 10 MiB per XML member
MAX_ZIP_TOTAL_XML_BYTES = 50 * 1024 * 1024   # 50 MiB total XML per archive
MAX_TEXT_READ_BYTES = 20 * 1024 * 1024       # 20 MiB cap for text/RTF/CSV/legacy reads
MAX_IGNORE_FILE_BYTES = 1 * 1024 * 1024      # 1 MiB cap for .filesiftignore / ignore.json
MAX_SHINGLES_UNCOMPRESSED_BYTES = 256 * 1024 # 256 KiB cap for cached shingle zlib decompression
MAX_PDF_TEXT_HEAD_PAGES = 150                # Cap head pages extracted on gigantic PDFs
MAX_PDF_TEXT_TAIL_PAGES = 10                 # Still inspect tail pages for DOI/copyright
MAX_IMAGE_PIXELS = 89_478_485                # Guard against Pillow decompression bombs


def get_app_data_dir() -> Path:
    """Return ~/.file-sift creating it with restrictive permissions on POSIX."""
    app_dir = Path.home() / APP_CONFIG_DIR_NAME
    if not app_dir.exists():
        app_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(app_dir, 0o700)
            except OSError:
                pass
    return app_dir


def get_platform_banner_tag() -> str:
    sys_name = platform.system().upper()
    if sys_name == "WINDOWS":
        return "CICS/WIN11"
    elif sys_name == "DARWIN":
        return "CICS/MACOS"
    elif sys_name == "LINUX":
        return "CICS/LINUX"
    return f"CICS/{sys_name[:6]}"
