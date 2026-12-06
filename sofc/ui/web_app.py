# -*- coding: utf-8 -*-
"""pywebview (Edge WebView2) desktop host, RPC bridge, and Win11 window integration.

Exposes :class:`WebBridge` as the sole ``js_api`` object to the HTML/CSS/JS
frontend under ``sofc/ui/web/``. All internal collaborators and state on
:class:`WebBridge` use leading-underscore names so pywebview's recursive JS API
reflection exposes only clean, flat RPC methods.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from sofc import actions
from sofc.cache import AppSettings, AppStorage, StandaloneWatchEntry
from sofc.models import (
    ActionEvent,
    ActionResult,
    CancellationToken,
    CancelledError,
    Category,
    PackageItem,
    ReleaseNotes,
    ScanProgress,
    UPDATE_METHOD_META,
)
from sofc.providers import ScanEngine, ScanResult
from sofc.providers.github import extract_github_repo
from sofc.ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    apply_titlebar_theme,
    create_app_icon_png,
    detect_system_dark_mode,
    enable_dpi_awareness,
    get_work_area,
)

APP_TITLE = "UpdateScout · 软件更新检查"

WEB_DIR = Path(__file__).resolve().parent / "web"
INDEX_HTML = WEB_DIR / "index.html"

LIGHT_BG_HEX = "#F6F7F9"
DARK_BG_HEX = "#131416"

DEFAULT_WINDOW_WIDTH = 1220
DEFAULT_WINDOW_HEIGHT = 780
MIN_WINDOW_WIDTH = 960
MIN_WINDOW_HEIGHT = 620

_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_ROUND = 2

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_LR_DEFAULTSIZE = 0x00000040

_GEOMETRY_RE = re.compile(r"^(\d+)x(\d+)(?:([+-]\d+)([+-]\d+))?$")
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_VALID_THEMES = frozenset({"auto", "light", "dark"})
_PATCHABLE_SETTING_KEYS = frozenset(
    {
        "theme",
        "show_noise",
        "auto_refresh_on_start",
        "default_update_method",
        "pane_ratio",
        "window_geometry",
        "column_widths",
        "package_update_methods",
    }
)


# ---------------------------------------------------------------------------
# Pure helper utilities (DPI, geometry, repo parsing, ICO, Win32 clipboard/DWM)
# ---------------------------------------------------------------------------


class ScanGeneration:
    """Thread-safe monotonic generation counter isolating stale async callbacks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gen = 0

    @property
    def current(self) -> int:
        with self._lock:
            return self._gen

    def next(self) -> int:
        with self._lock:
            self._gen += 1
            return self._gen

    def invalidate(self) -> int:
        return self.next()

    def is_current(self, generation: int) -> bool:
        with self._lock:
            return generation == self._gen


def resolve_effective_dark(theme_mode: str, system_dark: bool | None = None) -> bool:
    """Resolve effective dark/light boolean from setting (`auto`|`light`|`dark`)."""
    norm = (theme_mode or "auto").strip().lower()
    if norm == "dark":
        return True
    if norm == "light":
        return False
    if system_dark is None:
        return bool(detect_system_dark_mode())
    return bool(system_dark)


def parse_github_repo_input(raw: str) -> str:
    """Parse user input (`owner/repo` or pasted GitHub URL) into normalized `owner/repo`."""
    text = (raw or "").strip()
    if not text:
        return ""
    extracted = extract_github_repo(text)
    if extracted:
        return extracted
    cleaned = text.strip("/")
    if cleaned.lower().endswith(".git") and len(cleaned) > 4:
        cleaned = cleaned[:-4]
    if _OWNER_REPO_RE.fullmatch(cleaned) and ".." not in cleaned:
        if cleaned.lower() == "microsoft/winget-pkgs":
            return ""
        return cleaned
    return ""


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _parse_version_cmd(version_cmd: Any, exe_path: str = "") -> list[str]:
    """Parse optional CLI version command input into an argv list."""
    if isinstance(version_cmd, (list, tuple)):
        tokens = [str(part).strip() for part in version_cmd if str(part).strip()]
    elif isinstance(version_cmd, str) and version_cmd.strip():
        try:
            raw_tokens = shlex.split(version_cmd.strip(), posix=False)
        except ValueError:
            raw_tokens = version_cmd.strip().split()
        tokens = [tok.strip().strip('"').strip("'") for tok in raw_tokens if tok.strip()]
    else:
        return []

    if tokens and tokens[0].startswith("-") and exe_path:
        return [exe_path, *tokens]
    return tokens


def _get_system_dpi_scale() -> float:
    """Return primary display DPI scale factor (e.g. 1.5 at 150%), defaulting to 1.0."""
    if sys.platform != "win32":
        return 1.0
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if dpi >= 96:
            return max(1.0, min(3.0, dpi / 96.0))
    except Exception:
        pass
    return 1.0


def parse_geometry_string(geom: str) -> tuple[int, int, int | None, int | None] | None:
    """Parse `WxH` or `WxH+X+Y` geometry string."""
    match = _GEOMETRY_RE.match((geom or "").strip())
    if not match:
        return None
    w = int(match.group(1))
    h = int(match.group(2))
    x = int(match.group(3)) if match.group(3) is not None else None
    y = int(match.group(4)) if match.group(4) is not None else None
    if w <= 0 or h <= 0:
        return None
    return w, h, x, y


