import concurrent.futures
import curses
import hashlib
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image
from send2trash import send2trash

try:
    import docx  # python-docx
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

# Suppress MuPDF C-level console warnings
fitz.TOOLS.mupdf_display_errors(False)


# ==============================================================================
# FILETYPE CATEGORIES CONFIGURATION
# ==============================================================================
FILE_CATEGORIES = [
    {
        "key": "1",
        "id": "PDF",
        "label": "PDF Documents",
        "exts": {".pdf"},
        "default": True,
        "desc": "Binary, DOI, Text, Visual Page Hash & Preprint vs. VoR",
    },
    {
        "key": "2",
        "id": "IMG",
        "label": "Images & Photos",
        "exts": {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".gif"},
        "default": True,
        "desc": "Binary + Visual Perceptual Hash (catches resized/recompressed)",
    },
    {
        "key": "3",
        "id": "DOC",
        "label": "Word & Text Docs",
        "exts": {".doc", ".docx", ".odt", ".rtf", ".txt", ".md"},
        "default": True,
        "desc": "Binary + Extracted Text & Fuzzy Content Similarity",
    },
    {
        "key": "4",
        "id": "XLS",
        "label": "Spreadsheets",
        "exts": {".xls", ".xlsx", ".xlsm", ".ods", ".csv"},
        "default": False,
        "desc": "Binary + Sheet Cell Text Hash",
    },
    {
        "key": "5",
        "id": "PPT",
        "label": "Presentations",
        "exts": {".ppt", ".pptx", ".odp"},
        "default": False,
        "desc": "Binary + Slide Text Content Hash",
    },
    {
        "key": "6",
        "id": "MED",
        "label": "Audio & Video",
        "exts": {".mp3", ".wav", ".flac", ".m4a", ".aac", ".mp4", ".mkv", ".avi", ".mov", ".wmv"},
        "default": False,
        "desc": "Exact Byte-Size + SHA-256 Binary Hash",
    },
    {
        "key": "7",
        "id": "ARC",
        "label": "Archives & E-Books",
        "exts": {".zip", ".rar", ".7z", ".tar", ".gz", ".epub", ".mobi"},
        "default": False,
        "desc": "Exact Byte-Size + SHA-256 Binary Hash",
    },
]

