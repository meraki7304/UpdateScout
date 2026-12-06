# -*- coding: utf-8 -*-
"""Hardened WinGet provider, multilingual table/show/pin parsers, ARP & PE inspection.

Zero third-party dependencies — built strictly on the Python standard library
(`subprocess`, `unicodedata`, `winreg`, `ctypes`, `re`, `json`, `urllib.parse`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Callable
import unicodedata
import urllib.parse

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

from sofc.cache import AppStorage
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    Category,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    make_package_key,
)
from sofc.providers.github import _normalize_arch, extract_github_repo
from sofc.versioning import (
    compare_versions,
    is_major_upgrade,
    is_unknown_version,
    matches_concrete_version,
    parse_version,
)

WINGET_LIST_TIMEOUT = 150
WINGET_UPGRADE_TIMEOUT = 120
WINGET_SHOW_TIMEOUT = 60
WINGET_PIN_TIMEOUT = 30
MSIX_QUERY_TIMEOUT = 15
SHOW_CACHE_TTL_SECONDS = 24 * 60 * 60

# Benign WinGet exit codes indicating "no applicable updates / no matching packages".
_WINGET_BENIGN_EXIT_CODES: frozenset[int] = frozenset(
    {
        0,
        0x8A150014,
        -1978335212,  # signed 32-bit of 0x8A150014 (NO_APPLICABLE_INSTALLER)
        0x8A15002B,
        -1978335189,  # signed 32-bit of 0x8A15002B (UPDATE_NOT_APPLICABLE)
    }
)


# ---------------------------------------------------------------- Cancellable Subprocess

def run_command_cancellable(
    cmd: list[str],
    timeout: int = 120,
    token: CancellationToken | None = None,
) -> tuple[int, str, str]:
    """Execute `cmd` without a console window and support real-time cancellation.

    Uses `subprocess.Popen` + `CREATE_NO_WINDOW` (on Windows) + `token.track_process(proc)`.
    Returns `(returncode, stdout_text, stderr_text)` decoded as UTF-8 (`errors="replace"`).
    Raises `CancelledError` if `token` is cancelled before or during execution.
    """
    if token is not None:
        token.raise_if_cancelled("命令执行已取消")

    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    )
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    ctx = token.track_process(proc) if token is not None else nullcontext(proc)
    with ctx:
        try:
            out_bytes, err_bytes = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            if token is not None and token.is_cancelled:
                raise CancelledError("命令执行已取消")
            raise

    if token is not None and token.is_cancelled:
        raise CancelledError("命令执行已取消")

    stdout_text = (out_bytes or b"").decode("utf-8", errors="replace")
    stderr_text = (err_bytes or b"").decode("utf-8", errors="replace")
    return proc.returncode, stdout_text, stderr_text


# ---------------------------------------------------------------- Terminal & Width Helpers

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_SPINNER_ONLY_RE = re.compile(r"^[\s\-\\|/█▒░▓▄▀■]+$")


def _clean_terminal_lines(text: str) -> list[str]:
    """Strip ANSI escape sequences, BOM, and carriage-return spinner remnants."""
    if not text:
        return []
    normalized = _ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n")
    cleaned: list[str] = []
    for raw_line in normalized.split("\n"):
        if "\r" in raw_line:
            parts = raw_line.split("\r")
            if parts[-1] == "" and len(parts) >= 2:
                # Trailing CR (e.g. "line\r"): take preceding non-empty segment.
                line = parts[-2]
            else:
                line = parts[-1]
        else:
            line = raw_line
        line = line.replace("\ufeff", "")
        if _SPINNER_ONLY_RE.match(line) and line.strip() and not _is_separator_line(line):
            cleaned.append("")
            continue
        cleaned.append(line)
    return cleaned


def _char_width(ch: str) -> int:
    """Compute terminal display width matching WinGet's column alignment.

    Zero-width combining/format/control characters (`Mn`, `Me`, `Cf`, `Cc`) have
    width 0; East Asian Wide/Fullwidth (`W`, `F`) have width 2; others have 1.
    """
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf", "Cc"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(s: str) -> int:
    return sum(_char_width(ch) for ch in s)


def _take_field(line: str, start: int, end: int | None) -> str:
    """Slice a fixed-display-width column while keeping combining marks attached."""
    chars: list[str] = []
    pos = 0
    prev_in_range = False
    for ch in line:
        w = _char_width(ch)
        if w == 0:
            if prev_in_range and ch != "\ufeff":
                chars.append(ch)
            continue
        in_range = pos >= start and (end is None or pos < end)
        if in_range:
            chars.append(ch)
        prev_in_range = in_range
        pos += w
    return "".join(chars).strip()


def _is_separator_line(line: str) -> bool:
    stripped = line.strip()
    if len(stripped) < 5:
        return False
    chars = set(stripped)
    if not chars.issubset({"-", "─", " "}):
        return False
    dash_count = stripped.count("-") + stripped.count("─")
    return dash_count >= 5


# ---------------------------------------------------------------- WinGet List / Upgrade / Pin Parsers

@dataclass
class WinGetRawRow:
    """Single row parsed from `winget list` or `winget upgrade` output."""

    name: str
    id: str
    installed: str
    available: str = ""
    source: str = ""


# Multilingual header token dictionaries (matched case-insensitively left-to-right).
_LIST_HEADER_LOCALES: tuple[dict[str, tuple[str, ...]], ...] = (
    # Simplified Chinese
    {
        "name": ("名称",),
        "id": ("ID",),
        "installed": ("版本",),
        "available": ("可用", "可用版本"),
        "source": ("源",),
    },
    # Traditional Chinese
    {
        "name": ("名稱",),
        "id": ("識別碼", "ID"),
        "installed": ("版本",),
        "available": ("可用", "可用版本"),
        "source": ("來源", "源"),
    },
    # English (handles "Id" and "ID")
    {
        "name": ("Name",),
        "id": ("Id", "ID"),
        "installed": ("Version",),
        "available": ("Available",),
        "source": ("Source",),
    },
    # Japanese
    {
        "name": ("名前",),
        "id": ("ID",),
        "installed": ("バージョン",),
        "available": ("利用可能",),
        "source": ("ソース",),
    },
    # Korean
    {
        "name": ("이름",),
        "id": ("ID",),
        "installed": ("버전",),
        "available": ("사용 가능",),
        "source": ("원본",),
    },
    # German
    {
        "name": ("Name",),
        "id": ("ID", "Id"),
        "installed": ("Version",),
        "available": ("Verfügbar",),
        "source": ("Quelle",),
    },
    # French
    {
        "name": ("Nom",),
        "id": ("ID", "Id"),
        "installed": ("Version",),
        "available": ("Disponible",),
        "source": ("Source",),
    },
)

# Footer / summary lines emitted after WinGet tables; encountering any of these
# MUST terminate table parsing immediately so prose is never misparsed as a row.
_FOOTER_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Simplified / Traditional Chinese summaries
    re.compile(r"^有\s*\d+\s*[个個]\s*(?:程序包|套件|应用|應用|软件|軟體|升级|升級)"),
    re.compile(r"^\d+\s*[个個]\s*(?:升级|升級|更新|程序包|套件)"),
    re.compile(r"^以下(?:程序包|套件|软[件體])"),
    re.compile(r"^(?:未找到|找不到|没有|沒有).*(?:程序包|套件|升级|升級|更新|固定|釘選)"),
    re.compile(r"^使用\s+['\"`-]*--"),
    re.compile(r"^使用\s+['\"`]*winget\b", re.IGNORECASE),
    re.compile(r"^已省略\s*\d+"),
    re.compile(r"^当前没有配置任何固定"),
    re.compile(r"^目前未設定任何釘選"),
    # English summaries
    re.compile(
        r"^\d+\s+(?:upgrades?\s+available|package(?:\(s\)|s)?\s+(?:have|has|are|with|cannot|require))\b",
        re.IGNORECASE,
    ),
    re.compile(r"^The following packages\b", re.IGNORECASE),
    re.compile(
        r"^No\s+(?:installed\s+package|applicable\s+update|available\s+upgrade|package\s+found)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^There are no pins configured\b", re.IGNORECASE),
    re.compile(r"^(?:Use|Using)\s+(?:the\s+)?['\"`-]*winget\b", re.IGNORECASE),
    re.compile(r"^(?:Use|Using)\s+--include-unknown\b", re.IGNORECASE),
    re.compile(r"^\d+\s+more\s+packages?\b", re.IGNORECASE),
)


def _is_footer_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    for pat in _FOOTER_PATTERNS:
        if pat.search(stripped):
            return True
    # Guard against localized sentence-style footers referencing winget CLI options.
    if "--include-unknown" in stripped or "winget pin" in stripped.lower():
        return True
    return False


def _match_header_line(line: str) -> list[tuple[str, int]] | None:
    """Match a WinGet table header line case-insensitively and return `(col, start_width)`."""
    if not line.strip():
        return None
    for locale in _LIST_HEADER_LOCALES:
        matched_cols: list[tuple[str, int]] = []
        search_from = 0
        ok = True
        for col_name in ("name", "id", "installed"):
            found: tuple[int, int] | None = None
            for word in locale[col_name]:
                m = re.search(
                    rf"(?:^|\s)({re.escape(word)})(?:\s|$)",
                    line[search_from:],
                    re.IGNORECASE,
                )
                if m:
                    found = (search_from + m.start(1), search_from + m.end(1))
                    break
            if found is None:
                ok = False
                break
            matched_cols.append((col_name, _display_width(line[: found[0]])))
            search_from = found[1]
        if not ok:
            continue

        # Optional columns (`available`, `source`) — support both 4-column and 5-column tables.
        for opt_col in ("available", "source"):
            for word in locale[opt_col]:
                m = re.search(
                    rf"(?:^|\s)({re.escape(word)})(?:\s|$)",
                    line[search_from:],
                    re.IGNORECASE,
                )
                if m:
                    char_start = search_from + m.start(1)
                    matched_cols.append((opt_col, _display_width(line[:char_start])))
                    search_from = search_from + m.end(1)
                    break

        return matched_cols
    return None


def _find_table_header(lines: list[str]) -> tuple[int, list[tuple[str, int]]] | None:
    for i, line in enumerate(lines):
        cols = _match_header_line(line)
        if cols is None:
            continue
        # Confirm the next line is a dashed separator so prose never matches as a header.
        if i + 1 < len(lines) and _is_separator_line(lines[i + 1]):
            return i, cols
    return None


def parse_list_output(text: str) -> list[WinGetRawRow]:
    """Parse `winget list` / `winget upgrade` tabular output into `WinGetRawRow`s.

    Fixes:
      - 4-column (no `Available` column) and 5-column tables
      - Case-insensitive multilingual headers (English `Id`, zh-CN, zh-TW, etc.)
      - Accurate East Asian width + zero-width combining/format characters
      - Stripping ANSI escape sequences and `\\r` spinner remnants
      - Immediate termination on summary/footer lines so footnotes never become rows
    """
    lines = _clean_terminal_lines(text)
    header_info = _find_table_header(lines)
    if header_info is None:
        return []

    header_idx, cols = header_info
    results: list[WinGetRawRow] = []

    for line in lines[header_idx + 2 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if _is_separator_line(line):
            continue
        if _is_footer_line(line):
            break

        field_map: dict[str, str] = {}
        for idx, (col_name, start_pos) in enumerate(cols):
            end_pos = cols[idx + 1][1] if idx + 1 < len(cols) else None
            field_map[col_name] = _take_field(line, start_pos, end_pos)

        name = field_map.get("name", "")
        pkg_id = field_map.get("id", "")
        installed = field_map.get("installed", "")
        available = field_map.get("available", "")
        source = field_map.get("source", "")

        if not name or not pkg_id or not installed:
            continue
        # Defensive check: real WinGet IDs / versions never contain Chinese full stops or CLI flags.
        if "。" in pkg_id or "。" in installed or "--" in pkg_id:
            break

        results.append(
            WinGetRawRow(
                name=name,
                id=pkg_id,
                installed=installed,
                available=available,
                source=source,
            )
        )

    return results


def parse_pin_list_output(text: str) -> set[str]:
    """Parse `winget pin list` output and return the set of pinned package IDs."""
    lines = _clean_terminal_lines(text)
    header_info = _find_table_header(lines)
    if header_info is None:
        return set()

    header_idx, cols = header_info
    col_dict = {name: idx for idx, (name, _) in enumerate(cols)}
    if "id" not in col_dict or "installed" not in col_dict:
        return set()

    id_idx = col_dict["id"]
    id_start = cols[id_idx][1]
    id_end = cols[id_idx + 1][1] if id_idx + 1 < len(cols) else None

    pinned: set[str] = set()
    for line in lines[header_idx + 2 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if _is_separator_line(line):
            continue
        if _is_footer_line(line):
            break
        pkg_id = _take_field(line, id_start, id_end)
        if pkg_id and "。" not in pkg_id and "--" not in pkg_id:
            pinned.add(pkg_id)

    return pinned


# ---------------------------------------------------------------- WinGet Show Parser

@dataclass
class WinGetShowInfo:
    """Structured metadata extracted from `winget show --id <id> --exact`."""

    publisher: str = ""
    homepage: str = ""
    package_url: str = ""
    release_notes: str = ""
    release_notes_url: str = ""
    installer_url: str = ""
    installer_sha256: str = ""
    installer_type: str = ""
    scope: str = ""
    github_repo: str = ""
    version: str = ""
    architecture: str = ""


_SHOW_PUBLISHER_RE = re.compile(
    r"^(?:发布者|發行者|Publisher)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_SHOW_PUBLISHER_URL_RE = re.compile(
    r"^(?:发布者|發行者|Publisher)\s*URL\s*[:：]\s*(\S+)",
    re.IGNORECASE,
)
_SHOW_HOMEPAGE_RE = re.compile(
    r"^(?:主页|主頁|首頁|Homepage)\s*[:：]\s*(\S+)",
    re.IGNORECASE,
)
_SHOW_PACKAGE_URL_RE = re.compile(
    r"^(?:(?:程序)?包|套件|封裝|Package)\s*URL\s*[:：]\s*(\S+)",
    re.IGNORECASE,
)
_SHOW_NOTES_URL_RE = re.compile(
    r"^(?:发行说明|發行說明|版本資訊|Release\s*Notes)\s*URL\s*[:：]\s*(\S+)",
    re.IGNORECASE,
)
_SHOW_NOTES_RE = re.compile(
    r"^(?:发行说明|發行說明|版本資訊|Release\s*Notes)\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
_SHOW_INSTALLER_URL_RE = re.compile(
    r"^(?:安装程序|安裝程式|Installer)\s*URL\s*[:：]\s*(\S+)",
    re.IGNORECASE,
)
_SHOW_INSTALLER_SHA256_RE = re.compile(
    r"^(?:安装程序|安裝程式|Installer)\s*(?:SHA256|Hash)\s*[:：]\s*([0-9a-fA-F]{64})",
    re.IGNORECASE,
)
_SHOW_INSTALLER_TYPE_RE = re.compile(
    r"^(?:安装(?:程序)?类型|安裝(?:程式)?類型|Installer\s*Type)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_SHOW_SCOPE_RE = re.compile(
    r"^(?:(?:安装)?范围|(?:安裝)?範圍|(?:Install\s*)?Scope)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
# Top-level (column-0) field marker that terminates multi-line Release Notes.
_TOP_LEVEL_FIELD_RE = re.compile(
    r"^[A-Za-z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff /_-]{0,42}\s*[:：]"
)


def _github_installer_repo(info: WinGetShowInfo) -> str:
    """Use a direct Windows installer in the same GitHub Releases repo as evidence."""
    try:
        url = urllib.parse.urlsplit(info.installer_url)
    except ValueError:
        return ""
    parts = url.path.split("/")
    if (
        url.scheme.lower() == "https"
        and url.netloc.lower() == "github.com"
        and len(parts) >= 7
        and parts[3:5] == ["releases", "download"]
        and parts[-1].lower().endswith((".exe", ".msi", ".msix", ".msixbundle"))
    ):
        repo = extract_github_repo(info.installer_url)
        if repo and repo.casefold() == info.github_repo.casefold():
            return repo
    return ""


def parse_show_output(text: str) -> WinGetShowInfo:
    """Parse `winget show` output into `WinGetShowInfo`.

    Supports:
      - Inline single-line `发行说明: xxx` / `Release Notes: xxx` (case-insensitive)
      - Multi-paragraph release notes containing blank lines (stays in `in_notes`
        until a top-level `Key:` field appears at column 0)
      - Multilingual zh-CN / zh-TW / en-US fields and GitHub repo auto-extraction
    """
    info = WinGetShowInfo()
    publisher_url = ""
    notes_lines: list[str] = []
    notes_base_indent: int | None = None
    in_notes = False

    for line in _clean_terminal_lines(text):
        stripped = line.strip()

        if in_notes:
            if not stripped:
                # Preserve blank lines inside multi-paragraph release notes.
                notes_lines.append("")
                continue
            if line[:1] in (" ", "\t"):
                expanded = line.expandtabs(2)
                indent = len(expanded) - len(expanded.lstrip(" "))
                if notes_base_indent is None:
                    notes_base_indent = indent
                cut = min(indent, notes_base_indent)
                notes_lines.append(expanded[cut:].rstrip())
                continue
            # Non-indented, non-blank line: terminate notes when a top-level Key: starts.
            if _TOP_LEVEL_FIELD_RE.match(line):
                in_notes = False
            else:
                notes_lines.append(stripped)
                continue

        if not stripped:
            continue

        # Check Release Notes URL BEFORE Release Notes so "Release Notes Url:" isn't misread.
        m = _SHOW_NOTES_URL_RE.match(stripped)
        if m:
            if not info.release_notes_url:
                info.release_notes_url = m.group(1).strip()
            continue

        if not notes_lines:
            m = _SHOW_NOTES_RE.match(stripped)
            if m and not line[:1] in (" ", "\t"):
                in_notes = True
                inline_val = m.group(1).strip()
                if inline_val:
                    notes_lines.append(inline_val)
                continue

        m = _SHOW_PUBLISHER_URL_RE.match(stripped)
        if m:
            if not publisher_url:
                publisher_url = m.group(1).strip()
            continue

        m = _SHOW_PUBLISHER_RE.match(stripped)
        if m:
            if not info.publisher:
                info.publisher = m.group(1).strip()
            continue

        m = _SHOW_HOMEPAGE_RE.match(stripped)
        if m:
            if not info.homepage:
                info.homepage = m.group(1).strip()
            continue

        m = _SHOW_PACKAGE_URL_RE.match(stripped)
        if m:
            if not info.package_url:
                info.package_url = m.group(1).strip()
            continue

        m = re.match(r"^(?:Version|版本)\s*[:：]\s*(\S+)", stripped, re.IGNORECASE)
        if m and not info.version:
            info.version = m.group(1)
            continue

        m = re.match(r"^(?:Architecture|体系结构|架构|架構)\s*[:：]\s*(\S+)", stripped, re.IGNORECASE)
        if m and not info.architecture:
            info.architecture = m.group(1).lower()
            continue

        m = _SHOW_INSTALLER_URL_RE.match(stripped)
        if m:
            if not info.installer_url:
                info.installer_url = m.group(1).strip()
            continue

        m = _SHOW_INSTALLER_SHA256_RE.match(stripped)
        if m:
            if not info.installer_sha256:
                info.installer_sha256 = m.group(1).strip().lower()
            continue

        m = _SHOW_INSTALLER_TYPE_RE.match(stripped)
        if m:
            if not info.installer_type:
                info.installer_type = m.group(1).strip()
            continue

        m = _SHOW_SCOPE_RE.match(stripped)
        if m:
            if not info.scope:
                info.scope = m.group(1).strip()
            continue

    while notes_lines and not notes_lines[0].strip():
        notes_lines.pop(0)
    while notes_lines and not notes_lines[-1].strip():
        notes_lines.pop()
    info.release_notes = "\n".join(notes_lines)

    for candidate_url in (
        info.release_notes_url,
        info.package_url,
        info.installer_url,
        info.homepage,
        publisher_url,
    ):
        repo = extract_github_repo(candidate_url)
        if repo:
            info.github_repo = repo
            break

    return info


# ---------------------------------------------------------------- Windows ARP Registry Reader

@dataclass
class ArpEntry:
    """Installed software entry read directly from Windows Uninstall registry keys."""

    display_name: str
    display_version: str = ""
    publisher: str = ""
    install_location: str = ""
    uninstall_string: str = ""
    url_info_about: str = ""
    system_component: bool = False
    key_name: str = ""
    scope_prefix: str = ""


def _reg_query_str(key: Any, value_name: str) -> str:
    if winreg is None:
        return ""
    try:
        val, _ = winreg.QueryValueEx(key, value_name)
    except OSError:
        return ""
    if isinstance(val, str):
        return val.strip().strip("\x00").strip()
    return str(val).strip() if val is not None else ""


def _reg_query_int(key: Any, value_name: str) -> int:
    if winreg is None:
        return 0
    try:
        val, _ = winreg.QueryValueEx(key, value_name)
    except OSError:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def read_arp_entries() -> list[ArpEntry]:
    """Read 32-bit and 64-bit HKLM/HKCU Uninstall entries via stdlib `winreg`."""
    if winreg is None or os.name != "nt":
        return []

    subpath = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    views = (
        ("HKLM64", r"Machine\X64", winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_64KEY),
        ("HKLM32", r"Machine\X86", winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_32KEY),
        ("HKCU64", r"User\X64", winreg.HKEY_CURRENT_USER, winreg.KEY_READ | winreg.KEY_WOW64_64KEY),
        ("HKCU32", r"User\X86", winreg.HKEY_CURRENT_USER, winreg.KEY_READ | winreg.KEY_WOW64_32KEY),
    )

    entries: list[ArpEntry] = []
    seen_hkcu: set[str] = set()

    for label, scope_prefix, hive, flags in views:
        try:
            root_key = winreg.OpenKey(hive, subpath, 0, flags)
        except OSError:
            continue
        with root_key:
            try:
                subkey_count, _, _ = winreg.QueryInfoKey(root_key)
            except OSError:
                continue
            for idx in range(subkey_count):
                try:
                    sub_name = winreg.EnumKey(root_key, idx)
                except OSError:
                    break
                if label.startswith("HKCU"):
                    low_sub = sub_name.lower()
                    if low_sub in seen_hkcu:
                        continue
                    seen_hkcu.add(low_sub)
                try:
                    sub_key = winreg.OpenKey(root_key, sub_name, 0, winreg.KEY_READ)
                except OSError:
                    continue
                with sub_key:
                    display_name = _reg_query_str(sub_key, "DisplayName")
                    if not display_name:
                        continue
                    display_version = _reg_query_str(sub_key, "DisplayVersion")
                    publisher = _reg_query_str(sub_key, "Publisher")
                    install_location = _reg_query_str(sub_key, "InstallLocation")
                    uninstall_string = (
                        _reg_query_str(sub_key, "UninstallString")
                        or _reg_query_str(sub_key, "QuietUninstallString")
                    )
                    url_info_about = (
                        _reg_query_str(sub_key, "URLInfoAbout")
                        or _reg_query_str(sub_key, "URLUpdateInfo")
                        or _reg_query_str(sub_key, "HelpLink")
                    )
                    sys_comp = _reg_query_int(sub_key, "SystemComponent") == 1
                    entries.append(
                        ArpEntry(
                            display_name=display_name,
                            display_version=display_version,
                            publisher=publisher,
                            install_location=install_location,
                            uninstall_string=uninstall_string,
                            url_info_about=url_info_about,
                            system_component=sys_comp,
                            key_name=sub_name,
                            scope_prefix=scope_prefix,
                        )
                    )
    return entries


# ---------------------------------------------------------------- PE Version Info (ctypes version.dll)

class _VSFixedFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.c_uint32),
        ("dwStrucVersion", ctypes.c_uint32),
        ("dwFileVersionMS", ctypes.c_uint32),
        ("dwFileVersionLS", ctypes.c_uint32),
        ("dwProductVersionMS", ctypes.c_uint32),
        ("dwProductVersionLS", ctypes.c_uint32),
        ("dwFileFlagsMask", ctypes.c_uint32),
        ("dwFileFlags", ctypes.c_uint32),
        ("dwFileOS", ctypes.c_uint32),
        ("dwFileType", ctypes.c_uint32),
        ("dwFileSubtype", ctypes.c_uint32),
        ("dwFileDateMS", ctypes.c_uint32),
        ("dwFileDateLS", ctypes.c_uint32),
    ]


def _format_fixed_version(ms: int, ls: int) -> str:
    parts = ((ms >> 16) & 0xFFFF, ms & 0xFFFF, (ls >> 16) & 0xFFFF, ls & 0xFFFF)
    if parts == (0, 0, 0, 0):
        return ""
    return ".".join(str(p) for p in parts)


def _is_usable_pe_version(ver: str) -> bool:
    s = (ver or "").strip()
    if not s or is_unknown_version(s):
        return False
    parsed = parse_version(s)
    if parsed is None:
        return False
    return any(seg > 0 for seg in parsed.release)


def read_pe_version_info(exe_path: str | Path) -> tuple[str, str]:
    """Read `(FileVersion/ProductVersion, CompanyName)` from a Windows PE executable.

    Uses pure standard library `ctypes` against `version.dll`. Never raises;
    returns `("", "")` on non-Windows OS, missing files, or missing resources.
    """
    if os.name != "nt":
        return "", ""
    try:
        path_obj = Path(exe_path)
        if not path_obj.is_file():
            return "", ""
        path_str = str(path_obj)

        from ctypes import wintypes

        version_dll = ctypes.WinDLL("version", use_last_error=True)

        get_size = version_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = version_dll.GetFileVersionInfoW
        get_info.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        get_info.restype = wintypes.BOOL

        ver_query = version_dll.VerQueryValueW
        ver_query.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        ver_query.restype = wintypes.BOOL

        handle = wintypes.DWORD(0)
        size = int(get_size(path_str, ctypes.byref(handle)))
        if size <= 0:
            return "", ""

        buf = ctypes.create_string_buffer(size)
        if not get_info(path_str, 0, size, buf):
            return "", ""

        # Collect translation (lang, codepage) pairs plus common Windows defaults.
        translations: list[tuple[int, int]] = []
        ptr = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if ver_query(buf, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)):
            if ptr.value and length.value >= 4:
                pair_count = length.value // 4
                arr = (ctypes.c_uint16 * (pair_count * 2)).from_address(ptr.value)
                for idx in range(0, pair_count * 2, 2):
                    translations.append((int(arr[idx]), int(arr[idx + 1])))

        for fallback_pair in (
            (0x0409, 0x04B0),  # en-US Unicode
            (0x0409, 0x04E4),  # en-US Windows-1252
            (0x0804, 0x04B0),  # zh-CN Unicode
            (0x0000, 0x04B0),  # Neutral Unicode
        ):
            if fallback_pair not in translations:
                translations.append(fallback_pair)

        def _query_str(lang: int, cp: int, field_name: str) -> str:
            sub_block = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{field_name}"
            val_ptr = ctypes.c_void_p()
            val_len = wintypes.UINT(0)
            if ver_query(buf, sub_block, ctypes.byref(val_ptr), ctypes.byref(val_len)):
                if val_ptr.value and val_len.value > 0:
                    text = ctypes.wstring_at(val_ptr.value, val_len.value)
                    return text.split("\x00", 1)[0].strip()
            return ""

        file_ver = ""
        prod_ver = ""
        company = ""

        for lang, cp in translations:
            if not file_ver:
                file_ver = _query_str(lang, cp, "FileVersion")
            if not prod_ver:
                prod_ver = _query_str(lang, cp, "ProductVersion")
            if not company:
                company = _query_str(lang, cp, "CompanyName")
            if (_is_usable_pe_version(file_ver) or _is_usable_pe_version(prod_ver)) and company:
                break

        chosen_ver = ""
        if _is_usable_pe_version(prod_ver) and not _is_usable_pe_version(file_ver):
            chosen_ver = prod_ver
        elif _is_usable_pe_version(file_ver):
            chosen_ver = file_ver
        elif _is_usable_pe_version(prod_ver):
            chosen_ver = prod_ver
        else:
            # Fallback to binary VS_FIXEDFILEINFO header.
            fixed_ptr = ctypes.c_void_p()
            fixed_len = wintypes.UINT(0)
            if ver_query(buf, "\\", ctypes.byref(fixed_ptr), ctypes.byref(fixed_len)):
                if fixed_ptr.value and fixed_len.value >= ctypes.sizeof(_VSFixedFileInfo):
                    ffi = _VSFixedFileInfo.from_address(fixed_ptr.value)
                    if ffi.dwSignature == 0xFEEF04BD:
                        chosen_ver = (
                            _format_fixed_version(ffi.dwFileVersionMS, ffi.dwFileVersionLS)
                            or _format_fixed_version(ffi.dwProductVersionMS, ffi.dwProductVersionLS)
                        )
            if not chosen_ver:
                chosen_ver = file_ver or prod_ver

        return chosen_ver.strip(), company.strip()
    except Exception:
        return "", ""


# ---------------------------------------------------------------- MSIX Classification

_MSIX_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[._\-\\])VCLibs(?:[._\-]|$)", re.IGNORECASE),
    re.compile(r"WindowsAppRuntime|WinAppRuntime", re.IGNORECASE),
    re.compile(
        r"ShellExtension|ShareTarget|NarratorExtension|ContextMenu|SparseApp",
        re.IGNORECASE,
    ),
    re.compile(
        r"UI\.Xaml|(?:DotNet|NET)\.Native(?:\.(?:Runtime|Framework))?|DirectXRuntime",
        re.IGNORECASE,
    ),
    re.compile(r"LanguageExperiencePack|LocalExperiencePack", re.IGNORECASE),
    re.compile(r"Services\.Store\.Engagement|Advertising\.Xaml", re.IGNORECASE),
    re.compile(r"WidgetsPlatformRuntime|WebExperience|CrossDevice", re.IGNORECASE),
    re.compile(
        r"(?:HEIF|HEVC|AV1|VP9|AVC(?:Encoder)?|Webp|WebMedia|RawImage|MPEG2)(?:Image|Video|Media)?Extensions?",
        re.IGNORECASE,
    ),
    re.compile(
        r"QQExtension|WeixinShare|WeChatShare|LegionZoneExt",
        re.IGNORECASE,
    ),
    re.compile(
        r"Office\.(?:ActionsServer|PushNotificationUtility)|OfficePushNotificationUtility",
        re.IGNORECASE,
    ),
    re.compile(
        r"^Microsoft\.(?:DesktopAppInstaller|StorePurchaseApp|SecHealthUI|AAD\.BrokerPlugin|"
        r"AccountsControl|AsyncTextService|BioEnrollment|CredDialogHost|ECApp|LockApp|"
        r"MicrosoftEdgeDevToolsClient|Win32WebViewHost|Windows\.Apprep|"
        r"XboxIdentityProvider|XboxSpeechToTextOverlay|XboxGamingOverlay|"
        r"GamingServices|Winget\.Source)",
        re.IGNORECASE,
    ),
)


def _extract_msix_identifiers(pkg_id: str) -> tuple[str, str, str]:
    """From `MSIX\\Name_Ver_Arch_Res_PubId`, return `(full_name, family_name, pkg_name)`."""
    raw = pkg_id
    if raw.upper().startswith("MSIX\\"):
        raw = raw[5:]
    parts = raw.split("_")
    pkg_name = parts[0] if parts else raw
    family_name = f"{parts[0]}_{parts[-1]}" if len(parts) >= 2 and parts[-1] else raw
    return raw, family_name, pkg_name


def is_msix_noise_package(
    pkg_id: str,
    name: str = "",
    appx_info: dict[str, Any] | None = None,
) -> bool:
    """Return True if an MSIX entry is a framework, resource, or system extension noise item."""
    if appx_info:
        if bool(appx_info.get("IsFramework")) or bool(appx_info.get("IsResourcePackage")):
            return True
    full_name, family_name, pkg_name = _extract_msix_identifiers(pkg_id)
    for text in (pkg_name, family_name, full_name, name):
        if not text:
            continue
        for pat in _MSIX_NOISE_PATTERNS:
            if pat.search(text):
                return True
    return False


def classify_msix_packages(
    token: CancellationToken | None = None,
) -> dict[str, dict[str, Any]]:
    """Query read-only `Get-AppxPackage` metadata (15s timeout, degrades to `{}`).

    Returns a mapping keyed by `PackageFamilyName` (and `PackageFullName`) to
    dicts containing `IsFramework`, `IsResourcePackage`, `SignatureKind`,
    `PackageFamilyName`, `PackageFullName`, and `Name`.
    """
    if os.name != "nt":
        return {}
    if token is not None and token.is_cancelled:
        raise CancelledError("MSIX 检测已取消")

    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-AppxPackage | "
        "Select-Object Name,PackageFullName,PackageFamilyName,IsFramework,IsResourcePackage,SignatureKind | "
        "ConvertTo-Json -Compress"
    )
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_script,
    ]
    try:
        rc, stdout_text, _ = run_command_cancellable(
            cmd,
            timeout=MSIX_QUERY_TIMEOUT,
            token=token,
        )
    except CancelledError:
        raise
    except Exception:
        return {}

    if rc != 0 or not stdout_text.strip():
        return {}

    try:
        raw_data = json.loads(stdout_text)
    except ValueError:
        return {}

    records = [raw_data] if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else [])
    result: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        family = str(rec.get("PackageFamilyName") or "").strip()
        full = str(rec.get("PackageFullName") or "").strip()
        name = str(rec.get("Name") or "").strip()
        entry = {
            "Name": name,
            "PackageFullName": full,
            "PackageFamilyName": family,
            "IsFramework": bool(rec.get("IsFramework", False)),
            "IsResourcePackage": bool(rec.get("IsResourcePackage", False)),
            "SignatureKind": str(rec.get("SignatureKind") or ""),
        }
        if family:
            result[family] = entry
        if full and full != family:
            result[full] = entry
    return result


# ---------------------------------------------------------------- Publisher Conflict Detection

_PUBLISHER_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "未知",
        "n/a",
        "na",
        "none",
        "null",
        "-",
        "—",
    }
)

_PUBLISHER_STOPWORDS: frozenset[str] = frozenset(
    {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "llc",
        "llp",
        "ltd",
        "limited",
        "co",
        "company",
        "software",
        "technologies",
        "technology",
        "tech",
        "studio",
        "studios",
        "lab",
        "labs",
        "project",
        "projects",
        "foundation",
        "community",
        "team",
        "developers",
        "developer",
        "development",
        "dev",
        "org",
        "gmbh",
        "ag",
        "bv",
        "nv",
        "sas",
        "sarl",
        "srl",
        "sro",
        "ab",
        "oy",
        "kk",
        "pte",
        "pty",
        "plc",
        "holdings",
        "holding",
        "group",
        "international",
        "intl",
        "solutions",
        "systems",
        "services",
        "digital",
        "interactive",
        "entertainment",
        "media",
        "open",
        "source",
        "the",
        "and",
        "of",
        "com",
        "net",
        "io",
        "app",
        "cn",
        "www",
        "s",
        "r",
        "o",
        "z",
    }
)

_CJK_CORP_SUFFIX_RE = re.compile(
    r"(?:网络科技有限公司|信息科技有限公司|电子科技有限公司|科技有限公司|软件有限公司|"
    r"有限责任公司|股份有限公司|有限公司|科技|软件|工作室|团队|研发中心)$"
)
_PUB_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def _normalize_publisher(pub: str) -> tuple[set[str], str]:
    """Normalize a publisher name into `(core_tokens, compact_core_string)`."""
    if not isinstance(pub, str):
        return set(), ""
    s = pub.strip().lower()
    if not s or s in _PUBLISHER_PLACEHOLDERS:
        return set(), ""

    # Strip scheme if someone put a URL as publisher
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0]

    # Strip common Chinese corporate suffixes iteratively
    for _ in range(2):
        updated = _CJK_CORP_SUFFIX_RE.sub("", s).strip()
        if not updated or updated == s:
            break
        s = updated

    raw_tokens = _PUB_TOKEN_RE.findall(s)
    core_tokens = [tok for tok in raw_tokens if tok not in _PUBLISHER_STOPWORDS]
    if not core_tokens:
        core_tokens = raw_tokens
    return set(core_tokens), "".join(core_tokens)


def publishers_conflict(local_pub: str, winget_pub: str) -> bool:
    """Return True if local and winget publishers are both known and conflict.

    Ignores case, punctuation, and generic corporate suffixes (`Inc`, `Corp`,
    `Corporation`, `LLC`, `Ltd`, `Co`, `Software`, `Technologies`, `tech`, etc.).
    Returns False when either side is empty/unknown or shares a meaningful root.
    """
    local_tokens, local_compact = _normalize_publisher(local_pub)
    winget_tokens, winget_compact = _normalize_publisher(winget_pub)

    if not local_tokens or not winget_tokens:
        return False

    # Direct shared meaningful token (e.g. "Microsoft Corporation" vs "Microsoft").
    if local_tokens & winget_tokens:
        return False

    # Compact containment for compound identifiers (e.g. "Clash Verge Rev" vs "ClashVergeRev").
    shorter = min(len(local_compact), len(winget_compact))
    if shorter >= 4 and (local_compact in winget_compact or winget_compact in local_compact):
        return False

    return True


# ---------------------------------------------------------------- Classification Helpers

_JETBRAINS_TOOLBOX_NAMES: tuple[str, ...] = (
    "intellij idea",
    "pycharm",
    "webstorm",
    "clion",
    "goland",
    "rider",
    "datagrip",
    "phpstorm",
    "rubymine",
    "rustrover",
    "fleet",
    "aqua",
    "jetbrains toolbox",
)

_SELF_MANAGED_RULES: tuple[tuple[re.Pattern[str], str, str, Category | None], ...] = (
    (
        re.compile(r"\bgoogle chrome\b", re.IGNORECASE),
        "self",
        "Google Chrome 自带后台自动更新，请在「帮助 → 关于 Google Chrome」查看",
        Category.DESKTOP,
    ),
    (
        re.compile(r"\bmicrosoft edge\b", re.IGNORECASE),
        "self",
        "Microsoft Edge 自带自动更新，请在「设置 → 关于 Microsoft Edge」查看",
        Category.DESKTOP,
    ),
    (
        re.compile(r"\bmicrosoft (?:365|office)\b", re.IGNORECASE),
        "self",
        "Microsoft 365 / Office 由内置即点即用服务自动维护，请在应用内「账户 → 更新选项」升级",
        Category.DESKTOP,
    ),
    (
        re.compile(r"^steam$", re.IGNORECASE),
        "self",
        "Steam 客户端会自动更新，无需通过 winget 覆盖",
        Category.DESKTOP,
    ),
    (
        re.compile(r"\bvisual studio\s+\d{4}\b|\bvisual studio build tools\b", re.IGNORECASE),
        "self",
        "请通过 Visual Studio Installer 更新",
        Category.DEV_ENV,
    ),
    (
        re.compile(r"\b(?:discord|spotify|battle\.net|epic games launcher|riot client)\b", re.IGNORECASE),
        "self",
        "该应用由内置更新器自动维护",
        Category.DESKTOP,
    ),
    (
        re.compile(r"\b(?:wechat|微信|qq|feishu|飞书|dingtalk|钉钉|wps office)\b", re.IGNORECASE),
        "self",
        "该应用由内置更新机制维护，请在应用内检查更新",
        Category.DESKTOP,
    ),
)

_SYSTEM_ID_OR_NAME_RE = re.compile(
    r"(?:Microsoft\.VCRedist|Visual C\+\+.*Redistributable|"
    r"Windows\s+(?:SDK|Driver|Assessment|Software Development Kit)|"
    r"Vulkan\s+Run\s*Time|DirectX|Microsoft\.EdgeWebView2Runtime|"
    r"WebView2\s+Runtime|Update\s+Health\s+Tools)",
    re.IGNORECASE,
)

_DEV_ENV_RE = re.compile(
    r"(?:Nvidia\.CUDA|\bCUDA\s+Toolkit\b|Git\.Git|\bGit\b|"
    r"Python\.Python|OpenJS\.NodeJS|\bNode\.js\b|"
    r"EclipseAdoptium\.|Oracle\.JDK|Microsoft\.OpenJDK|Azul\.Zulu|Amazon\.Corretto|\bJDK\b|\bOpenJDK\b|"
    r"Microsoft\.VisualStudio|Microsoft\.DotNet|GoLang\.Go|Rustlang\.|"
    r"Docker\.DockerDesktop|JetBrains\.|Anysphere\.Cursor|Kitware\.CMake|"
    r"LLVM\.LLVM|MSYS2\.|Microsoft\.PowerShell|Microsoft\.WindowsTerminal|"
    r"Postman\.|dbeaver\.|SublimeHQ\.)",
    re.IGNORECASE,
)

_CLI_TOOL_RE = re.compile(
    r"(?:astral-sh\.uv|Oven-sh\.Bun|DenoLand\.Deno|GitHub\.cli|"
    r"BurntSushi\.ripgrep|jqlang\.jq|sharkdp\.|junegunn\.fzf|"
    r"Gyan\.FFmpeg|yt-dlp\.yt-dlp|cURL\.cURL|GitHub\.GitLFS)",
    re.IGNORECASE,
)

_CUDA_RE = re.compile(r"(?:^Nvidia\.CUDA\b|\bCUDA\s+Toolkit\b)", re.IGNORECASE)
_JDK_RE = re.compile(
    r"(?:EclipseAdoptium\.|Oracle\.JDK|Microsoft\.OpenJDK|Azul\.Zulu|Amazon\.Corretto|"
    r"\b(?:Open)?JDK\b|\bJava\s+(?:SE\s+)?Development\s+Kit\b)",
    re.IGNORECASE,
)

_UNINSTALL_EXE_SKIP_RE = re.compile(
    r"^(?:unins\d*|uninstall.*|msiexec|setup|updater|crashpad.*|elevate.*)$",
    re.IGNORECASE,
)


def _infer_category(pkg_id: str, name: str, *, is_noise: bool = False) -> Category:
    if is_noise:
        return Category.SYSTEM
    haystack = f"{pkg_id} {name}"
    if _SYSTEM_ID_OR_NAME_RE.search(haystack):
        return Category.SYSTEM
    if _CLI_TOOL_RE.search(haystack):
        return Category.CLI_TOOL
    if _DEV_ENV_RE.search(haystack):
        return Category.DEV_ENV
    return Category.DESKTOP


def _detect_self_managed(
    name: str,
    publisher: str,
    install_location: str,
) -> tuple[str, str, Category | None] | None:
    """Detect known self-updating or proprietary-manager desktop apps."""
    low_name = (name or "").strip().lower()
    low_pub = (publisher or "").strip().lower()
    low_loc = (install_location or "").strip().lower()

    if (
        "jetbrains" in low_pub
        or "jetbrains\\toolbox" in low_loc
        or any(jb in low_name for jb in _JETBRAINS_TOOLBOX_NAMES)
    ):
        return (
            "toolbox",
            "请通过 JetBrains Toolbox 管理与更新此 IDE",
            Category.DEV_ENV,
        )

    for pattern, owner, hint, cat in _SELF_MANAGED_RULES:
        if pattern.search(name or ""):
            return owner, hint, cat
    return None


def _extract_dir_from_uninstall(uninstall_string: str) -> Path | None:
    """Extract an existing parent directory from an ARP UninstallString."""
    raw = (uninstall_string or "").strip()
    if not raw or "msiexec" in raw.lower():
        return None
    candidate = ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        if end > 1:
            candidate = raw[1:end]
    else:
        try:
            parts = shlex.split(raw, posix=False)
            if parts:
                candidate = parts[0].strip('"')
        except ValueError:
            candidate = raw.split(" ", 1)[0].strip('"')
    if not candidate:
        return None
    p = Path(os.path.expandvars(candidate))
    if p.is_file():
        return p.parent
    if p.is_dir():
        return p
    return None


def _probe_local_pe_info(
    arp: ArpEntry | None,
    row_name: str,
    row_id: str,
) -> tuple[str, str]:
    """Attempt to read `(version, company)` from the app's main `.exe` in install dir."""
    if arp is None:
        return "", ""

    search_dirs: list[Path] = []
    if arp.install_location:
        loc = Path(os.path.expandvars(arp.install_location.strip('"')))
        if loc.is_dir():
            search_dirs.append(loc)
        elif loc.is_file() and loc.suffix.lower() == ".exe":
            ver, comp = read_pe_version_info(loc)
            if ver or comp:
                return ver, comp
            search_dirs.append(loc.parent)

    uninst_dir = _extract_dir_from_uninstall(arp.uninstall_string)
    if uninst_dir is not None and uninst_dir not in search_dirs:
        search_dirs.append(uninst_dir)

    name_tokens = set(re.findall(r"[a-z0-9]+", f"{row_name} {row_id}".lower()))
    best_ver = ""
    best_company = ""

    for directory in search_dirs:
        try:
            exes = [
                p
                for p in directory.iterdir()
                if p.is_file()
                and p.suffix.lower() == ".exe"
                and not _UNINSTALL_EXE_SKIP_RE.match(p.stem)
            ]
        except OSError:
            continue

        # Prefer executables whose filename matches package name / ID tokens.
        def _score(path: Path) -> tuple[int, str]:
            stem_tokens = set(re.findall(r"[a-z0-9]+", path.stem.lower()))
            overlap = len(stem_tokens & name_tokens)
            return (-overlap, path.name.lower())

        exes.sort(key=_score)
        for exe in exes[:3]:
            ver, comp = read_pe_version_info(exe)
            if not best_ver and ver and not is_unknown_version(ver):
                best_ver = ver
            if not best_company and comp:
                best_company = comp
            if best_ver and best_company:
                return best_ver, best_company

    return best_ver, best_company


