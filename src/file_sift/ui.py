"""COBOL/IBM-3270 curses TUI and testable review-state helpers for FILE-SIFT."""

import curses
import os
import platform
import re
import subprocess
from datetime import datetime
from pathlib import Path

from send2trash import send2trash

from file_sift import __app_name__, __author__, __version__
from file_sift.config import (
    DEFAULT_IMAGE_MATCH_MODE,
    EXT_TO_CAT,
    FILE_CATEGORIES,
    IMAGE_MATCH_MODE_LABELS,
    IMAGE_MATCH_MODES,
    get_platform_banner_tag,
)
from file_sift.exporter import export_audit_report, format_bytes
from file_sift.ignores import IgnoreManager
from file_sift.scanner import _is_reparse_or_symlink, scan_files_multiformat

_UI_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# ==============================================================================
# PURE / HEADLESS-TESTABLE STATE & SAFETY HELPERS
# ==============================================================================
def default_action_for_row(match_code: str, is_first_in_group: bool) -> str:
    """Return initial/auto-select action; visual derivatives (VIS-DERI) always default to KEEP."""
    if match_code == "VIS-DERI":
        return "KEEP"
    return "KEEP" if is_first_in_group else "TRASH"


def compute_reclaimable_bytes(rows: list[dict]) -> int:
    """Return total bytes of all rows currently marked [TRASH]."""
    return sum(int(r.get("size_bytes", 0)) for r in rows if r.get("action") == "TRASH")


def apply_directory_keep_rule(
    rows: list[dict],
    target_dir: Path,
    ignored_groups: set[str] | None = None,
) -> int:
    """For every non-ignored group with a member in ``target_dir``, keep files in ``target_dir``
    and mark copies in other directories as ``TRASH``. Returns number of groups updated."""
    ignored = ignored_groups or set()
    target_resolved = target_dir.resolve()

    groups_by_id: dict[str, list[dict]] = {}
    for r in rows:
        groups_by_id.setdefault(r["grp_num"], []).append(r)

    updated_groups = 0
    for grp_id, members in groups_by_id.items():
        if grp_id in ignored or any(m.get("code") == "VIS-DERI" for m in members):
            continue
        in_target = []
        for m in members:
            try:
                is_match = Path(m["path"]).parent.resolve() == target_resolved
            except OSError:
                is_match = Path(m["path"]).parent == target_dir
            in_target.append(is_match)

        if any(in_target):
            for m, keep_flag in zip(members, in_target):
                m["action"] = "KEEP" if keep_flag else "TRASH"
            updated_groups += 1

    return updated_groups


def format_progress_bar(current: int, total: int, width: int = 36) -> str:
    """Render an ASCII COBOL-style progress bar: ``[########------------]  40.0%``."""
    safe_width = max(4, int(width))
    if total <= 0:
        ratio = 0.0
    else:
        clamped = max(0, min(int(current), int(total)))
        ratio = clamped / int(total)
    filled = max(0, min(safe_width, int(round(ratio * safe_width))))
    return f"[{'#' * filled}{'-' * (safe_width - filled)}] {ratio * 100:5.1f}%"


def _has_symlink_ancestor(filepath: Path, base_folder: Path) -> bool:
    """Return True if ``filepath`` or any parent up to ``base_folder`` is a symlink/junction."""
    try:
        base_norm = Path(os.path.normpath(str(base_folder)))
        cur = Path(os.path.normpath(str(filepath)))
        while True:
            if _is_reparse_or_symlink(cur):
                return True
            if cur == base_norm or cur.parent == cur:
                break
            cur = cur.parent
    except OSError:
        return True
    return False


def trash_marked_files(
    rows: list[dict],
    trash_fn=send2trash,
    progress_callback=None,
    base_folder: Path | None = None,
) -> tuple[int, int, list[dict]]:
    """Send only rows marked ``TRASH`` to the OS trash via ``trash_fn`` (default: ``send2trash``).

    Never touches ``KEEP`` rows. Validates symlinks/junctions and optional ``base_folder``
    containment right before trashing to mitigate TOCTOU symlink swaps.
    Returns ``(deleted_count, error_count, remaining_rows)``.
    """
    deleted = 0
    errors = 0
    processed = 0
    reclaimed_bytes = 0
    remaining: list[dict] = []
    total_to_trash = sum(1 for r in rows if r.get("action") == "TRASH")

    for r in rows:
        if r.get("action") != "TRASH":
            remaining.append(r)
            continue
        fpath = Path(r["path"])
        fname = fpath.name
        if progress_callback is not None:
            progress_callback(processed, total_to_trash, fname, deleted, errors, reclaimed_bytes)
        try:
            if _is_reparse_or_symlink(fpath):
                raise ValueError("Refusing to trash symbolic link or junction.")
            if base_folder is not None:
                if _has_symlink_ancestor(fpath, base_folder):
                    raise ValueError("Refusing to traverse symlink/junction ancestor.")
                validate_safe_target_path(fpath, base_folder=base_folder)
            trash_fn(os.path.normpath(str(fpath)))
            deleted += 1
            reclaimed_bytes += int(r.get("size_bytes", 0))
        except Exception:
            errors += 1
            remaining.append(r)
        processed += 1
        if progress_callback is not None:
            progress_callback(processed, total_to_trash, fname, deleted, errors, reclaimed_bytes)

    return deleted, errors, remaining


def validate_safe_target_path(filepath: Path, base_folder: Path | None = None) -> Path:
    """Validate that ``filepath`` exists, is a regular non-symlink supported file inside ``base_folder``."""
    p = Path(filepath)
    if p.is_symlink():
        raise ValueError("Refusing to open symbolic link target.")
    resolved = p.resolve(strict=True)
    if not resolved.is_absolute() or not resolved.is_file():
        raise ValueError("Target is not a regular file.")
    if resolved.suffix.lower() not in EXT_TO_CAT:
        raise ValueError(f"Unsupported or potentially unsafe file extension: {resolved.suffix}")
    if base_folder is not None:
        base_resolved = Path(base_folder).resolve(strict=True)
        if not resolved.is_relative_to(base_resolved):
            raise ValueError("Target path escapes the scanned base directory.")
    return resolved