EXT_TO_CAT = {}
for cat in FILE_CATEGORIES:
    for ext in cat["exts"]:
        EXT_TO_CAT[ext] = cat["id"]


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
    """Computes a 256-bit difference perceptual hash (dHash) as an integer."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return bits


def build_shingle_set(clean_text: str, k: int = 5) -> set[int]:
    words = clean_text.split()
    if len(words) < k:
        return set()
    words = words[:2500]
    return {hash(" ".join(words[i : i + k])) for i in range(len(words) - k + 1)}


def compute_binary_hash(filepath: Path) -> str:
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# ==============================================================================
# OFFICE & TEXT EXTRACTORS
# ==============================================================================
def extract_xml_zip_text(filepath: Path, target_prefixes: tuple[str, ...]) -> str:
    """Extracts text from XML-based archives (.docx, .xlsx, .pptx, .odt, .ods, .odp)."""
    chunks = []
    with zipfile.ZipFile(filepath, "r") as zf:
        for name in zf.namelist():
            if any(name.startswith(p) for p in target_prefixes) and name.endswith(".xml"):
                xml_bytes = zf.read(name)
                root = ET.fromstring(xml_bytes)
                for elem in root.iter():
                    if elem.text and elem.text.strip():
                        chunks.append(elem.text.strip())
    return " ".join(chunks)


def extract_legacy_doc_strings(filepath: Path) -> str:
    """Extracts readable UTF-16LE and ASCII text runs from legacy binary .doc/.xls/.ppt."""
    data = filepath.read_bytes()
    ascii_runs = re.findall(rb"[\x20-\x7E]{6,}", data)
    utf16_runs = re.findall(rb"(?:[\x20-\x7E]\x00){6,}", data)
    parts = [b.decode("ascii", errors="ignore") for b in ascii_runs]
    parts.extend(b.decode("utf-16le", errors="ignore") for b in utf16_runs)
    # Filter out internal OLE/Word metadata noise
    filtered = [
        p for p in parts
        if not any(tok in p for tok in ("Microsoft", "Root Entry", "Word.Document", "Normal.dot", "Times New Roman"))
    ]
    return " ".join(filtered)


# ==============================================================================
# PARALLEL FILE FINGERPRINT WORKER
# ==============================================================================
def extract_file_fingerprint(task: tuple[str, str, bool]) -> dict | None:
    """
    Worker function executed across CPU cores.
    task = (filepath_str, category_id, compute_bhash_flag)
    """
    fitz.TOOLS.mupdf_display_errors(False)
    filepath_str, cat_id, need_bhash = task
    filepath = Path(filepath_str)
    ext = filepath.suffix.lower()

    try:
        byte_size = filepath.stat().st_size
        b_hash = compute_binary_hash(filepath) if need_bhash else None

        result = {
            "path": filepath,
            "cat": cat_id,
            "ext": ext,
            "size": byte_size,
            "b_hash": b_hash,
            "doi": None,
            "pages": -1,
            "text_hash": None,
            "shingles": set(),
            "page_dhashes": [],
            "quality_score": 0,
            "stage_label": f"{cat_id}-{ext.lstrip('.').upper()[:3]}",
        }

        # 1. PDF FILES
        if cat_id == "PDF":
            doc = fitz.open(filepath_str)
            if doc.is_encrypted or len(doc) == 0:
                doc.close()
                result["stage_label"] = "PDF-ENC"
                return result

            page_count = len(doc)
            metadata = doc.metadata or {}
            raw_pages_text = []
            page_dhashes = []

            for idx, page in enumerate(doc):
                raw_pages_text.append(page.get_text("text") or "")
                if idx < 12:
                    pix = page.get_pixmap(dpi=28, colorspace=fitz.csGRAY, alpha=False)
                    img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                    page_dhashes.append(compute_dhash_int(img))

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
            if len(clean_text) > 40:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                result["shingles"] = build_shingle_set(clean_text, k=5)

        # 2. IMAGE FILES (JPEG, PNG, TIFF, BMP, WEBP, GIF)
        elif cat_id == "IMG":
            with Image.open(filepath) as img:
                w, h = img.size
                # Prefer lossless/higher-resolution images when auto-selecting KEEP
                fmt_bonus = 20 if ext in {".tif", ".tiff", ".png", ".bmp"} else 0
                result["quality_score"] = (w * h) // 10000 + fmt_bonus
                result["stage_label"] = f"{w}x{h}"
                # Use frame 0 for multi-page TIFF or animated GIF/WEBP
                img.seek(0)
                result["page_dhashes"] = [compute_dhash_int(img)]

        # 3. WORD & TEXT DOCUMENTS (.doc, .docx, .odt, .rtf, .txt, .md)
        elif cat_id == "DOC":
            raw_text = ""
            if ext == ".docx":
                if HAS_DOCX:
                    d = docx.Document(filepath_str)
                    raw_text = "\n".join(p.text for p in d.paragraphs)
                    for tbl in d.tables:
                        for row in tbl.rows:
                            raw_text += "\n" + " ".join(c.text for c in row.cells)
                else:
                    raw_text = extract_xml_zip_text(filepath, ("word/document",))
                result["quality_score"] = 20
            elif ext == ".odt":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext == ".doc":
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5
            elif ext == ".rtf":
                raw = filepath.read_text(encoding="utf-8", errors="ignore")
                raw_text = re.sub(r"\\[a-z]+\d* ?|[{}]", " ", raw)
                result["quality_score"] = 10
            else:  # .txt, .md
                raw_text = filepath.read_text(encoding="utf-8", errors="ignore")
                result["quality_score"] = 10

            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 30:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                result["shingles"] = build_shingle_set(clean_text, k=5)

        # 4. SPREADSHEETS (.xls, .xlsx, .xlsm, .ods, .csv)
        elif cat_id == "XLS":
            raw_text = ""
            if ext in {".xlsx", ".xlsm"}:
                raw_text = extract_xml_zip_text(filepath, ("xl/sharedStrings", "xl/worksheets/"))
                result["quality_score"] = 20
            elif ext == ".ods":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext == ".csv":
                raw_text = filepath.read_text(encoding="utf-8", errors="ignore")
                result["quality_score"] = 10
            elif ext == ".xls":
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5

            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 20:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

        # 5. PRESENTATIONS (.ppt, .pptx, .odp)
        elif cat_id == "PPT":
            raw_text = ""
            if ext == ".pptx":
                raw_text = extract_xml_zip_text(filepath, ("ppt/slides/slide",))
                result["quality_score"] = 20
            elif ext == ".odp":
                raw_text = extract_xml_zip_text(filepath, ("content",))
                result["quality_score"] = 15
            elif ext == ".ppt":
                raw_text = extract_legacy_doc_strings(filepath)
                result["quality_score"] = 5

            clean_text = normalize_text_clean(raw_text)
            if len(clean_text) > 20:
                result["text_hash"] = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
                result["shingles"] = build_shingle_set(clean_text, k=5)

        return result
    except Exception:
        return None


# ==============================================================================
# MULTI-FORMAT DUPLICATE SCANNER
# ==============================================================================
def visual_pages_match(dhashes_a: list[int], dhashes_b: list[int], max_bit_diff: int = 20) -> bool:
    if not dhashes_a or len(dhashes_a) != len(dhashes_b):
        return False
    for ha, hb in zip(dhashes_a, dhashes_b):
        if (ha ^ hb).bit_count() > max_bit_diff:
            return False
    return True


def text_containment_similarity(shingles_a: set[int], shingles_b: set[int]) -> float:
    if not shingles_a or not shingles_b:
        return 0.0
    smaller = min(len(shingles_a), len(shingles_b))
    if smaller < 25:
        return 0.0
    return len(shingles_a & shingles_b) / smaller


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, x: int, y: int) -> bool:
        rx, ry = self.find(x), self.find(y)
        if rx != ry:
            self.parent[ry] = rx
            return True
        return False


def scan_files_multiformat(
    folder: Path,
    selected_cat_ids: set[str],
    progress_callback=None,
) -> list[dict]:
    """Scans selected file categories using multi-core content, visual, and binary hashing."""
    allowed_exts = set()
    for cat in FILE_CATEGORIES:
        if cat["id"] in selected_cat_ids:
            allowed_exts.update(cat["exts"])

    if not allowed_exts:
        return []

    candidate_files = []
    size_counts = defaultdict(int)

    for p in folder.rglob("*"):
        if p.is_file():
            ext = p.suffix.lower()
            if ext in allowed_exts:
                try:
                    sz = p.stat().st_size
                    cat_id = EXT_TO_CAT[ext]
                    candidate_files.append((p, cat_id, sz))
                    size_counts[sz] += 1
                except OSError:
                    continue

    # Optimization: For pure binary categories (MED, ARC), skip files with unique byte sizes!
    tasks = []
    for p, cat_id, sz in candidate_files:
        if cat_id in {"MED", "ARC"} and size_counts[sz] < 2:
            continue
        need_bhash = size_counts[sz] > 1
        tasks.append((str(p), cat_id, need_bhash))

    total = len(tasks)
    if total < 2:
        return []

    records = []
    workers = min(8, os.cpu_count() or 4)
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(extract_file_fingerprint, t) for t in tasks]
        for idx, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
            if progress_callback and (idx % 5 == 0 or idx == total):
                progress_callback(idx, total)
            res = fut.result()
            if res:
                records.append(res)

    n = len(records)
    uf = UnionFind(n)
    pair_reasons = {}

    def link(i: int, j: int, code: str):
        if uf.union(i, j):
            pair_reasons[(min(i, j), max(i, j))] = code

    # Tier 1: Exact Binary Hash (100% byte-identical across any format)
    by_bhash = defaultdict(list)
    for idx, r in enumerate(records):
        if r["b_hash"]:
            by_bhash[r["b_hash"]].append(idx)
    for idxs in by_bhash.values():
        for k in range(1, len(idxs)):
            link(idxs[0], idxs[k], "HASH-100")

    # Tier 2: Canonical DOI Match (PDFs)
    by_doi = defaultdict(list)
    for idx, r in enumerate(records):
        if r["doi"]:
            by_doi[r["doi"]].append(idx)
    for idxs in by_doi.values():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    sim = text_containment_similarity(records[i]["shingles"], records[j]["shingles"])
                    if sim >= 0.20 or (not records[i]["shingles"] and not records[j]["shingles"]):
                        link(i, j, "DOI-MATC")

    # Tier 3: Normalized Text Content Hash (PDF, DOC/DOCX/TXT, XLS/XLSX, PPT/PPTX)
    by_thash = defaultdict(list)
    for idx, r in enumerate(records):
        if r["text_hash"]:
            by_thash[(r["cat"], r["text_hash"])].append(idx)
    for idxs in by_thash.values():
        for k in range(1, len(idxs)):
            link(idxs[0], idxs[k], "CONT-TXT")

    # Tier 4: Visual Perceptual Hamming Match (Images & Same-Length PDFs)
    by_vis_bucket = defaultdict(list)
    for idx, r in enumerate(records):
        if r["page_dhashes"]:
            by_vis_bucket[(r["cat"], len(r["page_dhashes"]))].append(idx)
    for (cat_id, _), idxs in by_vis_bucket.items():
        # Slightly tighter threshold (14/256 bits) for single images to avoid false positives
        tol = 14 if cat_id == "IMG" else 22
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    if visual_pages_match(records[i]["page_dhashes"], records[j]["page_dhashes"], max_bit_diff=tol):
                        link(i, j, "VIS-HAMM")

    # Tier 5: Fuzzy N-Gram Text Containment (>= 68% within same document category)
    by_cat_shingles = defaultdict(list)
    for idx, r in enumerate(records):
        if len(r["shingles"]) >= 25:
            by_cat_shingles[r["cat"]].append(idx)
    for idxs in by_cat_shingles.values():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if uf.find(i) != uf.find(j):
                    sim = text_containment_similarity(records[i]["shingles"], records[j]["shingles"])
                    if sim >= 0.68:
                        link(i, j, f"SIM-{int(sim*100):02d}%")

    clusters = defaultdict(list)
    for idx in range(n):
        clusters[uf.find(idx)].append(idx)

    duplicate_groups = []
    for root_idx, member_idxs in clusters.items():
        if len(member_idxs) > 1:
            member_idxs.sort(
                key=lambda idx: (
                    -records[idx]["quality_score"],
                    bool(re.search(r"(_\d+|\(\d+\)|copy)", records[idx]["path"].stem, re.I)),
                    len(records[idx]["path"].name),
                    records[idx]["path"].stat().st_mtime,
                )
            )
            codes = [code for (x, y), code in pair_reasons.items() if uf.find(x) == root_idx]
            best_code = codes[0] if codes else "DUP-FILE"
            duplicate_groups.append({
                "code": best_code,
                "items": [
                    {
                        "path": records[i]["path"],
                        "cat": records[i]["cat"],
                        "stage_label": records[i]["stage_label"],
                    }
                    for i in member_idxs
                ],
            })

    return duplicate_groups


# ==============================================================================
# COBOL SCREENS
# ==============================================================================
class CobolScreenApp:
    def __init__(self, stdscr, base_folder: Path, groups: list[dict]):
        self.stdscr = stdscr
        self.base_folder = base_folder
        self.groups = groups
        self.rows = []
        self.ignored_groups = set()
        self.cursor = 0
        self.scroll_offset = 0
        self.status_msg = "SPACE=TOGGLE | G=KEEP GRP | X=DISMISS | R=RESCAN | N=NEW DIR | F10=TRASH"

        self._init_colors()
        self._build_flat_rows()

    def _init_colors(self):
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(2, curses.COLOR_GREEN, curses.COLOR_BLACK)
        curses.init_pair(3, curses.COLOR_RED, curses.COLOR_BLACK)
        curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)

    def _build_flat_rows(self):
        self.rows.clear()
        for idx, grp in enumerate(self.groups, start=1):
            grp_id = f"G{idx:03d}"
            for f_idx, item in enumerate(grp["items"]):
                fpath = item["path"]
                rel = str(fpath.parent.relative_to(self.base_folder))
                if rel == ".":
                    rel = "\\"
                self.rows.append({
                    "grp_num": grp_id,
                    "code": grp["code"],
                    "cat": item["cat"],
                    "stage_label": item["stage_label"],
                    "action": "KEEP" if f_idx == 0 else "TRASH",
                    "path": fpath,
                    "name": fpath.name,
                    "size_kb": f"{fpath.stat().st_size / 1024:8.1f}",
                    "rel_dir": rel,
                    "is_first_in_group": (f_idx == 0),
                })

    def _keep_entire_group(self):
        if not self.rows:
            return
        target_grp = self.rows[self.cursor]["grp_num"]
        self.ignored_groups.add(target_grp)
        for r in self.rows:
            if r["grp_num"] == target_grp:
                r["action"] = "KEEP"
        self.status_msg = f"GROUP {target_grp} MARKED FALSE-POSITIVE: ALL FILES SET TO [KEEP]"

    def _dismiss_group(self):
        if not self.rows:
            return
        target_grp = self.rows[self.cursor]["grp_num"]
        self.rows = [r for r in self.rows if r["grp_num"] != target_grp]
        if self.cursor >= len(self.rows):
            self.cursor = max(0, len(self.rows) - 1)
        self.status_msg = f"GROUP {target_grp} DISMISSED FROM REVIEW LIST (NO FILES DELETED)."

    def _auto_select_dups(self):
        for r in self.rows:
            if r["grp_num"] in self.ignored_groups:
                r["action"] = "KEEP"
            else:
                r["action"] = "KEEP" if r["is_first_in_group"] else "TRASH"
        self.status_msg = "AUTO-SELECT APPLIED (FALSE-POSITIVE GROUPS KEPT INTACT)"

    def _keep_all(self):
        for r in self.rows:
            r["action"] = "KEEP"
        self.status_msg = "RESET COMPLETE: ALL FILES MARKED [KEEP]"

    def _safe_addstr(self, y: int, x: int, text: str, attr=0):
        max_y, max_x = self.stdscr.getmaxyx()
        if 0 <= y < max_y and 0 <= x < max_x:
            trimmed = text[: max_x - x - 1]
            try:
                self.stdscr.addstr(y, x, trimmed, attr)
            except curses.error:
                pass

    def _confirm_and_execute(self) -> bool:
        to_trash = [r["path"] for r in self.rows if r["action"] == "TRASH"]
        if not to_trash:
            self.status_msg = "WARNING: NO RECORDS MARKED [TRASH]. NOTHING TO PROCESS."
            return False

        max_y, max_x = self.stdscr.getmaxyx()
        box_w = min(64, max_x - 4)
        box_h = 7
        start_y = max(2, (max_y - box_h) // 2)
        start_x = max(2, (max_x - box_w) // 2)

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.bkgd(" ", curses.color_pair(4))
        win.box()
        win.addstr(1, 2, "CONFIRMATION REQUIRED - SEND TO RECYCLE BIN", curses.A_BOLD | curses.color_pair(3))
        win.addstr(3, 2, f"RECORDS MARKED FOR TRASH : {len(to_trash)} FILE(S)")
        win.addstr(5, 2, "PRESS [Y] TO EXECUTE OR [N] TO ABORT...", curses.A_BOLD)
        win.refresh()

        while True:
            ch = win.getch()
            if ch in (ord("y"), ord("Y")):
                deleted = 0
                errors = 0
                for p in to_trash:
                    try:
                        send2trash(os.path.normpath(str(p)))
                        deleted += 1
                    except Exception:
                        errors += 1
                self.status_msg = f"JOB COMPLETE: {deleted} SENT TO TRASH ({errors} ERR). [R]=RESCAN [N]=NEW [F3]=EXIT"
                self.rows = [r for r in self.rows if r["action"] != "TRASH"]
                self.cursor = 0
                self.scroll_offset = 0
                return True
            elif ch in (ord("n"), ord("N"), 27):
                self.status_msg = "OPERATION CANCELLED BY OPERATOR."
                return False

    def render(self):
        self.stdscr.erase()
        max_y, max_x = self.stdscr.getmaxyx()

        active_groups = len({r["grp_num"] for r in self.rows})
        banner = f" SYS-FILE-DEDUP   CICS/WIN11   MULTI-FORMAT-MAP   GROUPS: {active_groups:03d}   FILES: {len(self.rows):04d} "
        self._safe_addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)

        dir_line = f" TARGET-DIR ===> {str(self.base_folder)}"
        self._safe_addstr(1, 0, dir_line, curses.color_pair(1))

        self._safe_addstr(2, 0, "=" * (max_x - 1), curses.color_pair(1))
        header = f" {'GRP':<4} {'TYPE':<4} {'MATCH':<8} {'INFO':<9} {'ACT':<7} {'SIZE(KB)':>8}  {'FILE-NAME':<32} {'SUB-FOLDER'}"
        self._safe_addstr(3, 0, header, curses.color_pair(1) | curses.A_BOLD)
        self._safe_addstr(4, 0, "-" * (max_x - 1), curses.color_pair(1))

        list_top = 5
        list_bottom = max_y - 4
        visible_rows = max(1, list_bottom - list_top)

        if self.cursor < self.scroll_offset:
            self.scroll_offset = self.cursor
        elif self.cursor >= self.scroll_offset + visible_rows:
            self.scroll_offset = self.cursor - visible_rows + 1

        for idx in range(visible_rows):
            row_idx = self.scroll_offset + idx
            if row_idx >= len(self.rows):
                break

            r = self.rows[row_idx]
            y = list_top + idx
            is_selected = (row_idx == self.cursor)

            act_tag = f"[{r['action']:<5}]"
            fname = r["name"][:31].ljust(32)
            info_col = r["stage_label"][:9].ljust(9)
            line_text = (
                f" {r['grp_num']:<4} {r['cat']:<4} {r['code']:<8} {info_col} "
                f"{act_tag:<7} {r['size_kb']}  {fname} {r['rel_dir']}"
            )

            if is_selected:
                self._safe_addstr(y, 0, line_text.ljust(max_x - 1), curses.color_pair(5) | curses.A_BOLD)
            else:
                color = curses.color_pair(2) if r["action"] == "KEEP" else curses.color_pair(3)
                self._safe_addstr(y, 0, line_text, color)

        trash_count = sum(1 for r in self.rows if r["action"] == "TRASH")
        keep_count = len(self.rows) - trash_count

        self._safe_addstr(max_y - 3, 0, "-" * (max_x - 1), curses.color_pair(1))
        msg_bar = f" MSG: {self.status_msg} | KEEP:{keep_count} TRASH:{trash_count}"
        self._safe_addstr(max_y - 2, 0, msg_bar, curses.color_pair(4) | curses.A_BOLD)

        pf_bar = " [SPACE]=TOGGLE [G]=KEEP-GRP [X]=DISMISS [R]=RESCAN [N]=NEW-DIR [F4]=AUTO [F10]=TRASH [F3]=EXIT"
        self._safe_addstr(max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))

        self.stdscr.refresh()

    def run(self) -> str:
        curses.curs_set(0)
        self.stdscr.keypad(True)

        while True:
            self.render()
            key = self.stdscr.getch()

            if key in (curses.KEY_UP, ord("k"), ord("K")):
                if self.rows:
                    self.cursor = max(0, self.cursor - 1)
            elif key in (curses.KEY_DOWN, ord("j"), ord("J")):
                if self.rows:
                    self.cursor = min(len(self.rows) - 1, self.cursor + 1)
            elif key == curses.KEY_PPAGE:
                self.cursor = max(0, self.cursor - 10)
            elif key == curses.KEY_NPAGE:
                if self.rows:
                    self.cursor = min(len(self.rows) - 1, self.cursor + 10)
            elif key in (ord(" "), 10, 13, curses.KEY_ENTER):
                if self.rows:
                    curr = self.rows[self.cursor]["action"]
                    self.rows[self.cursor]["action"] = "KEEP" if curr == "TRASH" else "TRASH"
                    self.status_msg = f"UPDATED {self.rows[self.cursor]['name']} -> [{self.rows[self.cursor]['action']}]"
            elif key in (ord("g"), ord("G")):
                self._keep_entire_group()
            elif key in (ord("x"), ord("X"), curses.KEY_DC):
                self._dismiss_group()
            elif key in (ord("r"), ord("R")):
                return "RESCAN"
            elif key in (ord("n"), ord("N")):
                return "NEW"
            elif key in (curses.KEY_F4, ord("4")):
                self._auto_select_dups()
            elif key in (curses.KEY_F5, ord("5")):
                self._keep_all()
            elif key in (curses.KEY_F10, ord("0")):
                if self.rows:
                    self._confirm_and_execute()
            elif key in (curses.KEY_F3, 27, ord("q"), ord("Q")):
                return "EXIT"


def prompt_directory_cobol(stdscr, default_path: Path | None = None) -> Path | None:
    """Custom COBOL Line-Editor with clean bright-white text and full arrow editing."""
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, curses.COLOR_BLACK)
    curses.init_pair(2, curses.COLOR_GREEN, curses.COLOR_BLACK)
    curses.init_pair(3, curses.COLOR_RED, curses.COLOR_BLACK)
    curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK)
    curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLACK)
    curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)

    curses.noecho()
    curses.curs_set(1)
    stdscr.keypad(True)

    buf = list(str(default_path)) if default_path else []
    cursor_pos = len(buf)
    view_offset = 0
    error_msg = ""

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        banner = " SYS-FILE-DEDUP   CICS/WIN11   DIRECTORY-SELECTION-MAP "
        stdscr.addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        stdscr.addstr(2, 2, "ENTER OR EDIT FOLDER PATH TO SCAN (USE '.' FOR CURRENT FOLDER):", curses.color_pair(1) | curses.A_BOLD)
        stdscr.addstr(3, 2, "KEYS: [LEFT/RIGHT/HOME/END]=MOVE  [BKSP/DEL]=EDIT  [CTRL+U/ESC]=CLEAR", curses.color_pair(1))

        if error_msg:
            stdscr.addstr(5, 2, f"ERR: {error_msg}", curses.color_pair(3) | curses.A_BOLD)

        prompt_label = "PATH ===> "
        field_y = 7
        field_x = 2 + len(prompt_label)
        field_width = max(20, max_x - field_x - 3)

        stdscr.addstr(field_y, 2, prompt_label, curses.color_pair(2) | curses.A_BOLD)

        if cursor_pos < view_offset:
            view_offset = cursor_pos
        elif cursor_pos >= view_offset + field_width:
            view_offset = cursor_pos - field_width + 1

        visible_text = "".join(buf[view_offset : view_offset + field_width])
        stdscr.addstr(field_y, field_x, visible_text.ljust(field_width), curses.color_pair(5) | curses.A_BOLD)

        pf_bar = " [ENTER]=NEXT STEP   [CTRL+U / ESC]=CLEAR LINE   [LEAVE BLANK + ENTER]=EXIT "
        stdscr.addstr(max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))

        stdscr.move(field_y, field_x + (cursor_pos - view_offset))
        stdscr.refresh()

        ch = stdscr.get_wch()

        if ch in ("\n", "\r", curses.KEY_ENTER):
            raw_input = "".join(buf).strip().strip('"').strip("'")
            if not raw_input:
                return None
            target = Path(raw_input).resolve()
            if target.is_dir():
                return target
            else:
                error_msg = f"INVALID DIRECTORY: '{raw_input}' - EDIT PATH AND PRESS ENTER."
        elif ch == curses.KEY_LEFT:
            cursor_pos = max(0, cursor_pos - 1)
        elif ch == curses.KEY_RIGHT:
            cursor_pos = min(len(buf), cursor_pos + 1)
        elif ch == curses.KEY_HOME:
            cursor_pos = 0
        elif ch == curses.KEY_END:
            cursor_pos = len(buf)
        elif ch in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if cursor_pos > 0:
                buf.pop(cursor_pos - 1)
                cursor_pos -= 1
                error_msg = ""
        elif ch == curses.KEY_DC:
            if cursor_pos < len(buf):
                buf.pop(cursor_pos)
                error_msg = ""
        elif ch in ("\x15", "\x1b"):
            buf.clear()
            cursor_pos = 0
            view_offset = 0
            error_msg = ""
        elif isinstance(ch, str) and ch.isprintable():
            buf.insert(cursor_pos, ch)
            cursor_pos += 1
            error_msg = ""


def prompt_filetypes_cobol(stdscr, folder: Path, preselected: set[str] | None = None) -> set[str] | None:
    """COBOL Checklist Map allowing user to choose which file categories to scan."""
    curses.curs_set(0)
    stdscr.keypad(True)

    selected = set(preselected) if preselected is not None else {
        c["id"] for c in FILE_CATEGORIES if c["default"]
    }
    cursor = 0
    warn_msg = ""

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        banner = " SYS-FILE-DEDUP   CICS/WIN11   FILETYPE-SELECTION-MAP "
        stdscr.addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        stdscr.addstr(1, 2, f"TARGET-DIR ===> {folder}", curses.color_pair(1))
        stdscr.addstr(3, 2, "SELECT FILE TYPES TO SCAN (REDUCES SCAN TIME & CPU EFFORT):", curses.color_pair(1) | curses.A_BOLD)

        header = f"   {'SEL':<5} {'KEY':<4} {'CATEGORY':<20} {'EXTENSIONS'}"
        stdscr.addstr(5, 2, header, curses.color_pair(1) | curses.A_BOLD)
        stdscr.addstr(6, 2, "-" * (max_x - 4), curses.color_pair(1))

        for idx, cat in enumerate(FILE_CATEGORIES):
            y = 7 + idx
            is_checked = cat["id"] in selected
            mark = "[X]" if is_checked else "[ ]"
            exts_str = ", ".join(sorted(cat["exts"]))
            row_str = f"   {mark:<5} [{cat['key']}]  {cat['label']:<20} {exts_str}"

            if idx == cursor:
                stdscr.addstr(y, 2, row_str.ljust(max_x - 4), curses.color_pair(5) | curses.A_BOLD | curses.A_REVERSE)
            else:
                color = curses.color_pair(2) if is_checked else curses.color_pair(1)
                stdscr.addstr(y, 2, row_str, color)

        # Show detection method description for highlighted category
        curr_cat = FILE_CATEGORIES[cursor]
        stdscr.addstr(15, 2, "-" * (max_x - 4), curses.color_pair(1))
        stdscr.addstr(16, 2, f"ENGINE: {curr_cat['desc']}", curses.color_pair(4))

        if warn_msg:
            stdscr.addstr(18, 2, f"ERR: {warn_msg}", curses.color_pair(3) | curses.A_BOLD)

        pf_bar = " [SPACE/1-7]=TOGGLE  [A]=SELECT ALL  [C]=CLEAR ALL  [ENTER]=START SCAN  [B/ESC]=BACK "
        stdscr.addstr(max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))
        stdscr.refresh()

        key = stdscr.getch()
        warn_msg = ""

        if key in (curses.KEY_UP, ord("k"), ord("K")):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, ord("j"), ord("J")):
            cursor = min(len(FILE_CATEGORIES) - 1, cursor + 1)
        elif key == ord(" "):
            cid = FILE_CATEGORIES[cursor]["id"]
            if cid in selected:
                selected.remove(cid)
            else:
                selected.add(cid)
        elif ord("1") <= key <= ord("7"):
            idx = key - ord("1")
            if idx < len(FILE_CATEGORIES):
                cursor = idx
                cid = FILE_CATEGORIES[idx]["id"]
                if cid in selected:
                    selected.remove(cid)
                else:
                    selected.add(cid)
        elif key in (ord("a"), ord("A")):
            selected = {c["id"] for c in FILE_CATEGORIES}
        elif key in (ord("c"), ord("C")):
            selected.clear()
        elif key in (10, 13, curses.KEY_ENTER):
            if not selected:
                warn_msg = "SELECT AT LEAST ONE FILE TYPE CATEGORY BEFORE SCANNING."
            else:
                return selected
        elif key in (ord("b"), ord("B"), 27, curses.KEY_F3):
            return None


def show_no_duplicates_screen(stdscr, folder: Path, active_cats: set[str]) -> str:
    """COBOL status screen when 0 duplicates are found."""
    curses.curs_set(0)
    stdscr.keypad(True)

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        banner = " SYS-FILE-DEDUP   CICS/WIN11   SCAN-COMPLETE-MAP "
        stdscr.addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        stdscr.addstr(2, 2, f"TARGET-DIR ===> {folder}", curses.color_pair(1))
        stdscr.addstr(3, 2, f"FILE-TYPES ===> {', '.join(sorted(active_cats))}", curses.color_pair(1))
        stdscr.addstr(5, 2, "SCAN COMPLETE: 0 DUPLICATE FILE GROUPS FOUND.", curses.color_pair(2) | curses.A_BOLD)
        stdscr.addstr(7, 2, "SELECT NEXT OPERATION:", curses.color_pair(1) | curses.A_BOLD)
        stdscr.addstr(9, 4, "[R]  RE-SCAN THIS SAME FOLDER", curses.color_pair(2))
        stdscr.addstr(10, 4, "[N]  NEW SCAN (CHANGE FOLDER OR FILE TYPES)", curses.color_pair(2))
        stdscr.addstr(11, 4, "[F3] EXIT PROGRAM", curses.color_pair(3))

        pf_bar = " [R]=RE-SCAN FOLDER   [N]=NEW SCAN   [F3/ESC]=EXIT "
        stdscr.addstr(max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("r"), ord("R")):
            return "RESCAN"
        elif key in (ord("n"), ord("N")):
            return "NEW"
        elif key in (curses.KEY_F3, 27, ord("q"), ord("Q")):
            return "EXIT"


def main(stdscr):
    current_folder: Path | None = None
    selected_cats: set[str] | None = None
    next_action = "NEW"

    while next_action != "EXIT":
        if next_action == "NEW" or current_folder is None or not selected_cats:
            while True:
                chosen_folder = prompt_directory_cobol(stdscr, default_path=current_folder)
                if not chosen_folder:
                    return
                chosen_cats = prompt_filetypes_cobol(stdscr, chosen_folder, preselected=selected_cats)
                if chosen_cats is not None:
                    current_folder = chosen_folder
                    selected_cats = chosen_cats
                    break
                # Pressing [B/ESC] on the filetype map returns to edit the folder path
                current_folder = chosen_folder

        def update_progress(curr, total):
            stdscr.addstr(
                9, 2,
                f"MULTI-CORE SCANNING {curr:04d} OF {total:04d} FILES ({', '.join(sorted(selected_cats))})...   ",
                curses.color_pair(2) | curses.A_BOLD
            )
            stdscr.refresh()

        curses.curs_set(0)
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        banner = " SYS-FILE-DEDUP   CICS/WIN11   SCAN-EXECUTION-MAP "
        stdscr.addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        stdscr.addstr(2, 2, f"TARGET-DIR ===> {current_folder}", curses.color_pair(1))
        stdscr.addstr(3, 2, f"FILE-TYPES ===> {', '.join(sorted(selected_cats))}", curses.color_pair(1))
        stdscr.addstr(9, 2, "INDEXING & LAUNCHING PARALLEL WORKERS... PLEASE WAIT.", curses.color_pair(2) | curses.A_BOLD)
        stdscr.refresh()

        groups = scan_files_multiformat(current_folder, selected_cats, progress_callback=update_progress)
        if not groups:
            next_action = show_no_duplicates_screen(stdscr, current_folder, selected_cats)
        else:
            app = CobolScreenApp(stdscr, current_folder, groups)
            next_action = app.run()


if __name__ == "__main__":
    curses.wrapper(main)