# ---------------------------------------------------------------- WinGetProvider

_ARP_SUFFIX_TAG_RE = re.compile(
    r"^(?:v?\d|x(?:86|64)|arm64|\(|\[|(?:64|32)-?bit|lts\b|preview\b|beta\b|insider\b)",
    re.IGNORECASE,
)


def _has_exact_row_version(installed: str) -> bool:
    s = (installed or "").strip()
    return bool(s) and not is_unknown_version(s) and not s.startswith("<")


def _pick_best_arp_candidate(
    candidates: list[ArpEntry],
    row: WinGetRawRow,
    *,
    require_version_compat: bool = False,
) -> ArpEntry | None:
    if not candidates:
        return None

    has_row_ver = _has_exact_row_version(row.installed)
    if has_row_ver:
        exact_ver = [
            cand
            for cand in candidates
            if cand.display_version
            and not is_unknown_version(cand.display_version)
            and compare_versions(cand.display_version, row.installed) == 0
        ]
        if exact_ver:
            if len(exact_ver) == 1:
                return exact_ver[0]
            with_pub = [c for c in exact_ver if c.publisher]
            return with_pub[0] if with_pub else exact_ver[0]
        if require_version_compat:
            # Exclude entries whose known installed version disagrees with row.installed.
            candidates = [
                cand
                for cand in candidates
                if not cand.display_version or is_unknown_version(cand.display_version)
            ]
            if not candidates:
                return None

    if len(candidates) == 1:
        return candidates[0]

    if require_version_compat:
        # Ambiguous fallback with multiple candidates and no version match -> refuse to guess.
        return None

    return candidates[0]


