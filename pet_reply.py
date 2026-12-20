"""Codex Pet Bubble UI: dots under feet, dark Codex popup above head, auto-chat & waiter handoff."""
import ctypes
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
import re
import subprocess
import sys
import time
import tkinter as tk
from tkinter import font as tkfont
import win32gui

from reply_images import shutdown as shutdown_images
from reply_markdown import PALETTE, render_markdown, setup_tags
from tts_engine import OPENAI_VOICES, Speaker
from action_icon import ActionIcon
from pet_compose import LocalDelivery, open_cloud_window, native_reply, session_metadata
from bubble_surface import BubbleSurface, PillShadow
from cloud_chat import CloudChat, CloudReplies, latest_cloud

try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
SETTINGS_PATH = BASE_DIR / "settings.json"
WAITER_EXE = BASE_DIR / "PetWaiter.exe"
TRANSPARENT_KEY = "#010101"
TOOLBAR_HIDE_GRACE_SECONDS = 0.5
DOTS_SLIDE_SECONDS = 0.18


class ReplyCaption(tk.Label):
    def __init__(self, parent, lines, **options):
        super().__init__(parent, width=1, padx=0, pady=0, **options)
        self.lines = lines
        self.full_text = ""
        self.face = tkfont.Font(root=self, font=self.cget("font"))
        self.bind("<Configure>", lambda event: self._fit(event.width))

    def set_text(self, text):
        self.full_text = " ".join(text.split())
        self._fit(self.winfo_width())

    def _fit(self, width):
        if width <= 1:
            return
        rest = self.full_text
        rows = []
        for row in range(self.lines):
            if self.face.measure(rest) <= width:
                rows.append(rest)
                break
            last = row == self.lines - 1
            suffix = "…" if last else ""
            lo, hi = 0, len(rest)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if self.face.measure(rest[:mid] + suffix) <= width:
                    lo = mid
                else:
                    hi = mid - 1
            cut = lo
            if not last and not rest[cut:cut + 1].isspace():
                cut = rest.rfind(" ", 0, lo + 1)
                if cut <= 0:
                    cut = lo
            rows.append(rest[:cut].rstrip() + suffix)
            rest = rest[cut:].lstrip()
        display = "\n".join(rows)
        if display != self.cget("text"):
            self.configure(text=display)


def rounded(canvas, x, y, right, bottom, radius, **options):
    return canvas.create_polygon(x+radius,y, right-radius,y, right,y, right,y+radius,
        right,bottom-radius, right,bottom, right-radius,bottom, x+radius,bottom,
        x,bottom, x,bottom-radius, x,y+radius, x,y, smooth=True, splinesteps=24, **options)


def load_settings() -> dict:
    try:
        settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            return {}
        for key in ("sprite_dx", "sprite_dy"):
            if type(settings.get(key)) is not int:
                settings.pop(key, None)
        return settings
    except (OSError, ValueError):
        return {}


def save_settings_atomic(data: dict) -> None:
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_PATH)
    except OSError:
        pass


def extract_assistant_text(row: dict) -> str | None:
    payload = row.get("payload") if isinstance(row, dict) else None
    if not isinstance(payload, dict):
        return None
    if (row.get("type") == "response_item"
            and payload.get("type") == "message"
            and payload.get("role") == "assistant"
            and payload.get("phase") in ("final_answer", "final", None)):
        content = payload.get("content")
        if not isinstance(content, list):
            return None
        chunks = [
            c["text"] for c in content
            if isinstance(c, dict) and c.get("type") in ("output_text", "text") and isinstance(c.get("text"), str)
        ]
        text = "\n".join(chunks).strip()
        return text or None
    return None


