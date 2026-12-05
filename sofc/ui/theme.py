# -*- coding: utf-8 -*-
"""Win11 Fluent-inspired theme, high-DPI scaling, DWM titlebar, and app icon.

Zero third-party dependencies — built exclusively on Python standard library
(`tkinter`, `tkinter.ttk`, `tkinter.font`, `ctypes`, `winreg`, `zlib`).

Tk 8.6 DPI note (verified on Windows 11 2560x1600 @ 150% / 144 DPI):
- Enable System DPI Awareness (`SetProcessDpiAwareness(1)`) BEFORE creating
  `tk.Tk()`. Do NOT enable Per-Monitor V2 (`SetProcessDpiAwarenessContext(-4)`),
  which Tk 8.6 does not handle on `WM_DPICHANGED`.
- Positive Tk font sizes (points) automatically scale via `tk scaling = dpi/72`,
  whereas layout pixel dimensions (`geometry`, `rowheight`, `padding`, column
  widths) are physical pixels and must be scaled with `DpiScaler.dp()`.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import math
import struct
import sys
import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Any
import zlib

# ---------------------------------------------------------------- Win32 consts

_SPI_GETWORKAREA = 0x0030
_SPI_GETHIGHCONTRAST = 0x0042
_HCF_HIGHCONTRASTON = 0x00000001
_COLOR_WINDOW = 5

_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_ROUND = 2

_PROCESS_SYSTEM_DPI_AWARE = 1

# ---------------------------------------------------------------- Palettes

REQUIRED_PALETTE_KEYS: tuple[str, ...] = (
    "bg",
    "surface",
    "surface_alt",
    "border",
    "fg",
    "fg_muted",
    "accent",
    "accent_hover",
    "accent_fg",
    "success",
    "warning",
    "danger",
    "info",
    "selection_bg",
    "selection_fg",
    "code_bg",
    "link_fg",
)

LIGHT_PALETTE: dict[str, str] = {
    "bg": "#F3F3F3",
    "surface": "#FFFFFF",
    "surface_alt": "#F8F9FB",
    "surface_hover": "#EBEFF5",
    "surface_pressed": "#E0E6EF",
    "header_bg": "#F5F6F8",
    "border": "#D9DCE2",
    "border_strong": "#8A9099",
    "fg": "#1A1A1A",
    "fg_muted": "#5C626B",
    "accent": "#0067C0",
    "accent_hover": "#005A9E",
    "accent_pressed": "#004578",
    "accent_fg": "#FFFFFF",
    "accent_soft": "#E6F2FB",
    "success": "#0F7B0F",
    "success_bg": "#EAF6EA",
    "warning": "#B45309",
    "warning_bg": "#FFF6E8",
    "danger": "#C42B1C",
    "danger_bg": "#FDECEB",
    "info": "#0067C0",
    "info_bg": "#EBF4FC",
    "selection_bg": "#D8EAFA",
    "selection_fg": "#111827",
    "code_bg": "#EEF1F5",
    "code_fg": "#1F2937",
    "link_fg": "#005FB8",
    "link_hover": "#004578",
    "pill_bg": "#EAECEF",
    "pill_hover": "#DFE3E8",
    "scrollbar_trough": "#F3F3F3",
    "scrollbar_thumb": "#C2C6CE",
    "scrollbar_thumb_hover": "#9AA0AA",
    "disabled_fg": "#8C939E",
    "disabled_bg": "#ECEEF1",
}

DARK_PALETTE: dict[str, str] = {
    "bg": "#1E1E1E",
    "surface": "#27272A",
    "surface_alt": "#2D2D31",
    "surface_hover": "#35353B",
    "surface_pressed": "#3F3F46",
    "header_bg": "#232326",
    "border": "#3A3A40",
    "border_strong": "#6E6E77",
    "fg": "#F3F4F6",
    "fg_muted": "#A6ACB8",
    "accent": "#4CC2FF",
    "accent_hover": "#6AD0FF",
    "accent_pressed": "#35B0F0",
    "accent_fg": "#0B1218",
    "accent_soft": "#1E3446",
    "success": "#6CCB5F",
    "success_bg": "#1E3321",
    "warning": "#FFB74D",
    "warning_bg": "#3B2E1A",
    "danger": "#FF7B72",
    "danger_bg": "#3E2223",
    "info": "#60CDFF",
    "info_bg": "#1D3242",
    "selection_bg": "#1E3A56",
    "selection_fg": "#F8FAFC",
    "code_bg": "#1B1C20",
    "code_fg": "#E5E7EB",
    "link_fg": "#60CDFF",
    "link_hover": "#8ADBFF",
    "pill_bg": "#2F2F35",
    "pill_hover": "#3A3A42",
    "scrollbar_trough": "#1E1E1E",
    "scrollbar_thumb": "#52525B",
    "scrollbar_thumb_hover": "#71717A",
    "disabled_fg": "#71717A",
    "disabled_bg": "#262629",
}

HIGH_CONTRAST_LIGHT_PALETTE: dict[str, str] = {
    **LIGHT_PALETTE,
    "bg": "#FFFFFF",
    "surface": "#FFFFFF",
    "surface_alt": "#F2F4F8",
    "header_bg": "#ECEFF4",
    "border": "#000000",
    "border_strong": "#000000",
    "fg": "#000000",
    "fg_muted": "#262626",
    "accent": "#00449E",
    "accent_hover": "#002F6C",
    "accent_fg": "#FFFFFF",
    "selection_bg": "#00449E",
    "selection_fg": "#FFFFFF",
    "link_fg": "#0038A8",
}

HIGH_CONTRAST_DARK_PALETTE: dict[str, str] = {
    **DARK_PALETTE,
    "bg": "#000000",
    "surface": "#0A0A0A",
    "surface_alt": "#161616",
    "header_bg": "#121212",
    "border": "#FFFFFF",
    "border_strong": "#FFFFFF",
    "fg": "#FFFFFF",
    "fg_muted": "#E5E7EB",
    "accent": "#1AEBFF",
    "accent_hover": "#7DF5FF",
    "accent_fg": "#000000",
    "warning": "#FFD54F",
    "danger": "#FF8A80",
    "success": "#76FF03",
    "selection_bg": "#1AEBFF",
    "selection_fg": "#000000",
    "code_bg": "#121212",
    "code_fg": "#FFFFFF",
    "link_fg": "#1AEBFF",
}


def get_palette(dark: bool, *, high_contrast: bool = False) -> dict[str, str]:
    """Return a copy of the appropriate semantic color palette."""
    if high_contrast:
        base = HIGH_CONTRAST_DARK_PALETTE if dark else HIGH_CONTRAST_LIGHT_PALETTE
    else:
        base = DARK_PALETTE if dark else LIGHT_PALETTE
    return dict(base)


# ---------------------------------------------------------------- DPI & Win32

def enable_dpi_awareness() -> None:
    """Enable System DPI Awareness before creating `tk.Tk()`.

    Uses `shcore.SetProcessDpiAwareness(1)` (PROCESS_SYSTEM_DPI_AWARE) and
    falls back to `user32.SetProcessDPIAware()`. Intentionally avoids
    Per-Monitor V2 (`-4`), which breaks geometry/fonts under Tk 8.6.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(_PROCESS_SYSTEM_DPI_AWARE)
        return
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def get_work_area(root: tk.Misc | None = None) -> tuple[int, int, int, int]:
    """Return usable screen work area `(left, top, right, bottom)` in pixels.

    Reads Windows `SystemParametersInfoW(SPI_GETWORKAREA)` so centered windows
    do not slip behind the taskbar. Falls back cleanly on errors or non-Windows.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            import ctypes.wintypes as wt

            rect = wt.RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(
                _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
            )
            if ok and rect.right > rect.left and rect.bottom > rect.top:
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass

    if root is not None:
        try:
            sw = int(root.winfo_screenwidth())
            sh = int(root.winfo_screenheight())
            if sw > 0 and sh > 0:
                return 0, 0, sw, sh
        except Exception:
            pass
    return 0, 0, 1920, 1080


class DpiScaler:
    """DPI scaling & work-area geometry helper for Tk 8.6 high-DPI displays."""

    MIN_SCALE: float = 1.0
    MAX_SCALE: float = 3.0
    BASE_DPI: float = 96.0

    def __init__(self, scale: float = 1.0, *, dpi: float | None = None) -> None:
        clamped = max(self.MIN_SCALE, min(self.MAX_SCALE, float(scale)))
        self.scale: float = clamped
        self.dpi: float = float(dpi) if dpi is not None else clamped * self.BASE_DPI

    @classmethod
    def from_dpi(cls, dpi: float) -> DpiScaler:
        """Create a scaler from a DPI value (clamped to `[1.0, 3.0]`)."""
        dpi_f = float(dpi)
        raw_scale = dpi_f / cls.BASE_DPI if dpi_f > 0 else 1.0
        return cls(raw_scale, dpi=dpi_f)

    @classmethod
    def from_root(cls, root: tk.Misc) -> DpiScaler:
        """Measure actual Tk DPI via `winfo_fpixels('1i')`."""
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = cls.BASE_DPI
        raw_scale = dpi / cls.BASE_DPI if dpi > 0 else 1.0
        # Tk derives 1i from EDID physical mm, producing e.g. 143.86 DPI at 150%.
        # Snap only tiny (<0.015) drift onto standard 25% Windows scale steps.
        nearest_quarter = round(raw_scale * 4.0) / 4.0
        if abs(raw_scale - nearest_quarter) < 0.015:
            raw_scale = nearest_quarter
        return cls(raw_scale, dpi=dpi)

    def dp(self, px: int | float, *, minimum: int | None = None) -> int:
        """Convert logical 96-DPI pixels to scaled physical pixels."""
        if px == 0:
            if minimum is not None and minimum > 0:
                return int(minimum)
            return 0
        scaled = int(round(px * self.scale))
        if px > 0 and scaled < 1:
            scaled = 1
        if minimum is not None:
            scaled = max(int(minimum), scaled)
        return scaled

    def pad(
        self, x: int | float, y: int | float | None = None
    ) -> int | tuple[int, int]:
        """Scale symmetric or `(x, y)` padding values."""
        if y is None:
            return self.dp(x)
        return (self.dp(x), self.dp(y))

    def font_size(self, pt: int | float, *, as_pixels: bool = False) -> int:
        """Convert a logical point size for Tk fonts.

        - `as_pixels=False` (default): returns positive Tk point size, which Tk
          already scales automatically according to `dpi / 72` (no double-scale).
        - `as_pixels=True`: returns negative Tk pixel height scaled linearly by
          `self.scale` (`-round(pt * (96/72) * scale)`).
        """
        if as_pixels:
            px = int(round(float(pt) * (self.BASE_DPI / 72.0) * self.scale))
            return -max(8, px)
        return max(6, int(round(float(pt))))

    def font_px(self, logical_px: int | float) -> int:
        """Convert a logical CSS/Fluent pixel font height to Tk negative pixels."""
        return -max(8, self.dp(logical_px))

    def compute_centered_geometry(
        self,
        logical_w: int,
        logical_h: int,
        *,
        work_area: tuple[int, int, int, int] | None = None,
        root: tk.Misc | None = None,
        margin_dp: int = 16,
        scale_input: bool = True,
    ) -> tuple[int, int, int, int]:
        """Compute `(width, height, x, y)` centered & clamped inside work area."""
        left, top, right, bottom = work_area if work_area is not None else get_work_area(root)
        area_w = max(1, right - left)
        area_h = max(1, bottom - top)

        target_w = self.dp(logical_w) if scale_input else int(logical_w)
        target_h = self.dp(logical_h) if scale_input else int(logical_h)

        margin = self.dp(margin_dp) if margin_dp > 0 else 0
        max_w = area_w - 2 * margin if area_w > 2 * margin + 100 else area_w
        max_h = area_h - 2 * margin if area_h > 2 * margin + 100 else area_h

        w = max(1, min(target_w, max_w))
        h = max(1, min(target_h, max_h))

        x = left + (area_w - w) // 2
        y = top + (area_h - h) // 2

        x = max(left, min(x, right - w))
        y = max(top, min(y, bottom - h))
        return w, h, x, y

    def clamp_geometry(
        self,
        w: int,
        h: int,
        x: int | None = None,
        y: int | None = None,
        *,
        work_area: tuple[int, int, int, int] | None = None,
        root: tk.Misc | None = None,
        min_w: int = 320,
        min_h: int = 240,
    ) -> tuple[int, int, int, int]:
        """Clamp a physical window rectangle `(w, h, x, y)` inside work area."""
        left, top, right, bottom = work_area if work_area is not None else get_work_area(root)
        area_w = max(1, right - left)
        area_h = max(1, bottom - top)

        clamped_w = min(max(int(w), min(int(min_w), area_w)), area_w)
        clamped_h = min(max(int(h), min(int(min_h), area_h)), area_h)

        if x is None:
            clamped_x = left + (area_w - clamped_w) // 2
        else:
            clamped_x = max(left, min(int(x), right - clamped_w))

        if y is None:
            clamped_y = top + (area_h - clamped_h) // 2
        else:
            clamped_y = max(top, min(int(y), bottom - clamped_h))

        return clamped_w, clamped_h, clamped_x, clamped_y

    def center_window(
        self,
        window: tk.Tk | tk.Toplevel,
        logical_w: int,
        logical_h: int,
        *,
        min_w: int | None = None,
        min_h: int | None = None,
        parent: tk.Misc | None = None,
        margin_dp: int = 16,
    ) -> tuple[int, int, int, int]:
        """Size, center, clamp to work area, and apply geometry to a Tk window."""
        work_area = get_work_area(window)
        w, h, x, y = self.compute_centered_geometry(
            logical_w,
            logical_h,
            work_area=work_area,
            margin_dp=margin_dp,
            scale_input=True,
        )

        if parent is not None:
            try:
                parent.update_idletasks()
                pw = parent.winfo_width()
                ph = parent.winfo_height()
                if pw > 1 and ph > 1:
                    px = parent.winfo_rootx() + (pw - w) // 2
                    py = parent.winfo_rooty() + (ph - h) // 2
                    w, h, x, y = self.clamp_geometry(
                        w, h, px, py, work_area=work_area, min_w=w, min_h=h
                    )
            except Exception:
                pass

        window.geometry(f"{w}x{h}+{x}+{y}")
        if min_w is not None and min_h is not None:
            window.minsize(min(w, self.dp(min_w)), min(h, self.dp(min_h)))
        return w, h, x, y


# ---------------------------------------------------------------- System Theme

def is_high_contrast_mode() -> bool:
    """Detect whether Windows High Contrast mode is currently active."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _HIGHCONTRASTW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.UINT),
                ("dwFlags", wt.DWORD),
                ("lpszDefaultScheme", wt.LPWSTR),
            ]

        hc = _HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(hc)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            _SPI_GETHIGHCONTRAST, hc.cbSize, ctypes.byref(hc), 0
        )
        return bool(ok and (hc.dwFlags & _HCF_HIGHCONTRASTON))
    except Exception:
        return False