def open_in_os_viewer(
    filepath: Path,
    base_folder: Path | None = None,
) -> tuple[bool, str]:
    """Open ``filepath`` in the OS default viewer without shell injection or curses stderr noise."""
    try:
        resolved = validate_safe_target_path(filepath, base_folder=base_folder)
    except (OSError, ValueError) as exc:
        return False, f"CANNOT OPEN FILE: {exc}"

    sys_name = platform.system().upper()
    try:
        if sys_name == "WINDOWS":
            os.startfile(os.path.normpath(str(resolved)))  # type: ignore[attr-defined]
        elif sys_name == "DARWIN":
            subprocess.Popen(
                ["open", "--", str(resolved)],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        else:
            subprocess.Popen(
                ["xdg-open", str(resolved)],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        return True, f"OPENED IN OS VIEWER: {resolved.name}"
    except Exception as exc:
        return False, f"OS VIEWER FAILED: {exc}"


def _format_timestamp(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, OverflowError):
        return "N/A"


def _safe_win_addstr(win, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if 0 <= y < max_y and 0 <= x < max_x:
        avail = max_x - x - 1
        if avail <= 0:
            return
        safe_text = _UI_CTRL_RE.sub(" ", text)
        try:
            win.addstr(y, x, safe_text[:avail], attr)
        except (curses.error, ValueError):
            pass


def _clamped_modal_dims(max_y: int, max_x: int, pref_h: int, pref_w: int) -> tuple[int, int, int, int]:
    """Compute (box_h, box_w, start_y, start_x) guaranteed to fit inside (max_y, max_x)."""
    box_h = max(5, min(pref_h, max_y - 2))
    box_w = max(24, min(pref_w, max_x - 2))
    start_y = max(0, (max_y - box_h) // 2)
    start_x = max(0, (max_x - box_w) // 2)
    return box_h, box_w, start_y, start_x


# ==============================================================================
# COBOL / IBM-3270 ASCII LOGO & COLOR HELPERS
# ==============================================================================
COBOL_LOGO_ART: tuple[str, ...] = (
    "######  ####  ##      ######         #####  ####  ######  ######",
    "##       ##   ##      ##            ##       ##   ##        ##  ",
    "#####    ##   ##      #####   ====   ####    ##   #####     ##  ",
    "##       ##   ##      ##                ##   ##   ##        ##  ",
    "##      ####  ######  ######        #####   ####  ##        ##  ",
)
COBOL_LOGO_SUBTITLE = f"IBM-3270 / COBOL DUPLICATE ENGINE     ::     AUTHOR: {__author__.upper()}"
COBOL_LOGO_INNER_WIDTH = 68  # 2-space margins + 64-col block art


def get_cobol_logo_lines(
    max_x: int,
    max_y: int,
    min_full_y: int = 20,
    min_compact_y: int = 14,
) -> list[str]:
    """Return framed IBM-3270/COBOL logo lines sized safely for the current terminal."""
    full_box_w = COBOL_LOGO_INNER_WIDTH + 2  # 70 columns including '+'/'|' rails
    if max_y >= min_full_y and max_x >= full_box_w + 4:
        border = "+" + "=" * COBOL_LOGO_INNER_WIDTH + "+"
        lines = [border]
        for row in COBOL_LOGO_ART:
            lines.append(f"|  {row.ljust(COBOL_LOGO_INNER_WIDTH - 4)}  |")
        lines.append(f"|  {COBOL_LOGO_SUBTITLE.ljust(COBOL_LOGO_INNER_WIDTH - 4)}  |")
        lines.append(border)
        return lines

    if max_y >= min_compact_y and max_x >= 44:
        inner_w = min(COBOL_LOGO_INNER_WIDTH, max_x - 6)
        border = "+" + "=" * inner_w + "+"
        label = f"  [## {__app_name__} ##]  IBM-3270 ENGINE   ::   AUTHOR: {__author__.upper()}"
        if len(label) > inner_w:
            label = f"  [## {__app_name__} ##]  BY {__author__.upper()}"
        return [
            border,
            f"|{label[:inner_w].ljust(inner_w)}|",
            border,
        ]

    return []


def render_cobol_logo(
    win,
    start_y: int,
    x: int,
    max_x: int,
    max_y: int,
    min_full_y: int = 20,
    min_compact_y: int = 14,
) -> int:
    """Draw the framed COBOL/IBM-3270 logo on ``win`` and return the number of rows used."""
    lines = get_cobol_logo_lines(
        max_x=max_x,
        max_y=max_y,
        min_full_y=min_full_y,
        min_compact_y=min_compact_y,
    )
    if not lines:
        return 0

    is_full = len(lines) == len(COBOL_LOGO_ART) + 3
    for offset, line in enumerate(lines):
        y = start_y + offset
        if offset == 0 or offset == len(lines) - 1:
            _safe_win_addstr(win, y, x, line, curses.color_pair(1) | curses.A_BOLD)
        elif is_full and 1 <= offset <= len(COBOL_LOGO_ART):
            # Cyan frame rails + classic IBM-3278/3279 phosphor green block letters
            _safe_win_addstr(win, y, x, "|", curses.color_pair(1) | curses.A_BOLD)
            inner = line[1:-1]
            _safe_win_addstr(win, y, x + 1, inner, curses.color_pair(2) | curses.A_BOLD)
            dash_idx = inner.find("====")
            if dash_idx >= 0:
                _safe_win_addstr(win, y, x + 1 + dash_idx, "====", curses.color_pair(4) | curses.A_BOLD)
            _safe_win_addstr(win, y, x + len(line) - 1, "|", curses.color_pair(1) | curses.A_BOLD)
        elif is_full and offset == len(lines) - 2:
            _safe_win_addstr(win, y, x, "|", curses.color_pair(1) | curses.A_BOLD)
            _safe_win_addstr(win, y, x + 1, line[1:-1], curses.color_pair(4) | curses.A_BOLD)
            _safe_win_addstr(win, y, x + len(line) - 1, "|", curses.color_pair(1) | curses.A_BOLD)
        else:
            # Compact 3-line banner
            _safe_win_addstr(win, y, x, "|", curses.color_pair(1) | curses.A_BOLD)
            inner = line[1:-1]
            _safe_win_addstr(win, y, x + 1, inner, curses.color_pair(4) | curses.A_BOLD)
            badge = f"[## {__app_name__} ##]"
            badge_idx = inner.find(badge)
            if badge_idx >= 0:
                _safe_win_addstr(win, y, x + 1 + badge_idx, badge, curses.color_pair(2) | curses.A_BOLD)
            _safe_win_addstr(win, y, x + len(line) - 1, "|", curses.color_pair(1) | curses.A_BOLD)

    return len(lines)


def _init_cobol_colors() -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, curses.COLOR_BLACK)
    curses.init_pair(2, curses.COLOR_GREEN, curses.COLOR_BLACK)
    curses.init_pair(3, curses.COLOR_RED, curses.COLOR_BLACK)
    curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK)
    curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)


# ==============================================================================
# COBOL SCREENS (FILE-SIFT)
# ==============================================================================
class FileSiftReviewScreen:
    def __init__(
        self,
        stdscr,
        base_folder: Path,
        groups: list[dict],
        plat_tag: str,
        ignore_manager: IgnoreManager | None = None,
    ):
        self.stdscr = stdscr
        self.base_folder = base_folder
        self.groups = groups
        self.plat_tag = plat_tag
        self.ignore_manager = ignore_manager or IgnoreManager(target_folder=base_folder)
        self.rows: list[dict] = []
        self.ignored_groups: set[str] = set()
        self.cursor = 0
        self.scroll_offset = 0
        self.status_msg = "SPACE=TGL | V=VIEW | O=OPEN | K=KEEP-DIR | G=KEEP-GRP | E=EXPORT | F10=TRASH"

        self._init_colors()
        self._build_flat_rows()

    def _init_colors(self) -> None:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(2, curses.COLOR_GREEN, curses.COLOR_BLACK)
        curses.init_pair(3, curses.COLOR_RED, curses.COLOR_BLACK)
        curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)

    def _build_flat_rows(self) -> None:
        self.rows.clear()
        for idx, grp in enumerate(self.groups, start=1):
            grp_id = f"G{idx:03d}"
            for f_idx, item in enumerate(grp["items"]):
                fpath = Path(item["path"])
                try:
                    rel = str(fpath.parent.relative_to(self.base_folder))
                except ValueError:
                    rel = str(fpath.parent)
                if rel == ".":
                    rel = os.sep
                size_bytes = item.get("size")
                if size_bytes is None:
                    try:
                        size_bytes = fpath.stat().st_size
                    except OSError:
                        size_bytes = 0
                self.rows.append(
                    {
                        "grp_num": grp_id,
                        "code": grp["code"],
                        "cat": item["cat"],
                        "stage_label": item["stage_label"],
                        "action": default_action_for_row(grp["code"], f_idx == 0),
                        "path": fpath,
                        "name": fpath.name,
                        "size_bytes": int(size_bytes),
                        "size_kb": f"{size_bytes / 1024:8.1f}",
                        "rel_dir": rel,
                        "is_first_in_group": (f_idx == 0),
                        "b_hash": item.get("b_hash"),
                        "text_hash": item.get("text_hash"),
                        "doi": item.get("doi"),
                        "pages": item.get("pages", -1),
                        "preview_text": item.get("preview_text", ""),
                    }
                )

    def _safe_addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        _safe_win_addstr(self.stdscr, y, x, text, attr)

    def _keep_entire_group(self) -> None:
        if not self.rows:
            return
        target_grp = self.rows[self.cursor]["grp_num"]
        grp_rows = [r for r in self.rows if r["grp_num"] == target_grp]

        max_y, max_x = self.stdscr.getmaxyx()
        box_h, box_w, start_y, start_x = _clamped_modal_dims(max_y, max_x, 8, min(68, max_x - 4))

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.bkgd(" ", curses.color_pair(4))
        win.box()
        _safe_win_addstr(
            win, 1, 2, f"FALSE-POSITIVE PROTECTION - GROUP {target_grp}", curses.A_BOLD | curses.color_pair(1)
        )
        _safe_win_addstr(win, 3, 2, "[S] KEEP FOR THIS SESSION ONLY")
        _safe_win_addstr(win, 4, 2, "[P] SAVE PERMANENTLY TO WHITELIST (~/.file-sift/ignore.json)")
        _safe_win_addstr(win, 6, 2, "PRESS [S], [P], OR [ESC] TO CANCEL...", curses.A_BOLD)
        win.refresh()

        while True:
            ch = win.getch()
            if ch in (ord("s"), ord("S")):
                self.ignored_groups.add(target_grp)
                for r in grp_rows:
                    r["action"] = "KEEP"
                self.status_msg = f"GROUP {target_grp} KEPT FOR THIS SESSION (ALL SET TO [KEEP])"
                return
            elif ch in (ord("p"), ord("P")):
                self.ignored_groups.add(target_grp)
                for r in grp_rows:
                    r["action"] = "KEEP"
                added = self.ignore_manager.add_whitelisted_group(grp_rows)
                self.status_msg = (
                    f"GROUP {target_grp} WHITELISTED PERMANENTLY ({added} PAIR(S) SAVED)."
                )
                return
            elif ch in (27, ord("n"), ord("N"), ord("q"), ord("Q")):
                self.status_msg = "KEEP-GROUP CANCELLED."
                return

    def _keep_selected_directory(self) -> None:
        if not self.rows:
            return
        target_dir = self.rows[self.cursor]["path"].parent
        updated = apply_directory_keep_rule(self.rows, target_dir, self.ignored_groups)
        self.status_msg = (
            f"KEEP-DIR APPLIED FOR '{target_dir.name}': {updated} GROUP(S) UPDATED."
        )

    def _open_selected_file(self) -> None:
        if not self.rows:
            return
        fpath = self.rows[self.cursor]["path"]
        _ok, msg = open_in_os_viewer(fpath, base_folder=self.base_folder)
        self.status_msg = msg

    def _show_preview_modal(self) -> None:
        if not self.rows:
            return
        row = self.rows[self.cursor]
        fpath: Path = row["path"]

        created_str = "N/A"
        modified_str = "N/A"
        try:
            st = fpath.stat()
            created_ts = getattr(st, "st_birthtime", st.st_ctime)
            created_str = _format_timestamp(created_ts)
            modified_str = _format_timestamp(st.st_mtime)
            size_bytes = st.st_size
        except OSError:
            size_bytes = row["size_bytes"]

        max_y, max_x = self.stdscr.getmaxyx()
        box_h, box_w, start_y, start_x = _clamped_modal_dims(
            max_y, max_x, min(22, max_y - 4), min(96, max_x - 4)
        )

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.keypad(True)
        win.bkgd(" ", curses.color_pair(1))
        win.box()

        inner_w = box_w - 4
        _safe_win_addstr(
            win, 1, 2,
            f" FILE INSPECTION & METADATA [{row['grp_num']} / {row['cat']}] ".ljust(inner_w),
            curses.color_pair(6) | curses.A_BOLD,
        )
        _safe_win_addstr(win, 2, 2, f"PATH    : {str(fpath)}", curses.color_pair(4))
        _safe_win_addstr(
            win, 3, 2,
            f"SIZE    : {format_bytes(size_bytes)} ({size_bytes:,} bytes)   ACTION: [{row['action']}]",
            curses.color_pair(2) if row["action"] == "KEEP" else curses.color_pair(3),
        )
        _safe_win_addstr(
            win, 4, 2,
            f"CREATED : {created_str}   MODIFIED: {modified_str}",
            curses.color_pair(1),
        )
        pages_info = f"   PAGES: {row['pages']}" if row.get("pages", -1) > 0 else ""
        _safe_win_addstr(
            win, 5, 2,
            f"MATCH   : {row['code']}   STAGE/DIM: {row['stage_label']}{pages_info}",
            curses.color_pair(1),
        )
        _safe_win_addstr(
            win, 6, 2,
            f"DOI     : {row.get('doi') or 'N/A'}",
            curses.color_pair(1),
        )
        _safe_win_addstr(win, 7, 2, "-" * inner_w, curses.color_pair(1))
        _safe_win_addstr(win, 8, 2, "TEXT PREVIEW (FIRST 8 LINES):", curses.color_pair(4) | curses.A_BOLD)

        preview_raw = row.get("preview_text") or "[NO TEXT PREVIEW AVAILABLE]"
        preview_lines = preview_raw.splitlines()[:8]
        max_preview_rows = max(1, box_h - 11)
        for idx, line in enumerate(preview_lines[:max_preview_rows]):
            _safe_win_addstr(win, 9 + idx, 2, line, curses.color_pair(2))

        footer = " [O]=OPEN IN OS VIEWER   [V / Q / ESC]=CLOSE PREVIEW "
        _safe_win_addstr(win, box_h - 2, 2, footer.ljust(inner_w), curses.color_pair(6))
        win.refresh()

        while True:
            ch = win.getch()
            if ch in (ord("o"), ord("O")):
                _ok, msg = open_in_os_viewer(fpath, base_folder=self.base_folder)
                self.status_msg = msg
                _safe_win_addstr(win, box_h - 2, 2, f" {msg} ".ljust(inner_w), curses.color_pair(4) | curses.A_BOLD)
                win.refresh()
            elif ch in (27, ord("q"), ord("Q"), ord("v"), ord("V"), 10, 13, curses.KEY_ENTER):
                return

    def _prompt_export_dir(self, current_dir: Path) -> Path:
        """Simple single-line COBOL input inside the review screen to customize export directory."""
        max_y, max_x = self.stdscr.getmaxyx()
        box_h, box_w, start_y, start_x = _clamped_modal_dims(max_y, max_x, 7, min(76, max_x - 4))

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.keypad(True)
        win.bkgd(" ", curses.color_pair(1))
        curses.curs_set(1)

        buf = list(str(current_dir))
        err = ""
        try:
            while True:
                win.erase()
                win.box()
                _safe_win_addstr(win, 1, 2, "EXPORT DIRECTORY (ENTER=CONFIRM, ESC=CANCEL)", curses.A_BOLD)
                if err:
                    _safe_win_addstr(win, 2, 2, f"ERR: {err}", curses.color_pair(3) | curses.A_BOLD)
                field_w = max(16, box_w - 14)
                txt = "".join(buf)
                vis = txt[-field_w:] if len(txt) > field_w else txt
                _safe_win_addstr(win, 4, 2, "DIR ===> ", curses.color_pair(2) | curses.A_BOLD)
                _safe_win_addstr(win, 4, 11, vis.ljust(field_w), curses.color_pair(5))
                win.move(4, min(box_w - 2, 11 + len(vis)))
                win.refresh()

                ch = win.get_wch()
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    raw = "".join(buf).strip().strip('"').strip("'")
                    try:
                        candidate = Path(os.path.expanduser(raw)).resolve() if raw else current_dir
                        if candidate.is_dir():
                            return candidate
                    except (OSError, RuntimeError, ValueError):
                        pass
                    err = "DIRECTORY DOES NOT EXIST OR IS INVALID."
                elif ch == "\x1b":
                    return current_dir
                elif ch in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                    if buf:
                        buf.pop()
                        err = ""
                elif ch == "\x15":
                    buf.clear()
                    err = ""
                elif isinstance(ch, str) and ch.isprintable():
                    buf.append(ch)
                    err = ""
        finally:
            curses.curs_set(0)

    def _export_report_modal(self) -> None:
        if not self.rows:
            self.status_msg = "NO ROWS AVAILABLE TO EXPORT."
            return

        export_dir = self.base_folder
        max_y, max_x = self.stdscr.getmaxyx()
        box_h, box_w, start_y, start_x = _clamped_modal_dims(max_y, max_x, 10, min(74, max_x - 4))

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.bkgd(" ", curses.color_pair(1))

        while True:
            win.erase()
            win.box()
            _safe_win_addstr(
                win, 1, 2, "EXPORT AUDIT REPORT (file-sift-report-YYYYMMDD-HHMMSS)", curses.A_BOLD | curses.color_pair(4)
            )
            _safe_win_addstr(win, 3, 2, f"OUTPUT DIR: {export_dir}")
            _safe_win_addstr(win, 5, 2, "[C] EXPORT CSV   [T] EXPORT TXT   [B] EXPORT BOTH")
            _safe_win_addstr(win, 6, 2, "[D] CHANGE OUTPUT DIRECTORY       [ESC] CANCEL")
            win.refresh()

            ch = win.getch()
            fmt = None
            if ch in (ord("c"), ord("C")):
                fmt = "csv"
            elif ch in (ord("t"), ord("T")):
                fmt = "txt"
            elif ch in (ord("b"), ord("B")):
                fmt = "both"
            elif ch in (ord("d"), ord("D")):
                export_dir = self._prompt_export_dir(export_dir)
                continue
            elif ch in (27, ord("q"), ord("Q")):
                self.status_msg = "REPORT EXPORT CANCELLED."
                return

            if fmt is not None:
                bar_w = max(12, min(36, box_w - 26))

                def update_export_progress(curr: int, total: int, fname: str) -> None:
                    bar = format_progress_bar(curr, total, width=bar_w)
                    _safe_win_addstr(
                        win,
                        8,
                        2,
                        f"EXPORT: {bar} ({curr}/{total})".ljust(box_w - 4),
                        curses.color_pair(2) | curses.A_BOLD,
                    )
                    win.refresh()

                update_export_progress(0, len(self.rows), "")
                try:
                    written = export_audit_report(
                        self.rows,
                        export_dir,
                        fmt=fmt,
                        progress_callback=update_export_progress,
                    )
                    names = ", ".join(p.name for p in written)
                    self.status_msg = f"EXPORTED: {names}"
                except Exception as exc:
                    self.status_msg = f"EXPORT FAILED: {exc}"
                return

    def _dismiss_group(self) -> None:
        if not self.rows:
            return
        target_grp = self.rows[self.cursor]["grp_num"]
        self.rows = [r for r in self.rows if r["grp_num"] != target_grp]
        if self.cursor >= len(self.rows):
            self.cursor = max(0, len(self.rows) - 1)
        self.status_msg = f"GROUP {target_grp} DISMISSED FROM REVIEW LIST (NO FILES DELETED)."

    def _auto_select_dups(self) -> None:
        for r in self.rows:
            if r["grp_num"] in self.ignored_groups or r["code"] == "VIS-DERI":
                r["action"] = "KEEP"
            else:
                r["action"] = default_action_for_row(r["code"], r["is_first_in_group"])
        self.status_msg = "AUTO-SELECT APPLIED (IGNORED & DERIVATIVE GROUPS KEPT INTACT)"

    def _keep_all(self) -> None:
        for r in self.rows:
            r["action"] = "KEEP"
        self.status_msg = "RESET COMPLETE: ALL FILES MARKED [KEEP]"

    def _confirm_and_execute(self) -> bool:
        to_trash = [r for r in self.rows if r["action"] == "TRASH"]
        if not to_trash:
            self.status_msg = "WARNING: NO RECORDS MARKED [TRASH]. NOTHING TO PROCESS."
            return False

        reclaim_str = format_bytes(compute_reclaimable_bytes(self.rows))
        # Detect groups where ALL copies are marked TRASH (zero KEEP copies remaining)
        grp_actions: dict[str, list[str]] = {}
        for r in self.rows:
            grp_actions.setdefault(r["grp_num"], []).append(r["action"])
        fully_trashed_groups = sum(1 for acts in grp_actions.values() if "KEEP" not in acts)

        max_y, max_x = self.stdscr.getmaxyx()
        box_h, box_w, start_y, start_x = _clamped_modal_dims(max_y, max_x, 10, min(74, max_x - 4))

        win = curses.newwin(box_h, box_w, start_y, start_x)
        win.bkgd(" ", curses.color_pair(4))
        win.box()
        _safe_win_addstr(win, 1, 2, "CONFIRMATION REQUIRED - SEND TO SYSTEM TRASH", curses.A_BOLD | curses.color_pair(3))
        _safe_win_addstr(win, 3, 2, f"RECORDS MARKED FOR TRASH : {len(to_trash)} FILE(S)")
        _safe_win_addstr(win, 4, 2, f"RECLAIMABLE SPACE        : {reclaim_str}")
        if fully_trashed_groups > 0:
            _safe_win_addstr(
                win,
                5,
                2,
                f"WARNING: {fully_trashed_groups} GROUP(S) HAVE ALL COPIES MARKED [TRASH]!",
                curses.A_BOLD | curses.color_pair(3),
            )
        _safe_win_addstr(win, min(box_h - 2, 7), 2, "PRESS [Y] TO EXECUTE OR [N] TO ABORT...", curses.A_BOLD)
        win.refresh()

        while True:
            ch = win.getch()
            if ch in (ord("y"), ord("Y")):
                inner_w = box_w - 4
                bar_w = max(12, min(38, inner_w - 22))

                def update_trash_progress(
                    completed: int,
                    total: int,
                    current_name: str,
                    deleted_so_far: int,
                    errors_so_far: int,
                    reclaimed_so_far: int,
                ) -> None:
                    win.erase()
                    win.bkgd(" ", curses.color_pair(1))
                    win.box()
                    _safe_win_addstr(
                        win,
                        1,
                        2,
                        " PROCESSING - SENDING FILES TO SYSTEM TRASH ".ljust(inner_w),
                        curses.color_pair(6) | curses.A_BOLD,
                    )
                    bar = format_progress_bar(completed, total, width=bar_w)
                    _safe_win_addstr(win, 3, 2, f"PROGRESS : {bar}", curses.color_pair(2) | curses.A_BOLD)
                    _safe_win_addstr(
                        win,
                        4,
                        2,
                        f"STATUS   : {completed}/{total} PROCESSED | TRASHED: {deleted_so_far} | ERR: {errors_so_far}",
                        curses.color_pair(1),
                    )
                    _safe_win_addstr(
                        win,
                        5,
                        2,
                        f"RECLAIMED: {format_bytes(reclaimed_so_far)} / {reclaim_str}",
                        curses.color_pair(2),
                    )
                    max_name_w = max(10, inner_w - 11)
                    shown_name = (
                        current_name
                        if len(current_name) <= max_name_w
                        else "..." + current_name[-(max_name_w - 3) :]
                    )
                    _safe_win_addstr(win, 6, 2, f"CURRENT  : {shown_name}", curses.color_pair(4))
                    _safe_win_addstr(
                        win,
                        8,
                        2,
                        "WORKING... MOVING DUPLICATES TO OS RECYCLE BIN / TRASH",
                        curses.color_pair(4) | curses.A_BOLD,
                    )
                    win.refresh()

                deleted, errors, remaining = trash_marked_files(
                    self.rows,
                    progress_callback=update_trash_progress,
                    base_folder=self.base_folder,
                )
                self.rows = remaining
                self.cursor = 0
                self.scroll_offset = 0
                self.status_msg = (
                    f"JOB COMPLETE: {deleted} SENT TO TRASH ({errors} ERR). [R]=RESCAN [N]=NEW [F3]=EXIT"
                )
                return True
            elif ch in (ord("n"), ord("N"), 27):
                self.status_msg = "OPERATION CANCELLED BY OPERATOR."
                return False

    def render(self) -> None:
        self.stdscr.erase()
        max_y, max_x = self.stdscr.getmaxyx()

        active_groups = len({r["grp_num"] for r in self.rows})
        banner = (
            f" {__app_name__} v{__version__}   {self.plat_tag}   DUP-REVIEW-MAP   "
            f"GROUPS: {active_groups:03d}   FILES: {len(self.rows):04d} "
        )
        self._safe_addstr(0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)

        logo_h = render_cobol_logo(
            self.stdscr,
            start_y=1,
            x=1,
            max_x=max_x,
            max_y=max_y,
            min_full_y=34,
            min_compact_y=18,
        )
        dir_y = 1 + logo_h

        dir_line = f" TARGET-DIR ===> {str(self.base_folder)}"
        self._safe_addstr(dir_y, 0, dir_line, curses.color_pair(1))

        self._safe_addstr(dir_y + 1, 0, "=" * (max_x - 1), curses.color_pair(1))
        fname_w = max(14, min(32, max_x - 62))
        header = (
            f" {'GRP':<4} {'TYPE':<4} {'MATCH':<8} {'INFO':<9} {'ACT':<7} "
            f"{'SIZE(KB)':>8}  {'FILE-NAME':<{fname_w}} {'SUB-FOLDER'}"
        )
        self._safe_addstr(dir_y + 2, 0, header, curses.color_pair(1) | curses.A_BOLD)
        self._safe_addstr(dir_y + 3, 0, "-" * (max_x - 1), curses.color_pair(1))

        list_top = dir_y + 4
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
            fname = r["name"][: fname_w - 1].ljust(fname_w)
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
        reclaim_str = format_bytes(compute_reclaimable_bytes(self.rows))

        self._safe_addstr(max_y - 3, 0, "-" * (max_x - 1), curses.color_pair(1))
        summary_suffix = f" | KEEP:{keep_count} TRASH:{trash_count} | RECLAIM: {reclaim_str}"
        max_msg_len = max(10, (max_x - 1) - len(summary_suffix) - 6)
        msg_bar = f" MSG: {self.status_msg[:max_msg_len]}{summary_suffix}"
        self._safe_addstr(max_y - 2, 0, msg_bar, curses.color_pair(4) | curses.A_BOLD)

        if max_x >= 98:
            pf_bar = (
                " [SPC]=TGL [V]=VIEW [O]=OPEN [K]=KEEP-DIR [G]=KEEP-GRP "
                "[E]=EXPORT [X]=DISM [F10]=TRASH [F3]=EXIT"
            )
        else:
            pf_bar = " [SPC]TGL [V]VIEW [O]OPEN [K]DIR [G]GRP [E]EXP [X]DISM [F10]TRASH [F3]EXIT"
        self._safe_addstr(max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))

        self.stdscr.refresh()

    def run(self) -> str:
        curses.curs_set(0)
        self.stdscr.keypad(True)

        while True:
            self.render()
            key = self.stdscr.getch()

            if key == curses.KEY_UP:
                if self.rows:
                    self.cursor = max(0, self.cursor - 1)
            elif key == curses.KEY_DOWN:
                if self.rows:
                    self.cursor = min(len(self.rows) - 1, self.cursor + 1)
            elif key == curses.KEY_HOME:
                self.cursor = 0
            elif key == curses.KEY_END:
                if self.rows:
                    self.cursor = len(self.rows) - 1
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
            elif key in (ord("v"), ord("V")):
                self._show_preview_modal()
            elif key in (ord("o"), ord("O")):
                self._open_selected_file()
            elif key in (ord("k"), ord("K")):
                self._keep_selected_directory()
            elif key in (ord("g"), ord("G")):
                self._keep_entire_group()
            elif key in (ord("e"), ord("E")):
                self._export_report_modal()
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