class LatestDialogueTracker:
    """Читает последние ответы из активного диалога питомца."""

    def __init__(self, home: Path, max_history: int = 10):
        self.home = home
        self.answer_revision = 0
        self.max_history = max_history
        self.current_file: Path | CloudChat | None = None
        self.chat_selected_manually = False
        self.offset = 0
        self.skip_fragment = False
        self.answers: list[str] = []
        self._last_scan = 0.0
        self.latest_file = None
        self.cloud = CloudReplies()
        self.cloud_worker = ThreadPoolExecutor(max_workers=1)
        self.pending_cloud = None
        self.pending_scan = None
        self.cloud_activity = {}
        self.cloud_generation = 0
        self.next_cloud_read = 0.0

    def _candidate_roots(self) -> list[Path]:
        roots = [self.home]
        pkgs_dir = Path.home() / "AppData" / "Local" / "Packages"
        if pkgs_dir.is_dir():
            for pkg in pkgs_dir.glob("OpenAI.*"):
                for sub in (
                    pkg / "LocalCache" / "Roaming" / ".codex",
                    pkg / "LocalCache" / "Local" / ".codex",
                    pkg / "LocalState",
                ):
                    if sub.is_dir():
                        roots.append(sub)
        return roots

    def _discover_latest_chat(self, include_cloud=True):
        candidates = []
        for root in self._candidate_roots():
            dbs = sorted(root.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
            for db in dbs[:1]:
                try:
                    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.2)) as conn:
                        row = conn.execute(
                            "SELECT rollout_path, COALESCE(NULLIF(recency_at_ms,0), NULLIF(recency_at,0)*1000, "
                            "created_at_ms, created_at*1000) AS activity FROM threads WHERE archived=0 "
                            "AND attached_thread_parent_id IS NULL "
                            "AND source IN ('vscode','appServer') ORDER BY activity DESC LIMIT 1"
                        ).fetchone()
                        if row and row[0]:
                            p = Path(row[0])
                            if p.is_file():
                                candidates.append((row[1] or 0, p))
                except (sqlite3.Error, OSError):
                    pass

        cloud = latest_cloud(self.home) if include_cloud else None
        if cloud:
            candidates.append(cloud)
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])

    def select_chat(self, chat, *, manual=True):
        if chat is None:
            return False
        offset, fragment = 0, False
        if isinstance(chat, Path):
            try:
                with chat.open("rb") as source:
                    offset = max(0, source.seek(0, os.SEEK_END) - 512 * 1024)
                    if offset:
                        source.seek(offset - 1)
                        fragment = source.read(1) != b"\n"
            except OSError:
                return False
        self.current_file = chat
        self.chat_selected_manually = manual
        self.answers = []
        self.offset, self.skip_fragment = offset, fragment
        self.check_older_reply = bool(offset)
        self.cloud_generation += 1
        self.next_cloud_read = 0
        return True

    def poll(self) -> bool:
        now = time.monotonic()
        changed = False
        if self.pending_scan is not None and self.pending_scan.done():
            scan, self.pending_scan = self.pending_scan, None
            try:
                latest = scan.result()
            except OSError:
                latest = None
            if latest:
                activity, candidate = latest
                if isinstance(candidate, CloudChat):
                    self.cloud_activity = {candidate: activity}
                self.latest_file = candidate
                empty_initial_cloud = (not self.chat_selected_manually
                                       and isinstance(self.current_file, CloudChat)
                                       and not self.answers and isinstance(candidate, Path))
                if self.current_file is None or empty_initial_cloud:
                    changed = self.select_chat(candidate, manual=False)
        if self.pending_scan is None and now - self._last_scan >= 2.0:
            self._last_scan = now
            self.pending_scan = self.cloud_worker.submit(self._discover_latest_chat)

        if self.pending_cloud and self.pending_cloud.done():
            completed, self.pending_cloud = self.pending_cloud, None
            try:
                generation, replies = completed.result()
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, RecursionError):
                generation, replies = None, None
            if generation == self.cloud_generation and replies is not None and replies != self.answers:
                self.answer_revision += 1
                self.answers = replies
                changed = True
        if isinstance(self.current_file, CloudChat):
            if self.pending_cloud is None and now >= self.next_cloud_read:
                self.next_cloud_read = now + 2
                self.pending_cloud = self.cloud_worker.submit(
                    self._read_cloud, self.current_file, self.cloud_generation,
                    self.cloud_activity.get(self.current_file))
            return changed

        if not self.current_file:
            return changed

        try:
            size = self.current_file.stat().st_size
            if size < self.offset:
                self.offset = 0
                self.answers.clear()
                self.skip_fragment = False
                changed = True
            if size == self.offset:
                return changed

            with self.current_file.open("rb") as f:
                f.seek(self.offset)
                limit = 4 * 1024 * 1024
                stop = self.offset + limit
                while f.tell() < stop:
                    line = f.readline(limit)
                    if not line:
                        break
                    complete = line.endswith(b"\n")
                    if self.skip_fragment or len(line) == limit and not complete:
                        self.skip_fragment = not complete
                        self.offset = f.tell()
                        continue
                    if not complete:
                        break
                    self.offset = f.tell()
                    try:
                        parsed = extract_assistant_text(json.loads(line))
                    except (ValueError, TypeError, RecursionError):
                        continue
                    if parsed:
                        self.answer_revision += 1
                        self.answers.append(parsed)
                        if len(self.answers) > self.max_history:
                            self.answers = self.answers[-self.max_history:]
                        changed = True
            if self.check_older_reply and not self.answers:
                answer = self._previous_local_answer()
                if answer:
                    self.answers.append(answer)
                    changed = True
            self.check_older_reply = False
            return changed
        except OSError:
            return changed

    def _previous_local_answer(self):
        # Migrated rollout names can contain both the public and the storage thread ID.
        ids = re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", self.current_file.stem)
        db = self.home / "thread_history_1.sqlite"
        try:
            with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.2)) as conn:
                for thread in reversed(ids):
                    row = conn.execute(
                        "SELECT json_extract(item_json,'$.text') FROM thread_items "
                        "WHERE thread_id=? AND item_type='agentMessage' "
                        "AND json_extract(item_json,'$.phase')='final_answer' "
                        "ORDER BY rollout_ordinal DESC LIMIT 1", (thread,)
                    ).fetchone()
                    if row and isinstance(row[0], str) and row[0].strip():
                        return row[0].strip()
        except sqlite3.Error:
            pass
        return None

    def _read_cloud(self, chat, generation, activity):
        return generation, self.cloud.read(chat, self.max_history, (generation, activity))


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def sprite_component(raw, width, height):
    # Separate the character from the wide notification and the small control bar.
    step = 6
    cols = (width + step - 1) // step + 2
    rows = (height + step - 1) // step + 2
    mask = bytearray(cols * rows)
    use_alpha = raw[3] == 0
    for y in range(0, height, step):
        row = (1 + y // step) * cols + 1
        for x in range(0, width, step):
            i = (y * width + x) * 4
            visible = raw[i+3] > 24 if use_alpha else (raw[i] | raw[i+1] | raw[i+2]) > 12
            mask[row + x // step] = visible
    best = None
    for seed in range(len(mask)):
        if not mask[seed]:
            continue
        stack = [seed]
        mask[seed] = 0
        left = right = seed % cols
        top = bottom = seed // cols
        area = 0
        while stack:
            pos = stack.pop()
            y, x = divmod(pos, cols)
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            area += 1
            for near in (pos-1, pos+1, pos-cols, pos+cols):
                if mask[near]:
                    mask[near] = 0
                    stack.append(near)
        w, h = right-left+1, bottom-top+1
        if h >= 6 and 0.2*h <= w <= 2*h and area < (cols-2)*(rows-2)*0.95:
            bounds = ((left-1)*step, (top-1)*step, min(width,right*step), min(height,bottom*step))
            if best is None or area > best[0]:
                best = area, bounds
    return best[1] if best else None


class OverlaySpriteDetector:
    """Безопасный (64-bit clean) сканер непрозрачных пикселей прозрачного оверлея питомца."""

    def __init__(self):
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        # Явные 64-битные сигнатуры (без них CreateDIBSection / SelectObject крашат 64-bit Python!)
        self.user32.GetDC.argtypes = [wintypes.HWND]
        self.user32.GetDC.restype = wintypes.HDC
        self.user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.user32.ReleaseDC.restype = ctypes.c_int
        self.user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        self.user32.PrintWindow.restype = wintypes.BOOL

        self.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self.gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(BITMAPINFOHEADER),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self.gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        self.gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL
        self.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self.gdi32.DeleteDC.restype = wintypes.BOOL

    def detect_bounds(self, hwnd: int, win_rect: wintypes.RECT) -> tuple[int, int, int, int] | None:
        w = win_rect.right - win_rect.left
        h = win_rect.bottom - win_rect.top
        if min(w, h) <= 0:
            return None
        hdc_screen = hdc_mem = hbmp = old = None
        try:
            hdc_screen = self.user32.GetDC(None)
            if not hdc_screen:
                return None
            hdc_mem = self.gdi32.CreateCompatibleDC(hdc_screen)
            if not hdc_mem:
                return None

            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h  # top-down BGRA
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0

            bits = ctypes.c_void_p()
            hbmp = self.gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                return None

            old = self.gdi32.SelectObject(hdc_mem, hbmp)
            if not old or old == ctypes.c_void_p(-1).value:
                old = None
                return None
            ok = self.user32.PrintWindow(hwnd, hdc_mem, 2)  # PW_RENDERFULLCONTENT

            box = None
            if ok:
                self.gdi32.GdiFlush()
                raw = (ctypes.c_ubyte * (w * h * 4)).from_address(bits.value)
                box = sprite_component(raw, w, h)
            if box:
                x, y, right, bottom = box
                return win_rect.left+x, win_rect.top+y, win_rect.left+right, win_rect.top+bottom
            return None
        except OSError:
            return None
        finally:
            if old:
                self.gdi32.SelectObject(hdc_mem, old)
            if hbmp:
                self.gdi32.DeleteObject(hbmp)
            if hdc_mem:
                self.gdi32.DeleteDC(hdc_mem)
            if hdc_screen:
                self.user32.ReleaseDC(None, hdc_screen)


class PetBubbleApp:
    def __init__(self, pid: int, pet_hwnd: int, lock_handle: int | None):
        self.pid = pid
        self.pet_hwnd = pet_hwnd
        self.lock_handle = lock_handle
        self.closing = False
        self.speech_poll = None
        self.settings = load_settings()
        self.speaker = Speaker(BASE_DIR, self.settings)
        self.tracker = LatestDialogueTracker(CODEX_HOME, max_history=10)
        self.sprite_detector = OverlaySpriteDetector()
        self.pending_dot_wave = None
        self.view_index = -1
        self.bubble_open = False
        self.reading_anchor = None
        self.applied_saved_box = None
        self.previous_overlay_rect = None
        self.pet_drag = None
        self.mouse_down = False
        self.last_probe = 0.0
        self.anchor_db = None
        self.saved_anchor = None
        self.next_anchor_read = 0.0
        self.sprite_measure = None
        self.sprite_measure_key = None
        self.sprite_offsets = None
        self.retry_measure_at = 0.0
        self.pet_width = 112
        self.config_stamp = None
        self.last_positions = {}
        self.next_stack_check = 0.0

        # Ручной сдвиг относительно найденного питомца (или фолбэк-позиции)
        self.manual_dx = int(self.settings.get("sprite_dx", 0))
        self.manual_dy = int(self.settings.get("sprite_dy", 0))
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._dragged = False
        self.controls_hovered = False
        self.controls_left_at = None
        self.next_toolbar_probe = 0.0
        self.native_panel_visible = False
        self.thumb_pointer_state = None
        self.tooltip_target = None
        self.tooltip_window = None
        self.tooltip_since = 0.0
        self.dots_slide_progress = 0.0
        self.dots_slide_updated_at = time.monotonic()

        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        self.user32.WindowFromPoint.argtypes = [wintypes.POINT]
        self.user32.WindowFromPoint.restype = wintypes.HWND
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetAncestor.restype = wintypes.HWND
        self.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetWindow.restype = wintypes.HWND
        self.user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.user32.MonitorFromWindow.restype = wintypes.HMONITOR
        self.user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfo)]
        self.user32.GetMonitorInfoW.restype = wintypes.BOOL

        self.proc_handle = self.kernel32.OpenProcess(0x100000, False, pid)

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True, "-transparentcolor", PALETTE["bg"])
        self.root.configure(bg=PALETTE["bg"])

        self._build_bubble_ui()
        self._build_dots_ui()

        self.tracker.poll()
        self._refresh_text()

        # Первый кадр позиционирования и явный показ пилюли
        ok, init_rect = self._pet_is_alive_and_visible()
        if ok:
            self._position_windows(init_rect)
            self.dots.deiconify()

        self.root.after(50, self._tick_follow_and_lifecycle)
        self.root.after(700, self._tick_poll_answers)

    def _build_dots_ui(self) -> None:
        self.dots = tk.Toplevel(self.root)
        self.dots.overrideredirect(True)
        self.dots.attributes("-topmost", True, "-transparentcolor", TRANSPARENT_KEY)
        self.dots.configure(bg=TRANSPARENT_KEY)

        self.pill_w, self.pill_h = 68, 48
        pill = tk.Canvas(self.dots, width=self.pill_w, height=self.pill_h, bg=TRANSPARENT_KEY, highlightthickness=0, cursor="hand2")
        pill.pack()
        self.dots_outline = pill.create_line(24,24,44,24,width=46,capstyle="round",fill="#353535")
        self.dots_canvas = pill
        self.dots_shadow = PillShadow(self.dots, self.pill_w, self.pill_h)
        pill.create_line(24,24,44,24,width=44,capstyle="round",fill="#191919")
        self.wave_dots = [
            (cx, pill.create_oval(cx-3, 21, cx+3, 27, fill="#bcbcbc", outline="", tags="dots"))
            for cx in (22, 34, 46)
        ]

        pill.bind("<ButtonPress-1>", self._on_dots_press)
        pill.bind("<B1-Motion>", self._on_dots_drag)
        pill.bind("<ButtonRelease-1>", self._on_dots_release)
        pill.bind("<Button-3>", self._reset_manual_offset)

    def _on_dots_press(self, event) -> None:
        self._drag_origin = (event.x_root, event.y_root, self.manual_dx, self.manual_dy)
        self._dragged = False

    def _on_dots_drag(self, event) -> None:
        if not self._drag_origin:
            return
        ox, oy, start_dx, start_dy = self._drag_origin
        if abs(event.x_root - ox) > 4 or abs(event.y_root - oy) > 4:
            self._dragged = True
            self.manual_dx = start_dx + (event.x_root - ox)
            self.manual_dy = start_dy + (event.y_root - oy)
            self._position_windows()

    def _on_dots_release(self, _event) -> None:
        was_dragged = self._dragged
        self._drag_origin = None
        self._dragged = False
        if was_dragged:
            self.settings["sprite_dx"] = self.manual_dx
            self.settings["sprite_dy"] = self.manual_dy
            save_settings_atomic(self.settings)
        else:
            self.toggle_bubble()

    def _reset_manual_offset(self, _event) -> None:
        self.manual_dx = 0
        self.manual_dy = 0
        self.settings["sprite_dx"] = 0
        self.settings["sprite_dy"] = 0
        save_settings_atomic(self.settings)
        self._position_windows()

    def _build_bubble_ui(self) -> None:
        self.width, self.height = 600, 424
        self.rendered_answer = None
        self.preferred_size = (600, 424)
        self.height_limit = 424
        self.fit_job = None
        self.surface = BubbleSurface(self.root)
        outer = tk.Canvas(self.root, bg=PALETTE["bg"], highlightthickness=0)
        outer.pack(fill="both", expand=True)

        card = tk.Frame(outer, bg=PALETTE["bg"])
        def layout(event):
            card.place(x=15, y=13, width=max(1,event.width-19), height=max(1,event.height-26))
        outer.bind("<Configure>", layout)

        header = tk.Frame(card, bg=PALETTE["bg"], padx=6, pady=4)
        self.answer_header = header
        header.pack(fill="x", padx=(0,12))

        tk.Label(header, text="● Codex", font=("Segoe UI", 9, "bold"),
                 bg=PALETTE["bg"], fg="#10a37f").pack(side="left")

        self.nav_label = tk.Label(header, text="", font=("Segoe UI", 9),
                                  bg=PALETTE["bg"], fg=PALETTE["muted"])
        self.nav_label.pack(side="left", padx=(8, 4))

        self.copy_btn = ActionIcon(header, "copy", self.copy_answer)
        self.copy_btn.pack(side="right", padx=3)

        tk.Frame(header, width=1, height=20, bg="#454548").pack(side="right", padx=4)
        self.tts_btn = ActionIcon(header, "speaker", self.speak_answer)
        self.tts_btn.pack(side="right", padx=3)
        self.tts_btn.bind("<Button-3>", self._show_voice_menu)
        tk.Frame(header, width=1, height=20, bg="#454548").pack(side="right", padx=4)
        compose = ActionIcon(header, "compose", self._toggle_reply)
        compose.pack(side="right")
        compose.bind("<Button-3>", self._reply_to_latest_local)
        tk.Frame(header, width=1, height=20, bg="#454548").pack(side="right", padx=4)
        next_answer = ActionIcon(header, "right", lambda: self.step_history(1))
        next_answer.pack(side="right")
        previous_answer = ActionIcon(header, "left", lambda: self.step_history(-1))
        previous_answer.pack(side="right")
        self.action_hints = {
            next_answer: "Последующий ответ", previous_answer: "Предыдущий ответ",
            compose: "Написать ассистенту", self.tts_btn: "Озвучить ответ",
            self.copy_btn: "Копировать",
        }
        def history_key(event):
            if self.reply_target is not None:
                return
            self.step_history(-1 if event.keysym == "Left" else 1)
            return "break"
        self.root.bind("<Left>", history_key)
        self.root.bind("<Right>", history_key)
        self.switch_btn = tk.Button(header, command=self._switch_chat,
                                    bg=PALETTE["bg"], activebackground=PALETTE["bg"],
                                    fg="#f2a65e", activeforeground="#ffc789", relief="flat", bd=0,
                                    cursor="hand2", font=("Segoe UI", 10))
        # Color-keyed pixels receive forwarded clicks without Tk's Enter event.
        # Handle the pointer pair directly; keyboard activation stays with Tk.
        switch_pressed = False
        def switch_press(_):
            nonlocal switch_pressed
            switch_pressed = True
            return "break"
        def switch_release(event):
            nonlocal switch_pressed
            armed, switch_pressed = switch_pressed, False
            if (armed and 0 <= event.x < self.switch_btn.winfo_width()
                    and 0 <= event.y < self.switch_btn.winfo_height()):
                self.switch_btn.invoke()
            return "break"
        self.switch_btn.bind("<ButtonPress-1>", switch_press)
        self.switch_btn.bind("<ButtonRelease-1>", switch_release)
        alert = tk.PhotoImage(width=20, height=20)
        for y in range(20):
            for x in range(20):
                radius = (x-9.5)**2+(y-9.5)**2
                if 57 <= radius <= 81 or (x in (9,10) and y in (5,6,7,8,9,10,13,14)):
                    alert.put("#f2a65e",(x,y))
        self.switch_btn.configure(image=alert, compound="left", text=" Сменить чат")
        self.switch_btn.image = alert

        body = tk.Frame(card, bg=PALETTE["bg"])
        self.reply_body = body
        self.reply_bar = tk.Frame(card, bg=PALETTE["bg"], pady=6)
        reply_header = tk.Frame(self.reply_bar, bg=PALETTE["bg"])
        reply_header.pack(fill="x", padx=(30, 19), pady=(0, 10))
        def circle(parent, size, fill, action):
            c = tk.Canvas(parent, width=size, height=size, bg=PALETTE["bg"], bd=0,
                          highlightthickness=0, cursor="hand2", takefocus=True)
            c.create_oval(1, 1, size-1, size-1, fill=fill, outline="#404040")
            for key in ("<ButtonRelease-1>", "<Return>", "<space>"):
                c.bind(key, lambda _, run=action: run())
            return c
        close = circle(outer, 28, "#222222", self._close_reply)
        close.create_line(9, 9, 19, 19, fill="white", width=2)
        close.create_line(19, 9, 9, 19, fill="white", width=2)
        self.reply_close = close
        def stop():
            if self.reply_job:
                self.reply_job.terminate()
        stop_button = circle(reply_header, 48, "#303030", stop)
        stop_button.create_rectangle(16, 16, 32, 32, fill="#aaaaaa", outline="")
        stop_button.pack(side="right")
        self.reply_action = circle(reply_header, 48, "#737373", self._send_reply)
        self.reply_action.create_line(33,17,33,24,30,27,16,27,fill="white",width=2,smooth=False)
        self.reply_action.create_line(20,22,15,27,20,32,fill="white",width=2)
        self.reply_action.pack(side="right", padx=(6,10))
        self.reply_title = ReplyCaption(reply_header, 1, anchor="w", font=("Segoe UI", 11, "bold"),
                                    fg="#ffffff", bg=PALETTE["bg"])
        self.reply_title.pack(fill="x")
        self.reply_status = ReplyCaption(reply_header, 2, bg=PALETTE["bg"], fg="#ababab",
                                        anchor="w", justify="left")
        self.reply_status.pack(fill="x")
        self.reply_row = tk.Canvas(self.reply_bar, height=42, bd=0, highlightthickness=0,
                                   bg=PALETTE["bg"])
        self.reply_row.pack(fill="x", padx=(8, 19))
        self.reply_input = tk.Entry(self.reply_row, relief="flat", bd=0, font=("Segoe UI", 11),
                                    bg="#141414", fg="white", insertbackground="white")
        self.reply_input.bind("<Return>", self._send_reply)
        self.reply_input.bind("<KP_Enter>", self._send_reply)
        self.reply_input.bind("<Escape>", lambda _: self._close_reply())
        self.reply_hint = tk.Label(self.reply_input, text="Продолжить", bg="#141414",
                                   fg="#999999", font=("Segoe UI", 11), cursor="xterm")
        self.reply_hint.bind("<Button-1>", lambda _: self.reply_input.focus_set())
        self.reply_value = tk.StringVar()
        self.reply_input.configure(textvariable=self.reply_value)
        def update_hint(*_):
            if self.reply_value.get():
                self.reply_hint.place_forget()
            else:
                self.reply_hint.place(x=3, rely=0.5, anchor="w")
                self.reply_hint.lift()
        self.reply_value.trace_add("write", update_hint)
        def draw_field(event):
            self.reply_row.delete("field")
            self.reply_row.create_line(21, 21, max(21, event.width-21), 21,
                                       capstyle="round", width=41, fill="#141414", tags="field")
        self.reply_row.bind("<Configure>", draw_field)
        self.reply_input.place(x=16, rely=0.5, anchor="w", relwidth=1, width=-32)
        self.reply_hint.lift()
        self.reply_target = self.reply_job = None
        self.native_job = None
        self.native_check = None
        self.reply_drafts = {}
        body.pack(fill="both", expand=True, pady=(4,8))

        scroll = tk.Canvas(body, bg=PALETTE["bg"], highlightthickness=0, width=12)
        scroll.pack(side="right", fill="y")

        self.text = tk.Text(body, wrap="word", relief="flat", bd=0, highlightthickness=0,
                            padx=6, pady=3)
        self.text.pack(fill="both", expand=True)
        previous_first = None
        active_until = None
        resting_shade, active_shade = 47, 85
        shade = start_shade = target_shade = resting_shade
        transition_start = 0.0
        transition_job = None

        def animate_thumb():
            nonlocal transition_job
            transition_job = None
            draw_thumb()

        def thumb_geometry(first, last):
            height = max(1, scroll.winfo_height())
            fraction = last-first
            size = min(height, max(28, height*fraction))
            top = first*(height-size)/(1-fraction) if fraction < 1 else 0
            return top, size

        def draw_thumb():
            nonlocal shade, start_shade, target_shade, transition_start, transition_job
            first, last = self.text.yview()
            top, size = thumb_geometry(first, last)
            if last-first >= 1 or not scroll.winfo_ismapped():
                if transition_job is not None:
                    self.root.after_cancel(transition_job)
                    transition_job = None
                shade = start_shade = target_shade = resting_shade
                self.surface.set_thumb(None)
                return
            x, y = scroll.winfo_pointerxy()
            over_scroll = (0 <= x-scroll.winfo_rootx() < scroll.winfo_width()
                           and 0 <= y-scroll.winfo_rooty() < scroll.winfo_height())
            goal = active_shade if over_scroll or active_until is not None else resting_shade
            now = time.monotonic()
            progress = min(1.0, (now-transition_start)/0.22)
            ease = progress*progress*(3-2*progress)
            shade = start_shade + (target_shade-start_shade)*ease
            if goal != target_shade:
                start_shade, target_shade = shade, goal
                transition_start = now
            if shade != target_shade and transition_job is None:
                transition_job = self.root.after(16, animate_thumb)
            self.surface.set_thumb((scroll.winfo_rootx()-self.root.winfo_rootx()+4,
                                    scroll.winfo_rooty()-self.root.winfo_rooty()+round(top),
                                    8, round(size), round(shade)))

        def settle():
            nonlocal active_until
            active_until = None
            draw_thumb()

        def thumb(first, last):
            nonlocal previous_first, active_until
            if previous_first is not None and first != previous_first:
                if active_until is not None:
                    self.root.after_cancel(active_until)
                active_until = self.root.after(450, settle)
            previous_first = first
            draw_thumb()

        def scroll_to(event, press=False):
            first, last = self.text.yview()
            top, size = thumb_geometry(first, last)
            if press:
                scroll.grip = event.y-top if top <= event.y <= top+size else size/2
            span = scroll.winfo_height()-size
            if span > 0:
                self.text.yview_moveto((event.y-scroll.grip)*(1-last+first)/span)
        self.text.config(yscrollcommand=thumb)
        for event in ("<Configure>", "<Map>", "<Motion>", "<Leave>"):
            scroll.bind(event, lambda _: draw_thumb())
        self.draw_scroll_thumb = draw_thumb
        scroll.bind("<Button-1>", lambda event: scroll_to(event, True))
        scroll.bind("<B1-Motion>", scroll_to)
        self.scroll_job = None
        self.scroll_remaining = 0.0

        def advance_scroll():
            distance = self.scroll_remaining
            step = round(distance * 0.28) or (1 if distance > 0 else -1)
            self.text.yview_scroll(step, "pixels")
            self.scroll_remaining -= step
            first, last = self.text.yview()
            if abs(self.scroll_remaining) < 1 or (step < 0 and first <= 0) or (step > 0 and last >= 1):
                self.scroll_job = None
                self.scroll_remaining = 0.0
            else:
                self.scroll_job = self.root.after(16, advance_scroll)

        def queue_scroll(distance):
            if self.scroll_remaining * distance < 0:
                self.scroll_remaining = 0.0
            self.scroll_remaining = max(-600, min(600, self.scroll_remaining + distance))
            if distance and self.scroll_job is None:
                advance_scroll()
            return "break"

        def wheel(event):
            return queue_scroll(-event.delta * 0.8)

        def scroll_key(event):
            if self.reply_target is None:
                return queue_scroll(-48 if event.keysym == "Up" else 48)

        for key in ("<Up>", "<Down>"):
            self.text.bind(key, scroll_key)
            self.root.bind(key, scroll_key)

        scroll.bind("<MouseWheel>", wheel)
        self.text.bind("<MouseWheel>", wheel)
        setup_tags(self.text, base_size=12)
        self.text.bind("<Configure>", self._queue_height_fit, add="+")
        self.text.bind("<Map>", self._queue_height_fit, add="+")
        self.text.bind("<<MediaSized>>", self._queue_height_fit, add="+")
        header.bind("<Configure>", self._queue_height_fit, add="+")

        self.voice_menu = tk.Menu(self.root, tearoff=False, bg="#252526", fg="#e5e5e5",
                                  activebackground="#3e3e42", activeforeground="#ffffff")

    def _show_voice_menu(self, event) -> None:
        self.voice_menu.delete(0, "end")
        pet_mode = self.settings.get("speech_mode", "pet") == "pet"
        self.voice_menu.add_command(label=("✓ " if pet_mode else "") + "Голос питомца из ChatGPT",
                                    command=lambda: self._set_voice("pet", ""))
        current = None if pet_mode else self.settings.get("tts_voice", "onyx")
        custom = self.speaker.available_custom_voices()
        if custom:
            self.voice_menu.add_command(label="── Мои голоса (voices/) ──", state="disabled")
            for v in custom:
                mark = "✓ " if current == v else "   "
                self.voice_menu.add_command(label=mark + v, command=lambda v=v: self._set_voice("custom", v))
            self.voice_menu.add_separator()

        self.voice_menu.add_command(label="── Голоса OpenAI API ──", state="disabled")
        for v in OPENAI_VOICES:
            mark = "✓ " if current == v else "   "
            self.voice_menu.add_command(label=mark + v, command=lambda v=v: self._set_voice("auto", v))
        self.voice_menu.tk_popup(event.x_root, event.y_root)

    def _set_voice(self, provider: str, voice: str) -> None:
        self.settings["speech_mode"] = "pet" if provider == "pet" else "manual"
        self.settings["tts_provider"] = provider
        self.settings["tts_voice"] = voice
        save_settings_atomic(self.settings)

    def current_answer(self) -> str:
        if not self.tracker.answers:
            if isinstance(self.tracker.current_file, CloudChat):
                return "Ожидаю сохранённый ответ этого чата ChatGPT."
            return "_Пока нет ответов модели. Напишите что-нибудь в Codex или питомцу._"
        idx = len(self.tracker.answers) - 1 if self.view_index < 0 else min(self.view_index, len(self.tracker.answers) - 1)
        return self.tracker.answers[idx]

    def step_history(self, delta: int) -> None:
        total = len(self.tracker.answers)
        if total <= 1:
            return
        cur = total - 1 if self.view_index < 0 else self.view_index
        nxt = max(0, min(total - 1, cur + delta))
        self.view_index = -1 if nxt == total - 1 else nxt
        self._refresh_text()

    def _refresh_text(self) -> None:
        if self.reply_target != self.tracker.current_file:
            self._close_reply()
        if self.scroll_job is not None:
            self.root.after_cancel(self.scroll_job)
            self.scroll_job = None
            self.scroll_remaining = 0.0
        total = len(self.tracker.answers)
        if total:
            cur = total if self.view_index < 0 else self.view_index + 1
            self.nav_label.configure(text=f"{cur}/{total}")
        else:
            self.nav_label.configure(text="")
        answer = self.current_answer()
        render_key = self.tracker.current_file, answer
        if self.rendered_answer == render_key:
            return
        body = answer.strip()
        self.preferred_size = (960, 520)
        if "```" not in body and len(body.splitlines()) <= 4:
            if len(body) <= 100:
                self.preferred_size = (520, 180)
            elif len(body) <= 360:
                self.preferred_size = (640, 256)
        self.height_limit = self.preferred_size[1]
        chat = self.tracker.current_file
        self.text.image_thread = chat.thread if isinstance(chat, CloudChat) else None
        if isinstance(chat, Path) and "sandbox:" in answer:
            try:
                self.text.image_thread = session_metadata(chat)["id"]
            except (OSError, ValueError, TypeError, KeyError):
                pass
        render_markdown(self.text, answer.rstrip())
        self.rendered_answer = render_key
        self._queue_height_fit()

    def _queue_height_fit(self, event=None):
        if self.fit_job is None:
            self.fit_job = self.root.after_idle(self._fit_answer_height)

    def _fit_answer_height(self):
        self.fit_job = None
        if self.reply_target is not None or not self.text.winfo_ismapped():
            return
        pixels = int(self.text.tk.call(self.text, "count", "-update", "-ypixels", "1.0", "end"))
        padding = 2 * self.text.winfo_pixels(self.text.cget("pady"))
        frame = self.root.winfo_height() - self.text.winfo_height()
        self.preferred_size = (self.preferred_size[0], min(self.height_limit, frame + padding + pixels))

    def toggle_bubble(self) -> None:
        self._cancel_native_reply()
        self.bubble_open = not self.bubble_open
        if self.bubble_open:
            self.tracker.poll()
            self._refresh_text()
            self._position_windows()
            self.root.deiconify()
            self.root.focus_force()
            self.next_stack_check = 0.0
        else:
            self._cancel_speech_poll()
            self.speaker.stop()
            self.tts_btn.set_symbol("speaker")
            self.root.withdraw()

    def _close_reply(self):
        if self.reply_target is not None:
            draft = self.reply_input.get()
            if draft:
                self.reply_drafts[self.reply_target] = draft
            else:
                self.reply_drafts.pop(self.reply_target, None)
            self.reply_input.delete(0, "end")
            self.reply_target = None
            self.surface.card_inset = 0
            self.surface.schedule()
            self.reply_close.place_forget()
            self.reply_bar.pack_forget()
            self.answer_header.pack(fill="x", padx=(0, 12))
            self.reply_body.pack(fill="both", expand=True, pady=(4, 8))
            if self.bubble_open:
                self._position_windows()
            self._queue_height_fit()

    def _reply_to_latest_local(self, event):
        if not hasattr(self, "local_reply_menu"):
            self.local_reply_menu = tk.Menu(self.root, tearoff=False)
            self.local_reply_menu.add_command(label="Продолжить последний чат Codex", command=self._select_latest_local_reply)
        self.local_reply_menu.tk_popup(event.x_root, event.y_root)

    def _select_latest_local_reply(self):
        if self.native_job is not None:
            return
        try:
            latest = self.tracker._discover_latest_chat(include_cloud=False)
            chat = latest[1] if latest else None
        except OSError:
            return
        if chat is not None and self.tracker.select_chat(chat):
            self.view_index = -1
            self.tracker.poll()
            self._refresh_text()
            self._toggle_reply()

    def _toggle_reply(self):
        if self.native_job is not None:
            return
        if self.reply_target is not None:
            self._close_reply()
            return
        chat = self.tracker.current_file
        if chat is None:
            return
        self._open_native_reply(chat)

    def _open_native_reply(self, chat, active_writer=False, message=None):
        def unavailable():
            self._native_reply_unavailable(chat)
            if active_writer and self.reply_target == chat:
                self.reply_status.set_text("Чат открыт в Codex. Черновик сохранён здесь.")

        # Move our topmost card out of the pet's hit area during native hover.
        self.bubble_open = False
        self.root.withdraw()
        self.root.update_idletasks()
        self.compose_title = ""
        try:
            thread = chat.thread if isinstance(chat, CloudChat) else session_metadata(chat)["id"]
            self.native_job = native_reply(CODEX_HOME, thread, self.pet_hwnd, self.pid,
                                           lambda title: setattr(self, "compose_title", title), message=message)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            self.native_job = None
        if self.native_job is None:
            unavailable()
            return
        deadline = time.monotonic() + 18
        def check():
            self.native_check = None
            status = self.native_job.poll()
            if status is None and time.monotonic() < deadline:
                self.native_check = self.root.after(100, check)
                return
            if status is None:
                self._cancel_native_reply()
            self.native_job = None
            if status != 0:
                unavailable()
            elif active_writer and chat == self.tracker.current_file:
                self._native_reply_unavailable(chat)
                if self.reply_value.get() == message:
                    self.reply_value.set("")
                self.reply_status.set_text("Передано полю Codex. Ожидаю ответ…")
        self.native_check = self.root.after(100, check)

    def _cancel_native_reply(self):
        if self.native_check is not None:
            self.root.after_cancel(self.native_check)
            self.native_check = None
        if self.native_job is not None:
            if self.native_job.poll() is None:
                self.native_job.kill()
            self.native_job = None

    def _native_reply_unavailable(self, chat):
        if chat != self.tracker.current_file:
            return
        self.bubble_open = True
        self._show_reply_fallback(chat)
        self.root.deiconify()
        self.root.focus_force()
        self.reply_input.focus_set()
        self.next_stack_check = 0.0

    def _show_reply_fallback(self, chat):
        self.reply_target = chat
        self.answer_header.pack_forget()
        self.reply_body.pack_forget()
        self.surface.set_thumb(None)
        self.reply_bar.pack(fill="both", expand=True)
        self.reply_title.set_text(self.compose_title or "Продолжить чат")
        cloud = isinstance(chat, CloudChat)
        self.surface.card_inset = 9
        self.surface.schedule()
        self.reply_close.place(x=8, y=6)
        self.root.tk.call("raise", self.reply_close)
        if cloud:
            self.reply_status.set_text("↵ Открыть чат и скопировать текст для вставки")
        else:
            preview = " ".join(self.tracker.answers[-1].split()) if self.tracker.answers else ""
            self.reply_status.set_text("Ожидаю ответ Codex…" if self.reply_job else preview or "Команда выполнена")
        self.reply_value.set(self.reply_drafts.pop(chat, ""))
        self.root.update_idletasks()
        self._position_windows()

    def _send_reply(self, event=None):
        chat = self.reply_target
        if chat is None or chat != self.tracker.current_file:
            return "break"
        try:
            if isinstance(chat, CloudChat):
                left, top, right, bottom = self._work_area_for_window(self.pet_hwnd)
                w, h = min(640, right-left), min(520, bottom-top)
                x = max(left, min(self.root.winfo_x(), right-w))
                y = max(top, min(self.root.winfo_y(), bottom-h))
                open_cloud_window(chat.thread, x, y, w, h)
                draft = self.reply_input.get()
                if draft.strip():
                    try:
                        self.root.clipboard_clear()
                        self.root.clipboard_append(draft)
                    except tk.TclError:
                        self.reply_status.set_text("Чат открыт. Скопируй текст из поля вручную.")
                        return "break"
                self._close_reply()
                self.toggle_bubble()
                return "break"
            message = self.reply_input.get()
            if not message.strip():
                return "break"
            if self.reply_job is not None:
                self.reply_status.set_text("Дождитесь окончания предыдущего ответа.")
                return "break"
            job = self.reply_job = LocalDelivery(chat, message, self.pid)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            self.reply_status.set_text(f"Не удалось отправить. {exc}")
            return "break"
        previous_revision = self.tracker.answer_revision
        self.reply_input.delete(0, "end")
        self.reply_status.set_text("Отправляю в Codex…")
        accepted = False

        def finished():
            nonlocal accepted
            if self.closing or self.reply_job is not job:
                return
            while True:
                try:
                    state, detail = job.events.get_nowait()
                except Empty:
                    self.root.after(150, finished)
                    return
                if state == "done":
                    self.reply_job = None
                    if job.queued and not accepted and self.reply_target == chat:
                        self.reply_status.set_text("В очереди. Откройте чат в Codex. Не отправляйте повторно.")
                    return
                if state == "failed":
                    if self.reply_target == chat:
                        self.reply_input.insert(0, message + (" " if self.reply_input.get() else ""))
                        self.reply_status.set_text(detail or "Ошибка отправки. Черновик сохранён.")
                    else:
                        self.reply_drafts[chat] = (message + " " + self.reply_drafts.get(chat, "")).rstrip()
                elif state == "busy" and self.reply_target == chat:
                    self.reply_status.set_text(detail)
                elif state == "accepted":
                    accepted = True
                    if self.tracker.current_file == chat and self.tracker.answer_revision == previous_revision:
                        self.pending_dot_wave = chat, previous_revision, time.monotonic()
                    if self.reply_target == chat:
                        if self.reply_input.get():
                            self.reply_status.set_text("Ожидаю ответ Codex…")
                        else:
                            self._close_reply()
                elif state == "interrupted" and self.tracker.current_file == chat:
                    if self.reply_target is None and self.bubble_open:
                        self._show_reply_fallback(chat)
                    if self.reply_target == chat:
                        self.reply_status.set_text(detail)
                    self.pending_dot_wave = None
                    for cx, item in self.wave_dots:
                        self.dots_canvas.coords(item, cx-3, 21, cx+3, 27)

        self.root.after(150, finished)
        return "break"

    def copy_answer(self) -> None:
        if not self.tracker.answers:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.current_answer())
        self.copy_btn.set_symbol("check")
        self.root.after(1200, lambda: self.copy_btn.set_symbol("copy"))

    def _cancel_speech_poll(self):
        if self.speech_poll is not None:
            self.root.after_cancel(self.speech_poll)
            self.speech_poll = None

    def speak_answer(self) -> None:
        self._cancel_speech_poll()
        if self.speaker.speaking:
            self.speaker.stop()
            self.tts_btn.set_symbol("speaker")
            return
        if not self.tracker.answers:
            return
        self.tts_btn.set_symbol("stop")
        events = SimpleQueue()
        self.speaker.speak_async(self.current_answer(), on_done=lambda: events.put(None),
                                 on_error=events.put)

        def poll():
            self.speech_poll = None
            try:
                error = events.get_nowait()
            except Empty:
                self.speech_poll = self.root.after(80, poll)
                return
            self.tts_btn.set_symbol("speaker")
            if error:
                from tkinter import messagebox
                messagebox.showinfo("Озвучка", error, parent=self.root)
        poll()

    def _pet_is_alive_and_visible(self) -> tuple[bool, wintypes.RECT]:
        rect = wintypes.RECT()
        if self.proc_handle and self.kernel32.WaitForSingleObject(self.proc_handle, 0) != 258:
            return False, rect
        owner = wintypes.DWORD()
        if (not self.user32.GetWindowThreadProcessId(wintypes.HWND(self.pet_hwnd), ctypes.byref(owner))
                or owner.value != self.pid or not self.user32.IsWindowVisible(self.pet_hwnd)):
            return False, rect
        if self.user32.IsIconic(self.pet_hwnd):
            return False, rect
        cloaked = wintypes.DWORD(0)
        self.dwmapi.DwmGetWindowAttribute(self.pet_hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if cloaked.value:
            return False, rect
        if not self.user32.GetWindowRect(self.pet_hwnd, ctypes.byref(rect)):
            return False, rect
        if rect.right - rect.left < 20 or rect.bottom - rect.top < 20:
            return False, rect
        return True, rect

    def _work_area_for_window(self, hwnd: int) -> tuple[int, int, int, int]:
        hmon = self.user32.MonitorFromWindow(hwnd, 2)
        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(MonitorInfo)
        if hmon and self.user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcWork
            return r.left, r.top, r.right, r.bottom
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _saved_sprite_box(self, now):
        if now < self.next_anchor_read:
            return self.saved_anchor
        self.next_anchor_read = now + 0.5
        try:
            config = CODEX_HOME / "config.toml"
            stamp = config.stat().st_mtime_ns
            if self.config_stamp != stamp:
                match = re.search(r'(?m)^\s*avatar-overlay-mascot-width-px\s*=\s*(\d+)\b',
                                  config.read_text("utf-8"))
                self.pet_width = max(80, min(224, int(match[1]))) if match else 112
                self.config_stamp = stamp
        except OSError:
            pass
        db = CODEX_HOME / ".codex-global-state.sqlite"
        try:
            if self.anchor_db is None:
                self.anchor_db = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)
            row = self.anchor_db.execute(
                "SELECT value FROM settings WHERE scope='global' AND key='electron-avatar-overlay-bounds'"
            ).fetchone()
            if not row:
                self.saved_anchor = None
                self.applied_saved_box = None
                return None
            state = json.loads(row[0])
            display = state["displayBounds"]
            monitor = self.user32.MonitorFromWindow(self.pet_hwnd, 2)
            info = MonitorInfo()
            info.cbSize = ctypes.sizeof(info)
            if not self.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return None
            rect = info.rcMonitor
            sx = (rect.right-rect.left) / display["width"]
            sy = (rect.bottom-rect.top) / display["height"]
            anchor = state.get("anchor") or state
            left = round(rect.left + (anchor["x"] - display["x"]) * sx)
            top = round(rect.top + (anchor["y"] - display["y"]) * sy)
            self.saved_anchor = (left, top, left + round(self.pet_width*sx),
                                 top + round(self.pet_width*208/192*sy))
        except sqlite3.Error:
            if self.anchor_db is not None:
                self.anchor_db.close()
                self.anchor_db = None
        except (ValueError, KeyError, TypeError, ZeroDivisionError, OSError):
            pass
        return self.saved_anchor

    def _calibrate_anchor(self, saved, now):
        if saved is None:
            return None
        key = (saved[2] - saved[0], saved[3] - saved[1],
               self.user32.GetDpiForWindow(self.pet_hwnd))
        if key != self.sprite_measure_key:
            self.sprite_measure_key = key
            self.sprite_offsets = None
            self.retry_measure_at = 0.0
        if self.sprite_measure:
            process, start, original, original_key = self.sprite_measure
            if process.poll() is None and now - start >= 5:
                process.kill()
            if process.poll() is not None:
                output, _ = process.communicate()
                self.sprite_measure = None
                if process.returncode == 0 and original == saved and original_key == key:
                    try:
                        measured = tuple(map(int, output.split()))
                    except ValueError:
                        measured = ()
                    if len(measured) == 4 and measured[2] > measured[0] and measured[3] > measured[1]:
                        self.sprite_offsets = tuple(a-b for a,b in zip(measured, saved))
        if self.sprite_offsets is None and self.sprite_measure is None and now >= self.retry_measure_at:
            self.retry_measure_at = now + 30
            shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            try:
                process = subprocess.Popen(
                    [str(shell), "-NoProfile", "-NonInteractive", "-File",
                     str(BASE_DIR / "pet_native_reply.ps1"), str(self.pet_hwnd), str(self.pid),
                     "-MeasureSprite"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                self.sprite_measure = process, now, saved, key
            except OSError:
                pass
        if self.sprite_offsets is not None:
            return tuple(a+b for a,b in zip(saved, self.sprite_offsets))
        return saved

    def _resolve_pet_box(self, win_rect: wintypes.RECT, work_right: int, work_top: int) -> tuple[int, int, int, int]:
        detected = self.sprite_detector.detect_bounds(self.pet_hwnd, win_rect)
        if detected is not None:
            return detected
        # Безотказный фолбэк, если Chromium DirectComposition не отдал пиксели через PrintWindow:
        # дефолтная зона питомца в правом верхнем углу экрана (как на твоем скриншоте)
        pet_right = min(win_rect.right, work_right) - 22
        pet_left = pet_right - 150
        pet_top = max(win_rect.top, work_top) + 18
        pet_bottom = pet_top + 135
        return (pet_left, pet_top, pet_right, pet_bottom)

    def _panel_at_feet(self, center, feet, dpi, work_left, work_right):
        # Look for a bounded hit region. A full-width transparent host also
        # answers WindowFromPoint, so a positive hit alone is ambiguous.
        def hits(x, y):
            hwnd = self.user32.WindowFromPoint(wintypes.POINT(x, y))
            return bool(hwnd and self.user32.GetAncestor(hwnd, 2) == self.pet_hwnd)

        for side in (-1, 1):
            inner = center + side * round(42*dpi/96)
            if not work_left <= inner < work_right:
                continue
            for offset in (22, 38):
                y = feet + round(offset*dpi/96)
                if hits(inner, y):
                    for width in (110, 280):
                        outer = center + side * round(width*dpi/96)
                        if work_left <= outer < work_right and not hits(outer, y):
                            return True
        return False

    def _update_tooltip(self, text, point, work_area, now):
        if text != self.tooltip_target:
            self.tooltip_target = text
            self.tooltip_since = now
            if self.tooltip_window is not None:
                self.tooltip_window.destroy()
                self.tooltip_window = None
        if not text or now - self.tooltip_since < 0.65 or self.tooltip_window is not None:
            return

        window = self.tooltip_window = tk.Toplevel(self.root)
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True, "-transparentcolor", TRANSPARENT_KEY)
        canvas = tk.Canvas(window, bg=TRANSPARENT_KEY, highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        label = canvas.create_text(0, 0, text=text, anchor="nw", fill="#f5f5f5", font=("Segoe UI", 11))
        left, top, right, bottom = canvas.bbox(label)
        width, height = right-left+36, bottom-top+18
        canvas.move(label, 18-left, 9-top)
        center_y = height / 2
        for inset, color in ((0, "#414141"), (1, "#2b2b2b")):
            background = canvas.create_line(center_y, center_y, width-center_y, center_y,
                                            width=height-2*inset, capstyle="round", fill=color)
            canvas.tag_lower(background, label)
        wl, wt, wr, wb = work_area
        x = max(wl, min(point.x+12, wr-width))
        y = point.y+22 if point.y+22+height <= wb else max(wt, point.y-height-8)
        window.geometry(f"{width}x{height}+{x}+{y}")
        hwnd = self.user32.GetAncestor(window.winfo_id(), 2)
        win32gui.SetWindowLong(hwnd, -20, win32gui.GetWindowLong(hwnd, -20) | 0x08000020)
        window.deiconify()

    def _position_windows(self, rect: wintypes.RECT | None = None) -> None:
        if rect is None:
            ok, rect = self._pet_is_alive_and_visible()
            if not ok:
                return
        wl, wt, wr, wb = self._work_area_for_window(self.pet_hwnd)
        width, height = self.preferred_size
        if self.reply_target is not None:
            width = 500
            height = self.reply_bar.winfo_reqheight() + 32
        self.width = min(width, max(1, wr-wl-12))
        self.height = min(height, max(1, wb-wt-12))
        pl, pt, pr, pb = self._tracking_box(rect, wl, wt, wr, wb)

        cx = (pl + pr) // 2 + self.manual_dx
        feet_y = pb + 6 + self.manual_dy
        head_y = pt + self.manual_dy

        dots_x = max(wl + 4, min(cx - self.pill_w//2, wr-self.pill_w-4))
        dots_y = max(wt + 4, min(feet_y, wb-self.pill_h-4))
        dpi = self.user32.GetDpiForWindow(wintypes.HWND(self.pet_hwnd)) or 96
        hover_y = pb + round(50*dpi/96)
        lowered_y = min(wb-self.pill_h-4, max(dots_y, hover_y))
        lowered_x = dots_x
        if lowered_y < hover_y:
            # Near the taskbar, leave the toolbar accessible by moving beside it.
            center = (pl+pr)//2
            clearance = round(58*dpi/96)
            right = center + clearance
            lowered_x = right if right+self.pill_w <= wr-4 else center-clearance-self.pill_w
            lowered_x = max(wl+4, min(lowered_x, wr-self.pill_w-4))
        now = time.monotonic()
        if now >= self.next_toolbar_probe:
            self.next_toolbar_probe = now + 0.16
            self.native_panel_visible = self._panel_at_feet((pl + pr) // 2, pb, dpi, wl, wr)
        step = (now - self.dots_slide_updated_at) / DOTS_SLIDE_SECONDS
        self.dots_slide_updated_at = now
        if self.controls_hovered:
            self.dots_slide_progress = min(1.0, self.dots_slide_progress + step)
        else:
            self.dots_slide_progress = max(0.0, self.dots_slide_progress - step)

        point = wintypes.POINT()
        has_pointer = self.user32.GetCursorPos(ctypes.byref(point))
        if self._drag_origin is None and has_pointer:
            on_pet = pl <= point.x < pr and pt <= point.y < pb
            # Keep the button still while the pointer crosses the toolbar or rests on it.
            in_path = (min(pl, dots_x, lowered_x)-4 <= point.x < max(pr, dots_x+self.pill_w, lowered_x+self.pill_w)+4
                       and min(pb, dots_y, lowered_y)-4 <= point.y < max(pb, lowered_y+self.pill_h, dots_y+self.pill_h)+4)
            if on_pet or self.native_panel_visible or (self.controls_hovered and in_path):
                self.controls_hovered = True
                self.controls_left_at = None
            else:
                if self.controls_hovered and self.controls_left_at is None:
                    self.controls_left_at = now
                if (self.controls_left_at is not None and
                        now - self.controls_left_at >= TOOLBAR_HIDE_GRACE_SECONDS):
                    self.controls_hovered = False
                    self.controls_left_at = None
        # Ease between offsets relative to the current pet position.
        progress = self.dots_slide_progress
        eased = progress * progress * (3 - 2 * progress)
        x = dots_x + round((lowered_x - dots_x) * eased)
        y = dots_y + round((lowered_y - dots_y) * eased)
        self._place(self.dots, self.pill_w, self.pill_h, x, y)
        displaced = (x, y) != (dots_x, dots_y)
        if displaced != (self.dots_shadow.position is not None):
            self.dots_canvas.itemconfigure(self.dots_outline, state="hidden" if displaced else "normal")
            self.dots_canvas.itemconfigure("dots", fill="#e2e2e2" if displaced else "#bcbcbc")
        self.dots_shadow.show((x, y) if displaced else None)

        hint = None
        if self.bubble_open:
            bx = max(wl + 6, min(cx - self.width // 2, wr - self.width - 6))
            by = head_y - self.height - 8
            if by < wt + 6:
                right_x = pr + 12
                left_x = pl - self.width - 12
                if right_x + self.width <= wr - 6 or left_x >= wl + 6:
                    bx = right_x if right_x + self.width <= wr - 6 else left_x
                    by = max(wt + 6, min(pt, wb - self.height - 6))
                else:
                    by = min(max(y + self.pill_h, pb) + 6, wb - self.height - 6)
            self._place(self.root, self.width, self.height, bx, by)
            self._keep_answer_above_pet()
            # The layered background can receive pointer events instead of Tk.
            # Recheck hover only when the pointer moves relative to the card.
            over_action = False
            if has_pointer and self.answer_header.winfo_ismapped():
                for icon in self.answer_header.winfo_children():
                    if isinstance(icon, ActionIcon) and icon.winfo_ismapped():
                        x = point.x - icon.winfo_rootx()
                        y = point.y - icon.winfo_rooty()
                        hovered = 0 <= x < icon.winfo_width() and 0 <= y < icon.winfo_height()
                        if hovered:
                            hint = ("Прервать" if icon is self.tts_btn and self.speaker.speaking
                                    else self.action_hints.get(icon))
                        over_action |= hovered
                        if hovered != icon.hovered:
                            icon.set_hover(hovered)
            self.surface.set_button_cursor(over_action)
            if has_pointer and self.reply_target is None:
                pointer_state = point.x - bx, point.y - by
                if self.thumb_pointer_state != pointer_state:
                    self.thumb_pointer_state = pointer_state
                    self.draw_scroll_thumb()

        if has_pointer and self.dots.winfo_ismapped() and (
                0 <= point.x - self.dots.winfo_rootx() < self.pill_w
                and 0 <= point.y - self.dots.winfo_rooty() < self.pill_h):
            hint = "Свернуть" if self.bubble_open else "Последние ответы"
        self._update_tooltip(hint if has_pointer and not self.mouse_down else None, point, (wl, wt, wr, wb), now)

    def _keep_answer_above_pet(self):
        now = time.monotonic()
        if now < self.next_stack_check or not self.root.winfo_ismapped():
            return
        self.next_stack_check = now + 0.2
        # Walk only the windows above our Tk wrapper. Raise it only if the pet
        # overtook it, without activating the bubble or interrupting a drag.
        hwnd = self.user32.GetAncestor(self.root.winfo_id(), 2)  # GA_ROOT
        above = hwnd
        for _ in range(128):
            if not above:
                break
            above = self.user32.GetWindow(above, 3)  # GW_HWNDPREV
            if above == self.pet_hwnd:
                self.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x13)  # TOPMOST, NOSIZE|NOMOVE|NOACTIVATE
                self.surface.sync()
                break

    def _place(self, window, width, height, x, y):
        position = (width, height, x, y)
        if self.last_positions.get(window) != position:
            window.geometry(f"{width}x{height}+{x}+{y}")
            self.last_positions[window] = position

    def _tracking_box(self, rect, work_left, work_top, work_right, work_bottom):
        now = time.monotonic()
        saved = self.saved_anchor if self.pet_drag is not None else self._saved_sprite_box(now)
        saved = self._calibrate_anchor(saved, now) if self.pet_drag is None else None
        current_rect = rect.left, rect.top, rect.right, rect.bottom
        previous = self.previous_overlay_rect
        self.previous_overlay_rect = current_rect
        if self.reading_anchor is None:
            box = saved or self._resolve_pet_box(rect, work_right, work_top)
            self.last_probe = now
        else:
            box = self.reading_anchor
            # A translated overlay carries the sprite. Resizing the overlay for a
            # status notification can move its origin without moving the sprite.
            dx, dy = rect.left-previous[0], rect.top-previous[1]
            if self.pet_drag is None and dx == rect.right-previous[2] and dy == rect.bottom-previous[3]:
                box = box[0]+dx, box[1]+dy, box[2]+dx, box[3]+dy
        if saved and saved != self.applied_saved_box:
            if self.pet_drag is None:
                box = saved
                self.applied_saved_box = saved
        down = bool(self.user32.GetAsyncKeyState(1) & 0x8000)
        if down:
            point = wintypes.POINT()
            if self.user32.GetCursorPos(ctypes.byref(point)):
                if (down and not self.mouse_down and self._drag_origin is None
                        and box[0] <= point.x <= box[2] and box[1] <= point.y <= box[3]
                        and self.root.winfo_containing(point.x, point.y) is None):
                    self.pet_drag = point.x, point.y, box
                if self.pet_drag is not None:
                    start_x, start_y, original = self.pet_drag
                    # Limit the whole sprite, preserving the original grab offset.
                    dx = max(work_left-original[0], min(point.x-start_x, work_right-original[2]))
                    dy = max(work_top-original[1], min(point.y-start_y, work_bottom-original[3]))
                    box = original[0]+dx, original[1]+dy, original[2]+dx, original[3]+dy
                    self.last_probe = now
        if not down:
            if self.pet_drag is not None:
                self.next_anchor_read = now + 0.5
            self.pet_drag = None
        self.mouse_down = down
        if not saved and self.pet_drag is None and now-self.last_probe >= 0.5:
            self.last_probe = now
            actual = self.sprite_detector.detect_bounds(self.pet_hwnd, rect)
            if actual and (abs(actual[0]+actual[2]-box[0]-box[2]) > 48
                           or abs(actual[1]+actual[3]-box[1]-box[3]) > 48):
                box = actual
        self.reading_anchor = box
        return box

    def _animate_dots(self):
        if self.pending_dot_wave is None:
            return False
        chat, previous_revision, started = self.pending_dot_wave
        waiting = self.tracker.current_file == chat and self.tracker.answer_revision == previous_revision
        elapsed = time.monotonic() - started
        waiting = waiting and elapsed < 1800
        for index, (cx, item) in enumerate(self.wave_dots):
            phase = (elapsed - index * 0.12) % 1.05
            rise = 6 * math.sin(math.pi * phase / 0.55) ** 2 if waiting and phase < 0.55 else 0
            self.dots_canvas.coords(item, cx-3, 21-rise, cx+3, 27-rise)
        if not waiting:
            self.pending_dot_wave = None
        return waiting

    def _tick_follow_and_lifecycle(self) -> None:
        alive, rect = self._pet_is_alive_and_visible()
        if not alive:
            self._handoff_to_waiter_and_exit()
            return
        delay = 500
        try:
            self._position_windows(rect)
            sliding = self.dots_slide_progress != float(self.controls_hovered)
            waving = self._animate_dots()
            delay = 16 if self.mouse_down or sliding or waving else 32
        finally:
            if not self.closing:
                self.root.after(delay, self._tick_follow_and_lifecycle)

    def _switch_chat(self):
        if self.tracker.select_chat(self.tracker.latest_file):
            self.tracker.poll()
            self.view_index = -1
            self._refresh_text()
            self.switch_btn.pack_forget()

    def _tick_poll_answers(self) -> None:
        if self.closing:
            return
        try:
            if self.tracker.poll():
                self.view_index = -1
                if self.bubble_open:
                    self._refresh_text()
            show_switch = bool(self.tracker.latest_file and self.tracker.latest_file != self.tracker.current_file)
            if show_switch != bool(self.switch_btn.winfo_manager()):
                if show_switch:
                    self.switch_btn.pack(side="right", padx=5)
                else:
                    self.switch_btn.pack_forget()
        finally:
            if not self.closing:
                self.root.after(700, self._tick_poll_answers)

    def _handoff_to_waiter_and_exit(self) -> None:
        if self.closing:
            return
        self.closing = True
        if self.reply_job and not self.reply_job.started:
            self.reply_job.terminate()
        if self.sprite_measure:
            process = self.sprite_measure[0]
            process.kill()
            process.communicate()
            self.sprite_measure = None
        self._cancel_speech_poll()
        self._cancel_native_reply()
        self.speaker.stop()
        if self.anchor_db is not None:
            self.anchor_db.close()
            self.anchor_db = None
        if self.proc_handle:
            self.kernel32.CloseHandle(self.proc_handle)
            self.proc_handle = None

        self.tracker.cloud_worker.shutdown(wait=False, cancel_futures=True)
        shutdown_images()
        if "reply_mermaid" in sys.modules:
            sys.modules["reply_mermaid"].shutdown()
        self.root.withdraw()
        self.dots_shadow.show(None)
        self.dots.withdraw()
        self._start_waiter()

    def _start_waiter(self):
        try:
            if self.lock_handle:
                os.set_handle_inheritable(self.lock_handle, True)
                startup = subprocess.STARTUPINFO()
                startup.lpAttributeList = {"handle_list": [self.lock_handle]}
                subprocess.Popen([str(WAITER_EXE), "--resume", str(self.lock_handle)],
                                 cwd=BASE_DIR, close_fds=True, startupinfo=startup,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                subprocess.Popen([str(WAITER_EXE)], cwd=BASE_DIR,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            # Keep the lock until the replacement can start, including during an update.
            self.root.after(2000, self._start_waiter)
            return
        if self.lock_handle:
            self.kernel32.CloseHandle(self.lock_handle)
            self.lock_handle = None
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(2)
    target_pid = int(sys.argv[1])
    target_hwnd = int(sys.argv[2])
    mutex_handle = int(sys.argv[3]) if len(sys.argv) >= 4 else None
    PetBubbleApp(target_pid, target_hwnd, mutex_handle).run()
