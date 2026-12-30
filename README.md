# FILE-SIFT

```text
+====================================================================+
|  ######  ####  ##      ######         #####  ####  ######  ######  |
|  ##       ##   ##      ##            ##       ##   ##        ##    |
|  #####    ##   ##      #####   ====   ####    ##   #####     ##    |
|  ##       ##   ##      ##                ##   ##   ##        ##    |
|  ##      ####  ######  ######        #####   ####  ##        ##    |
|  IBM-3270 / COBOL DUPLICATE ENGINE     ::     AUTHOR: FABIO DOSSI  |
+====================================================================+
```

**`FILE-SIFT`** is a fast, multi-core, COBOL/IBM-3270-styled terminal application for finding and safely trashing duplicate files across **Windows 11, Linux, and macOS**.

> **Website & Downloads:** [https://fdossi.github.io/FILE-SIFT/](https://fdossi.github.io/FILE-SIFT/) · [Latest GitHub Release](https://github.com/fdossi/FILE-SIFT/releases/latest) · Created by **Fabio Dossi** · Licensed under **AGPLv3**

---

## Key Capabilities

* **Selective File-Type Scanning:** Choose exact categories (`PDF`, `IMG`, `DOC`, `XLS`, `PPT`, `MED`, `ARC`, `DAT`) before scanning to save CPU time.
* **5-Tier Intelligent Detection Engine:**
  1. **`HASH-100`** — Exact SHA-256 binary match.
  2. **`DOI-MATC`** — Canonical academic DOI matching (automatically distinguishes **Published Version of Record (`PUB-VOR`)** from **Preprints (`PREPRNT`)** and keeps the published version).
  3. **`CONT-TXT`** — Normalized text content hashing across PDFs, Word & Docs (`.doc`/`.docx`/`.odt`/`.rtf`/`.txt`/`.md`/`.markdown`/`.mdx`/`.mkd`/`.rst`/`.tex`/`.org`/`.adoc`/`.bib`/`.ris`), Spreadsheets (`.xlsx`/`.ods`/`.csv`/`.tsv`), Presentations (`.pptx`/`.ppsx`/`.odp`), and Data/Config files (`.json`/`.jsonl`/`.yaml`/`.yml`/`.toml`/`.xml`/`.ini`/`.cfg`/`.sql`).
  4. **`VIS-HAMM`, `VIS-COVR` & `VIS-DERI`** — Color-aware visual perceptual hashing (**256-bit `dHash` + 64-bit DCT `pHash`** indexed via an exact **BK-tree**, verified with **YCbCr chroma classification, 7×7 `Cb×Cr` histogram, 8×8 spatial chroma grid, aspect-ratio, bit-depth, and multi-frame guards**). Catches resized/recompressed copies (`.jpg`, `.jpeg`, `.jfif`, `.png`, `.tif`, `.webp`, `.bmp`, `.gif`, `.ico`) while distinguishing grayscale vs. pseudocolor images, different false-color palettes, 16-bit vs. 8-bit raw scientific TIFFs, and multi-frame z-stacks. PDF pages also support **cover-sheet tolerance (`VIS-COVR`)** for 1-page cover differences when `min(pages) >= 3`.
  5. **`SIM-XX%`** — Pure-Python **64-permutation MinHash + LSH (`16×4`)** index with exact n-gram containment verification (`>= 0.68`) for $O(N)$ fuzzy matching across large document collections.
* **SQLite Fingerprint Cache (`~/.file-sift/cache.db`):** Stores compact binary fingerprints keyed by `(canonical_path, file_size_bytes, mtime_ns, schema_version)` with automatic invalidation on file edits and automatic pruning of removed files.
* **Quick Preview & OS Viewer (`[V]` / `[O]`):** Inspect full path, byte size, timestamps, DOI, stage/dimensions, and the first 8 extracted text lines in a COBOL pop-up modal, or launch the file directly in your OS default viewer.
* **Directory-Level Keep Rule (`[K]`):** Keep every duplicate residing inside the highlighted file's parent folder across all non-ignored groups in a single keystroke.
* **Live Reclaimable Space & Audit Reports (`[E]`):** Live `RECLAIM:` byte counter in the status bar and timestamped `.csv` / `.txt` audit report export (`file-sift-report-YYYYMMDD-HHMMSS.{csv,txt}`).
* **Persistent Exclusions & False-Positive Whitelist:** Global `~/.file-sift/ignore.json` + folder-local `.filesiftignore` support, plus permanent false-positive pair whitelisting via `[G]`.
* **Live Progress Bars & Feedback:** Real-time COBOL ASCII progress bars (`[########----] 66.7%`) with file counters, reclaimed bytes, and current filename display during scanning, report export (`[E]`), and duplicate trashing (`F10`).
* **Safe Deletion Only:** Never permanently deletes files—all deletions require `F10` confirmation and go strictly through your operating system's **Recycle Bin / Trash** (`send2trash`).

---

## Installation & Usage

### Option 1: Windows 11 Standalone `.exe` (No Python Required)
1. Download **`FILE-SIFT.exe`** from the [GitHub Releases](../../releases) page.
2. Double-click `FILE-SIFT.exe` or run it from PowerShell / Windows Terminal:
   ```powershell
   .\FILE-SIFT.exe
   .\FILE-SIFT.exe "D:\MyDocuments" -t PDF,IMG
   ```

### Option 2: Install via `pip` on Linux, macOS, or Windows
Install directly from GitHub:
```bash
pip install git+https://github.com/fdossi/FILE-SIFT.git
```
*(Or clone the repository and run `pip install -e .` for local development)*

Run from any terminal:
```bash
file-sift
# Or pass a target folder and file types directly:
file-sift ~/Documents -t PDF,DOC,IMG
file-sift ~/Documents -t ALL
```

### CLI Flags

| Flag | Description |
| :--- | :--- |
| `path` | Optional directory path to pre-fill or scan immediately |
| `-t`, `--types TYPES` | Comma-separated categories (`PDF,IMG,DOC,XLS,PPT,MED,ARC,DAT` or `ALL`) |
| `--image-mode MODE` | Image matching strictness: `visual` *(default: cross-format + color/bit-depth/frame guards)*, `strict` *(same format + guards)*, `exact` *(SHA-256 only)*, or `similar` *(also surface derivatives as `VIS-DERI`, all defaulted to `[KEEP]`)* |
| `--same-format` | Shortcut for `--image-mode strict` (never groups e.g. `.tif` with `.png`) |
| `--clear-cache` | Clear the persistent SQLite fingerprint cache (`~/.file-sift/cache.db`) |
| `--reset-ignores` | Clear saved false-positive pair whitelists in `~/.file-sift/ignore.json` |
| `-v`, `--version` | Show `file-sift` version and exit |

---

## Ignoring Folders & Patterns (`.filesiftignore`)

`FILE-SIFT` automatically skips `.git`, `node_modules`, `__pycache__`, `.venv`, and `venv` by default (configurable in `~/.file-sift/ignore.json`) and ignores symbolic links/junctions to avoid loops.

You can also place a **`.filesiftignore`** file in the root of any scanned folder using gitignore-style lines:

```gitignore
# Ignore build and draft folders
archive/
drafts/*

# Ignore temporary or backup exports
*.tmp
*.bak
*_old.pdf
```

When reviewing duplicates, pressing **`[G]`** (`KEEP WHOLE GROUP`) prompts you to keep the group for the **current session (`[S]`)** or save its pairs **permanently (`[P]`)** to `~/.file-sift/ignore.json`. Run `file-sift --reset-ignores` at any time to clear saved pair whitelists.

---

## Running Tests & Building `FILE-SIFT.exe` Locally

### Run Automated QA Test Suite
```powershell
python -m pip install -e ".[dev]"
pytest -v
```

### Build Standalone Windows 11 `FILE-SIFT.exe`
```powershell
python -m pip install ".[build]"
pyinstaller --onefile --console --name FILE-SIFT --paths src src/file_sift/__main__.py
```
The standalone executable will be created at `dist\FILE-SIFT.exe`.

---

## COBOL Screen Controls

| Key | Action |
| :--- | :--- |
| `UP / DOWN` / `PGUP / PGDN` | Navigate records (`HOME / END` jump to start/end) |
| `SPACE` / `ENTER` | Toggle highlighted file between `[KEEP ]` and `[TRASH]` |
| `V` | Open Quick File Preview & Metadata pop-up (first 8 text lines, DOI, timestamps, size) |
| `O` | Open highlighted file in the OS default viewer (also works inside `[V]` modal) |
| `K` | **Keep All in Selected Folder** — mark copies in highlighted file's folder `[KEEP ]` and others `[TRASH]` across all non-ignored groups |
| `G` | Keep entire group — choose `[S]` session-only or `[P]` permanent false-positive whitelist |
| `E` | Export timestamped audit report (`file-sift-report-YYYYMMDD-HHMMSS.csv` / `.txt`) |
| `X` / `DEL` | Dismiss group from review list (no files deleted) |
| `R` | Re-scan current folder |
| `N` | Start new scan (change folder or file types) |
| `M` *(file-type screen)* | Cycle image comparison mode (`VISUAL` / `STRICT` / `EXACT` / `SIMILAR`) |
| `F4` (`4`) | Auto-select best copy to keep per group (`VIS-DERI` derivative groups remain `[KEEP ]`) |
| `F5` (`5`) | Reset all files to `[KEEP ]` |
| `F10` (`0`) | Confirm and move all `[TRASH]` files to Recycle Bin / Trash |
| `F3` / `ESC` / `Q` | Exit `FILE-SIFT` |

---

## License

Copyright (C) 2026 **Fabio Dossi**.

`FILE-SIFT` is free software: you can redistribute it and/or modify it under the terms of the **GNU Affero General Public License v3.0 (AGPLv3)** as published by the Free Software Foundation. See [LICENSE](LICENSE) for the full license text.