def prompt_directory_cobol(stdscr, plat_tag: str, default_path: Path | None = None) -> Path | None:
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

        banner = f" {__app_name__} v{__version__}   {plat_tag}   DIRECTORY-SELECTION-MAP "
        _safe_win_addstr(stdscr, 0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        logo_h = render_cobol_logo(
            stdscr,
            start_y=1,
            x=2,
            max_x=max_x,
            max_y=max_y,
            min_full_y=18,
            min_compact_y=13,
        )
        top_y = 2 + logo_h

        _safe_win_addstr(stdscr, top_y, 2, "ENTER OR EDIT FOLDER PATH TO SCAN (USE '.' FOR CURRENT FOLDER):", curses.color_pair(1) | curses.A_BOLD)
        _safe_win_addstr(stdscr, top_y + 1, 2, "KEYS: [LEFT/RIGHT/HOME/END]=MOVE  [BKSP/DEL]=EDIT  [CTRL+U/ESC]=CLEAR", curses.color_pair(1))

        if error_msg:
            _safe_win_addstr(stdscr, top_y + 3, 2, f"ERR: {error_msg}", curses.color_pair(3) | curses.A_BOLD)

        prompt_label = "PATH ===> "
        field_y = top_y + 5
        field_x = 2 + len(prompt_label)
        field_width = max(20, max_x - field_x - 3)

        _safe_win_addstr(stdscr, field_y, 2, prompt_label, curses.color_pair(2) | curses.A_BOLD)

        if cursor_pos < view_offset:
            view_offset = cursor_pos
        elif cursor_pos >= view_offset + field_width:
            view_offset = cursor_pos - field_width + 1

        visible_text = "".join(buf[view_offset : view_offset + field_width])
        _safe_win_addstr(stdscr, field_y, field_x, visible_text.ljust(field_width), curses.color_pair(5) | curses.A_BOLD)

        pf_bar = " [ENTER]=NEXT STEP   [CTRL+U / ESC]=CLEAR LINE   [LEAVE BLANK + ENTER]=EXIT "
        _safe_win_addstr(stdscr, max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))

        try:
            stdscr.move(field_y, min(max_x - 2, field_x + (cursor_pos - view_offset)))
        except curses.error:
            pass
        stdscr.refresh()

        ch = stdscr.get_wch()

        if ch in ("\n", "\r", curses.KEY_ENTER):
            raw_input = "".join(buf).strip().strip('"').strip("'")
            if not raw_input:
                return None
            try:
                target = Path(os.path.expanduser(raw_input)).resolve()
                if target.is_dir():
                    return target
            except (OSError, RuntimeError, ValueError):
                pass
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