def _detect_high_contrast_is_dark() -> bool | None:
    """Inspect `GetSysColor(COLOR_WINDOW)` luminance when high contrast is on."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        colorref = int(ctypes.windll.user32.GetSysColor(_COLOR_WINDOW))
        r = colorref & 0xFF
        g = (colorref >> 8) & 0xFF
        b = (colorref >> 16) & 0xFF
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        return luma < 128.0
    except Exception:
        return None


def detect_system_dark_mode() -> bool:
    """Detect Windows dark mode via registry + high-contrast luminance check.

    Checks `SystemParametersInfoW(SPI_GETHIGHCONTRAST)` first (if high contrast
    is enabled, infers dark vs light from the active system window color), then
    reads `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize\\AppsUseLightTheme`
    (`0` = dark, `1` = light). Safe fallback to `False`.
    """
    if sys.platform != "win32":
        return False

    if is_high_contrast_mode():
        hc_dark = _detect_high_contrast_is_dark()
        if hc_dark is not None:
            return hc_dark

    try:
        import winreg

        subkey = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(value) == 0
    except Exception:
        return False


def apply_titlebar_theme(
    window: tk.Tk | tk.Toplevel,
    dark: bool,
    *,
    rounded_corners: bool = True,
) -> bool:
    """Apply Win11/Win10 immersive dark/light titlebar and rounded corners.

    Calls `dwmapi.DwmSetWindowAttribute` with `DWMWA_USE_IMMERSIVE_DARK_MODE`
    (20, falling back to 19) and optional `DWMWA_WINDOW_CORNER_PREFERENCE` (33).
    Fully exception-safe; returns `True` if the titlebar attribute succeeded.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        window.update_idletasks()
        wid = int(window.winfo_id())
        if not wid:
            return False

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetParent.argtypes = [wt.HWND]
        user32.GetParent.restype = wt.HWND

        parent_hwnd = user32.GetParent(wt.HWND(wid))
        hwnd = wt.HWND(parent_hwnd if parent_hwnd else wid)

        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wt.HWND,
            wt.DWORD,
            ctypes.c_void_p,
            wt.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        dark_val = ctypes.c_int(1 if dark else 0)
        hr = dwmapi.DwmSetWindowAttribute(
            hwnd,
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
        if hr != 0:
            hr = dwmapi.DwmSetWindowAttribute(
                hwnd,
                _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD,
                ctypes.byref(dark_val),
                ctypes.sizeof(dark_val),
            )

        if rounded_corners:
            try:
                pref = ctypes.c_int(_DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(
                    hwnd,
                    _DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(pref),
                    ctypes.sizeof(pref),
                )
            except Exception:
                pass

        return hr == 0
    except Exception:
        return False


# ---------------------------------------------------------------- Fonts

def resolve_fonts(root: tk.Misc) -> tuple[str, str]:
    """Choose best installed `(ui_font, mono_font)` family names."""
    try:
        available = set(tkfont.families(root))
    except Exception:
        available = set()

    ui_candidates = ("Microsoft YaHei UI", "Segoe UI", "Microsoft YaHei", "Arial")
    mono_candidates = ("Cascadia Mono", "Cascadia Code", "Consolas", "Courier New")

    ui_font = next((f for f in ui_candidates if f in available), "Segoe UI")
    mono_font = next((f for f in mono_candidates if f in available), "Consolas")
    return ui_font, mono_font


def build_font_map(
    ui_font: str,
    mono_font: str,
    scaler: DpiScaler,
) -> dict[str, tuple[Any, ...]]:
    """Build semantic Tk font tuple map."""
    fs = scaler.font_size
    return {
        "title": (ui_font, fs(13), "bold"),
        "heading": (ui_font, fs(11), "bold"),
        "subheading": (ui_font, fs(10), "bold"),
        "body": (ui_font, fs(10)),
        "body_bold": (ui_font, fs(10), "bold"),
        "body_italic": (ui_font, fs(10), "italic"),
        "small": (ui_font, fs(9)),
        "small_bold": (ui_font, fs(9), "bold"),
        "caption": (ui_font, fs(8)),
        "mono": (mono_font, fs(9)),
        "mono_bold": (mono_font, fs(9), "bold"),
    }


# ---------------------------------------------------------------- Built-in Icon

def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    c = color.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return (0, 103, 192)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _encode_rgba_png(width: int, height: int, rgba: bytes) -> bytes:
    """Encode raw RGBA bytes as a PNG image using only stdlib `zlib`/`struct`."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    stride = width * 4
    scanlines = b"".join(
        b"\x00" + rgba[y * stride : (y + 1) * stride] for y in range(height)
    )
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(scanlines, level=6))
        + _chunk(b"IEND", b"")
    )


def _point_in_triangle(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
) -> bool:
    v0x, v0y = cx - ax, cy - ay
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = px - ax, py - ay
    dot00 = v0x * v0x + v0y * v0y
    dot01 = v0x * v1x + v0y * v1y
    dot02 = v0x * v2x + v0y * v2y
    dot11 = v1x * v1x + v1y * v1y
    dot12 = v1x * v2x + v1y * v2y
    denom = dot00 * dot11 - dot01 * dot01
    if abs(denom) < 1e-9:
        return False
    inv = 1.0 / denom
    u = (dot11 * dot02 - dot01 * dot12) * inv
    v = (dot00 * dot12 - dot01 * dot02) * inv
    return u >= 0.0 and v >= 0.0 and (u + v) <= 1.0


def _render_refresh_icon_rgba(
    size: int,
    bg_top: tuple[int, int, int],
    bg_bottom: tuple[int, int, int],
    fg_rgb: tuple[int, int, int],
) -> bytes:
    """Render a 2x2-supersampled rounded-square refresh-arrow icon as RGBA."""
    buf = bytearray(size * size * 4)
    # Normalized coordinates [-1, 1] x [-1, 1]
    half = 0.88
    corner = 0.36
    inner = half - corner

    r_outer = 0.56
    r_inner = 0.36
    r_mid = 0.46
    # Two symmetrical curved arrows (refresh motif):
    # Top-right arc: -140 deg .. -15 deg (pointing clockwise at -15 deg)
    # Bottom-left arc: 40 deg .. 165 deg (pointing clockwise at 165 deg)
    # Using screen coordinates where +y is down, angles increase clockwise.
    # Let's define two arcs in radians:
    arc1_start = math.radians(-145.0)
    arc1_end = math.radians(-18.0)
    arc2_start = math.radians(35.0)
    arc2_end = math.radians(162.0)

    def _arrow_triangle(end_angle: float) -> tuple[float, float, float, float, float, float]:
        # Tip extends forward along tangent (clockwise = angle + pi/2)
        cx_ = r_mid * math.cos(end_angle)
        cy_ = r_mid * math.sin(end_angle)
        tx = -math.sin(end_angle)
        ty = math.cos(end_angle)
        rx = math.cos(end_angle)
        ry = math.sin(end_angle)
        # Tip slightly forward, base spans radially inward/outward
        tip_x = cx_ + 0.17 * tx - 0.02 * rx
        tip_y = cy_ + 0.17 * ty - 0.02 * ry
        b1_x = cx_ - 0.07 * tx + 0.21 * rx
        b1_y = cy_ - 0.07 * ty + 0.21 * ry
        b2_x = cx_ - 0.07 * tx - 0.21 * rx
        b2_y = cy_ - 0.07 * ty - 0.21 * ry
        return tip_x, tip_y, b1_x, b1_y, b2_x, b2_y

    tri1 = _arrow_triangle(arc1_end)
    tri2 = _arrow_triangle(arc2_end)

    # Rounded start caps for clean vector-like endpoints
    cap_r = (r_outer - r_inner) * 0.5
    cap1 = (r_mid * math.cos(arc1_start), r_mid * math.sin(arc1_start))
    cap2 = (r_mid * math.cos(arc2_start), r_mid * math.sin(arc2_start))

    offsets = (0.25, 0.75)
    inv_size = 2.0 / size

    for py in range(size):
        for px in range(size):
            r_acc = 0.0
            g_acc = 0.0
            b_acc = 0.0
            a_acc = 0.0

            for sy in offsets:
                ny = (py + sy) * inv_size - 1.0
                # Vertical subtle Fluent gradient factor [0, 1]
                t = max(0.0, min(1.0, (ny + half) / (2.0 * half)))
                br = bg_top[0] + (bg_bottom[0] - bg_top[0]) * t
                bg_ = bg_top[1] + (bg_bottom[1] - bg_top[1]) * t
                bb = bg_top[2] + (bg_bottom[2] - bg_top[2]) * t

                for sx in offsets:
                    nx = (px + sx) * inv_size - 1.0
                    # Signed distance to rounded square
                    qx = abs(nx) - inner
                    qy = abs(ny) - inner
                    dx = max(qx, 0.0)
                    dy = max(qy, 0.0)
                    sdf = math.hypot(dx, dy) + min(max(qx, qy), 0.0) - corner
                    if sdf > 0.0:
                        continue

                    # Subtle glossy highlight at top edge of icon
                    if ny < -0.55:
                        gloss = (-0.55 - ny) * 0.14
                        cr = min(255.0, br + 255.0 * gloss)
                        cg = min(255.0, bg_ + 255.0 * gloss)
                        cb = min(255.0, bb + 255.0 * gloss)
                    else:
                        cr, cg, cb = br, bg_, bb

                    # Check refresh glyph
                    rad = math.hypot(nx, ny)
                    in_glyph = False
                    if r_inner <= rad <= r_outer:
                        ang = math.atan2(ny, nx)
                        if (arc1_start <= ang <= arc1_end) or (arc2_start <= ang <= arc2_end):
                            in_glyph = True
                    if not in_glyph:
                        if (
                            math.hypot(nx - cap1[0], ny - cap1[1]) <= cap_r
                            or math.hypot(nx - cap2[0], ny - cap2[1]) <= cap_r
                            or _point_in_triangle(nx, ny, *tri1)
                            or _point_in_triangle(nx, ny, *tri2)
                        ):
                            in_glyph = True

                    if in_glyph:
                        r_acc += fg_rgb[0]
                        g_acc += fg_rgb[1]
                        b_acc += fg_rgb[2]
                    else:
                        r_acc += cr
                        g_acc += cg
                        b_acc += cb
                    a_acc += 1.0

            idx = (py * size + px) * 4
            if a_acc > 0.0:
                buf[idx] = int(round(r_acc / a_acc))
                buf[idx + 1] = int(round(g_acc / a_acc))
                buf[idx + 2] = int(round(b_acc / a_acc))
                buf[idx + 3] = int(round(255.0 * (a_acc / 4.0)))
    return bytes(buf)


def create_app_icon_png(palette: dict[str, str], size: int = 32) -> bytes:
    """Create raw RGBA PNG bytes of the built-in rounded-square refresh icon."""
    # Always render a vibrant Win11 blue icon badge with crisp white arrows so
    # it stands out cleanly on both dark and light taskbars/titlebars.
    accent = _hex_to_rgb(palette.get("accent", "#0067C0"))
    # If accent is very bright (dark-mode cyan), derive a rich Win11 gradient.
    luma = 0.2126 * accent[0] + 0.7152 * accent[1] + 0.0722 * accent[2]
    if luma > 150:
        bg_top = (36, 152, 232)
        bg_bottom = (0, 96, 184)
        fg_rgb = (255, 255, 255)
    else:
        bg_top = (
            min(255, accent[0] + 24),
            min(255, accent[1] + 34),
            min(255, accent[2] + 28),
        )
        bg_bottom = (
            max(0, accent[0] - 12),
            max(0, accent[1] - 20),
            max(0, accent[2] - 24),
        )
        fg_rgb = _hex_to_rgb(palette.get("accent_fg", "#FFFFFF"))

    rgba = _render_refresh_icon_rgba(size, bg_top, bg_bottom, fg_rgb)
    return _encode_rgba_png(size, size, rgba)


def apply_app_icon(
    window: tk.Tk | tk.Toplevel,
    palette: dict[str, str],
    *,
    sizes: tuple[int, ...] = (48, 32, 24, 16),
) -> tuple[tk.PhotoImage, ...]:
    """Generate and apply multi-size pure-stdlib app icons, keeping GC refs."""
    icons: list[tk.PhotoImage] = []
    try:
        for sz in sizes:
            png_b64 = base64.b64encode(create_app_icon_png(palette, size=sz)).decode("ascii")
            icons.append(tk.PhotoImage(master=window, data=png_b64))
        if icons:
            is_root = isinstance(window, tk.Tk)
            window.iconphoto(is_root, *icons)
            # Keep strong references on the window object to prevent GC.
            setattr(window, "_sofc_app_icons", tuple(icons))
    except Exception:
        pass
    return tuple(icons)


# ---------------------------------------------------------------- ThemeContext

@dataclass
class ThemeContext:
    """Resolved theme state returned by `apply_theme`."""

    mode: str                          # Requested mode: "auto" | "light" | "dark"
    resolved_mode: str                 # Effective mode: "light" | "dark"
    is_dark: bool
    high_contrast: bool
    palette: dict[str, str]
    scaler: DpiScaler
    style: ttk.Style
    fonts: dict[str, tuple[Any, ...]]
    ui_font: str
    mono_font: str

    def dp(self, px: int | float, *, minimum: int | None = None) -> int:
        return self.scaler.dp(px, minimum=minimum)


def _configure_tk_option_defaults(
    root: tk.Tk, palette: dict[str, str], fonts: dict[str, tuple[Any, ...]]
) -> None:
    """Style classic Tk popups (e.g. `tk.Menu`, `Listbox`) to match the theme."""
    p = palette
    defaults = (
        ("*Menu.background", p["surface"]),
        ("*Menu.foreground", p["fg"]),
        ("*Menu.activeBackground", p["selection_bg"]),
        ("*Menu.activeForeground", p["selection_fg"]),
        ("*Menu.disabledForeground", p["disabled_fg"]),
        ("*Menu.relief", "flat"),
        ("*Menu.borderWidth", 1),
        ("*Menu.activeBorderWidth", 0),
        ("*Menu.font", fonts["body"]),
        ("*TCombobox*Listbox.background", p["surface"]),
        ("*TCombobox*Listbox.foreground", p["fg"]),
        ("*TCombobox*Listbox.selectBackground", p["selection_bg"]),
        ("*TCombobox*Listbox.selectForeground", p["selection_fg"]),
        ("*TCombobox*Listbox.font", fonts["body"]),
    )
    for pattern, value in defaults:
        try:
            root.option_add(pattern, value)
        except Exception:
            pass


def configure_tree_tags(
    tree: ttk.Treeview,
    palette: dict[str, str],
    *,
    fonts: dict[str, tuple[Any, ...]] | None = None,
) -> None:
    """Configure semantic & zebra tags on a `ttk.Treeview`.

    Unlike `tk.Text`, `ttk.Treeview` resolves conflicting tag attributes using
    the FIRST registered tag with a non-empty option. Semantic tags are
    therefore registered before `odd`/`even`, and `odd`/`even` only configure
    fallback zebra `background` (never `foreground`).
    """
    p = palette
    tree.tag_configure("blocked", foreground=p["danger"])
    tree.tag_configure("major_warn", foreground=p["warning"])
    tree.tag_configure(
        "needs_review",
        foreground=p["warning"],
        background=p.get("warning_bg", p["surface_alt"]),
    )
    tree.tag_configure("success", foreground=p["success"])

    updatable_kw: dict[str, Any] = {"foreground": p["accent"]}
    if fonts and "body_bold" in fonts:
        updatable_kw["font"] = fonts["body_bold"]
    tree.tag_configure("updatable", **updatable_kw)

    tree.tag_configure("ignored", foreground=p.get("disabled_fg", p["fg_muted"]))
    tree.tag_configure("muted", foreground=p["fg_muted"])

    # Zebra fallbacks registered LAST and without foreground so semantic styles win
    tree.tag_configure("odd", background=p["surface_alt"])
    tree.tag_configure("even", background=p["surface"])


def apply_theme(
    root: tk.Tk,
    mode: str = "auto",
    scaler: DpiScaler | None = None,
) -> ThemeContext:
    """Apply Win11 Fluent-styled `clam` theme, fonts, DWM titlebar, and icon.

    Args:
        root: Root `tk.Tk` window.
        mode: `"auto"` (follow Windows dark/light + high contrast), `"light"`,
            or `"dark"`.
        scaler: Optional `DpiScaler`; measured automatically from `root` if
            omitted.
    """
    norm_mode = mode.strip().lower() if isinstance(mode, str) else "auto"
    if norm_mode not in ("auto", "light", "dark"):
        norm_mode = "auto"

    dpi_scaler = scaler if scaler is not None else DpiScaler.from_root(root)
    high_contrast = is_high_contrast_mode()
    is_dark = detect_system_dark_mode() if norm_mode == "auto" else (norm_mode == "dark")
    resolved_mode = "dark" if is_dark else "light"
    p = get_palette(is_dark, high_contrast=high_contrast)

    ui_font, mono_font = resolve_fonts(root)
    fonts = build_font_map(ui_font, mono_font, dpi_scaler)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    root.configure(bg=p["bg"])
    _configure_tk_option_defaults(root, p, fonts)

    dp = dpi_scaler.dp

    # Base defaults across all ttk widgets
    style.configure(
        ".",
        background=p["bg"],
        foreground=p["fg"],
        font=fonts["body"],
        bordercolor=p["border"],
        lightcolor=p["surface"],
        darkcolor=p["border"],
        troughcolor=p["scrollbar_trough"],
        selectbackground=p["selection_bg"],
        selectforeground=p["selection_fg"],
        focuscolor=p["accent"],
        insertcolor=p["fg"],
    )

    # Frames
    style.configure("TFrame", background=p["bg"])
    style.configure("Toolbar.TFrame", background=p["bg"])
    style.configure("Statusbar.TFrame", background=p["header_bg"])
    style.configure("Surface.TFrame", background=p["surface"])
    style.configure(
        "Card.TFrame",
        background=p["surface"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="solid",
    )

    # Labels
    style.configure("TLabel", background=p["bg"], foreground=p["fg"], font=fonts["body"])
    style.configure("Surface.TLabel", background=p["surface"], foreground=p["fg"], font=fonts["body"])
    style.configure("Statusbar.TLabel", background=p["header_bg"], foreground=p["fg_muted"], font=fonts["small"])
    style.configure("Muted.TLabel", background=p["bg"], foreground=p["fg_muted"], font=fonts["small"])
    style.configure("SurfaceMuted.TLabel", background=p["surface"], foreground=p["fg_muted"], font=fonts["small"])
    style.configure("Title.TLabel", background=p["bg"], foreground=p["fg"], font=fonts["title"])
    style.configure("Heading.TLabel", background=p["bg"], foreground=p["fg"], font=fonts["heading"])
    style.configure("Subheading.TLabel", background=p["bg"], foreground=p["fg"], font=fonts["subheading"])
    style.configure("Mono.TLabel", background=p["bg"], foreground=p["fg"], font=fonts["mono"])
    style.configure("Success.TLabel", background=p["bg"], foreground=p["success"], font=fonts["small_bold"])
    style.configure("Warning.TLabel", background=p["bg"], foreground=p["warning"], font=fonts["small_bold"])
    style.configure("Danger.TLabel", background=p["bg"], foreground=p["danger"], font=fonts["small_bold"])
    style.configure("Info.TLabel", background=p["bg"], foreground=p["info"], font=fonts["small_bold"])
    style.configure(
        "Badge.TLabel",
        background=p["accent_soft"],
        foreground=p["accent"] if not is_dark else p["fg"],
        font=fonts["small_bold"],
        padding=(dp(8), dp(2)),
    )

    # Buttons — Default secondary Fluent button
    style.configure(
        "TButton",
        background=p["surface"],
        foreground=p["fg"],
        bordercolor=p["border"],
        lightcolor=p["surface"],
        darkcolor=p["surface"],
        borderwidth=1,
        relief="solid",
        padding=(dp(12), dp(6)),
        font=fonts["body"],
        focusthickness=1,
        focuscolor=p["accent"],
        anchor="center",
    )
    style.map(
        "TButton",
        background=[
            ("disabled", p["disabled_bg"]),
            ("pressed", p["surface_pressed"]),
            ("active", p["surface_hover"]),
        ],
        foreground=[
            ("disabled", p["disabled_fg"]),
            ("active", p["fg"]),
        ],
        bordercolor=[
            ("disabled", p["border"]),
            ("focus", p["accent"]),
            ("active", p["border_strong"]),
        ],
    )

    # Primary CTA button (single prominent accent action)
    style.configure(
        "Primary.TButton",
        background=p["accent"],
        foreground=p["accent_fg"],
        bordercolor=p["accent"],
        lightcolor=p["accent"],
        darkcolor=p["accent"],
        borderwidth=1,
        relief="solid",
        padding=(dp(14), dp(6)),
        font=fonts["body_bold"],
        focusthickness=1,
        focuscolor=p["accent_fg"],
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", p["disabled_bg"]),
            ("pressed", p["accent_pressed"]),
            ("active", p["accent_hover"]),
        ],
        foreground=[
            ("disabled", p["disabled_fg"]),
            ("pressed", p["accent_fg"]),
            ("active", p["accent_fg"]),
        ],
        bordercolor=[
            ("disabled", p["border"]),
            ("pressed", p["accent_pressed"]),
            ("active", p["accent_hover"]),
        ],
    )

    # Ghost button (subtle borderless toolbar/action button)
    style.configure(
        "Ghost.TButton",
        background=p["bg"],
        foreground=p["fg"],
        bordercolor=p["bg"],
        lightcolor=p["bg"],
        darkcolor=p["bg"],
        borderwidth=0,
        relief="flat",
        padding=(dp(9), dp(5)),
        font=fonts["body"],
        focusthickness=1,
        focuscolor=p["accent"],
    )
    style.map(
        "Ghost.TButton",
        background=[
            ("disabled", p["bg"]),
            ("pressed", p["surface_pressed"]),
            ("active", p["surface_hover"]),
        ],
        foreground=[
            ("disabled", p["disabled_fg"]),
            ("active", p["fg"]),
        ],
    )

    style.configure(
        "SurfaceGhost.TButton",
        background=p["surface"],
        foreground=p["fg"],
        bordercolor=p["surface"],
        lightcolor=p["surface"],
        darkcolor=p["surface"],
        borderwidth=0,
        relief="flat",
        padding=(dp(8), dp(4)),
        font=fonts["small"],
    )
    style.map(
        "SurfaceGhost.TButton",
        background=[
            ("disabled", p["surface"]),
            ("pressed", p["surface_pressed"]),
            ("active", p["surface_hover"]),
        ],
        foreground=[("disabled", p["disabled_fg"])],
    )

    # Filter pills (inactive & active capsule buttons)
    style.configure(
        "Pill.TButton",
        background=p["pill_bg"],
        foreground=p["fg_muted"],
        bordercolor=p["border"],
        lightcolor=p["pill_bg"],
        darkcolor=p["pill_bg"],
        borderwidth=1,
        relief="flat",
        padding=(dp(11), dp(4)),
        font=fonts["small"],
        focusthickness=1,
        focuscolor=p["accent"],
    )
    style.map(
        "Pill.TButton",
        background=[
            ("disabled", p["disabled_bg"]),
            ("pressed", p["surface_pressed"]),
            ("active", p["pill_hover"]),
        ],
        foreground=[
            ("disabled", p["disabled_fg"]),
            ("active", p["fg"]),
        ],
        bordercolor=[
            ("active", p["border_strong"]),
        ],
    )

    active_pill_fg = p["accent"] if not is_dark else p["fg"]
    style.configure(
        "ActivePill.TButton",
        background=p["accent_soft"],
        foreground=active_pill_fg,
        bordercolor=p["accent"],
        lightcolor=p["accent_soft"],
        darkcolor=p["accent_soft"],
        borderwidth=1,
        relief="solid",
        padding=(dp(11), dp(4)),
        font=fonts["small_bold"],
        focusthickness=1,
        focuscolor=p["accent"],
    )
    style.map(
        "ActivePill.TButton",
        background=[
            ("pressed", p["selection_bg"]),
            ("active", p["selection_bg"]),
        ],
        foreground=[
            ("active", active_pill_fg),
        ],
        bordercolor=[
            ("active", p["accent"]),
        ],
    )

    # Checkbutton / Radiobutton
    style.configure(
        "TCheckbutton",
        background=p["bg"],
        foreground=p["fg"],
        indicatorcolor=p["surface"],
        indicatorbackground=p["surface"],
        indicatorforeground=p["accent"],
        font=fonts["body"],
        padding=(dp(4), dp(2)),
    )
    style.map(
        "TCheckbutton",
        background=[("active", p["bg"])],
        foreground=[("disabled", p["disabled_fg"])],
        indicatorcolor=[
            ("selected", p["accent"]),
            ("active", p["surface_hover"]),
        ],
    )
    style.configure(
        "TRadiobutton",
        background=p["bg"],
        foreground=p["fg"],
        indicatorcolor=p["surface"],
        font=fonts["body"],
        padding=(dp(4), dp(2)),
    )
    style.map(
        "TRadiobutton",
        background=[("active", p["bg"])],
        foreground=[("disabled", p["disabled_fg"])],
        indicatorcolor=[("selected", p["accent"])],
    )

    # Entry & Combobox
    style.configure(
        "TEntry",
        fieldbackground=p["surface"],
        foreground=p["fg"],
        insertcolor=p["fg"],
        bordercolor=p["border_strong"],
        lightcolor=p["surface"],
        darkcolor=p["surface"],
        borderwidth=1,
        padding=(dp(8), dp(5)),
        font=fonts["body"],
    )
    style.map(
        "TEntry",
        bordercolor=[
            ("disabled", p["border"]),
            ("focus", p["accent"]),
            ("hover", p["fg_muted"]),
        ],
        fieldbackground=[("disabled", p["disabled_bg"])],
        foreground=[("disabled", p["disabled_fg"])],
    )

    style.configure(
        "TCombobox",
        fieldbackground=p["surface"],
        background=p["surface"],
        foreground=p["fg"],
        arrowcolor=p["fg_muted"],
        bordercolor=p["border_strong"],
        lightcolor=p["surface"],
        darkcolor=p["surface"],
        padding=(dp(8), dp(5)),
        font=fonts["body"],
    )
    style.map(
        "TCombobox",
        fieldbackground=[
            ("readonly", p["surface"]),
            ("disabled", p["disabled_bg"]),
        ],
        foreground=[("disabled", p["disabled_fg"])],
        bordercolor=[("focus", p["accent"])],
        arrowcolor=[("active", p["fg"]), ("disabled", p["disabled_fg"])],
    )

    # Treeview (clean flat border, generous DPI-scaled rowheight, smooth selection)
    try:
        style.layout(
            "Treeview",
            [("Treeview.treearea", {"sticky": "nswe"})],
        )
    except tk.TclError:
        pass

    style.configure(
        "Treeview",
        background=p["surface"],
        fieldbackground=p["surface"],
        foreground=p["fg"],
        bordercolor=p["border"],
        lightcolor=p["surface"],
        darkcolor=p["surface"],
        borderwidth=0,
        relief="flat",
        rowheight=dp(30),
        indent=dp(16),
        font=fonts["body"],
    )
    style.map(
        "Treeview",
        background=[("selected", p["selection_bg"])],
        foreground=[("selected", p["selection_fg"])],
    )

    style.configure(
        "Treeview.Heading",
        background=p["header_bg"],
        foreground=p["fg_muted"],
        bordercolor=p["border"],
        lightcolor=p["header_bg"],
        darkcolor=p["header_bg"],
        borderwidth=1,
        relief="flat",
        padding=(dp(8), dp(6)),
        font=fonts["small_bold"],
    )
    style.map(
        "Treeview.Heading",
        background=[
            ("pressed", p["surface_pressed"]),
            ("active", p["surface_hover"]),
        ],
        foreground=[
            ("active", p["fg"]),
            ("pressed", p["fg"]),
        ],
    )

    # Scrollbars (clean slim Win11-style thumb without dated grip lines)
    sb_width = dp(11)
    for sb_style in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(
            sb_style,
            background=p["scrollbar_thumb"],
            troughcolor=p["scrollbar_trough"],
            bordercolor=p["scrollbar_trough"],
            lightcolor=p["scrollbar_thumb"],
            darkcolor=p["scrollbar_thumb"],
            arrowcolor=p["fg_muted"],
            gripcount=0,
            borderwidth=0,
            relief="flat",
            width=sb_width,
            arrowsize=sb_width,
        )
        style.map(
            sb_style,
            background=[
                ("pressed", p["fg_muted"]),
                ("active", p["scrollbar_thumb_hover"]),
            ],
            arrowcolor=[
                ("active", p["fg"]),
                ("disabled", p["scrollbar_trough"]),
            ],
        )

    # Notebook & Tabs
    style.configure(
        "TNotebook",
        background=p["bg"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=0,
        tabmargins=(0, 0, 0, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=p["bg"],
        foreground=p["fg_muted"],
        bordercolor=p["border"],
        lightcolor=p["bg"],
        darkcolor=p["bg"],
        borderwidth=1,
        padding=(dp(14), dp(6)),
        font=fonts["small"],
        focuscolor=p["surface"],
    )
    style.map(
        "TNotebook.Tab",
        background=[
            ("selected", p["surface"]),
            ("active", p["surface_hover"]),
        ],
        foreground=[
            ("selected", p["fg"]),
            ("active", p["fg"]),
        ],
        expand=[("selected", (0, 0, 0, 0))],
    )

    # Progressbar
    for pb_style in ("TProgressbar", "Horizontal.TProgressbar", "Vertical.TProgressbar"):
        style.configure(
            pb_style,
            background=p["accent"],
            troughcolor=p["pill_bg"],
            bordercolor=p["pill_bg"],
            lightcolor=p["accent"],
            darkcolor=p["accent"],
            thickness=dp(6),
            borderwidth=0,
        )

    # Panedwindow & Separator
    style.configure("TPanedwindow", background=p["bg"])
    style.configure(
        "Sash",
        sashthickness=dp(6),
        sashpad=0,
        handlepad=0,
        handlesize=0,
        gripcount=0,
        background=p["bg"],
        bordercolor=p["border"],
        lightcolor=p["bg"],
        darkcolor=p["bg"],
    )
    style.configure("TSeparator", background=p["border"])

    # Labelframe (for dialogs/settings sections)
    style.configure(
        "TLabelframe",
        background=p["bg"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="solid",
    )
    style.configure(
        "TLabelframe.Label",
        background=p["bg"],
        foreground=p["fg_muted"],
        font=fonts["small_bold"],
    )

    apply_titlebar_theme(root, is_dark)
    apply_app_icon(root, p)

    return ThemeContext(
        mode=norm_mode,
        resolved_mode=resolved_mode,
        is_dark=is_dark,
        high_contrast=high_contrast,
        palette=p,
        scaler=dpi_scaler,
        style=style,
        fonts=fonts,
        ui_font=ui_font,
        mono_font=mono_font,
    )