def compute_initial_window_rect(
    saved_geometry: str = "",
    *,
    work_area_px: tuple[int, int, int, int] | None = None,
    dpi_scale: float | None = None,
) -> tuple[int, int, int, int]:
    """Compute safe logical `(width, height, x, y)` inside the primary work area.

    pywebview 6.x WinForms expects logical 96-DPI pixel coordinates and applies
    per-window DPI scaling internally.
    """
    scale = dpi_scale if dpi_scale is not None else _get_system_dpi_scale()
    scale = max(1.0, float(scale))
    raw_l, raw_t, raw_r, raw_b = work_area_px if work_area_px is not None else get_work_area()

    left = int(round(raw_l / scale))
    top = int(round(raw_t / scale))
    right = int(round(raw_r / scale))
    bottom = int(round(raw_b / scale))

    area_w = max(MIN_WINDOW_WIDTH, right - left)
    area_h = max(MIN_WINDOW_HEIGHT, bottom - top)
    max_w = max(MIN_WINDOW_WIDTH, area_w - 24) if area_w > MIN_WINDOW_WIDTH + 24 else area_w
    max_h = max(MIN_WINDOW_HEIGHT, area_h - 24) if area_h > MIN_WINDOW_HEIGHT + 24 else area_h

    parsed = parse_geometry_string(saved_geometry)
    # Upgrade untouched bare legacy default ("1120x740" with no saved position) to spacious master-detail size
    if parsed is None or (parsed[2] is None and parsed[3] is None and saved_geometry.strip() == "1120x740"):
        w = min(DEFAULT_WINDOW_WIDTH, max_w)
        h = min(DEFAULT_WINDOW_HEIGHT, max_h)
        x = left + max(0, (area_w - w) // 2)
        y = top + max(0, (area_h - h) // 2)
        return w, h, x, y

    req_w, req_h, req_x, req_y = parsed
    w = max(min(MIN_WINDOW_WIDTH, max_w), min(req_w, max_w))
    h = max(min(MIN_WINDOW_HEIGHT, max_h), min(req_h, max_h))

    if req_x is None or req_y is None or req_x <= -10000 or req_y <= -10000:
        x = left + max(0, (area_w - w) // 2)
        y = top + max(0, (area_h - h) // 2)
    else:
        x = max(left, min(req_x, right - w))
        y = max(top, min(req_y, bottom - h))
    return w, h, x, y


def format_safe_window_geometry(
    width: int,
    height: int,
    x: int | None,
    y: int | None,
) -> str | None:
    """Validate and format logical window rect into `WxH+X+Y`, rejecting minimized coords."""
    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        return None
    if w < 480 or h < 320 or w > 10000 or h > 10000:
        return None
    if x is None or y is None:
        return f"{w}x{h}"
    try:
        ix = int(x)
        iy = int(y)
    except (TypeError, ValueError):
        return f"{w}x{h}"
    # Win32 minimized windows report (-32000, -32000); never persist off-screen sentinel coords.
    if ix <= -10000 or iy <= -10000 or ix >= 30000 or iy >= 30000:
        return None
    sx = f"+{ix}" if ix >= 0 else str(ix)
    sy = f"+{iy}" if iy >= 0 else str(iy)
    return f"{w}x{h}{sx}{sy}"


def build_app_icon_ico(
    palette: Mapping[str, str] | None = None,
    sizes: tuple[int, ...] = (16, 24, 32, 48, 64),
) -> bytes:
    """Pack multi-resolution PNG frames from `create_app_icon_png` into a Win32 `.ico` file."""
    pal = dict(palette) if palette is not None else dict(LIGHT_PALETTE)
    frames: list[tuple[int, bytes]] = []
    for sz in sizes:
        png = create_app_icon_png(pal, size=sz)
        frames.append((sz, png))

    header = struct.pack("<HHH", 0, 1, len(frames))
    entries = bytearray()
    body = bytearray()
    offset = 6 + 16 * len(frames)
    for sz, png_bytes in frames:
        dim_byte = 0 if sz >= 256 else int(sz)
        entries += struct.pack(
            "<BBBBHHII",
            dim_byte,
            dim_byte,
            0,
            0,
            1,
            32,
            len(png_bytes),
            offset,
        )
        offset += len(png_bytes)
        body += png_bytes
    return header + bytes(entries) + bytes(body)


def ensure_app_icon_file(
    data_dir: Path,
    palette: Mapping[str, str] | None = None,
) -> Path | None:
    """Persist the generated multi-size `.ico` file into `data_dir` (or temp dir)."""
    ico_bytes = build_app_icon_ico(palette)
    candidates = [
        Path(data_dir) / "sofc_app.ico",
        Path(tempfile.gettempdir()) / "sofc_app.ico",
    ]
    for target in candidates:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.stat().st_size != len(ico_bytes):
                tmp = target.with_suffix(".ico.tmp")
                tmp.write_bytes(ico_bytes)
                os.replace(tmp, target)
            return target
        except OSError:
            continue
    return None


def get_window_hwnd(window: Any, title: str = APP_TITLE) -> int:
    """Extract the native Win32 HWND from a pywebview window, falling back to FindWindowW."""
    native = getattr(window, "native", None)
    if native is not None:
        handle = getattr(native, "Handle", None)
        if handle is not None:
            for attr in ("ToInt64", "ToInt32"):
                fn = getattr(handle, attr, None)
                if callable(fn):
                    try:
                        val = int(fn())
                        if val:
                            return val
                    except Exception:
                        pass
            try:
                val = int(handle)
                if val:
                    return val
            except Exception:
                pass

    if sys.platform == "win32" and title:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            user32.FindWindowW.restype = wintypes.HWND
            hwnd = user32.FindWindowW(None, title)
            return int(hwnd or 0)
        except Exception:
            pass
    return 0


def apply_hwnd_titlebar_theme(
    hwnd: int,
    dark: bool,
    *,
    rounded_corners: bool = True,
) -> bool:
    """Apply Win11/Win10 immersive dark/light titlebar and rounded corners directly to an HWND."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        target_hwnd = wintypes.HWND(int(hwnd))
        dark_val = ctypes.c_int(1 if dark else 0)
        hr = dwmapi.DwmSetWindowAttribute(
            target_hwnd,
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
        if hr != 0:
            hr = dwmapi.DwmSetWindowAttribute(
                target_hwnd,
                _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD,
                ctypes.byref(dark_val),
                ctypes.sizeof(dark_val),
            )

        if rounded_corners:
            try:
                pref = ctypes.c_int(_DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(
                    target_hwnd,
                    _DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(pref),
                    ctypes.sizeof(pref),
                )
            except Exception:
                pass

        return hr == 0
    except Exception:
        return False


def apply_window_icon(window: Any, hwnd: int, ico_path: Path | None) -> bool:
    """Apply custom `.ico` icon to the WinForms window and/or Win32 HWND."""
    if ico_path is None or not ico_path.is_file():
        return False

    applied = False
    native = getattr(window, "native", None)
    if native is not None:
        try:
            from System.Drawing import Icon as NetIcon  # type: ignore[import-not-found]

            icon_obj = NetIcon(str(ico_path))

            def _set_net_icon() -> None:
                native.Icon = icon_obj

            if getattr(native, "InvokeRequired", False):
                from System import Action  # type: ignore[import-not-found]

                native.Invoke(Action(_set_net_icon))
            else:
                _set_net_icon()
            setattr(window, "_sofc_net_icon", icon_obj)
            applied = True
        except Exception:
            pass

    if not applied and sys.platform == "win32" and hwnd:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            big_icon = user32.LoadImageW(
                None,
                str(ico_path),
                _IMAGE_ICON,
                48,
                48,
                _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
            )
            small_icon = user32.LoadImageW(
                None,
                str(ico_path),
                _IMAGE_ICON,
                16,
                16,
                _LR_LOADFROMFILE,
            )
            if big_icon:
                user32.SendMessageW(wintypes.HWND(int(hwnd)), _WM_SETICON, _ICON_BIG, int(big_icon))
                applied = True
            if small_icon:
                user32.SendMessageW(wintypes.HWND(int(hwnd)), _WM_SETICON, _ICON_SMALL, int(small_icon))
                applied = True
            if applied:
                setattr(window, "_sofc_hicons", (big_icon, small_icon))
        except Exception:
            pass

    return applied


def copy_text_win32(text: str) -> tuple[bool, str]:
    """Write Unicode text to the Windows clipboard via pure Win32 ctypes (zero tkinter).

    Thread-safe and free of Tk STA conflicts. Uses explicit 64-bit safe ctypes
    argument and return types to prevent handle truncation.
    """
    if sys.platform != "win32":
        return False, "当前平台不支持 Win32 剪贴板写入"

    payload = "" if text is None else str(text)
    encoded = (payload + "\x00").encode("utf-16-le")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)

    if not opened:
        err = ctypes.get_last_error()
        return False, f"剪贴板正被其他程序占用（错误码 {err}）"

    hmem = None
    try:
        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            return False, f"清空剪贴板失败（错误码 {err}）"

        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False, "分配剪贴板内存失败"

        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            hmem = None
            return False, "锁定剪贴板内存失败"
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)

        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(hmem)
            hmem = None
            return False, f"写入剪贴板失败（错误码 {err}）"

        # Ownership of hmem transfers to the OS once SetClipboardData succeeds.
        hmem = None
        return True, ""
    except Exception as exc:
        if hmem:
            try:
                kernel32.GlobalFree(hmem)
            except Exception:
                pass
        return False, f"剪贴板操作异常：{exc}"
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _event_stage_to_level(stage: str) -> str:
    st = (stage or "").strip().lower()
    if st == "success":
        return "success"
    if st == "failed":
        return "error"
    if st == "cancelled":
        return "warn"
    if st == "log":
        return "dim"
    return "info"


def _install_stage_to_status(stage: str) -> str:
    st = (stage or "").strip().lower()
    if st == "start":
        return "installing"
    return st


# ---------------------------------------------------------------------------
# WebBridge — pywebview js_api object (ONLY public methods are RPC endpoints)
# ---------------------------------------------------------------------------


class WebBridge:
    """RPC bridge mounted as `window.pywebview.api` inside WebView2.

    Every internal field and helper starts with `_` so pywebview's recursive
    object reflection never crawls internal dependencies (`_storage`, `_engine`,
    `_window`, `_lock`, etc.).
    """

    def __init__(
        self,
        storage: AppStorage,
        engine: ScanEngine | None = None,
        *,
        base_dir: Path | None = None,
        window: Any | None = None,
        downloads_dir: Path | None = None,
        on_theme_applied: Callable[[bool], None] | None = None,
    ) -> None:
        self._storage: AppStorage = storage
        self._base_dir: Path = Path(base_dir) if base_dir is not None else storage.base_dir
        self._engine: ScanEngine = (
            engine if engine is not None else ScanEngine(storage, base_dir=self._base_dir)
        )
        self._window: Any | None = window
        self._downloads_dir: Path | None = Path(downloads_dir) if downloads_dir is not None else None
        self._on_theme_applied = on_theme_applied

        self._lock = threading.RLock()
        self._items: list[PackageItem] = []
        self._items_by_key: dict[str, PackageItem] = {}
        self._scanned_at: float | None = None

        self._op_kind: str = "idle"  # "idle" | "scan" | "action" | "download"
        self._op_token: CancellationToken | None = None
        self._install_token: CancellationToken | None = None
        self._installing: bool = False
        self._scan_gen = ScanGeneration()
        self._closed: bool = False
        self._hwnd: int = 0

    # ------------------------------------------------------------ Internal hooks

    def _attach_window(self, window: Any) -> None:
        with self._lock:
            self._window = window

    def _set_hwnd(self, hwnd: int) -> None:
        with self._lock:
            self._hwnd = int(hwnd or 0)

    def _mark_closed(self) -> None:
        with self._lock:
            self._closed = True

    def _emit(self, payload: Mapping[str, Any]) -> bool:
        """Thread-safely push an event dictionary into `window.__sofcEmit(...)`."""
        with self._lock:
            if self._closed or self._window is None:
                return False
            window = self._window

        try:
            js_arg = json.dumps(payload, ensure_ascii=False)
            # Escape JS line terminators (U+2028 / U+2029) for strict script safety.
            js_arg = js_arg.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
            window.evaluate_js(f"window.__sofcEmit && window.__sofcEmit({js_arg})")
            return True
        except Exception:
            return False

    def _resolve_methods(self, items: list[PackageItem]) -> list[PackageItem]:
        fn = getattr(self._engine, "resolve_update_methods", None)
        if callable(fn):
            result = fn(items)
            if isinstance(result, list):
                return result
        return items

    def _set_items(
        self,
        items: Sequence[PackageItem],
        *,
        scanned_at: float | None = None,
        update_scanned_at: bool = False,
    ) -> list[PackageItem]:
        item_list = list(items)
        with self._lock:
            self._items = item_list
            self._items_by_key = {it.key: it for it in item_list}
            if update_scanned_at:
                self._scanned_at = scanned_at
        return item_list

    def _snapshot_items(self) -> list[PackageItem]:
        with self._lock:
            return list(self._items)

    def _ui_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [it.to_ui_dict() for it in self._items]

    def _get_item(self, key: str) -> PackageItem | None:
        k = (key or "").strip()
        if not k:
            return None
        with self._lock:
            return self._items_by_key.get(k)

    def _refresh_items_in_memory(self) -> list[PackageItem]:
        with self._lock:
            items = list(self._items)
        self._engine.apply_ignore_rules(items)
        items = self._resolve_methods(items)
        self._set_items(items)
        return items

    def _clear_busy_if_token(self, token: CancellationToken) -> None:
        with self._lock:
            if self._op_token is token:
                self._op_token = None
                self._op_kind = "idle"

    def _apply_window_theme(self, effective_dark: bool) -> None:
        hwnd = 0
        window = None
        with self._lock:
            hwnd = self._hwnd
            window = self._window

        if not hwnd and window is not None:
            hwnd = get_window_hwnd(window)
            if hwnd:
                self._set_hwnd(hwnd)

        if hwnd:
            apply_hwnd_titlebar_theme(hwnd, effective_dark)
        elif window is not None and hasattr(window, "winfo_id"):
            # Tk fallback compatibility
            apply_titlebar_theme(window, effective_dark)

        if self._on_theme_applied is not None:
            try:
                self._on_theme_applied(effective_dark)
            except Exception:
                pass

    # ------------------------------------------------------------ Public RPC API

    def get_initial_state(self) -> dict[str, Any]:
        """Load cached snapshot, settings, watch warnings, theme, and method metadata."""
        items, scanned_at = self._storage.load_scan_snapshot()
        self._engine.apply_ignore_rules(items)
        items = self._resolve_methods(items)
        self._set_items(items, scanned_at=scanned_at, update_scanned_at=True)

        settings = self._storage.load_settings()
        watch = self._storage.load_watch_config(self._base_dir)

        warnings: list[str] = []
        if self._storage.degraded and self._storage.degraded_reason:
            warnings.append(self._storage.degraded_reason)
        warnings.extend(watch.warnings)

        system_dark = bool(detect_system_dark_mode())
        effective_dark = resolve_effective_dark(settings.theme, system_dark)

        return {
            "items": [it.to_ui_dict() for it in items],
            "scanned_at": scanned_at,
            "settings": settings.to_dict(),
            "warnings": warnings,
            "watch_error": watch.error or "",
            "system_dark": system_dark,
            "effective_dark": effective_dark,
            "method_meta": UPDATE_METHOD_META,
        }

    def start_scan(self) -> dict[str, Any]:
        """Start an asynchronous multi-provider scan with generation & re-entrancy guards."""
        with self._lock:
            if self._op_kind != "idle":
                return {"started": False, "error": f"当前正在执行其他任务 ({self._op_kind})"}
            self._op_kind = "scan"
            gen = self._scan_gen.next()
            token = CancellationToken()
            self._op_token = token

        def _worker() -> None:
            def _on_progress(prog: ScanProgress) -> None:
                if token.is_cancelled or not self._scan_gen.is_current(gen):
                    return
                self._emit(
                    {
                        "type": "scan_progress",
                        "stage": prog.stage,
                        "message": prog.message,
                        "completed": int(prog.completed),
                        "total": int(prog.total),
                        "fraction": prog.fraction,
                    }
                )

            def _on_partial(partial_items: list[PackageItem]) -> None:
                if token.is_cancelled or not self._scan_gen.is_current(gen):
                    return
                resolved = self._resolve_methods(list(partial_items))
                self._set_items(resolved)
                self._emit(
                    {
                        "type": "scan_partial",
                        "items": [it.to_ui_dict() for it in resolved],
                    }
                )

            try:
                result: ScanResult = self._engine.scan(
                    token=token,
                    on_progress=_on_progress,
                    on_partial_items=_on_partial,
                )
            except CancelledError:
                self._clear_busy_if_token(token)
                if self._scan_gen.is_current(gen):
                    self._emit(
                        {
                            "type": "scan_done",
                            "items": self._ui_items(),
                            "scanned_at": self._scanned_at,
                            "warnings": [],
                            "watch_error": "",
                            "cancelled": True,
                        }
                    )
                return
            except Exception as exc:
                self._clear_busy_if_token(token)
                if self._scan_gen.is_current(gen):
                    self._emit(
                        {
                            "type": "scan_done",
                            "items": self._ui_items(),
                            "scanned_at": self._scanned_at,
                            "warnings": [f"扫描异常：{exc}"],
                            "watch_error": "",
                            "cancelled": False,
                        }
                    )
                return

            self._clear_busy_if_token(token)
            if not self._scan_gen.is_current(gen):
                return

            resolved_items = self._resolve_methods(list(result.items))
            self._set_items(
                resolved_items,
                scanned_at=result.scanned_at,
                update_scanned_at=True,
            )
            self._emit(
                {
                    "type": "scan_done",
                    "items": [it.to_ui_dict() for it in resolved_items],
                    "scanned_at": result.scanned_at,
                    "warnings": list(result.warnings),
                    "watch_error": result.watch_error or "",
                    "cancelled": False,
                }
            )

        threading.Thread(target=_worker, name="sofc-web-scan", daemon=True).start()
        return {"started": True}

    def cancel_task(self) -> dict[str, Any]:
        """Cancel the currently running scan, update/download, or sequential install task."""
        with self._lock:
            op_token = self._op_token
            install_token = self._install_token
            active = (
                self._op_kind != "idle"
                or op_token is not None
                or install_token is not None
                or self._installing
            )

        if op_token is not None:
            try:
                op_token.cancel()
            except Exception:
                pass
        if install_token is not None:
            try:
                install_token.cancel()
            except Exception:
                pass
        return {"cancelled": bool(active)}

    def fetch_notes(self, key: str) -> dict[str, Any]:
        """Fetch release notes for the package identified by `key`."""
        item = self._get_item(key)
        if item is None:
            return {
                "ok": False,
                "text": "",
                "release_url": "",
                "homepage": "",
                "source": "",
                "version": "",
                "github_repo": "",
                "error": "未找到对应的软件条目",
            }
        try:
            rn: ReleaseNotes = self._engine.fetch_notes(item)
            if item.is_mismatch_blocked:
                return {
                    "ok": True,
                    "text": rn.text or "",
                    "release_url": "",
                    "homepage": "",
                    "source": rn.source or "hint",
                    "version": rn.version or item.available or item.installed or "",
                    "github_repo": "",
                }
            return {
                "ok": True,
                "text": rn.text or "",
                "release_url": rn.release_url or item.release_url or "",
                "homepage": rn.homepage or str(item.metadata.get("homepage") or ""),
                "source": rn.source or "",
                "version": rn.version or item.available or item.installed or "",
                "github_repo": item.github_repo or "",
            }
        except Exception as exc:
            return {
                "ok": False,
                "text": "",
                "release_url": item.release_url or "",
                "homepage": str(item.metadata.get("homepage") or ""),
                "source": "",
                "version": item.available or item.installed or "",
                "github_repo": item.github_repo or "",
                "error": str(exc),
            }

    def resolve_github_asset(self, key: str) -> dict[str, Any]:
        """Resolve the best matching Windows GitHub Release asset for inspector preview."""
        item = self._get_item(key)
        if item is None:
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": "未找到对应的软件条目",
            }
        if item.is_mismatch_blocked:
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": "检测到发布者冲突，已禁止解析 GitHub 安装包",
            }
        if not item.github_repo:
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": "该软件未关联 GitHub 仓库",
            }
        resolver = getattr(self._engine, "resolve_github_asset", None)
        if not callable(resolver):
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": "当前后端引擎不支持 GitHub 资产解析",
            }
        try:
            asset, err = resolver(item)
        except Exception as exc:
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": str(exc),
            }

        if asset is None:
            return {
                "ok": False,
                "asset_name": "",
                "asset_size": 0,
                "download_url": "",
                "sha256_available": False,
                "error": err or "未找到适配本机架构的 Windows 安装包资产",
            }

        item.github_asset_name = asset.name
        return {
            "ok": True,
            "asset_name": asset.name,
            "asset_size": int(asset.size or 0),
            "download_url": asset.download_url,
            "sha256_available": bool(asset.sha256),
            "error": "",
        }

    def set_global_update_method(self, method: str) -> dict[str, Any]:
        """Persist the global default update method and immediately re-resolve all items."""
        settings = self._storage.set_default_update_method(method or "auto")
        items = self._resolve_methods(self._snapshot_items())
        self._set_items(items)
        return {
            "ok": True,
            "settings": settings.to_dict(),
            "items": [it.to_ui_dict() for it in items],
        }

    def set_package_update_method(self, key: str, method: str) -> dict[str, Any]:
        """Persist (or clear with `""`/`"auto"`) a single package's update method override."""
        item = self._get_item(key)
        if item is None:
            return {
                "ok": False,
                "item": None,
                "settings": self._storage.load_settings().to_dict(),
                "error": "未找到对应的软件条目",
            }

        norm = (method or "").strip().lower()
        if (
            norm not in ("", "auto")
            and item.supported_methods
            and norm not in item.supported_methods
        ):
            return {
                "ok": False,
                "item": item.to_ui_dict(),
                "settings": self._storage.load_settings().to_dict(),
                "error": f"该软件不支持更新方式：{norm}",
            }

        target_id = item.id or item.key
        settings = self._storage.set_package_update_method(target_id, norm)
        # If clearing an override that was previously stored under item.key, clear it too.
        if norm in ("", "auto") and item.key and item.key != target_id:
            settings = self._storage.set_package_update_method(item.key, "")

        self._resolve_methods(self._snapshot_items())
        return {
            "ok": True,
            "item": item.to_ui_dict(),
            "settings": settings.to_dict(),
        }

    def execute_updates(
        self,
        keys: list[str],
        method_override: str = "",
    ) -> dict[str, Any]:
        """Execute selected package updates or downloads asynchronously."""
        raw_keys = [keys] if isinstance(keys, str) else list(keys or [])
        selected: list[PackageItem] = []
        seen: set[str] = set()
        for raw_k in raw_keys:
            k = str(raw_k or "").strip()
            if not k or k in seen:
                continue
            seen.add(k)
            it = self._get_item(k)
            if it is not None:
                selected.append(it)

        if not selected:
            return {"started": False, "error": "请先选择至少一个有效软件"}

        override = (method_override or "").strip().lower()
        mode = "download" if override == "download" else "execute"

        with self._lock:
            if self._op_kind != "idle":
                return {
                    "started": False,
                    "error": "已有后台任务正在运行，请等待完成或先取消",
                }
            self._op_kind = "download" if override == "download" else "action"
            self._scan_gen.invalidate()
            token = CancellationToken()
            self._op_token = token

        def _worker() -> None:
            def _on_evt(ev: ActionEvent) -> None:
                has_bytes = ev.progress_total > 0
                if has_bytes:
                    progress = ev.progress_done
                    total = ev.progress_total
                elif ev.count > 0:
                    if ev.stage in ("success", "failed", "cancelled", "done"):
                        progress = ev.index
                    else:
                        progress = max(0, ev.index - 1)
                    total = ev.count
                else:
                    progress = 0
                    total = 0
                self._emit(
                    {
                        "type": "action_event",
                        "kind": ev.action or mode,
                        "item_key": ev.item_key,
                        "item_name": ev.item_name,
                        "message": ev.message,
                        "level": _event_stage_to_level(ev.stage),
                        "progress": int(progress),
                        "total": int(total),
                        "index": int(ev.index),
                        "count": int(ev.count),
                        "status": ev.stage,
                        "done": ev.stage == "done",
                        "error": ev.message if ev.stage == "failed" else "",
                        "output_path": ev.output_path,
                    }
                )

            try:
                exec_kwargs: dict[str, Any] = {
                    "method_override": override,
                    "storage": self._storage,
                    "token": token,
                    "on_event": _on_evt,
                }
                if self._downloads_dir is not None:
                    exec_kwargs["dest_dir"] = self._downloads_dir
                results: list[ActionResult] = actions.execute_items(
                    selected,
                    **exec_kwargs,
                )
            except Exception as exc:
                self._clear_busy_if_token(token)
                self._emit(
                    {
                        "type": "action_event",
                        "kind": mode,
                        "item_key": "",
                        "item_name": "",
                        "message": f"执行异常：{exc}",
                        "level": "error",
                        "progress": 0,
                        "total": len(selected),
                        "status": "failed",
                        "done": True,
                        "error": str(exc),
                    }
                )
                self._emit(
                    {
                        "type": "action_done",
                        "mode": mode,
                        "results": [],
                        "cancelled": bool(token.is_cancelled),
                    }
                )
                return

            self._clear_busy_if_token(token)
            result_dicts = [r.to_dict() for r in results]
            inferred_mode = mode
            if inferred_mode != "download" and results and all(
                (r.method == "download") or (r.ok and bool(r.output_path) and r.method != "github_asset")
                for r in results
            ):
                inferred_mode = "download"

            self._emit(
                {
                    "type": "action_done",
                    "mode": inferred_mode,
                    "results": result_dicts,
                    "cancelled": bool(token.is_cancelled or any(r.cancelled for r in results)),
                }
            )

        threading.Thread(target=_worker, name="sofc-web-action", daemon=True).start()
        return {"started": True, "error": ""}

    def install_downloaded(
        self,
        paths: list[str],
        sequential: bool = True,
    ) -> dict[str, Any]:
        """Install downloaded installer files sequentially (default) or individually."""
        raw_paths = [paths] if isinstance(paths, str) else list(paths or [])
        path_objs = [Path(str(p).strip()) for p in raw_paths if str(p or "").strip()]
        if not path_objs:
            return {"started": False, "error": "没有可安装的安装包路径"}

        use_sequential = True if sequential is None else bool(sequential)

        with self._lock:
            if self._installing:
                return {"started": False, "error": "已有安装任务正在进行中"}
            self._installing = True
            token = CancellationToken()
            self._install_token = token

        def _worker() -> None:
            try:
                if use_sequential:
                    def _on_evt(ev: ActionEvent) -> None:
                        self._emit(
                            {
                                "type": "install_progress",
                                "path": ev.output_path or ev.item_key,
                                "status": _install_stage_to_status(ev.stage),
                                "message": ev.message,
                                "done": ev.stage == "done",
                                "ok": ev.ok,
                                "index": int(ev.index),
                                "count": int(ev.count),
                            }
                        )

                    actions.install_files_sequential(
                        path_objs,
                        on_event=_on_evt,
                        token=token,
                    )
                else:
                    total = len(path_objs)
                    ok_cnt = 0
                    for idx, p in enumerate(path_objs, 1):
                        if token.is_cancelled:
                            self._emit(
                                {
                                    "type": "install_progress",
                                    "path": str(p),
                                    "status": "cancelled",
                                    "message": "安装已取消",
                                    "done": False,
                                    "ok": False,
                                    "index": idx,
                                    "count": total,
                                }
                            )
                            continue
                        self._emit(
                            {
                                "type": "install_progress",
                                "path": str(p),
                                "status": "installing",
                                "message": f"正在启动安装：{p.name}",
                                "done": False,
                                "ok": None,
                                "index": idx,
                                "count": total,
                            }
                        )
                        ok, msg = actions.install_file(p, wait=False, token=token)
                        if ok:
                            ok_cnt += 1
                        self._emit(
                            {
                                "type": "install_progress",
                                "path": str(p),
                                "status": "success" if ok else "failed",
                                "message": msg,
                                "done": False,
                                "ok": ok,
                                "index": idx,
                                "count": total,
                            }
                        )
                    self._emit(
                        {
                            "type": "install_progress",
                            "path": "",
                            "status": "done",
                            "message": f"安装操作结束：成功 {ok_cnt}/{total}",
                            "done": True,
                            "ok": ok_cnt == total,
                            "index": total,
                            "count": total,
                        }
                    )
            except Exception as exc:
                self._emit(
                    {
                        "type": "install_progress",
                        "path": "",
                        "status": "failed",
                        "message": f"安装过程异常：{exc}",
                        "done": True,
                        "ok": False,
                    }
                )
            finally:
                with self._lock:
                    self._installing = False
                    if self._install_token is token:
                        self._install_token = None

        threading.Thread(target=_worker, name="sofc-web-install", daemon=True).start()
        return {"started": True}

    def cleanup_downloaded(self, paths: list[str]) -> dict[str, Any]:
        """Delete finished installer files from disk with clear count & freed-size feedback."""
        raw_paths = [paths] if isinstance(paths, str) else list(paths or [])
        unique_paths: list[Path] = []
        seen: set[str] = set()
        for raw_p in raw_paths:
            s = str(raw_p or "").strip()
            if not s:
                continue
            norm_k = s.lower()
            if norm_k not in seen:
                seen.add(norm_k)
                unique_paths.append(Path(s))

        if not unique_paths:
            return {
                "removed": 0,
                "failed": 0,
                "freed_bytes": 0,
                "message": "无可清理的安装包（0 个文件留在磁盘）。",
            }

        removed = 0
        failed = 0
        freed_bytes = 0
        for p in unique_paths:
            if not p.exists() or not p.is_file():
                continue
            try:
                size = p.stat().st_size
                p.unlink()
                removed += 1
                freed_bytes += size
            except OSError:
                failed += 1

        if removed == 0 and failed == 0:
            msg = "无可清理的安装包（0 个文件留在磁盘）。"
        elif failed == 0:
            msg = f"清理完成：已删除 {removed} 个安装包，释放 {_format_bytes(freed_bytes)}。"
        else:
            msg = (
                f"已删除 {removed} 个安装包（释放 {_format_bytes(freed_bytes)}），"
                f"{failed} 个文件正被占用未能删除。"
            )
        return {
            "removed": removed,
            "failed": failed,
            "freed_bytes": freed_bytes,
            "message": msg,
        }

    def open_downloads_dir(self) -> dict[str, Any]:
        """Open the downloads folder in Windows Explorer."""
        dest = self._downloads_dir or actions.get_downloads_dir()
        dest.mkdir(parents=True, exist_ok=True)
        ok = actions.reveal_in_explorer(dest)
        return {"ok": bool(ok), "path": str(dest)}

    def open_url(self, url: str) -> dict[str, Any]:
        """Safely open an http/https URL in the system default browser."""
        ok = actions.open_release_page(str(url or ""))
        return {"ok": bool(ok)}

    def open_store_updates(self) -> dict[str, Any]:
        """Open Microsoft Store Downloads & Updates."""
        ok = actions.open_ms_store_updates()
        return {"ok": bool(ok)}

    def reveal_file(self, path: str) -> dict[str, Any]:
        """Highlight a file (or open a folder) in Windows Explorer."""
        target = str(path or "").strip()
        if not target:
            return {"ok": False}
        ok = actions.reveal_in_explorer(Path(target))
        return {"ok": bool(ok)}

    def copy_text(self, text: str) -> dict[str, Any]:
        """Copy text to the Windows clipboard using pure Win32 ctypes."""
        ok, err = copy_text_win32(str(text or ""))
        return {"ok": bool(ok), "error": err}

    def ignore_version(self, key: str) -> dict[str, Any]:
        """Skip the currently available version of `key` and refresh items."""
        item = self._get_item(key)
        if item is None:
            return {"ok": False, "items": self._ui_items(), "error": "未找到对应的软件条目"}
        if item.is_mismatch_blocked:
            return {
                "ok": False,
                "items": self._ui_items(),
                "error": "发布者冲突项请使用「永久忽略」，不支持仅跳过单个版本号",
            }
        version = (item.available or item.installed or "").strip()
        if not version:
            return {"ok": False, "items": self._ui_items(), "error": "当前软件没有可跳过的版本号"}
        self._storage.ignore_version(item.id or item.key, version)
        items = self._refresh_items_in_memory()
        return {"ok": True, "items": [it.to_ui_dict() for it in items]}

    def ignore_forever(self, key: str) -> dict[str, Any]:
        """Permanently ignore updates for `key` and refresh items."""
        item = self._get_item(key)
        if item is None:
            return {"ok": False, "items": self._ui_items(), "error": "未找到对应的软件条目"}
        reason = "已永久忽略（发布者冲突）" if item.is_mismatch_blocked else ""
        self._storage.ignore_forever(item.id or item.key, reason=reason)
        items = self._refresh_items_in_memory()
        return {"ok": True, "items": [it.to_ui_dict() for it in items]}

    def unignore(self, key: str) -> dict[str, Any]:
        """Remove any ignore rule for `key` (and merged IDs) and refresh items."""
        item = self._get_item(key)
        if item is None:
            return {"ok": False, "items": self._ui_items(), "error": "未找到对应的软件条目"}
        candidate_ids = [item.id, item.key]
        merged_ids = item.metadata.get("merged_ids")
        if isinstance(merged_ids, list):
            candidate_ids.extend(str(x) for x in merged_ids if x)
        for cid in candidate_ids:
            if cid:
                self._storage.unignore(cid)
        items = self._refresh_items_in_memory()
        return {"ok": True, "items": [it.to_ui_dict() for it in items]}

    def bind_github_repo(self, key: str, repo_input: str) -> dict[str, Any]:
        """Parse and persist a GitHub `owner/repo` mapping for `key` (empty clears it)."""
        item = self._get_item(key)
        if item is None:
            return {
                "ok": False,
                "repo": "",
                "item": None,
                "error": "未找到对应的软件条目",
            }

        if item.is_mismatch_blocked:
            return {
                "ok": False,
                "repo": "",
                "item": item.to_ui_dict(),
                "error": "检测到发布者冲突，已禁止关联 GitHub 仓库",
            }

        raw = (repo_input or "").strip()
        watch_key = f"{item.provider or 'winget'}:{item.id}"

        if not raw:
            try:
                self._storage.save_watch_mapping(self._base_dir, watch_key, "")
                self._storage.set_discovered_repo(item.key, "")
            except Exception as exc:
                return {
                    "ok": False,
                    "repo": "",
                    "item": item.to_ui_dict(),
                    "error": f"清除绑定失败：{exc}",
                }
            item.github_repo = ""
            self._resolve_methods(self._snapshot_items())
            return {"ok": True, "repo": "", "item": item.to_ui_dict(), "error": ""}

        parsed = parse_github_repo_input(raw)
        if not parsed:
            return {
                "ok": False,
                "repo": "",
                "item": item.to_ui_dict(),
                "error": "格式无效，请输入 owner/repo 或有效 GitHub 仓库地址",
            }

        try:
            self._storage.save_watch_mapping(self._base_dir, watch_key, parsed)
            self._storage.set_discovered_repo(item.key, parsed)
        except Exception as exc:
            return {
                "ok": False,
                "repo": "",
                "item": item.to_ui_dict(),
                "error": f"保存绑定失败：{exc}",
            }

        item.github_repo = parsed
        if not item.release_url:
            item.release_url = f"https://github.com/{parsed}/releases"
        self._resolve_methods(self._snapshot_items())
        return {
            "ok": True,
            "repo": parsed,
            "item": item.to_ui_dict(),
            "error": "",
        }

    def pick_executable_file(self) -> dict[str, Any]:
        """Open a native file picker for `.exe` and inspect its PE version metadata."""
        with self._lock:
            window = self._window

        if window is None:
            return {
                "ok": False,
                "path": "",
                "version": "",
                "company": "",
                "error": "窗口尚未就绪",
            }

        dialog_type: Any = 10
        try:
            import webview  # type: ignore[import-not-found]

            dialog_type = getattr(getattr(webview, "FileDialog", None), "OPEN", 10)
        except Exception:
            pass

        file_types = ("Executable (*.exe)", "All files (*.*)")
        selection: Any = None
        try:
            native = getattr(window, "native", None)
            if native is not None and getattr(native, "InvokeRequired", False):
                # WinForms OpenFileDialog requires an STA thread; marshal onto the Form UI thread.
                from System import Action  # type: ignore[import-not-found]

                holder: list[Any] = [None]
                err_holder: list[BaseException | None] = [None]

                def _invoke_open() -> None:
                    try:
                        holder[0] = window.create_file_dialog(
                            dialog_type,
                            file_types=file_types,
                        )
                    except BaseException as exc:  # pragma: no cover - GUI thread safety
                        err_holder[0] = exc

                native.Invoke(Action(_invoke_open))
                if err_holder[0] is not None:
                    raise err_holder[0]
                selection = holder[0]
            else:
                selection = window.create_file_dialog(
                    dialog_type,
                    file_types=file_types,
                )
        except Exception as exc:
            return {
                "ok": False,
                "path": "",
                "version": "",
                "company": "",
                "error": f"打开文件选择框失败：{exc}",
            }

        chosen_path = ""
        if isinstance(selection, str):
            chosen_path = selection.strip()
        elif isinstance(selection, (list, tuple)) and selection:
            chosen_path = str(selection[0] or "").strip()

        if not chosen_path:
            return {"ok": False, "path": "", "version": "", "company": ""}

        version = ""
        company = ""
        try:
            from sofc.providers.winget import read_pe_version_info

            version, company = read_pe_version_info(chosen_path)
        except Exception:
            pass

        return {
            "ok": True,
            "path": chosen_path,
            "version": version or "",
            "company": company or "",
        }

    def add_standalone_watch(
        self,
        name: str,
        exe_path: str,
        repo_input: str,
        version_cmd: str = "",
    ) -> dict[str, Any]:
        """Persist a new standalone/portable software watch entry into `github_watch.json`."""
        clean_exe = (exe_path or "").strip()
        clean_name = (name or "").strip() or (Path(clean_exe).stem if clean_exe else "")
        repo = parse_github_repo_input(repo_input or "")

        if not clean_name:
            return {"ok": False, "error": "请填写软件名称或选择本地 .exe 文件"}
        if not repo:
            return {"ok": False, "error": "请输入有效的 GitHub 仓库（owner/repo 或完整 URL）"}

        slug = _SLUG_RE.sub("-", clean_name.lower()).strip("-") or "app"
        cmd_list = _parse_version_cmd(version_cmd, exe_path=clean_exe)
        entry = StandaloneWatchEntry(
            key=f"standalone:{slug}",
            name=clean_name,
            repo=repo,
            exe=clean_exe,
            version_cmd=cmd_list,
            category=Category.DESKTOP.value,
        )
        try:
            self._storage.save_standalone_watch(self._base_dir, entry)
        except Exception as exc:
            return {"ok": False, "error": f"保存便携软件监控失败：{exc}"}

        return {"ok": True, "error": "", "key": entry.key, "repo": repo}

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Update and persist allowed UI settings, dynamically refreshing Win11 titlebar theme."""
        if not isinstance(patch, Mapping):
            settings = self._storage.load_settings()
            system_dark = bool(detect_system_dark_mode())
            return {
                "ok": False,
                "settings": settings.to_dict(),
                "effective_dark": resolve_effective_dark(settings.theme, system_dark),
                "error": "无效的设置参数",
            }

        clean_patch: dict[str, Any] = {}
        for k, v in patch.items():
            if k not in _PATCHABLE_SETTING_KEYS:
                continue
            if k == "theme":
                norm_theme = str(v or "auto").strip().lower()
                clean_patch[k] = norm_theme if norm_theme in _VALID_THEMES else "auto"
            elif k in ("show_noise", "auto_refresh_on_start"):
                clean_patch[k] = bool(v)
            elif k == "pane_ratio":
                try:
                    clean_patch[k] = max(0.15, min(0.85, float(v)))
                except (TypeError, ValueError):
                    continue
            else:
                clean_patch[k] = v

        settings = (
            self._storage.update_settings(**clean_patch)
            if clean_patch
            else self._storage.load_settings()
        )

        if "default_update_method" in clean_patch or "package_update_methods" in clean_patch:
            self._resolve_methods(self._snapshot_items())

        system_dark = bool(detect_system_dark_mode())
        effective_dark = resolve_effective_dark(settings.theme, system_dark)

        if "theme" in clean_patch:
            self._apply_window_theme(effective_dark)

        return {
            "ok": True,
            "settings": settings.to_dict(),
            "effective_dark": effective_dark,
            "system_dark": system_dark,
        }


# ---------------------------------------------------------------------------
# Win11 WebView2 Host Launcher
# ---------------------------------------------------------------------------


def _invoke_on_ready(
    callback: Callable[..., None],
    window: Any,
    bridge: WebBridge,
) -> None:
    """Call `on_ready(window, bridge)` or `on_ready(window)` on a daemon thread."""
    def _runner() -> None:
        try:
            params = inspect.signature(callback).parameters
            if len(params) >= 2:
                callback(window, bridge)
            elif len(params) == 1:
                callback(window)
            else:
                callback()
        except Exception:
            pass

    threading.Thread(target=_runner, name="sofc-web-on-ready", daemon=True).start()


def launch_web_app(
    *,
    storage: AppStorage | None = None,
    engine: ScanEngine | None = None,
    base_dir: Path | None = None,
    debug: bool = False,
    on_ready: Callable[..., None] | None = None,
    start_kwargs: Mapping[str, Any] | None = None,
    title: str = APP_TITLE,
    index_html: Path | None = None,
) -> WebBridge:
    """Launch the pywebview Edge WebView2 Win11 desktop window."""
    enable_dpi_awareness()
    import webview  # type: ignore[import-not-found]

    owned_storage = storage is None
    active_storage = storage if storage is not None else AppStorage(base_dir=base_dir)
    resolved_base = Path(base_dir) if base_dir is not None else active_storage.base_dir
    active_engine = (
        engine if engine is not None else ScanEngine(active_storage, base_dir=resolved_base)
    )

    settings = active_storage.load_settings()
    system_dark = bool(detect_system_dark_mode())
    effective_dark = resolve_effective_dark(settings.theme, system_dark)
    bg_hex = DARK_BG_HEX if effective_dark else LIGHT_BG_HEX
    icon_palette = DARK_PALETTE if effective_dark else LIGHT_PALETTE

    w, h, x, y = compute_initial_window_rect(settings.window_geometry)
    ico_path = ensure_app_icon_file(active_storage.data_dir, palette=icon_palette)

    target_html = Path(index_html) if index_html is not None else INDEX_HTML
    if not target_html.is_file():
        raise FileNotFoundError(f"前端入口文件不存在：{target_html}")

    bridge = WebBridge(
        storage=active_storage,
        engine=active_engine,
        base_dir=resolved_base,
    )

    window = webview.create_window(
        title,
        url=str(target_html.as_uri()),
        js_api=bridge,
        width=w,
        height=h,
        x=x,
        y=y,
        min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
        background_color=bg_hex,
        text_select=False,
    )
    if window is None:
        if owned_storage:
            active_storage.close()
        raise RuntimeError("webview.create_window 返回空对象，无法启动 WebView2 窗口")

    bridge._attach_window(window)

    ready_fired = threading.Event()

    def _on_shown() -> None:
        hwnd = get_window_hwnd(window, title=title)
        bridge._set_hwnd(hwnd)
        # Re-read latest theme setting in case anything updated before shown.
        cur_settings = active_storage.load_settings()
        cur_dark = resolve_effective_dark(cur_settings.theme)
        apply_hwnd_titlebar_theme(hwnd, cur_dark, rounded_corners=True)
        apply_window_icon(window, hwnd, ico_path)

    def _on_loaded() -> None:
        if on_ready is not None and not ready_fired.is_set():
            ready_fired.set()
            _invoke_on_ready(on_ready, window, bridge)

    def _on_closing() -> None:
        bridge.cancel_task()
        try:
            geom = format_safe_window_geometry(
                window.width,
                window.height,
                window.x,
                window.y,
            )
            if geom:
                active_storage.update_settings(window_geometry=geom)
        except Exception:
            pass
        bridge._mark_closed()
        if owned_storage:
            try:
                active_storage.close()
            except Exception:
                pass

    window.events.shown += _on_shown
    if on_ready is not None:
        window.events.loaded += _on_loaded
    window.events.closing += _on_closing

    merged_start_kwargs: dict[str, Any] = {
        "gui": "edgechromium",
        "debug": bool(debug),
    }
    if ico_path is not None and ico_path.is_file():
        merged_start_kwargs["icon"] = str(ico_path)
    if start_kwargs:
        merged_start_kwargs.update(start_kwargs)

    try:
        webview.start(**merged_start_kwargs)
    finally:
        bridge.cancel_task()
        bridge._mark_closed()
        if owned_storage:
            try:
                active_storage.close()
            except Exception:
                pass

    return bridge


def main(
    *,
    debug: bool = False,
    storage: AppStorage | None = None,
    on_ready: Callable[..., None] | None = None,
    start_kwargs: Mapping[str, Any] | None = None,
) -> None:
    """Desktop entry point for the pywebview Edge WebView2 UI."""
    launch_web_app(
        storage=storage,
        debug=debug,
        on_ready=on_ready,
        start_kwargs=start_kwargs,
    )


__all__ = [
    "APP_TITLE",
    "DARK_BG_HEX",
    "INDEX_HTML",
    "LIGHT_BG_HEX",
    "ScanGeneration",
    "WEB_DIR",
    "WebBridge",
    "apply_hwnd_titlebar_theme",
    "apply_window_icon",
    "build_app_icon_ico",
    "compute_initial_window_rect",
    "copy_text_win32",
    "ensure_app_icon_file",
    "format_safe_window_geometry",
    "get_window_hwnd",
    "launch_web_app",
    "main",
    "parse_geometry_string",
    "parse_github_repo_input",
    "resolve_effective_dark",
]