def prompt_filetypes_cobol(
    stdscr,
    folder: Path,
    plat_tag: str,
    preselected: set[str] | None = None,
    mode_holder: dict[str, str] | None = None,
) -> set[str] | None:
    curses.curs_set(0)
    stdscr.keypad(True)

    selected = set(preselected) if preselected is not None else {
        c["id"] for c in FILE_CATEGORIES if c["default"]
    }
    if mode_holder is None:
        mode_holder = {"image_mode": DEFAULT_IMAGE_MATCH_MODE}
    elif mode_holder.get("image_mode") not in IMAGE_MATCH_MODES:
        mode_holder["image_mode"] = DEFAULT_IMAGE_MATCH_MODE
    cursor = 0
    warn_msg = ""

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        banner = f" {__app_name__} v{__version__}   {plat_tag}   FILETYPE-SELECTION-MAP "
        _safe_win_addstr(stdscr, 0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        logo_h = render_cobol_logo(
            stdscr,
            start_y=1,
            x=2,
            max_x=max_x,
            max_y=max_y,
            min_full_y=30,
            min_compact_y=24,
        )
        base_y = 1 + logo_h
        _safe_win_addstr(stdscr, base_y, 2, f"TARGET-DIR ===> {folder}", curses.color_pair(1))
        _safe_win_addstr(stdscr, base_y + 1, 2, "SELECT FILE TYPES TO SCAN (REDUCES SCAN TIME & CPU EFFORT):", curses.color_pair(1) | curses.A_BOLD)

        header = f"   {'SEL':<5} {'KEY':<4} {'CATEGORY':<20} {'EXTENSIONS'}"
        _safe_win_addstr(stdscr, base_y + 3, 2, header, curses.color_pair(1) | curses.A_BOLD)
        _safe_win_addstr(stdscr, base_y + 4, 2, "-" * max(10, max_x - 4), curses.color_pair(1))

        list_start_y = base_y + 5
        for idx, cat in enumerate(FILE_CATEGORIES):
            y = list_start_y + idx
            is_checked = cat["id"] in selected
            mark = "[X]" if is_checked else "[ ]"
            exts_str = ", ".join(sorted(cat["exts"]))
            row_str = f"   {mark:<5} [{cat['key']}]  {cat['label']:<20} {exts_str}"

            if idx == cursor:
                _safe_win_addstr(stdscr, y, 2, row_str.ljust(max(10, max_x - 4)), curses.color_pair(5) | curses.A_BOLD | curses.A_REVERSE)
            else:
                color = curses.color_pair(2) if is_checked else curses.color_pair(1)
                _safe_win_addstr(stdscr, y, 2, row_str, color)

        curr_cat = FILE_CATEGORIES[cursor]
        divider_y = list_start_y + len(FILE_CATEGORIES)
        _safe_win_addstr(stdscr, divider_y, 2, "-" * max(10, max_x - 4), curses.color_pair(1))
        _safe_win_addstr(stdscr, divider_y + 1, 2, f"ENGINE  : {curr_cat['desc']}", curses.color_pair(4))
        cur_img_mode = mode_holder["image_mode"]
        _safe_win_addstr(
            stdscr,
            divider_y + 2,
            2,
            f"IMG-MODE: {IMAGE_MATCH_MODE_LABELS[cur_img_mode]}  [M]=CYCLE",
            curses.color_pair(2),
        )

        if warn_msg:
            warn_y = min(max_y - 2, divider_y + 4)
            _safe_win_addstr(stdscr, warn_y, 2, f"ERR: {warn_msg}", curses.color_pair(3) | curses.A_BOLD)

        max_key_char = str(min(9, len(FILE_CATEGORIES)))
        pf_bar = f" [SPC/1-{max_key_char}]=TGL  [M]=IMG-MODE  [A]=ALL  [C]=CLR  [ENTER]=SCAN  [B/ESC]=BACK "
        _safe_win_addstr(stdscr, max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))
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
        elif ord("1") <= key <= ord(max_key_char):
            idx = key - ord("1")
            if idx < len(FILE_CATEGORIES):
                cursor = idx
                cid = FILE_CATEGORIES[idx]["id"]
                if cid in selected:
                    selected.remove(cid)
                else:
                    selected.add(cid)
        elif key in (ord("m"), ord("M")):
            cur_idx = IMAGE_MATCH_MODES.index(mode_holder["image_mode"])
            mode_holder["image_mode"] = IMAGE_MATCH_MODES[(cur_idx + 1) % len(IMAGE_MATCH_MODES)]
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


