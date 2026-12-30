"""Multi-format file fingerprinting and hardened content extractors."""

import hashlib
import os
import re
import stat
import unicodedata
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image

from file_sift.config import (
    MAX_IMAGE_PIXELS,
    MAX_PDF_DHASH_PAGES,
    MAX_PDF_TEXT_HEAD_PAGES,
    MAX_PDF_TEXT_TAIL_PAGES,
    MAX_SHINGLE_WORDS,
    MAX_TEXT_READ_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_SINGLE_XML_BYTES,
    MAX_ZIP_TOTAL_XML_BYTES,
    MIN_SHINGLES_FOR_SIM,
    PREVIEW_MAX_LINE_LEN,
    PREVIEW_MAX_LINES,
    SHINGLE_K,
)
from file_sift.ignores import canonicalize_path
from file_sift.image_features import (
    extract_image_features,
    format_image_preview_text,
    format_image_stage_label,
    to_grayscale_8bit,
)
from file_sift.minhash import compute_minhash_signature, hash_shingle_64

# Suppress MuPDF C-level console warnings and Pillow warnings from corrupting curses
fitz.TOOLS.mupdf_display_errors(False)
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)
warnings.filterwarnings("ignore", category=UserWarning, module=r"^PIL(\.|$)")

# ==============================================================================
# REGEX & TEXT HELPERS
# ==============================================================================
DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+\b", re.IGNORECASE)
NOISE_LINE_REGEX = re.compile(
    r"^(accepted article|downloaded from https?://.*|wileyonlinelibrary\.com.*|"
    r"this article is protected by copyright.*|springer|crossmark|\d{1,3})$",
    re.IGNORECASE,
)

PREPRINT_PATTERNS = [
    re.compile(r"\baccepted article\b", re.I),
    re.compile(r"undergone full peer review but has not been through the copyediting", re.I),
    re.compile(r"\bauthor['’]?s? accepted manuscript\b", re.I),
    re.compile(r"\bpreprint\b", re.I),
    re.compile(r"\barxiv:\s*\d{4}\.\d+", re.I),
    re.compile(r"\b(bio|med|chem)rxiv\b", re.I),
    re.compile(r"\brunning title\s*:", re.I),
    re.compile(r"\bauthor responsible for correspondence\b", re.I),
]

PUBLISHED_PATTERNS = [
    re.compile(r"\bhow to cite this article\s*:", re.I),
    re.compile(r"\b(19|20)\d{2}\s*;\s*\d+\s*:\s*\d+\s*[-–]\s*\d+", re.I),
    re.compile(r"\((19|20)\d{2}\)\s*\d+\s*:\s*\d+\s*[-–]\s*\d+", re.I),
    re.compile(r"\bpublished online\s*:", re.I),
    re.compile(r"\bcrossmark\b", re.I),
    re.compile(r"©\s*(19|20)\d{2}\s+(john wiley|springer|elsevier|oxford|cambridge|nature|taylor)", re.I),
    re.compile(r"\boriginal (article|paper)\b", re.I),
]

_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_XML_DANGEROUS_ENTITY_RE = re.compile(
    rb"<!ENTITY\b|<\x00!\x00E\x00N\x00T\x00I\x00T\x00Y\x00|\x00<\x00!\x00E\x00N\x00T\x00I\x00T\x00Y",
    re.IGNORECASE,
)


def classify_pdf_stage(raw_text: str, page_count: int) -> tuple[int, str]:
    sample = raw_text[:8000] + "\n" + raw_text[-4000:]
    score = 0
    for pat in PREPRINT_PATTERNS:
        if pat.search(sample):
            score -= 25
    for pat in PUBLISHED_PATTERNS:
        if pat.search(sample):
            score += 15
    if page_count > 0:
        words_per_page = len(raw_text.split()) / page_count
        if words_per_page >= 450:
            score += 10
        elif words_per_page < 280 and page_count >= 10:
            score -= 10

    if score <= -15:
        return score, "PREPRNT"
    elif score >= 15:
        return score, "PUB-VOR"
    return score, "STD-PDF"


def normalize_text_clean(raw_text: str) -> str:
    text = unicodedata.normalize("NFKC", raw_text)
    cleaned_lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or NOISE_LINE_REGEX.match(s):
            continue
        cleaned_lines.append(s)
    joined = " ".join(cleaned_lines).lower()
    joined = re.sub(r"[^\w\s]", " ", joined)
    return " ".join(joined.split())


