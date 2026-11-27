# AGENTS.md

## Source of truth / layout
- The shipped app is `src/file_sift/` (src layout). `cli.py` holds all scanning logic and the curses TUI; `__main__.py` only calls `entry_point()`. Both console scripts (`file-sift`, `FILE-SIFT`) resolve to `file_sift.cli:entry_point`.
- Root `pdf_dedup_cobol.py` is an older standalone near-copy of `cli.py` (no argparse/`--types`, different TUI class). It is not what ships: change `src/file_sift/cli.py` first; only mirror changes there when deliberately maintaining the legacy script.
- `build/lib/`, `src/file_sift.egg-info/`, `build/`, `dist/`, and `.spec` files are ignored/generated artifacts — do not hand-edit. CI builds with the explicit `pyinstaller` command in `.github/workflows/release.yml`, not `FILE-SIFT.spec`.
- Version is duplicated in `pyproject.toml` and `src/file_sift/__init__.py`; bump both together.

## Commands
- Dev install: `python -m pip install -e .`; PyInstaller extra: `python -m pip install ".[build]"`.
- There is no test, lint, formatter, or typecheck config/suite. Smoke-check with `python -m file_sift --version` / `--help` after install, or `$env:PYTHONPATH='src'; python -m file_sift --version` on Windows without installing. Scanning is a curses TUI — verify it interactively.
- Build the Windows exe: `pyinstaller --onefile --console --name FILE-SIFT --paths src src/file_sift/__main__.py` (output `dist\FILE-SIFT.exe`). Pushing a `v*` tag runs `.github/workflows/release.yml` on windows-latest/Python 3.12 to upload the exe and publish a GitHub Release.
- `file-sift <dir> -t PDF,IMG` (or `-t ALL`) skips the folder/type prompts and scans immediately; unknown type tokens exit 1.

## Implementation quirks
- `entry_point()` calls `multiprocessing.freeze_support()` because scans use `ProcessPoolExecutor` (up to 8 workers); removing it breaks the frozen Windows exe.
- `fitz.TOOLS.mupdf_display_errors(False)` is set at import and again inside each worker — MuPDF C-level warnings corrupt the curses screen. Keep both calls.
- Supported formats come from `FILE_CATEGORIES`; `EXT_TO_CAT` is derived from it. Add new extensions/categories there, not in the scan loop. Detection thresholds (DOI overlap `0.20`, visual Hamming tolerance `14` for IMG / `22` otherwise, shingle similarity `0.68`) live in `scan_files_multiformat`.
- Deletion happens only after the F10 confirmation screen and goes through `send2trash(os.path.normpath(...))`. Never substitute `Path.unlink`/`rmtree`: trash-only deletion is the safety contract.
- Windows relies on the conditional `windows-curses` dependency; in non-TTY/headless environments the TUI cannot be exercised meaningfully.