def show_no_duplicates_screen(
    stdscr,
    folder: Path,
    active_cats: set[str],
    plat_tag: str,
    image_mode: str = DEFAULT_IMAGE_MATCH_MODE,
) -> str:
    curses.curs_set(0)
    stdscr.keypad(True)

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        banner = f" {__app_name__} v{__version__}   {plat_tag}   SCAN-COMPLETE-MAP "
        _safe_win_addstr(stdscr, 0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        logo_h = render_cobol_logo(
            stdscr,
            start_y=1,
            x=2,
            max_x=max_x,
            max_y=max_y,
            min_full_y=22,
            min_compact_y=16,
        )
        base_y = 2 + logo_h
        _safe_win_addstr(stdscr, base_y, 2, f"TARGET-DIR ===> {folder}", curses.color_pair(1))
        mode_note = f"  [IMG:{image_mode.upper()}]" if "IMG" in active_cats else ""
        _safe_win_addstr(stdscr, base_y + 1, 2, f"FILE-TYPES ===> {', '.join(sorted(active_cats))}{mode_note}", curses.color_pair(1))
        _safe_win_addstr(stdscr, base_y + 3, 2, "SCAN COMPLETE: 0 DUPLICATE FILE GROUPS FOUND.", curses.color_pair(2) | curses.A_BOLD)
        _safe_win_addstr(stdscr, base_y + 5, 2, "SELECT NEXT OPERATION:", curses.color_pair(1) | curses.A_BOLD)
        _safe_win_addstr(stdscr, base_y + 7, 4, "[R]  RE-SCAN THIS SAME FOLDER", curses.color_pair(2))
        _safe_win_addstr(stdscr, base_y + 8, 4, "[N]  NEW SCAN (CHANGE FOLDER OR FILE TYPES)", curses.color_pair(2))
        _safe_win_addstr(stdscr, base_y + 9, 4, "[F3] EXIT PROGRAM", curses.color_pair(3))

        pf_bar = " [R]=RE-SCAN FOLDER   [N]=NEW SCAN   [F3/ESC]=EXIT "
        _safe_win_addstr(stdscr, max_y - 1, 0, pf_bar.ljust(max_x - 1), curses.color_pair(6))
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("r"), ord("R")):
            return "RESCAN"
        elif key in (ord("n"), ord("N")):
            return "NEW"
        elif key in (curses.KEY_F3, 27, ord("q"), ord("Q")):
            return "EXIT"