def extract_preview_lines(
    raw_text: str,
    max_lines: int = PREVIEW_MAX_LINES,
    max_line_len: int = PREVIEW_MAX_LINE_LEN,
) -> str:
    """Extract up to ``max_lines`` sanitized non-empty lines for the COBOL preview modal."""
    if not raw_text:
        return ""
    lines: list[str] = []
    for raw_line in raw_text.splitlines():
        clean = _CTRL_CHARS_RE.sub(" ", raw_line).replace("\t", " ").strip()
        if not clean:
            continue
        lines.append(clean[:max_line_len])
        if len(lines) >= max_lines:
            break
    return "\n".join(lines)


def extract_doi(raw_text: str, metadata: dict) -> str | None:
    for val in (metadata or {}).values():
        if isinstance(val, str):
            m = DOI_REGEX.search(val)
            if m:
                return m.group(0).rstrip(".,;)").lower()
    m = DOI_REGEX.search(raw_text)
    if m:
        return m.group(0).rstrip(".,;)").lower()
    return None


def compute_dhash_int(img: Image.Image, hash_size: int = 16) -> int:
    gray = to_grayscale_8bit(img).resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return bits


def build_shingle_set(clean_text: str, k: int = SHINGLE_K) -> set[int]:
    """Build a deterministic set of 61-bit BLAKE2b hashes for k-word shingles."""
    words = clean_text.split()
    if len(words) < k:
        return set()
    words = words[:MAX_SHINGLE_WORDS]
    return {hash_shingle_64(" ".join(words[i : i + k])) for i in range(len(words) - k + 1)}


def compute_binary_hash(filepath: Path) -> str:
    """Compute SHA-256 of a regular non-symlink file safely (refuses symlinks and FIFOs)."""
    path = Path(filepath)
    if path.is_symlink():
        raise OSError("Refusing to hash symbolic link")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Refusing to hash non-regular file")
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb") as f:
            fd = -1
            for chunk in iter(lambda: f.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


# ==============================================================================
# HARDENED OFFICE & TEXT EXTRACTORS
# ==============================================================================
def _validate_zip_archive_limits(
    zf: zipfile.ZipFile,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_single_bytes: int = MAX_ZIP_SINGLE_XML_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_XML_BYTES,
) -> bool:
    """Reject ZIP archives exceeding defensive entry-count or uncompressed-size limits."""
    infos = zf.infolist()
    if len(infos) > max_entries:
        return False
    total_declared = 0
    for info in infos:
        if info.file_size > max_single_bytes:
            return False
        total_declared += info.file_size
        if total_declared > max_total_bytes:
            return False
    return True


def _read_bounded_zip_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_bytes: int,
) -> bytes | None:
    """Read a ZIP member with a hard decompressed-byte ceiling (defends against lying headers)."""
    with zf.open(info, "r") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        return None
    if _XML_DANGEROUS_ENTITY_RE.search(data):
        return None
    return data