def _build_unbound_arp_id(arp: ArpEntry | None, row: WinGetRawRow) -> str:
    """Build a local `ARP\\...` ID when detaching a publisher-conflicting WinGet correlation."""
    if arp is not None and arp.key_name:
        prefix = (arp.scope_prefix or "").strip("\\") or "Local"
        return f"ARP\\{prefix}\\{arp.key_name}"
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", (row.name or row.id).strip()) or "unknown"
    return f"ARP\\Local\\{safe_name}"


class WinGetProvider:
    """Hardened WinGet scanner, release notes fetcher, and installer metadata provider."""

    def __init__(
        self,
        *,
        list_timeout: int = WINGET_LIST_TIMEOUT,
        upgrade_timeout: int = WINGET_UPGRADE_TIMEOUT,
        show_timeout: int = WINGET_SHOW_TIMEOUT,
        pin_timeout: int = WINGET_PIN_TIMEOUT,
    ) -> None:
        self.list_timeout = list_timeout
        self.upgrade_timeout = upgrade_timeout
        self.show_timeout = show_timeout
        self.pin_timeout = pin_timeout

    def probe_powershell_client(self, token: CancellationToken | None = None) -> bool:
        """Optional read-only check for `Microsoft.WinGet.Client` PowerShell module.

        Default scanning uses the hardened CLI and does not require this module.
        """
        if os.name != "nt":
            return False
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "(Get-Module -ListAvailable -Name Microsoft.WinGet.Client) -ne $null",
        ]
        try:
            rc, stdout_text, _ = run_command_cancellable(cmd, timeout=8, token=token)
            return rc == 0 and stdout_text.strip().lower() == "true"
        except CancelledError:
            raise
        except Exception:
            return False

    def _run_winget(
        self,
        args: list[str],
        *,
        timeout: int,
        token: CancellationToken | None,
    ) -> tuple[int, str, str]:
        cmd = ["winget", *args, "--disable-interactivity"]
        return run_command_cancellable(cmd, timeout=timeout, token=token)

    def _get_show_info_cached(
        self,
        pkg_id: str,
        storage: AppStorage,
        token: CancellationToken | None,
        mem_cache: dict[str, WinGetShowInfo],
        *,
        timeout: int | None = None,
    ) -> WinGetShowInfo:
        low_id = pkg_id.lower()
        if low_id in mem_cache:
            return mem_cache[low_id]

        cache_key = f"winget_show_catalogue:{low_id}"
        cached = storage.get_http_cache(cache_key, allow_expired=False)
        if cached is not None and cached.notes:
            try:
                data = json.loads(cached.notes)
                if isinstance(data, dict):
                    info = WinGetShowInfo(
                        publisher=str(data.get("publisher") or ""),
                        homepage=str(data.get("homepage") or ""),
                        package_url=str(data.get("package_url") or ""),
                        release_notes=str(data.get("release_notes") or ""),
                        release_notes_url=str(data.get("release_notes_url") or ""),
                        installer_url=str(data.get("installer_url") or ""),
                        installer_sha256=str(data.get("installer_sha256") or ""),
                        installer_type=str(data.get("installer_type") or ""),
                        scope=str(data.get("scope") or ""),
                        github_repo=str(data.get("github_repo") or ""),
                    )
                    mem_cache[low_id] = info
                    return info
            except ValueError:
                pass

        try:
            rc, stdout_text, _ = self._run_winget(
                ["show", "--id", pkg_id, "--exact", "--source", "winget",
                 "--accept-source-agreements", "--disable-interactivity"],
                timeout=self.show_timeout if timeout is None else timeout,
                token=token,
            )
            info = parse_show_output(stdout_text) if stdout_text else WinGetShowInfo()
            if rc == 0 and (info.publisher or info.homepage or info.installer_url or info.release_notes or info.github_repo):
                payload = json.dumps(
                    {
                        "publisher": info.publisher,
                        "homepage": info.homepage,
                        "package_url": info.package_url,
                        "release_notes": info.release_notes,
                        "release_notes_url": info.release_notes_url,
                        "installer_url": info.installer_url,
                        "installer_sha256": info.installer_sha256,
                        "installer_type": info.installer_type,
                        "scope": info.scope,
                        "github_repo": info.github_repo,
                    },
                    ensure_ascii=False,
                )
                storage.set_http_cache(
                    cache_key,
                    "",
                    "",
                    info.release_notes_url or info.package_url,
                    payload,
                    SHOW_CACHE_TTL_SECONDS,
                )
        except CancelledError:
            raise
        except Exception:
            info = WinGetShowInfo()

        mem_cache[low_id] = info
        return info

    @staticmethod
    def _build_arp_indexes(
        arp_entries: list[ArpEntry],
    ) -> tuple[dict[str, ArpEntry], dict[str, list[ArpEntry]]]:
        by_key: dict[str, ArpEntry] = {}
        by_name: dict[str, list[ArpEntry]] = {}
        for entry in arp_entries:
            if entry.key_name:
                by_key.setdefault(entry.key_name.lower(), entry)
            if entry.display_name:
                by_name.setdefault(entry.display_name.lower(), []).append(entry)
        return by_key, by_name

    @staticmethod
    def _match_arp(
        row: WinGetRawRow,
        arp_entries: list[ArpEntry],
        by_key: dict[str, ArpEntry],
        by_name: dict[str, list[ArpEntry]],
    ) -> ArpEntry | None:
        # 1. Direct ARP registry key match (`ARP\Machine\X64\<key_name>`)
        if row.id.upper().startswith("ARP\\"):
            seg = row.id.rsplit("\\", 1)[-1].lower()
            if seg in by_key:
                return by_key[seg]

        # 2. Exact DisplayName match (prefer matching version if multiple exist)
        low_name = row.name.strip().lower()
        if low_name in by_name:
            picked = _pick_best_arp_candidate(
                by_name[low_name], row, require_version_compat=False
            )
            if picked is not None:
                return picked

        # 3. Prefix match when WinGet truncated display name with `…`
        if low_name.endswith("…") and len(low_name) >= 5:
            prefix = low_name[:-1].rstrip()
            prefix_matches = [
                entry for entry in arp_entries if entry.display_name.lower().startswith(prefix)
            ]
            picked = _pick_best_arp_candidate(
                prefix_matches, row, require_version_compat=False
            )
            if picked is not None:
                return picked

        # 4. Strict fallback: match by package ID tail segment when display name has version/arch suffix
        if "." in row.id and not row.id.upper().startswith(("ARP\\", "MSIX\\")):
            tail = row.id.rsplit(".", 1)[-1].lower()
            if len(tail) >= 4:
                has_row_ver = _has_exact_row_version(row.installed)
                tail_matches: list[ArpEntry] = []
                for entry in arp_entries:
                    dn = entry.display_name.strip().lower()
                    if dn == tail:
                        tail_matches.append(entry)
                    elif dn.startswith(tail + " "):
                        suffix = dn[len(tail) + 1 :].strip()
                        ver_match = (
                            has_row_ver
                            and bool(entry.display_version)
                            and compare_versions(entry.display_version, row.installed) == 0
                        )
                        if ver_match or _ARP_SUFFIX_TAG_RE.match(suffix):
                            tail_matches.append(entry)
                return _pick_best_arp_candidate(
                    tail_matches, row, require_version_compat=True
                )

        return None

    @staticmethod
    def _lookup_msix(pkg_id: str, msix_map: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        if not msix_map:
            return None
        full_name, family_name, pkg_name = _extract_msix_identifiers(pkg_id)
        for key in (full_name, family_name, pkg_name):
            if key in msix_map:
                return msix_map[key]
        low_targets = {full_name.lower(), family_name.lower()}
        for k, v in msix_map.items():
            if k.lower() in low_targets:
                return v
        return None

    def scan(
        self,
        storage: AppStorage,
        token: CancellationToken | None = None,
        on_progress: Callable[[ScanProgress], None] | None = None,
    ) -> tuple[list[PackageItem], list[str]]:
        """Run hardened WinGet scan with ARP/PE verification, MSIX classification, and pin tracking."""
        warnings: list[str] = []

        def _emit(
            stage: str,
            message: str,
            completed: int,
            total: int = 5,
            items_found: int = 0,
            done: bool = False,
            error: str = "",
        ) -> None:
            if on_progress is not None:
                on_progress(
                    ScanProgress(
                        stage=stage,
                        message=message,
                        completed=completed,
                        total=total,
                        provider="winget",
                        items_found=items_found,
                        done=done,
                        error=error,
                    )
                )

        if token is not None:
            token.raise_if_cancelled("WinGet 扫描已取消")

        # 1. winget list
        _emit("winget_list", "正在枚举本机已安装软件（winget list）…", 0)
        try:
            list_rc, list_stdout, list_stderr = self._run_winget(
                ["list", "--accept-source-agreements"],
                timeout=self.list_timeout,
                token=token,
            )
        except CancelledError:
            raise
        except FileNotFoundError:
            msg = "未找到 winget 命令，请确认系统已安装 Windows「应用安装程序」"
            warnings.append(msg)
            _emit("winget_list", msg, 5, done=True, error=msg)
            return [], warnings
        except subprocess.TimeoutExpired:
            msg = f"winget list 执行超时（>{self.list_timeout}s），请稍后重试"
            warnings.append(msg)
            _emit("winget_list", msg, 5, done=True, error=msg)
            return [], warnings
        except Exception as exc:
            msg = f"winget list 执行失败：{exc}"
            warnings.append(msg)
            _emit("winget_list", msg, 5, done=True, error=msg)
            return [], warnings

        list_rows = parse_list_output(list_stdout)
        if list_rc not in _WINGET_BENIGN_EXIT_CODES:
            err_snippet = (list_stderr.strip() or list_stdout.strip())[:200]
            if not list_rows:
                warnings.append(
                    f"winget list 执行失败（返回码 {list_rc}）：{err_snippet or '无输出'}"
                )
            else:
                warnings.append(
                    f"winget list 返回非零退出码（{list_rc}），结果可能不完整：{err_snippet}"
                )
        elif list_stderr.strip():
            err_clean = " ".join(_clean_terminal_lines(list_stderr)).strip()
            if err_clean and not _SPINNER_ONLY_RE.match(err_clean):
                warnings.append(f"winget list 警告：{err_clean[:200]}")

        # 2. winget upgrade --include-unknown
        if token is not None:
            token.raise_if_cancelled("WinGet 扫描已取消")
        _emit("winget_upgrade", "正在检查可用更新与未知版本条目（winget upgrade）…", 1)
        upgrade_rows: list[WinGetRawRow] = []
        try:
            upg_rc, upg_stdout, upg_stderr = self._run_winget(
                ["upgrade", "--include-unknown", "--accept-source-agreements"],
                timeout=self.upgrade_timeout,
                token=token,
            )
            upgrade_rows = parse_list_output(upg_stdout)
            if upg_rc not in _WINGET_BENIGN_EXIT_CODES and not upgrade_rows:
                err_snippet = (upg_stderr.strip() or upg_stdout.strip())[:200]
                warnings.append(
                    f"winget upgrade 返回非零退出码（{upg_rc}）：{err_snippet or '无输出'}"
                )
        except CancelledError:
            raise
        except subprocess.TimeoutExpired:
            warnings.append(f"winget upgrade 执行超时（>{self.upgrade_timeout}s），已仅使用 list 结果")
        except Exception as exc:
            warnings.append(f"winget upgrade 执行异常：{exc}")

        # 3. winget pin list
        if token is not None:
            token.raise_if_cancelled("WinGet 扫描已取消")
        _emit("winget_pin", "正在读取 winget 固定版本规则（winget pin list）…", 2)
        pinned_ids: set[str] = set()
        try:
            pin_rc, pin_stdout, _ = self._run_winget(
                ["pin", "list"],
                timeout=self.pin_timeout,
                token=token,
            )
            if pin_rc == 0 and pin_stdout:
                pinned_ids = {pid.lower() for pid in parse_pin_list_output(pin_stdout)}
        except CancelledError:
            raise
        except Exception as exc:
            warnings.append(f"读取 winget pin list 失败：{exc}")

        # 4. Read local ARP registry & MSIX Appx metadata
        if token is not None:
            token.raise_if_cancelled("WinGet 扫描已取消")
        _emit("winget_local", "正在关联本地注册表（ARP）与 MSIX 元数据…", 3)
        arp_entries = read_arp_entries()
        arp_by_key, arp_by_name = self._build_arp_indexes(arp_entries)
        msix_map = classify_msix_packages(token=token)

        # Build upgrade candidate indexes for merging.
        upg_by_exact: dict[tuple[str, str], WinGetRawRow] = {}
        upg_by_id: dict[str, list[WinGetRawRow]] = {}
        for urow in upgrade_rows:
            upg_by_exact[(urow.id.lower(), urow.installed.lower())] = urow
            upg_by_id.setdefault(urow.id.lower(), []).append(urow)

        # Ensure any upgrade row not returned by `winget list` is still surfaced.
        seen_list_exact = {(r.id.lower(), r.installed.lower()) for r in list_rows}
        seen_list_ids = {r.id.lower() for r in list_rows}
        combined_rows = list(list_rows)
        for urow in upgrade_rows:
            exact_key = (urow.id.lower(), urow.installed.lower())
            if exact_key not in seen_list_exact and urow.id.lower() not in seen_list_ids:
                combined_rows.append(urow)
                seen_list_exact.add(exact_key)
                seen_list_ids.add(urow.id.lower())

        # Count occurrences of each package ID (to detect side-by-side multi-version installs).
        id_counts: dict[str, int] = {}
        existing_arp_ids: set[str] = set()
        for r in combined_rows:
            low_id = r.id.lower()
            id_counts[low_id] = id_counts.get(low_id, 0) + 1
            if r.id.upper().startswith("ARP\\"):
                existing_arp_ids.add(low_id)

        # 5. Materialize PackageItems with anti-mismatch barrier & owner classification.
        _emit("winget_verify", "正在校验未知版本与发布者一致性…", 4)
        show_mem_cache: dict[str, WinGetShowInfo] = {}
        key_occurrence: dict[tuple[str, str], int] = {}
        items: list[PackageItem] = []

        for row in combined_rows:
            if token is not None:
                token.raise_if_cancelled("WinGet 扫描已取消")

            item_id = row.id
            low_id = row.id.lower()
            low_inst = row.installed.lower()
            pair_key = (low_id, low_inst)

            # Merge `available` and `source` from `winget upgrade --include-unknown`.
            available = row.available
            source = row.source
            if not available:
                cand = upg_by_exact.get(pair_key)
                if cand is None and low_id in upg_by_id:
                    for maybe in upg_by_id[low_id]:
                        if is_unknown_version(row.installed):
                            cand = maybe
                            break
                        cmp_c = compare_versions(row.installed, maybe.available)
                        if cmp_c is not None and cmp_c < 0:
                            cand = maybe
                            break
                if cand is not None and cand.available:
                    available = cand.available
                    if not source and cand.source:
                        source = cand.source

            arp = self._match_arp(row, arp_entries, arp_by_key, arp_by_name)
            publisher = arp.publisher if arp else ""
            install_location = arp.install_location if arp else ""
            metadata: dict[str, Any] = {}
            if arp is not None:
                if arp.url_info_about:
                    metadata["url_info_about"] = arp.url_info_about
                if arp.uninstall_string:
                    metadata["uninstall_string"] = arp.uninstall_string
                if arp.key_name:
                    metadata["arp_key"] = arp.key_name
                scope, _, view = arp.scope_prefix.lower().partition("\\")
                if scope in {"user", "machine"}:
                    metadata["installed_scope"] = scope
                # The 64-bit registry view can also contain ARM64 apps.
                if view == "x86":
                    metadata["installed_architecture"] = "x86"
                if arp.uninstall_string.lstrip().casefold().startswith(("msiexec ", "msiexec.exe ")):
                    metadata["installed_installer_type"] = "msi"

            is_pinned = low_id in pinned_ids
            is_sbs = id_counts.get(low_id, 0) > 1
            is_msix = row.id.upper().startswith("MSIX\\") or source.lower() == "msstore"

            installed = row.installed
            status = PackageStatus.UNTRACKED
            action_kind = ActionKind.READ_ONLY
            owner = source.lower() if source else ""
            upgrade_command: list[str] = []
            upgrade_hint = ""
            major = False
            is_noise = False
            status_detail = ""
            category = _infer_category(row.id, row.name)
            release_url = ""
            github_repo = ""
            conflict_info: tuple[str, str, str] | None = None

            appx_info = self._lookup_msix(row.id, msix_map) if is_msix else None
            if appx_info:
                metadata["msix"] = appx_info

            # --- Branch 0: System frameworks, runtime packs & shell/video extensions (all sources) ---
            if is_msix_noise_package(row.id, row.name, appx_info):
                is_noise = True
                category = Category.SYSTEM
                owner = "msix_system" if is_msix else (source.lower() or "system")
                available = ""
                status = PackageStatus.UNTRACKED
                action_kind = ActionKind.READ_ONLY
                status_detail = "Windows 系统框架或扩展组件"

            # --- Branch 1: MSIX / Microsoft Store packages ---
            elif is_msix:
                owner = "msstore"
                action_kind = ActionKind.OPEN_STORE
                upgrade_hint = "请通过 Microsoft Store 更新此应用"
                if available and not is_unknown_version(installed):
                    cmp_ms = compare_versions(installed, available)
                    if cmp_ms is not None and cmp_ms < 0:
                        status = PackageStatus.UPDATABLE
                        major = is_major_upgrade(installed, available)
                        status_detail = f"Microsoft Store 有新版本 {available}"
                    else:
                        available = ""
                        status = PackageStatus.UP_TO_DATE
                elif source.lower() == "msstore" and not is_unknown_version(installed):
                    status = PackageStatus.UP_TO_DATE
                else:
                    status = PackageStatus.UNTRACKED
                    status_detail = "Microsoft Store / MSIX 应用，请在微软商店检查更新"

            # --- Branch 2: Unknown / Inexact (`< x.y.z`) Version Anti-Mismatch Barrier ---
            elif is_unknown_version(installed) or installed.strip().startswith("<"):
                metadata["raw_installed"] = installed
                local_ver = arp.display_version if arp else ""
                local_pub = publisher

                if is_unknown_version(local_ver) or not local_pub:
                    pe_ver, pe_company = _probe_local_pe_info(arp, row.name, row.id)
                    if is_unknown_version(local_ver) and pe_ver and not is_unknown_version(pe_ver):
                        local_ver = pe_ver
                    if not local_pub and pe_company:
                        local_pub = pe_company
                        publisher = pe_company

                if source.lower() == "winget" and available:
                    show_info = self._get_show_info_cached(
                        row.id, storage, token, show_mem_cache
                    )
                    if show_info.publisher:
                        metadata["winget_publisher"] = show_info.publisher
                    if local_pub:
                        metadata["local_publisher"] = local_pub

                    if publishers_conflict(local_pub, show_info.publisher):
                        conflict_info = (local_ver, local_pub, show_info.publisher)
                    else:
                        if show_info.homepage:
                            metadata["homepage"] = show_info.homepage
                        if show_info.release_notes_url:
                            metadata["release_notes_url"] = show_info.release_notes_url
                            release_url = show_info.release_notes_url
                        if show_info.github_repo:
                            github_repo = show_info.github_repo
                            if direct_repo := _github_installer_repo(show_info):
                                metadata["github_manifest_installer_repo"] = direct_repo

                        if local_ver and not is_unknown_version(local_ver):
                            installed = local_ver
                            cmp_v = compare_versions(local_ver, available)
                            if cmp_v is not None and cmp_v < 0:
                                status = PackageStatus.UPDATABLE
                                owner = "winget"
                                action_kind = ActionKind.WINGET_UPGRADE
                                major = is_major_upgrade(local_ver, available)
                                upgrade_command = [
                                    "winget",
                                    "upgrade",
                                    "--id",
                                    row.id,
                                    "--exact",
                                    "--source", "winget",
                                    "--version", available,
                                    "--accept-package-agreements",
                                    "--accept-source-agreements",
                                ]
                                upgrade_hint = f"winget upgrade --id {row.id} --exact --source winget --version {available}"
                                status_detail = "已通过本地版本与发布者校验，可安全更新"
                            elif cmp_v is not None and cmp_v >= 0:
                                status = PackageStatus.UP_TO_DATE
                                owner = "winget"
                                available = ""
                                action_kind = ActionKind.READ_ONLY
                                status_detail = "已核验本地版本，当前已是最新"
                            else:
                                status = PackageStatus.NEEDS_REVIEW
                                owner = "winget"
                                action_kind = ActionKind.READ_ONLY
                                status_detail = f"本地版本 {local_ver} 无法与 {available} 精确比较，需人工确认"
                        else:
                            status = PackageStatus.NEEDS_REVIEW
                            owner = "winget"
                            action_kind = ActionKind.READ_ONLY
                            status_detail = (
                                f"本地版本未知（{row.installed}），无法确认是否需要更新至 {available}，请人工核对"
                            )
                else:
                    if local_ver and not is_unknown_version(local_ver):
                        installed = local_ver
                        status = PackageStatus.UP_TO_DATE if source else PackageStatus.UNTRACKED
                    else:
                        status = PackageStatus.NEEDS_REVIEW if source else PackageStatus.UNTRACKED
                        if source:
                            status_detail = f"本地版本未知（{row.installed}），需人工确认"

            # --- Branch 3: Known version tracked by winget ---
            elif source.lower() == "winget":
                owner = "winget"
                if available:
                    cmp_v = compare_versions(installed, available)
                    if cmp_v is not None and cmp_v < 0:
                        local_pub = publisher
                        if not local_pub:
                            _, pe_company = _probe_local_pe_info(arp, row.name, row.id)
                            if pe_company:
                                local_pub = pe_company
                                publisher = pe_company

                        show_info_b3: WinGetShowInfo | None = None
                        if local_pub:
                            show_info_b3 = self._get_show_info_cached(
                                row.id, storage, token, show_mem_cache
                            )
                            if show_info_b3.publisher:
                                metadata["winget_publisher"] = show_info_b3.publisher
                            metadata["local_publisher"] = local_pub

                        if show_info_b3 is not None and publishers_conflict(
                            local_pub, show_info_b3.publisher
                        ):
                            conflict_info = (installed, local_pub, show_info_b3.publisher)
                        else:
                            if show_info_b3 is not None:
                                if show_info_b3.homepage:
                                    metadata["homepage"] = show_info_b3.homepage
                                if show_info_b3.release_notes_url:
                                    metadata["release_notes_url"] = show_info_b3.release_notes_url
                                    release_url = show_info_b3.release_notes_url
                                if show_info_b3.github_repo:
                                    github_repo = show_info_b3.github_repo
                                    if direct_repo := _github_installer_repo(show_info_b3):
                                        metadata["github_manifest_installer_repo"] = direct_repo
                            status = PackageStatus.UPDATABLE
                            major = is_major_upgrade(installed, available)
                            action_kind = ActionKind.WINGET_UPGRADE
                            upgrade_command = [
                                "winget",
                                "upgrade",
                                "--id",
                                row.id,
                                "--exact",
                                "--source", "winget",
                                "--version", available,
                                "--accept-package-agreements",
                                "--accept-source-agreements",
                            ]
                            upgrade_hint = f"winget upgrade --id {row.id} --exact --source winget --version {available}"
                    else:
                        available = ""
                        status = PackageStatus.UP_TO_DATE
                        action_kind = ActionKind.READ_ONLY
                else:
                    status = PackageStatus.UP_TO_DATE
                    action_kind = ActionKind.READ_ONLY

            # --- Branch 4: Untracked (no winget source) -> Self-managed or general untracked ---
            else:
                self_info = _detect_self_managed(row.name, publisher, install_location)
                if self_info is not None:
                    owner, upgrade_hint, forced_cat = self_info
                    action_kind = ActionKind.SELF_MANAGED
                    status = PackageStatus.UNTRACKED
                    status_detail = upgrade_hint
                    if forced_cat is not None:
                        category = forced_cat
                else:
                    owner = ""
                    action_kind = ActionKind.READ_ONLY
                    status = PackageStatus.UNTRACKED

            # --- Auto-unbind mis-correlated WinGet packages on Publisher conflict ---
            if conflict_info is not None:
                c_local_ver, c_local_pub, c_winget_pub = conflict_info
                unbound_id = _build_unbound_arp_id(arp, row)
                if unbound_id.lower() in existing_arp_ids:
                    continue
                item_id = unbound_id
                source = ""
                available = ""
                is_pinned = False
                is_sbs = False
                github_repo = ""
                release_url = ""
                upgrade_command = []
                upgrade_hint = ""
                major = False
                metadata.pop("homepage", None)
                metadata.pop("release_notes_url", None)
                metadata.pop("winget_publisher", None)
                metadata["unbound_winget_id"] = row.id
                metadata["unbound_winget_publisher"] = c_winget_pub
                metadata["local_publisher"] = c_local_pub
                if (
                    c_local_ver
                    and not is_unknown_version(c_local_ver)
                    and not c_local_ver.strip().startswith("<")
                ):
                    installed = c_local_ver
                elif installed.strip().startswith("<") or is_unknown_version(installed):
                    installed = "Unknown"
                category = _infer_category(item_id, row.name)
                self_info = _detect_self_managed(row.name, publisher, install_location)
                if self_info is not None:
                    owner, upgrade_hint, forced_cat = self_info
                    action_kind = ActionKind.SELF_MANAGED
                    status = PackageStatus.UNTRACKED
                    status_detail = f"{upgrade_hint}（已自动过滤 WinGet 同名错配包 {row.id}）"
                    if forced_cat is not None:
                        category = forced_cat
                else:
                    owner = ""
                    action_kind = ActionKind.READ_ONLY
                    status = PackageStatus.UNTRACKED
                    status_detail = (
                        f"已自动解绑 WinGet 同名错配包 {row.id}"
                        f"（发布者冲突：本地 {c_local_pub} ≠ winget {c_winget_pub}）"
                    )

            # --- Safety annotations for pinned packages, CUDA, and multi-version JDKs ---
            if is_pinned:
                pin_note = "已被 winget pin 固定版本"
                status_detail = f"{status_detail}；{pin_note}" if status_detail else pin_note

            if _CUDA_RE.search(f"{item_id} {row.name}"):
                category = Category.DEV_ENV
                cuda_note = "CUDA 与显卡驱动及项目环境绑定，支持多版本共存，建议按需并存安装而非直接覆盖"
                status_detail = f"{status_detail}；{cuda_note}" if status_detail else cuda_note
            elif _JDK_RE.search(f"{item_id} {row.name}") and is_sbs:
                category = Category.DEV_ENV
                jdk_note = "检测到多版本 JDK 共存，建议仅升级同主版本安全补丁"
                status_detail = f"{status_detail}；{jdk_note}" if status_detail else jdk_note

            if (
                not github_repo
                and status != PackageStatus.MISMATCH_BLOCKED
                and arp is not None
                and arp.url_info_about
            ):
                github_repo = extract_github_repo(arp.url_info_about)

            final_low_id = item_id.lower()
            final_pair_key = (final_low_id, installed.lower())
            occ = key_occurrence.get(final_pair_key, 0)
            key_occurrence[final_pair_key] = occ + 1
            disambiguator = str(occ) if occ > 0 else ""
            pkg_key = make_package_key("winget", item_id, installed, disambiguator)
            items.append(
                PackageItem(
                    key=pkg_key,
                    provider="winget",
                    id=item_id,
                    name=row.name,
                    installed=installed,
                    available=available,
                    source=source,
                    category=category,
                    status=status,
                    action_kind=action_kind,
                    owner=owner,
                    upgrade_command=upgrade_command,
                    upgrade_hint=upgrade_hint,
                    is_major_upgrade=major,
                    is_noise=is_noise,
                    is_pinned=is_pinned,
                    publisher=publisher,
                    install_location=install_location,
                    release_url=release_url,
                    github_repo=github_repo,
                    status_detail=status_detail,
                    metadata=metadata,
                )
            )

        _emit(
            "winget_done",
            f"WinGet 扫描完成：发现 {len(items)} 项已安装软件",
            5,
            items_found=len(items),
            done=True,
        )
        return items, warnings

    def populate_github_metadata(
        self, items: list[PackageItem], storage: AppStorage,
        token: CancellationToken | None = None,
    ) -> None:
        """Look up exact WinGet catalogue IDs even if WinGet found no upgrade."""
        groups: dict[str, list[PackageItem]] = {}
        for item in items:
            if (
                item.provider.lower() == "winget"
                and item.source.lower() == "winget"
                and item.action_kind in (ActionKind.READ_ONLY, ActionKind.WINGET_UPGRADE)
                and item.status in (PackageStatus.UP_TO_DATE, PackageStatus.UPDATABLE, PackageStatus.IGNORED)
                and not (item.is_noise or item.is_pinned or item.is_mismatch_blocked)
                and not is_unknown_version(item.installed)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", item.id)
            ):
                groups.setdefault(item.id.casefold(), []).append(item)
        if not groups:
            return

        def read_group(group: list[PackageItem]) -> WinGetShowInfo:
            if token is not None:
                token.raise_if_cancelled("GitHub 仓库识别已取消")
            return self._get_show_info_cached(group[0].id, storage, token, {}, timeout=15)

        with ThreadPoolExecutor(max_workers=min(4, len(groups))) as pool:
            for group, info in zip(groups.values(), pool.map(read_group, groups.values())):
                if not info.github_repo:
                    continue
                for item in group:
                    local = str(item.metadata.get("local_publisher") or item.publisher or "")
                    # Never use a catalogue link when local publisher evidence contradicts it.
                    if publishers_conflict(local, info.publisher):
                        continue
                    item.github_repo = info.github_repo
                    if direct_repo := _github_installer_repo(info):
                        item.metadata["github_manifest_installer_repo"] = direct_repo

    def fetch_release_notes(
        self,
        item: PackageItem,
        storage: AppStorage,
        token: CancellationToken | None = None,
    ) -> ReleaseNotes:
        """Fetch release notes for a winget package (with SQLite cache)."""
        if token is not None:
            token.raise_if_cancelled("获取更新日志已取消")

        ver_key = (item.available or item.installed or "latest").strip()
        if item.is_mismatch_blocked:
            return ReleaseNotes(
                text="",
                release_url="",
                homepage="",
                source="winget",
                version=ver_key,
            )

        cached = storage.get_notes(item.key, ver_key)
        if cached:
            return ReleaseNotes(
                text=cached,
                release_url=item.release_url or str(item.metadata.get("release_notes_url", "")),
                homepage=str(item.metadata.get("homepage", "")),
                source="cache",
                version=ver_key,
            )

        if (
            not item.id
            or item.id.upper().startswith(("ARP\\", "MSIX\\"))
            or item.source.lower() != "winget"
        ):
            return ReleaseNotes(
                text="",
                release_url=item.release_url,
                homepage=str(item.metadata.get("homepage", "")),
                source="winget",
                version=ver_key,
            )

        rc, stdout_text, _ = self._run_winget(
            ["show", "--id", item.id, "--exact", "--accept-source-agreements"],
            timeout=self.show_timeout,
            token=token,
        )
        info = parse_show_output(stdout_text) if (rc == 0 and stdout_text) else WinGetShowInfo()

        if info.github_repo:
            storage.set_discovered_repo(item.key, info.github_repo)
        if info.release_notes:
            storage.set_notes(item.key, ver_key, info.release_notes)

        return ReleaseNotes(
            text=info.release_notes,
            release_url=info.release_notes_url or info.package_url or item.release_url,
            homepage=info.homepage or str(item.metadata.get("homepage", "")),
            source="winget",
            version=ver_key,
        )

    def fetch_installer_info(
        self,
        item: PackageItem,
        token: CancellationToken | None = None,
        *,
        target_version: str = "",
        architecture: str = "",
    ) -> dict[str, Any]:
        """Query official installer URL, SHA256, type, and scope from `winget show`.

        Returns dict with keys:
          `url`, `sha256`, `installer_type`, `is_store`, `is_portable`, `scope`
        """
        if token is not None:
            token.raise_if_cancelled("查询安装包信息已取消")

        if item.is_mismatch_blocked:
            return {
                "url": "",
                "sha256": "",
                "installer_type": "",
                "is_store": False,
                "is_portable": False,
                "scope": "",
            }

        if (
            item.source.lower() == "msstore"
            or item.id.upper().startswith("MSIX\\")
            or item.action_kind == ActionKind.OPEN_STORE
        ):
            return {
                "url": "",
                "sha256": "",
                "installer_type": "msstore",
                "is_store": True,
                "is_portable": False,
                "scope": "",
            }

        if not item.id or item.id.upper().startswith("ARP\\"):
            return {
                "url": "",
                "sha256": "",
                "installer_type": "",
                "is_store": False,
                "is_portable": False,
                "scope": "",
            }

        version = (target_version or item.available or "").strip()
        if (
            item.provider.casefold() != "winget"
            or item.source.casefold() != "winget"
            or compare_versions(item.installed, version) != -1
        ):
            return {"url": "", "error": "没有与当前更新目标一致的 WinGet 安装包，请重新扫描"}

        scope = str(item.metadata.get("installed_scope") or "").lower()
        target_arch = _normalize_arch(
            architecture or str(item.metadata.get("installed_architecture") or "")
        )
        installer_kind = str(item.metadata.get("installed_installer_type") or "").lower()
        args = ["show", "--id", item.id, "--exact", "--source", "winget",
                "--version", version, "--architecture", target_arch, "--accept-source-agreements"]
        if scope in {"user", "machine"}:
            args.extend(["--scope", scope])
        if installer_kind:
            args.extend(["--installer-type", installer_kind])
        rc, stdout_text, _ = self._run_winget(args, timeout=self.show_timeout, token=token)
        info = parse_show_output(stdout_text) if (rc == 0 and stdout_text) else WinGetShowInfo()
        if (
            not info.installer_url
            or (info.version and not matches_concrete_version(info.version, version))
            or (scope and info.scope and scope != info.scope.casefold())
            or (info.architecture and info.architecture not in {target_arch, "neutral"})
            or (installer_kind and info.installer_type and installer_kind != info.installer_type.casefold())
            or publishers_conflict(item.publisher, info.publisher)
        ):
            return {"url": "", "error": "WinGet 未提供与所选版本及安装范围一致的安装包，请重新扫描"}

        inst_type = info.installer_type.strip().lower()
        url_path = (
            urllib.parse.urlsplit(info.installer_url).path.lower()
            if info.installer_url
            else ""
        )
        is_portable = inst_type in ("zip", "portable") or url_path.endswith(".zip")
        is_store = (
            inst_type == "msstore"
            or (not info.installer_url and item.owner == "msstore")
        )
        if is_portable:
            is_store = False

        return {
            "url": info.installer_url,
            "sha256": info.installer_sha256,
            "installer_type": info.installer_type,
            "is_store": is_store,
            "is_portable": is_portable,
            "scope": info.scope or scope,
            "version": info.version or version,
            "architecture": info.architecture or target_arch,
        }