def run_tui(
    stdscr,
    initial_folder: Path | None = None,
    initial_cats: set[str] | None = None,
    image_mode: str = DEFAULT_IMAGE_MATCH_MODE,
) -> None:
    _init_cobol_colors()
    plat_tag = get_platform_banner_tag()
    current_folder: Path | None = initial_folder
    selected_cats: set[str] | None = initial_cats
    mode_holder = {
        "image_mode": image_mode if image_mode in IMAGE_MATCH_MODES else DEFAULT_IMAGE_MATCH_MODE
    }
    next_action = "SCAN_NOW" if (current_folder and selected_cats) else "NEW"

    while next_action != "EXIT":
        if next_action == "NEW" or current_folder is None or not selected_cats:
            while True:
                chosen_folder = prompt_directory_cobol(stdscr, plat_tag, default_path=current_folder)
                if not chosen_folder:
                    return
                chosen_cats = prompt_filetypes_cobol(
                    stdscr,
                    chosen_folder,
                    plat_tag,
                    preselected=selected_cats,
                    mode_holder=mode_holder,
                )
                if chosen_cats is not None:
                    current_folder = chosen_folder
                    selected_cats = chosen_cats
                    break
                current_folder = chosen_folder

        current_image_mode = mode_holder["image_mode"]
        curses.curs_set(0)
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        banner = f" {__app_name__} v{__version__}   {plat_tag}   SCAN-EXECUTION-MAP "
        _safe_win_addstr(stdscr, 0, 0, banner.ljust(max_x - 1), curses.color_pair(6) | curses.A_BOLD)
        logo_h = render_cobol_logo(
            stdscr,
            start_y=1,
            x=2,
            max_x=max_x,
            max_y=max_y,
            min_full_y=20,
            min_compact_y=14,
        )
        base_y = 2 + logo_h
        status_y = base_y + 3
        progress_y = base_y + 5

        _safe_win_addstr(stdscr, base_y, 2, f"TARGET-DIR ===> {current_folder}", curses.color_pair(1))
        img_mode_suffix = f" [IMG:{current_image_mode.upper()}]" if "IMG" in selected_cats else ""
        _safe_win_addstr(
            stdscr,
            base_y + 1,
            2,
            f"FILE-TYPES ===> {', '.join(sorted(selected_cats))}{img_mode_suffix}",
            curses.color_pair(1),
        )
        _safe_win_addstr(stdscr, status_y, 2, "INDEXING & LAUNCHING PARALLEL WORKERS... PLEASE WAIT.", curses.color_pair(2) | curses.A_BOLD)
        init_bar_w = max(16, min(44, max_x - 28))
        _safe_win_addstr(stdscr, progress_y, 2, f"PROGRESS : {format_progress_bar(0, 0, width=init_bar_w)}", curses.color_pair(4))
        stdscr.refresh()

        def update_progress(curr: int, total: int) -> None:
            _cur_max_y, cur_max_x = stdscr.getmaxyx()
            bar_w = max(16, min(44, cur_max_x - 28))
            bar = format_progress_bar(curr, total, width=bar_w)
            _safe_win_addstr(
                stdscr,
                status_y,
                2,
                f"MULTI-CORE SCANNING {curr:04d} OF {total:04d} FILES ({', '.join(sorted(selected_cats))})...   ",
                curses.color_pair(2) | curses.A_BOLD,
            )
            _safe_win_addstr(
                stdscr,
                progress_y,
                2,
                f"PROGRESS : {bar}   ",
                curses.color_pair(4) | curses.A_BOLD,
            )
            stdscr.refresh()

        ignore_mgr = IgnoreManager(target_folder=current_folder)
        groups = scan_files_multiformat(
            current_folder,
            selected_cats,
            progress_callback=update_progress,
            ignore_manager=ignore_mgr,
            image_mode=current_image_mode,
        )
        if not groups:
            next_action = show_no_duplicates_screen(
                stdscr, current_folder, selected_cats, plat_tag, image_mode=current_image_mode
            )
        else:
            app = FileSiftReviewScreen(stdscr, current_folder, groups, plat_tag, ignore_manager=ignore_mgr)
            next_action = app.run()