def extract_xml_zip_text(
    filepath: Path,
    target_prefixes: tuple[str, ...],
    max_entries: int = MAX_ZIP_ENTRIES,
    max_single_bytes: int = MAX_ZIP_SINGLE_XML_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_XML_BYTES,
) -> str:
    """Safely extract text from Office/ODF ZIP XML streams with zip-bomb & entity guards."""
    chunks: list[str] = []
    total_read = 0

    with zipfile.ZipFile(filepath, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            return ""
        for info in infos:
            name = info.filename
            if not (any(name.startswith(p) for p in target_prefixes) and name.endswith(".xml")):
                continue
            if info.file_size > max_single_bytes:
                continue
            remaining = max_total_bytes - total_read
            if remaining <= 0:
                break
            limit = min(max_single_bytes, remaining)
            xml_bytes = _read_bounded_zip_member(zf, info, limit)
            if xml_bytes is None:
                continue
            total_read += len(xml_bytes)
            try:
                root = ET.fromstring(xml_bytes)
            except ET.ParseError:
                continue
            for elem in root.iter():
                if elem.text and elem.text.strip():
                    chunks.append(elem.text.strip())
    return " ".join(chunks)


def _read_bounded_bytes(filepath: Path, max_bytes: int = MAX_TEXT_READ_BYTES) -> bytes:
    with open(filepath, "rb") as fh:
        return fh.read(max_bytes)


def extract_legacy_doc_strings(filepath: Path) -> str:
    data = _read_bounded_bytes(filepath, MAX_TEXT_READ_BYTES)
    ascii_runs = re.findall(rb"[\x20-\x7E]{6,}", data)
    utf16_runs = re.findall(rb"(?:[\x20-\x7E]\x00){6,}", data)
    parts = [b.decode("ascii", errors="ignore") for b in ascii_runs]
    parts.extend(b.decode("utf-16le", errors="ignore") for b in utf16_runs)
    filtered = [
        p for p in parts
        if not any(tok in p for tok in ("Microsoft", "Root Entry", "Word.Document", "Normal.dot", "Times New Roman"))
    ]
    return " ".join(filtered)


def _extract_docx_text_safe(filepath: Path) -> str:
    """Extract .docx text safely via bounded XML reading without touching untrusted word/media parts."""
    try:
        with zipfile.ZipFile(filepath, "r") as zf:
            if not _validate_zip_archive_limits(zf):
                return ""
    except (zipfile.BadZipFile, OSError):
        return ""
    return extract_xml_zip_text(filepath, ("word/document",))


# ==============================================================================
# PARALLEL FILE FINGERPRINT WORKER
# ==============================================================================
def extract_file_fingerprint(task: tuple) -> dict | None:
    """Compute a complete fingerprint record for a single file (safe for ProcessPoolExecutor)."""
    # Keep MuPDF C-level warnings and Pillow warnings silent in every worker process
    fitz.TOOLS.mupdf_display_errors(False)
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)
    warnings.filterwarnings("ignore", category=UserWarning, module=r"^PIL(\.|$)")

    if len(task) == 5:
        filepath_str, cat_id, need_bhash, byte_size, mtime_ns = task
    else:
        filepath_str, cat_id, need_bhash = task
        byte_size = -1
        mtime_ns = -1

    filepath = Path(filepath_str)
    ext = filepath.suffix.lower()

    try:
        if byte_size < 0 or mtime_ns < 0:
            st = filepath.stat()
            byte_size = st.st_size
            mtime_ns = st.st_mtime_ns

        cpath = canonicalize_path(filepath)
        b_hash = compute_binary_hash(filepath) if need_bhash else None

        result = {
            "path": filepath,
            "canonical_path": cpath,
            "cat": cat_id,
            "ext": ext,
            "size": byte_size,
            "mtime_ns": mtime_ns,
            "b_hash": b_hash,
            "doi": None,
            "pages": -1,
            "text_hash": None,
            "shingles": set(),
            "minhash_sig": (),
            "page_dhashes": [],
            "img_features": None,
            "quality_score": 0,
            "stage_label": f"{cat_id}-{ext.lstrip('.').upper()[:3]}",
            "preview_text": "",
        }

        if cat_id == "PDF":
            doc = fitz.open(filepath_str)
            try:
                if doc.is_encrypted or len(doc) == 0:
                    result["stage_label"] = "PDF-ENC"
                    result["preview_text"] = "[ENCRYPTED OR EMPTY PDF]"
                    return result

                page_count = len(doc)
                metadata = doc.metadata or {}
                raw_pages_text = []
                page_dhashes = []

                if page_count <= MAX_PDF_TEXT_HEAD_PAGES + MAX_PDF_TEXT_TAIL_PAGES:
                    text_page_indices = set(range(page_count))
                else:
                    text_page_indices = set(range(MAX_PDF_TEXT_HEAD_PAGES)) | set(
                        range(page_count - MAX_PDF_TEXT_TAIL_PAGES, page_count)
                    )

                total_text_chars = 0
                for idx in range(page_count):
                    if idx not in text_page_indices and idx >= MAX_PDF_DHASH_PAGES:
                        continue
                    page = doc[idx]
                    if idx in text_page_indices and total_text_chars < MAX_TEXT_READ_BYTES:
                        ptxt = page.get_text("text") or ""
                        remaining_chars = MAX_TEXT_READ_BYTES - total_text_chars
                        if len(ptxt) > remaining_chars:
                            ptxt = ptxt[:remaining_chars]
                        raw_pages_text.append(ptxt)
                        total_text_chars += len(ptxt)
                    if idx < MAX_PDF_DHASH_PAGES:
                        rect = page.rect
                        max_pt = max(rect.width, rect.height)
                        if rect.width > 0 and rect.height > 0 and max_pt > 0:
                            # Clamp pixmap edge <= 1024 px to defend against giant /MediaBox bombs
                            scale = min(28.0 / 72.0, 1024.0 / max_pt)
                            pix = page.get_pixmap(
                                matrix=fitz.Matrix(scale, scale),
                                colorspace=fitz.csGRAY,
                                alpha=False,
                            )
                            img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                            page_dhashes.append(compute_dhash_int(img))
            finally:
                doc.close()

            full_raw = "\n".join(raw_pages_text)
            pub_score, pub_label = classify_pdf_stage(full_raw, page_count)
            doi = extract_doi(full_raw[:6000] + "\n" + full_raw[-3000:], metadata)
            clean_text = normalize_text_clean(full_raw)

            result["pages"] = page_count
            result["doi"] = doi
            result["page_dhashes"] = page_dhashes
            result["quality_score"] = pub_score
            result["stage_label"] = pub_label
            result["preview_text"] = extract_preview_lines(full_raw)
            if len(clean_text) > 40:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                shingles = build_shingle_set(clean_text, k=SHINGLE_K)
                result["shingles"] = shingles
                if len(shingles) >= MIN_SHINGLES_FOR_SIM:
                    result["minhash_sig"] = compute_minhash_signature(shingles)

        elif cat_id == "IMG":
            with Image.open(filepath) as img:
                w, h = img.size
                if w <= 0 or h <= 0 or w * h > MAX_IMAGE_PIXELS:
                    return None
                img.seek(0)
                img_features, rgb_work = extract_image_features(img, return_normalized_rgb=True)
                fmt_bonus = 20 if ext in {".tif", ".tiff", ".png", ".bmp"} else 0
                depth_bonus = 15 if img_features["bit_depth"] > 8 else 0
                frame_bonus = 10 if img_features["n_frames"] > 1 else 0
                result["quality_score"] = (w * h) // 10000 + fmt_bonus + depth_bonus + frame_bonus
                result["img_features"] = img_features
                result["stage_label"] = format_image_stage_label(img_features)
                result["preview_text"] = format_image_preview_text(img_features, ext)
                # Compute dHash from the same alpha-composited working image as pHash & chroma
                result["page_dhashes"] = [compute_dhash_int(rgb_work)]

        elif cat_id == "DOC":
            raw_text = ""
            if ext == ".docx":
                raw_text = _extract_docx_text_safe(filepath)
                result["quality_score"] = 20
            elif ext == ".odt":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext == ".doc":
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5
            elif ext == ".rtf":
                raw = _read_bounded_bytes(filepath, MAX_TEXT_READ_BYTES).decode("utf-8", errors="ignore")
                raw_text = re.sub(r"\\[a-z]+\d* ?|[{}]", " ", raw)
                result["quality_score"] = 10
            else:
                raw_text = _read_bounded_bytes(filepath, MAX_TEXT_READ_BYTES).decode("utf-8", errors="ignore")
                result["quality_score"] = 10

            result["preview_text"] = extract_preview_lines(raw_text)
            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 30:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                shingles = build_shingle_set(clean_text, k=SHINGLE_K)
                result["shingles"] = shingles
                if len(shingles) >= MIN_SHINGLES_FOR_SIM:
                    result["minhash_sig"] = compute_minhash_signature(shingles)

        elif cat_id == "XLS":
            raw_text = ""
            if ext in {".xlsx", ".xlsm"}:
                raw_text = extract_xml_zip_text(filepath, ("xl/sharedStrings", "xl/worksheets/"))
                result["quality_score"] = 20
            elif ext == ".ods":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext in {".csv", ".tsv"}:
                raw_text = _read_bounded_bytes(filepath, MAX_TEXT_READ_BYTES).decode("utf-8", errors="ignore")
                result["quality_score"] = 10
            elif ext == ".xls":
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5

            result["preview_text"] = extract_preview_lines(raw_text)
            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 20:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

        elif cat_id == "PPT":
            raw_text = ""
            if ext in {".pptx", ".ppsx"}:
                raw_text = extract_xml_zip_text(filepath, ("ppt/slides/slide",))
                result["quality_score"] = 20
            elif ext == ".odp":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext in {".ppt", ".pps"}:
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5

            result["preview_text"] = extract_preview_lines(raw_text)
            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 20:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                shingles = build_shingle_set(clean_text, k=SHINGLE_K)
                result["shingles"] = shingles
                if len(shingles) >= MIN_SHINGLES_FOR_SIM:
                    result["minhash_sig"] = compute_minhash_signature(shingles)

        elif cat_id == "DAT":
            raw_text = _read_bounded_bytes(filepath, MAX_TEXT_READ_BYTES).decode("utf-8", errors="ignore")
            result["quality_score"] = 10
            result["preview_text"] = extract_preview_lines(raw_text)
            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 20:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

        else:
            result["preview_text"] = f"[BINARY {cat_id} FILE - NO TEXT PREVIEW]"

        return result
    except Exception:
        return None
