# -*- coding: utf-8 -*-
"""Controlled upgrade queue, atomic SHA256 downloads, sequential install, and OS helpers."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

from sofc.models import (
    ActionEvent,
    ActionKind,
    ActionResult,
    CancellationToken,
    CancelledError,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    UpdateMethod,
)

from sofc.versioning import compare_versions, matches_concrete_version

if TYPE_CHECKING:
    from sofc.cache import AppStorage

USER_AGENT = "sofc-update-checker/2.0"
DOWNLOAD_CHUNK_SIZE = 1 << 16  # 64 KiB
DOWNLOAD_TIMEOUT = 60
UPGRADE_TIMEOUT = 600
MS_STORE_UPDATES_URI = "ms-windows-store://downloadsandupdates"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ---------------------------------------------------------------------------
# OS / Known Folder / Browser / Explorer helpers
# ---------------------------------------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> _GUID:
        b = value.bytes_le
        return cls(
            int.from_bytes(b[0:4], "little"),
            int.from_bytes(b[4:6], "little"),
            int.from_bytes(b[6:8], "little"),
            (ctypes.c_ubyte * 8)(*b[8:16]),
        )


def get_downloads_dir() -> Path:
    """Resolve the user's real Windows Downloads folder via SHGetKnownFolderPath."""
    if sys.platform == "win32":
        try:
            folder_id = _GUID.from_uuid(uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}"))
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(_GUID),
                wintypes.DWORD,
                wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ole32.CoTaskMemFree.restype = None

            path_ptr = ctypes.c_void_p()
            hr = shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr)
            )
            if hr == 0 and path_ptr.value:
                try:
                    resolved = ctypes.wstring_at(path_ptr.value)
                    if resolved:
                        return Path(resolved)
                finally:
                    ole32.CoTaskMemFree(path_ptr)
        except Exception:
            pass
    return Path.home() / "Downloads"


def is_safe_http_url(url: str) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urllib.parse.urlparse(url.strip())
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def open_release_page(url: str) -> bool:
    """Safely open an http:// or https:// release URL in the default browser."""
    if not is_safe_http_url(url):
        return False
    try:
        return bool(webbrowser.open(url.strip()))
    except Exception:
        return False


def open_ms_store_updates() -> bool:
    """Open the Microsoft Store Downloads & Updates page."""
    if sys.platform == "win32":
        try:
            os.startfile(MS_STORE_UPDATES_URI)  # type: ignore[attr-defined]
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(MS_STORE_UPDATES_URI))
    except Exception:
        return False


def reveal_in_explorer(path: Path) -> bool:
    """Highlight `path` in Windows Explorer (or open directory if `path` is a folder)."""
    target = Path(path)
    if sys.platform != "win32":
        try:
            return bool(webbrowser.open(target.parent.as_uri()))
        except Exception:
            return False
    try:
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        if target.exists():
            subprocess.Popen(["explorer", f"/select,{target}"])
            return True
        if target.parent.exists():
            os.startfile(str(target.parent))  # type: ignore[attr-defined]
            return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# WinGet exit code interpretation & safe owner command whitelist
# ---------------------------------------------------------------------------

_WINGET_SUCCESS_CODES = frozenset({0, 3010, 1641, 0x8A150109})

_WINGET_CODE_MESSAGES: dict[int, tuple[str, bool]] = {
    0: ("升级成功", False),
    3010: ("升级成功，需要重启系统后生效", False),
    1641: ("升级成功，安装器已请求重启系统", False),
    0x8A150109: ("升级成功，需要重启计算机以完成更新", False),
    0x8A15002B: ("未找到适用的可用升级（可能已是最新或需改用下载安装包）", True),
    0x8A150010: ("安装程序 SHA256 哈希不匹配（清单可能滞后），建议改用「下载安装包」或稍后重试", True),
    0x8A150011: ("安装程序下载失败或网络超时，请检查网络或改用「下载安装包」", True),
    0x8A150014: ("未在软件源中找到匹配的软件包", False),
    0x8A150019: ("该软件包已被 winget pin 锁定，已跳过升级", False),
    0x8A150024: ("软件正在运行或文件被占用，请先完全关闭该应用后重试", True),
    0x8A15004C: ("安装需要管理员权限，或您取消了 UAC 授权提示", True),
    0x8A150003: ("命令行参数无效或安装器不支持静默升级，建议改用「下载安装包」", True),
    0x8A150017: ("此软件不支持静默升级（或安装技术不匹配），建议改用「下载安装包」手动安装", True),
    1223: ("用户取消了安装或 UAC 授权", False),
    1602: ("用户取消了安装向导", False),
    1603: ("安装器执行失败（常见原因：目标软件仍在运行占用文件），请关闭应用后重试或改用「下载安装包」", True),
    1618: ("另一个 MSI 安装程序正在运行，请等待其结束后重试", False),
}


def is_winget_success_code(returncode: int) -> bool:
    code_u32 = returncode & 0xFFFFFFFF
    return returncode in _WINGET_SUCCESS_CODES or code_u32 in _WINGET_SUCCESS_CODES


def explain_winget_exit_code(returncode: int, output: str = "") -> tuple[str, bool]:
    """Translate WinGet / MSI exit codes into actionable Chinese explanations.

    Returns:
        (explanation_text, suggest_download_fallback)
    """
    code_u32 = returncode & 0xFFFFFFFF
    if returncode in _WINGET_CODE_MESSAGES:
        return _WINGET_CODE_MESSAGES[returncode]
    if code_u32 in _WINGET_CODE_MESSAGES:
        return _WINGET_CODE_MESSAGES[code_u32]

    low = (output or "").lower()
    if any(tok in low for tok in ("hash does not match", "哈希不匹配", "installer hash")):
        return _WINGET_CODE_MESSAGES[0x8A150010]
    if any(tok in low for tok in ("no applicable update", "找不到可用的升级", "no available upgrade")):
        return _WINGET_CODE_MESSAGES[0x8A15002B]
    if any(tok in low for tok in ("application is currently running", "in use", "正在运行", "被占用")):
        return _WINGET_CODE_MESSAGES[0x8A150024]
    if any(tok in low for tok in ("cancelled by the user", "uac", "用户已取消", "elevation")):
        return _WINGET_CODE_MESSAGES[0x8A15004C]
    if any(tok in low for tok in ("reboot", "restart required", "需要重启")):
        return ("升级完成，但需要重启系统后生效", False)

    return (
        f"升级失败（退出码 {returncode} / 0x{code_u32:08X}），可查看执行日志或改用「下载安装包」手动安装",
        True,
    )


_SAFE_PKG_TOKEN_RE = re.compile(r"^(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+(?:@[A-Za-z0-9._-]+)?$")
_SAFE_MINOR_RE = re.compile(r"^\d+\.\d+$")
_SAFE_SIMPLE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CONFIRM_ONLY_OWNERS = frozenset({"nvm", "fnm", "volta", "pyenv", "conda"})


def is_safe_owner_command(cmd: Sequence[str]) -> tuple[bool, str]:
    """Check whether `cmd` belongs to the strict allowlist of safe self-upgrade commands."""
    if not cmd:
        return False, "未提供可执行的升级命令"
    parts = [str(x).strip() for x in cmd if str(x).strip()]
    if not parts:
        return False, "升级命令为空"

    exe = Path(parts[0]).stem.lower()
    args = parts[1:]

    if exe in _CONFIRM_ONLY_OWNERS:
        return False, "该命令涉及运行时版本切换，请复制后在终端确认执行"

    if exe == "uv":
        if args == ["self", "update"]:
            return True, ""
        if len(args) == 3 and args[0] == "python" and args[1] == "upgrade" and _SAFE_MINOR_RE.fullmatch(args[2]):
            return True, ""
        return False, "uv 命令超出安全自升级白名单"

    if exe in ("bun", "deno") and args == ["upgrade"]:
        return True, ""

    if exe == "rustup" and args == ["update"]:
        return True, ""

    if exe == "npm":
        if len(args) == 3 and args[0] in ("install", "i") and args[1] == "-g" and _SAFE_PKG_TOKEN_RE.fullmatch(args[2]):
            return True, ""
        return False, "npm 命令超出全局包安全升级白名单"

    if exe == "pnpm":
        if args == ["self-update"]:
            return True, ""
        if len(args) == 3 and args[0] == "add" and args[1] == "-g" and _SAFE_PKG_TOKEN_RE.fullmatch(args[2]):
            return True, ""
        return False, "pnpm 命令超出安全升级白名单"

    if exe == "scoop":
        if len(args) == 2 and args[0] == "update" and _SAFE_SIMPLE_NAME_RE.fullmatch(args[1]):
            return True, ""
        return False, "scoop 命令超出单包升级白名单"

    if exe == "choco":
        if (
            len(args) in (2, 3)
            and args[0] == "upgrade"
            and _SAFE_SIMPLE_NAME_RE.fullmatch(args[1])
            and (len(args) == 2 or args[2] in ("-y", "--yes"))
        ):
            return True, ""
        return False, "choco 命令超出单包升级白名单"

    if exe in ("python", "python3", "py") and args == ["-m", "pip", "install", "--upgrade", "pip"]:
        return True, ""

    if exe in ("pip", "pip3") and args == ["install", "--upgrade", "pip"]:
        return True, ""

    return False, f"命令 `{parts[0]}` 不在自动执行白名单中，请复制后手动核对执行"


# ---------------------------------------------------------------------------
# Streaming command runner & upgrade_items
# ---------------------------------------------------------------------------


def _run_streaming_command(
    cmd: list[str],
    *,
    timeout: int = UPGRADE_TIMEOUT,
    token: CancellationToken | None = None,
    on_line: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Execute `cmd` without a console window and stream stdout+stderr line-by-line."""
    if token is not None:
        token.raise_if_cancelled()

    resolved = list(cmd)
    if resolved and not Path(resolved[0]).is_file():
        found = shutil.which(resolved[0])
        if found:
            resolved[0] = found

    proc = subprocess.Popen(
        resolved,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )

    collected: list[str] = []
    start_time = time.monotonic()

    def _consume() -> int:
        assert proc.stdout is not None
        while True:
            if token is not None and token.is_cancelled:
                raise CancelledError("升级已取消")
            if time.monotonic() - start_time > timeout:
                proc.kill()
                raise subprocess.TimeoutExpired(cmd, timeout)
            raw_line = proc.stdout.readline()
            if not raw_line:
                break
            text_line = raw_line.decode("utf-8", errors="replace").replace("\r", "").rstrip("\n")
            if text_line.strip():
                collected.append(text_line)
                if on_line is not None:
                    on_line(text_line)
        return proc.wait(timeout=max(1, int(timeout - (time.monotonic() - start_time))))

    if token is not None:
        with token.track_process(proc):
            rc = _consume()
            if token.is_cancelled:
                raise CancelledError("升级已取消")
            return rc, "\n".join(collected[-200:])

    rc = _consume()
    return rc, "\n".join(collected[-200:])


def upgrade_items(
    items: Sequence[PackageItem],
    token: CancellationToken | None = None,
    on_event: Callable[[ActionEvent], None] | None = None,
    *,
    stream_runner: Callable[..., tuple[int, str]] = _run_streaming_command,
) -> list[ActionResult]:
    """Execute upgrades sequentially in a controlled queue; one failure never stops the rest."""
    results: list[ActionResult] = []
    total = len(items)

    def emit(event: ActionEvent) -> None:
        if on_event is not None:
            on_event(event)

    for idx, item in enumerate(items, 1):
        if token is not None and token.is_cancelled:
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="upgrade",
                    stage="cancelled",
                    message="操作已取消",
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message="已取消",
                    cancelled=True,
                )
            )
            continue

        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action="upgrade",
                stage="start",
                message=f"正在处理 ({idx}/{total})：{item.name}",
                index=idx,
                count=total,
            )
        )

        # Hard safety block for Publisher mismatch
        if item.is_mismatch_blocked:
            orig_detail = str(item.metadata.get("_orig_status_detail") or "").strip()
            msg = orig_detail or item.status_detail or "检测到软件 Publisher 冲突，已禁止执行升级"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="upgrade",
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                )
            )
            continue

        # ActionKind routing
        if item.action_kind == ActionKind.WINGET_UPGRADE:
            cmd = _confirmed_winget_upgrade_command(item, "--silent")
            if not cmd:
                results.append(_stale_winget_result(item, UpdateMethod.SILENT.value))
                continue
            res = _exec_upgrade_cmd(
                item, cmd, idx, total, token, emit, stream_runner, is_winget=True
            )
            results.append(res)

        elif item.action_kind == ActionKind.OWNER_COMMAND:
            allowed, deny_reason = is_safe_owner_command(item.upgrade_command)
            if not allowed:
                cmd_preview = " ".join(item.upgrade_command) if item.upgrade_command else item.upgrade_hint
                msg = f"{deny_reason}：{cmd_preview}" if cmd_preview else deny_reason
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="command",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                        detail=cmd_preview,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                    )
                )
            else:
                res = _exec_upgrade_cmd(
                    item,
                    list(item.upgrade_command),
                    idx,
                    total,
                    token,
                    emit,
                    stream_runner,
                    is_winget=False,
                )
                results.append(res)

        elif item.action_kind == ActionKind.OPEN_RELEASE:
            opened = open_release_page(item.release_url)
            msg = f"已打开发布页：{item.release_url}" if opened else "无法打开发布页（缺少有效 http/https 链接）"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="open",
                    stage="success" if opened else "failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=opened,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=opened,
                    message=msg,
                )
            )

        elif item.action_kind == ActionKind.OPEN_STORE:
            opened = open_ms_store_updates()
            msg = "已打开微软商店「下载和更新」页面" if opened else "无法打开微软商店"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="open",
                    stage="success" if opened else "failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=opened,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=opened,
                    message=msg,
                )
            )

        else:
            msg = item.upgrade_hint or item.status_detail or "该软件为自维护或只读项，不支持自动执行升级"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="upgrade",
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                )
            )

    emit(
        ActionEvent(
            item_key="",
            action="upgrade",
            stage="done",
            message=f"批量执行完成：成功 {sum(1 for r in results if r.ok)}/{total}",
            index=total,
            count=total,
            ok=all(r.ok for r in results),
        )
    )
    return results


def _exec_upgrade_cmd(
    item: PackageItem,
    cmd: list[str],
    idx: int,
    total: int,
    token: CancellationToken | None,
    emit: Callable[[ActionEvent], None],
    stream_runner: Callable[..., tuple[int, str]],
    *,
    is_winget: bool,
    method: str = "",
    installer_kind: str = "command",
    action_name: str = "",
) -> ActionResult:
    resolved_action = action_name or ("upgrade" if is_winget else "command")

    def on_line(line: str) -> None:
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=resolved_action,
                stage="log",
                message=line,
                index=idx,
                count=total,
            )
        )

    try:
        rc, output = stream_runner(cmd, timeout=UPGRADE_TIMEOUT, token=token, on_line=on_line)
    except CancelledError:
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=resolved_action,
                stage="cancelled",
                message=f"已取消 {item.name} 的升级",
                index=idx,
                count=total,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message="升级已取消",
            cancelled=True,
            method=method,
            installer_kind=installer_kind,
        )
    except FileNotFoundError as exc:
        msg = f"未找到命令 `{cmd[0]}`：{exc}"
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=resolved_action,
                stage="failed",
                message=msg,
                index=idx,
                count=total,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message=msg,
            method=method,
            installer_kind=installer_kind,
        )
    except subprocess.TimeoutExpired:
        msg = f"执行超时（>{UPGRADE_TIMEOUT}s），建议改用「下载安装包」手动更新"
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=resolved_action,
                stage="failed",
                message=msg,
                index=idx,
                count=total,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message=msg,
            method=method,
            installer_kind=installer_kind,
        )
    except Exception as exc:
        msg = f"执行异常：{exc}"
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=resolved_action,
                stage="failed",
                message=msg,
                index=idx,
                count=total,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message=msg,
            method=method,
            installer_kind=installer_kind,
        )

    if is_winget:
        ok = is_winget_success_code(rc)
        msg, _ = explain_winget_exit_code(rc, output)
    else:
        ok = rc == 0
        msg = "命令执行成功" if ok else f"命令退出码 {rc}（请查看执行日志）"

    emit(
        ActionEvent(
            item_key=item.key,
            item_name=item.name,
            action=resolved_action,
            stage="success" if ok else "failed",
            message=msg,
            index=idx,
            count=total,
            ok=ok,
            returncode=rc,
        )
    )
    return ActionResult(
        item_key=item.key,
        item_name=item.name,
        action_kind=item.action_kind,
        ok=ok,
        message=msg,
        returncode=rc,
        stdout=output,
        method=method,
        installer_kind=installer_kind,
    )


# ---------------------------------------------------------------------------
# Atomic .part downloads with honest SHA256 verification
# ---------------------------------------------------------------------------

_INVALID_WIN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_CD_FILENAME_STAR_RE = re.compile(
    r"filename\*\s*=\s*(?:[A-Za-z0-9_-]*'[^']*')?([^;\r\n]+)", re.IGNORECASE
)
_CD_FILENAME_RE = re.compile(
    r'filename\s*=\s*(?:"([^"]+)"|([^;\r\n]+))', re.IGNORECASE
)
_KNOWN_INSTALLER_EXTS = frozenset(
    {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle", ".zip", ".7z", ".cab"}
)


def _basename_safe(raw_name: str) -> str:
    decoded = urllib.parse.unquote(raw_name.strip().strip('"').strip("'"))
    # Strip any POSIX or Windows directory prefix to block path traversal
    name = PureWindowsPath(PurePosixPath(decoded).name).name
    name = _INVALID_WIN_FILENAME_RE.sub("_", name).strip(" .")
    return name


def extract_download_filename(
    headers: Mapping[str, str] | Any,
    final_url: str,
    fallback_id: str,
    *,
    installer_type: str = "",
) -> str:
    """Derive a safe filename from Content-Disposition or redirected URL."""
    cd = ""
    content_type = ""
    if headers is not None:
        getter = getattr(headers, "get", None)
        if callable(getter):
            cd = str(getter("Content-Disposition") or getter("content-disposition") or "")
            content_type = str(getter("Content-Type") or getter("content-type") or "").lower()

    candidate = ""
    if cd:
        m_star = _CD_FILENAME_STAR_RE.search(cd)
        if m_star:
            candidate = _basename_safe(m_star.group(1))
        else:
            m_plain = _CD_FILENAME_RE.search(cd)
            if m_plain:
                candidate = _basename_safe(m_plain.group(1) or m_plain.group(2) or "")

    if not candidate and final_url:
        parsed_path = urllib.parse.urlparse(final_url).path
        if parsed_path and not parsed_path.endswith("/"):
            candidate = _basename_safe(parsed_path.rsplit("/", 1)[-1])

    if not candidate:
        candidate = _basename_safe(fallback_id) or "installer"

    suffix = Path(candidate).suffix.lower()
    if suffix not in _KNOWN_INSTALLER_EXTS:
        itype = (installer_type or "").lower()
        if "zip" in itype or "portable" in itype or "zip" in content_type:
            candidate = f"{candidate}.zip"
        elif "msi" in itype and "msix" not in itype or "x-msi" in content_type:
            candidate = f"{candidate}.msi"
        elif "msix" in itype:
            candidate = f"{candidate}.msix"
        elif not suffix:
            candidate = f"{candidate}.exe"

    return candidate


def _infer_installer_kind(filename_or_path: str, installer_type: str = "") -> str:
    """Classify installer file kind into `exe|msi|msix|zip|store|""`."""
    ext = Path(filename_or_path).suffix.lower() if filename_or_path else ""
    if ext == ".exe":
        return "exe"
    if ext == ".msi":
        return "msi"
    if ext in (".msix", ".msixbundle", ".appx", ".appxbundle"):
        return "msix"
    if ext in (".zip", ".7z", ".cab"):
        return "zip"

    itype = (installer_type or "").strip().lower()
    if "zip" in itype or "portable" in itype:
        return "zip"
    if "msix" in itype or "appx" in itype:
        return "msix"
    if "msi" in itype:
        return "msi"
    if "msstore" in itype or itype == "store":
        return "store"
    if any(tok in itype for tok in ("exe", "nullsoft", "inno", "burn", "wix", "nsis")):
        return "exe"
    return ""


def _default_installer_resolver(
    item: PackageItem, token: CancellationToken | None = None
) -> dict[str, Any]:
    try:
        from sofc.providers.winget import WinGetProvider

        return WinGetProvider().fetch_installer_info(item, token=token)
    except Exception:
        return {}


def _resolve_github_asset_default(
    item: PackageItem,
    storage: AppStorage | None = None,
    token: CancellationToken | None = None,
) -> tuple[GitHubAsset | None, str]:
    from sofc.providers.github import GitHubEnricher

    enricher = GitHubEnricher()
    if storage is not None:
        return enricher.resolve_windows_asset(item, storage, token=token)

    from sofc.cache import AppStorage as _AppStorage

    with _AppStorage(db_path=Path(":memory:")) as mem_storage:
        return enricher.resolve_windows_asset(item, mem_storage, token=token)


def _resolve_download_source(
    item: PackageItem,
    *,
    storage: AppStorage | None = None,
    token: CancellationToken | None = None,
    installer_resolver: Callable[[PackageItem, CancellationToken | None], dict[str, Any]] | None = None,
    github_asset_resolver: Callable[[PackageItem, CancellationToken | None], tuple[GitHubAsset | None, str]] | None = None,
) -> dict[str, Any]:
    """Resolve download URL + SHA256 from winget manifest and/or GitHub Releases."""
    if installer_resolver is not None:
        return installer_resolver(item, token) or {}

    def _try_github() -> dict[str, Any]:
        if github_asset_resolver is not None:
            asset, err = github_asset_resolver(item, token)
        else:
            asset, err = _resolve_github_asset_default(item, storage=storage, token=token)
        if asset is not None and asset.download_url:
            return {
                "url": asset.download_url,
                "sha256": asset.sha256,
                "filename": asset.name,
                "installer_type": asset.content_type,
                "is_store": False,
                "source": "github",
                "error": "",
            }
        return {"url": "", "sha256": "", "is_store": False, "source": "github", "error": err}

    prefer_github = bool(
        item.github_repo
        and (
            item.metadata.get("github_preferred") is True
            or item.via_github
            or item.provider != "winget"
            or item.action_kind == ActionKind.OPEN_RELEASE
        )
    )
    if prefer_github:
        gh_info = _try_github()
        if not gh_info.get("url"):
            gh_info["error"] = gh_info.get("error") or "GitHub 未找到与所选目标一致的安装包，可打开发布页检查"
        return gh_info

    wg_info = _default_installer_resolver(item, token) or {}
    if wg_info.get("url") or wg_info.get("is_store"):
        return wg_info
    return {**wg_info, "error": wg_info.get("error") or "当前来源未提供该版本的安装包；未自动切换来源"}



def _download_url_atomic(
    item: PackageItem,
    *,
    url: str,
    target_dir: Path,
    idx: int,
    total_items: int,
    used_names: set[str],
    emit: Callable[[ActionEvent], None],
    opener: Callable[..., Any],
    token: CancellationToken | None = None,
    expected_sha256: str = "",
    preferred_filename: str = "",
    installer_type: str = "",
    action_name: str = "download",
    method: str = UpdateMethod.DOWNLOAD.value,
    throttle_seconds: float = 0.15,
    emit_final_success: bool = True,
) -> ActionResult:
    """Stream `url` atomically via `.part` file with honest SHA256 verification."""
    if not is_safe_http_url(url):
        msg = f"拒绝不安全的下载地址协议：{url}"
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=action_name,
                stage="failed",
                message=msg,
                index=idx,
                count=total_items,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message=msg,
            method=method,
            open_url=item.release_url,
        )

    clean_sha = (expected_sha256 or "").strip().lower()
    part_path: Path | None = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with opener(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            headers = getattr(resp, "headers", {})
            safe_pref = _basename_safe(preferred_filename) if preferred_filename else ""
            if safe_pref:
                filename = safe_pref
            else:
                filename = extract_download_filename(
                    headers, final_url, item.id or item.name, installer_type=installer_type
                )
            if filename.lower() in used_names:
                stem = Path(filename).stem
                suf = Path(filename).suffix
                filename = f"{stem}_{idx}{suf}"
            used_names.add(filename.lower())

            final_path = target_dir / filename
            part_path = target_dir / f"{filename}.part"
            kind = _infer_installer_kind(filename, installer_type)

            content_len_raw = headers.get("Content-Length") if hasattr(headers, "get") else None
            try:
                total_bytes = int(content_len_raw) if content_len_raw else 0
            except ValueError:
                total_bytes = 0

            sha = hashlib.sha256()
            done_bytes = 0
            last_emit = 0.0

            with open(part_path, "wb") as fp:
                while True:
                    if token is not None and token.is_cancelled:
                        raise CancelledError("下载已取消")
                    chunk = resp.read(DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    fp.write(chunk)
                    sha.update(chunk)
                    done_bytes += len(chunk)

                    now = time.monotonic()
                    is_complete = total_bytes > 0 and done_bytes >= total_bytes
                    if last_emit == 0.0 or (now - last_emit >= throttle_seconds) or is_complete:
                        last_emit = now
                        pct_txt = (
                            f" ({int(done_bytes * 100 / total_bytes)}%)"
                            if total_bytes > 0
                            else ""
                        )
                        emit(
                            ActionEvent(
                                item_key=item.key,
                                item_name=item.name,
                                action=action_name,
                                stage="progress",
                                message=f"正在下载 {item.name}{pct_txt}",
                                progress_done=done_bytes,
                                progress_total=total_bytes,
                                index=idx,
                                count=total_items,
                            )
                        )

            actual_hash = sha.hexdigest().lower()
            if clean_sha:
                if actual_hash != clean_sha:
                    part_path.unlink(missing_ok=True)
                    msg = (
                        f"SHA256 校验失败（预期 {clean_sha[:12]}…，实际 {actual_hash[:12]}…），"
                        f"已删除临时文件"
                    )
                    emit(
                        ActionEvent(
                            item_key=item.key,
                            item_name=item.name,
                            action=action_name,
                            stage="failed",
                            message=msg,
                            index=idx,
                            count=total_items,
                            ok=False,
                        )
                    )
                    return ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        sha256_verified=False,
                        method=method,
                        installer_kind=kind,
                        open_url=item.release_url,
                    )
                sha_verified: bool | None = True
                ok_msg = "下载完成（SHA256 校验通过）"
            else:
                sha_verified = None
                ok_msg = "下载完成（源未提供 SHA256 哈希，未校验）"

            os.replace(part_path, final_path)
            part_path = None
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action=action_name,
                    stage="success" if emit_final_success else "verify",
                    message=ok_msg,
                    progress_done=done_bytes,
                    progress_total=total_bytes or done_bytes,
                    index=idx,
                    count=total_items,
                    ok=True if emit_final_success else None,
                    output_path=str(final_path),
                )
            )
            return ActionResult(
                item_key=item.key,
                item_name=item.name,
                action_kind=item.action_kind,
                ok=True,
                message=ok_msg,
                output_path=str(final_path),
                sha256_verified=sha_verified,
                method=method,
                installer_kind=kind,
                open_url=item.release_url,
            )

    except CancelledError:
        if part_path is not None:
            part_path.unlink(missing_ok=True)
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=action_name,
                stage="cancelled",
                message=f"已取消下载 {item.name}",
                index=idx,
                count=total_items,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message="下载已取消",
            cancelled=True,
            method=method,
            open_url=item.release_url,
        )
    except Exception as exc:
        if part_path is not None:
            part_path.unlink(missing_ok=True)
        msg = f"下载失败：{exc}"
        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=action_name,
                stage="failed",
                message=msg,
                index=idx,
                count=total_items,
                ok=False,
            )
        )
        return ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=item.action_kind,
            ok=False,
            message=msg,
            method=method,
            open_url=item.release_url,
        )


def download_items(
    items: Sequence[PackageItem],
    dest_dir: Path | None = None,
    token: CancellationToken | None = None,
    on_event: Callable[[ActionEvent], None] | None = None,
    *,
    installer_resolver: Callable[[PackageItem, CancellationToken | None], dict[str, Any]] | None = None,
    url_opener: Callable[..., Any] | None = None,
    throttle_seconds: float = 0.15,
    storage: AppStorage | None = None,
    github_asset_resolver: Callable[[PackageItem, CancellationToken | None], tuple[GitHubAsset | None, str]] | None = None,
) -> list[ActionResult]:
    """Download installers atomically via `.part` files with honest SHA256 reporting."""
    target_dir = Path(dest_dir) if dest_dir is not None else get_downloads_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    opener = url_opener or urllib.request.urlopen

    results: list[ActionResult] = []
    used_names: set[str] = set()
    total_items = len(items)

    def emit(event: ActionEvent) -> None:
        if on_event is not None:
            on_event(event)

    for idx, item in enumerate(items, 1):
        if token is not None and token.is_cancelled:
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message="下载已取消",
                    cancelled=True,
                    method=UpdateMethod.DOWNLOAD.value,
                )
            )
            continue

        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action="download",
                stage="start",
                message=f"准备下载 ({idx}/{total_items})：{item.name}",
                index=idx,
                count=total_items,
            )
        )

        if item.is_mismatch_blocked:
            orig_detail = str(item.metadata.get("_orig_status_detail") or "").strip()
            msg = orig_detail or item.status_detail or "Publisher 冲突项禁止下载安装"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="download",
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total_items,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                    method=UpdateMethod.DOWNLOAD.value,
                )
            )
            continue

        try:
            info = _resolve_download_source(
                item,
                storage=storage,
                token=token,
                installer_resolver=installer_resolver,
                github_asset_resolver=github_asset_resolver,
            )
        except CancelledError:
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message="下载已取消",
                    cancelled=True,
                    method=UpdateMethod.DOWNLOAD.value,
                )
            )
            continue
        except Exception as exc:
            msg = f"获取安装器信息失败：{exc}"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="download",
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total_items,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                    method=UpdateMethod.DOWNLOAD.value,
                )
            )
            continue

        url = str(info.get("url") or "").strip()
        expected_sha256 = str(info.get("sha256") or "").strip().lower()
        installer_type = str(info.get("installer_type") or "")
        preferred_filename = str(info.get("filename") or "")
        is_store = bool(info.get("is_store", False))

        if not url:
            if is_store or item.action_kind == ActionKind.OPEN_STORE:
                msg = "该软件来自微软商店，无独立安装包直链，请通过微软商店更新"
                ikind = "store"
            elif info.get("error"):
                msg = str(info["error"])
                ikind = ""
            elif item.via_github and item.release_url:
                msg = "最新版本领先 winget 源，请前往 GitHub 发布页手动下载"
                ikind = "release"
            else:
                msg = "软件清单未提供官方安装包下载地址"
                ikind = ""
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="download",
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total_items,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                    method=UpdateMethod.DOWNLOAD.value,
                    installer_kind=ikind,
                    open_url=item.release_url,
                )
            )
            continue

        res = _download_url_atomic(
            item,
            url=url,
            target_dir=target_dir,
            idx=idx,
            total_items=total_items,
            used_names=used_names,
            emit=emit,
            opener=opener,
            token=token,
            expected_sha256=expected_sha256,
            preferred_filename=preferred_filename,
            installer_type=installer_type,
            action_name="download",
            method=UpdateMethod.DOWNLOAD.value,
            throttle_seconds=throttle_seconds,
            emit_final_success=True,
        )
        results.append(res)

    emit(
        ActionEvent(
            item_key="",
            action="download",
            stage="done",
            message=f"下载任务完成：成功 {sum(1 for r in results if r.ok)}/{total_items}",
            index=total_items,
            count=total_items,
            ok=all(r.ok for r in results),
        )
    )
    return results


# ---------------------------------------------------------------------------
# Sequential installation (msiexec / ShellExecuteExW / explorer for .zip)
# ---------------------------------------------------------------------------

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SW_SHOWNORMAL = 1
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _shell_execute_exe(
    path: Path, *, wait: bool = False, token: CancellationToken | None = None
) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "仅 Windows 支持直接启动 .exe 安装器"

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = _SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "open"
    sei.lpFile = str(path)
    sei.lpDirectory = str(path.parent)
    sei.nShow = _SW_SHOWNORMAL

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL

    ctypes.set_last_error(0)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        if err == 1223:
            return False, "用户取消了安装或 UAC 授权"
        return False, f"启动安装程序失败（错误码 {err}）"

    hproc = sei.hProcess
    if not hproc:
        return True, "已启动安装程序"

    try:
        if not wait:
            return True, "已启动安装程序"
        while True:
            if token is not None and token.is_cancelled:
                return False, "已取消等待安装（安装向导窗口若仍开启请手动关闭）"
            res = kernel32.WaitForSingleObject(hproc, 200)
            if res == _WAIT_OBJECT_0:
                exit_code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)):
                    code = int(exit_code.value)
                    if code in (0, 3010, 1641):
                        return True, "安装完成" + ("（需要重启生效）" if code != 0 else "")
                    if code in (1223, 1602):
                        return False, "用户取消了安装"
                    return False, f"安装程序退出码 {code}"
                return True, "安装程序已结束"
            if res != _WAIT_TIMEOUT:
                return True, "安装程序已启动"
    finally:
        kernel32.CloseHandle(hproc)


def install_file(
    path: Path,
    *,
    wait: bool = False,
    token: CancellationToken | None = None,
) -> tuple[bool, str]:
    """Launch an installer safely according to its real file extension."""
    target = Path(path)
    if not target.exists():
        return False, f"安装包不存在：{target}"
    if token is not None and token.is_cancelled:
        return False, "操作已取消"

    ext = target.suffix.lower()

    if ext == ".msi":
        proc = subprocess.Popen(["msiexec", "/i", str(target)])
        if not wait:
            return True, "已启动 MSI 安装向导"
        try:
            while True:
                if token is not None and token.is_cancelled:
                    return False, "已取消等待 MSI 安装"
                rc = proc.poll()
                if rc is not None:
                    if rc in (0, 3010, 1641):
                        return True, "MSI 安装完成" + ("（需要重启生效）" if rc != 0 else "")
                    if rc in (1602, 1223):
                        return False, "用户取消了 MSI 安装"
                    if rc == 1618:
                        return False, "另一 MSI 安装程序正在运行（错误 1618），请稍后重试"
                    return False, f"MSI 安装退出码 {rc}"
                time.sleep(0.2)
        except OSError as exc:
            return False, f"MSI 安装异常：{exc}"

    if ext == ".exe":
        return _shell_execute_exe(target, wait=wait, token=token)

    if ext in (".zip", ".7z", ".cab"):
        opened = reveal_in_explorer(target)
        return (
            opened,
            "已在资源管理器中定位便携压缩包，请手动解压安装" if opened else "无法打开压缩包所在目录",
        )

    if ext in (".msix", ".msixbundle", ".appx", ".appxbundle"):
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True, "已调用 Windows 应用安装程序打开 MSIX/Appx 包"
        except OSError as exc:
            return False, f"无法打开 MSIX/Appx 安装包：{exc}"

    opened = reveal_in_explorer(target)
    return (
        opened,
        f"已在资源管理器中定位文件（{ext or '无后缀'}），请手动检查后运行"
        if opened
        else f"不支持自动安装的文件类型：{ext or '无后缀'}",
    )


def install_files_sequential(
    paths: Sequence[Path],
    on_event: Callable[[ActionEvent], None] | None = None,
    token: CancellationToken | None = None,
    *,
    installer_fn: Callable[..., tuple[bool, str]] = install_file,
) -> list[ActionResult]:
    """Install downloaded files strictly one by one to avoid UAC storms and MSI 1618."""
    results: list[ActionResult] = []
    total = len(paths)

    def emit(event: ActionEvent) -> None:
        if on_event is not None:
            on_event(event)

    for idx, raw_path in enumerate(paths, 1):
        path = Path(raw_path)
        key = str(path)
        if token is not None and token.is_cancelled:
            emit(
                ActionEvent(
                    item_key=key,
                    item_name=path.name,
                    action="install",
                    stage="cancelled",
                    message="顺序安装已取消",
                    index=idx,
                    count=total,
                    ok=False,
                    output_path=key,
                )
            )
            results.append(
                ActionResult(
                    item_key=key,
                    item_name=path.name,
                    action_kind=ActionKind.WINGET_UPGRADE,
                    ok=False,
                    message="已取消",
                    output_path=key,
                    cancelled=True,
                )
            )
            continue

        emit(
            ActionEvent(
                item_key=key,
                item_name=path.name,
                action="install",
                stage="start",
                message=f"正在顺序安装 ({idx}/{total})：{path.name}",
                index=idx,
                count=total,
                output_path=key,
            )
        )
        ok, msg = installer_fn(path, wait=True, token=token)
        emit(
            ActionEvent(
                item_key=key,
                item_name=path.name,
                action="install",
                stage="success" if ok else "failed",
                message=msg,
                index=idx,
                count=total,
                ok=ok,
                output_path=key,
            )
        )
        results.append(
            ActionResult(
                item_key=key,
                item_name=path.name,
                action_kind=ActionKind.WINGET_UPGRADE,
                ok=ok,
                message=msg,
                output_path=key,
            )
        )

    emit(
        ActionEvent(
            item_key="",
            action="install",
            stage="done",
            message=f"顺序安装结束：成功 {sum(1 for r in results if r.ok)}/{total}",
            index=total,
            count=total,
            ok=all(r.ok for r in results),
        )
    )
    return results


# ---------------------------------------------------------------------------
# Unified multi-method execution engine (`execute_items`)
# ---------------------------------------------------------------------------


def _confirmed_winget_upgrade_command(item: PackageItem, mode: str) -> list[str]:
    """Never install a different catalogue version than the one displayed."""
    shown = (item.available or "").strip()
    catalog = str(item.metadata.get("winget_available") or "").strip()
    if not catalog and not (item.via_github or item.metadata.get("github_preferred")):
        catalog = shown
    if (not _is_winget_cli_target(item)
        or not matches_concrete_version(catalog, shown)
        or compare_versions(item.installed, catalog) != -1
    ):
        return []
    cmd = ["winget", "upgrade", "--id", item.id, "--exact", "--source", "winget",
           "--version", catalog, mode, "--accept-package-agreements",
           "--accept-source-agreements"]
    if mode == "--silent":
        cmd.append("--disable-interactivity")
    scope = str(item.metadata.get("installed_scope") or "").lower()
    if scope in {"user", "machine"}:
        cmd.extend(["--scope", scope])
    architecture = str(item.metadata.get("installed_architecture") or "").lower()
    if architecture in {"x64", "x86", "arm64"}:
        cmd.extend(["--architecture", architecture])
    installer_kind = str(item.metadata.get("installed_installer_type") or "").lower()
    if installer_kind:
        cmd.extend(["--installer-type", installer_kind])
    return cmd


def _stale_winget_result(item: PackageItem, method: str) -> ActionResult:
    return ActionResult(
        item_key=item.key, item_name=item.name, action_kind=item.action_kind,
        ok=False, message="当前显示的版本与 WinGet 更新目标不一致，请重新扫描后再操作",
        method=method,
    )


def _is_winget_cli_target(item: PackageItem) -> bool:
    return (
        (item.provider or "").strip().lower() == "winget"
        and (item.source or "").strip().lower() == "winget"
        and bool((item.id or "").strip())
        and not (item.id or "").upper().startswith(("ARP\\", "MSIX\\"))
    )


def execute_items(
    items: Sequence[PackageItem],
    *,
    method_override: str = "",
    storage: AppStorage | None = None,
    dest_dir: Path | None = None,
    token: CancellationToken | None = None,
    on_event: Callable[[ActionEvent], None] | None = None,
    stream_runner: Callable[..., tuple[int, str]] = _run_streaming_command,
    installer_resolver: Callable[[PackageItem, CancellationToken | None], dict[str, Any]] | None = None,
    github_asset_resolver: Callable[[PackageItem, CancellationToken | None], tuple[GitHubAsset | None, str]] | None = None,
    url_opener: Callable[..., Any] | None = None,
    installer_fn: Callable[..., tuple[bool, str]] = install_file,
    throttle_seconds: float = 0.15,
) -> list[ActionResult]:
    """Unified controlled execution engine supporting all `UpdateMethod` strategies.

    Resolves each item's effective update method (`method_override` if valid for the
    item, otherwise `item.preferred_method` / safe default), enforces hard blocking
    on `MISMATCH_BLOCKED` items, and executes sequentially without letting one
    failure halt the rest of the queue.
    """
    from sofc.providers import compute_supported_methods

    results: list[ActionResult] = []
    used_names: set[str] = set()
    total = len(items)
    opener = url_opener or urllib.request.urlopen
    clean_override = (method_override or "").strip().lower()
    resolved_dest: Path | None = None

    def get_target_dir() -> Path:
        nonlocal resolved_dest
        if resolved_dest is None:
            resolved_dest = Path(dest_dir) if dest_dir is not None else get_downloads_dir()
            resolved_dest.mkdir(parents=True, exist_ok=True)
        return resolved_dest

    def emit(event: ActionEvent) -> None:
        if on_event is not None:
            on_event(event)

    for idx, item in enumerate(items, 1):
        if token is not None and token.is_cancelled:
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action=clean_override or item.preferred_method or "execute",
                    stage="cancelled",
                    message="操作已取消",
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message="已取消",
                    cancelled=True,
                    method=clean_override or item.preferred_method,
                )
            )
            continue

        # Hard safety barrier for Publisher mismatch — NEVER bypassed by method_override
        if item.is_mismatch_blocked:
            orig_detail = str(item.metadata.get("_orig_status_detail") or "").strip()
            msg = orig_detail or item.status_detail or "检测到软件 Publisher 冲突，已禁止执行更新"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action=UpdateMethod.READ_ONLY.value,
                    stage="failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                    method=UpdateMethod.READ_ONLY.value,
                )
            )
            continue

        supported = (
            list(item.supported_methods)
            if item.supported_methods
            else compute_supported_methods(item)
        )
        if not supported:
            supported = [UpdateMethod.READ_ONLY.value]

        if clean_override:
            if (
                clean_override not in supported
                and not (
                    clean_override == UpdateMethod.DOWNLOAD.value
                    and bool(item.github_repo)
                    and item.action_kind != ActionKind.OPEN_STORE
                )
            ):
                results.append(ActionResult(
                    item_key=item.key, item_name=item.name, action_kind=item.action_kind,
                    ok=False, method=clean_override,
                    message="当前项目不支持所选更新方式；未自动切换来源或操作",
                ))
                continue
            method = clean_override
        else:
            pref = (item.preferred_method or "").strip().lower()
            method = pref if (pref and pref in supported) else supported[0]

        emit(
            ActionEvent(
                item_key=item.key,
                item_name=item.name,
                action=method,
                stage="start",
                message=f"正在处理 ({idx}/{total})：{item.name}",
                index=idx,
                count=total,
            )
        )

        # ---- 1. SILENT ----
        if method == UpdateMethod.SILENT.value:
            if _is_winget_cli_target(item):
                cmd = _confirmed_winget_upgrade_command(item, "--silent")
                if not cmd:
                    results.append(_stale_winget_result(item, UpdateMethod.SILENT.value))
                    continue
                results.append(
                    _exec_upgrade_cmd(
                        item,
                        cmd,
                        idx,
                        total,
                        token,
                        emit,
                        stream_runner,
                        is_winget=True,
                        method=method,
                        installer_kind="command",
                        action_name="silent",
                    )
                )
            elif item.action_kind == ActionKind.OWNER_COMMAND:
                allowed, deny_reason = is_safe_owner_command(item.upgrade_command)
                if allowed:
                    results.append(
                        _exec_upgrade_cmd(
                            item,
                            list(item.upgrade_command),
                            idx,
                            total,
                            token,
                            emit,
                            stream_runner,
                            is_winget=False,
                            method=method,
                            installer_kind="command",
                            action_name="silent",
                        )
                    )
                else:
                    cmd_preview = (
                        " ".join(item.upgrade_command)
                        if item.upgrade_command
                        else item.upgrade_hint
                    )
                    msg = f"{deny_reason}：{cmd_preview}" if cmd_preview else deny_reason
                    emit(
                        ActionEvent(
                            item_key=item.key,
                            item_name=item.name,
                            action="silent",
                            stage="failed",
                            message=msg,
                            index=idx,
                            count=total,
                            ok=False,
                            detail=cmd_preview,
                        )
                    )
                    results.append(
                        ActionResult(
                            item_key=item.key,
                            item_name=item.name,
                            action_kind=item.action_kind,
                            ok=False,
                            message=msg,
                            method=method,
                            installer_kind="command",
                        )
                    )
            else:
                msg = "该软件不支持静默升级"
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="silent",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        method=method,
                    )
                )

        # ---- 2. INTERACTIVE ----
        elif method == UpdateMethod.INTERACTIVE.value:
            if _is_winget_cli_target(item):
                cmd = _confirmed_winget_upgrade_command(item, "--interactive")
                if not cmd:
                    results.append(_stale_winget_result(item, UpdateMethod.INTERACTIVE.value))
                    continue
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="interactive",
                        stage="launch",
                        message=f"正在启动 {item.name} 的官方安装向导，请按提示完成安装…",
                        index=idx,
                        count=total,
                    )
                )
                results.append(
                    _exec_upgrade_cmd(
                        item,
                        cmd,
                        idx,
                        total,
                        token,
                        emit,
                        stream_runner,
                        is_winget=True,
                        method=method,
                        installer_kind="command",
                        action_name="interactive",
                    )
                )
            else:
                # Non-winget interactive: download installer + launch wizard
                try:
                    info = _resolve_download_source(
                        item,
                        storage=storage,
                        token=token,
                        installer_resolver=installer_resolver,
                        github_asset_resolver=github_asset_resolver,
                    )
                except CancelledError:
                    results.append(
                        ActionResult(
                            item_key=item.key,
                            item_name=item.name,
                            action_kind=item.action_kind,
                            ok=False,
                            message="已取消",
                            cancelled=True,
                            method=method,
                        )
                    )
                    continue
                url = str(info.get("url") or "").strip()
                if not url:
                    msg = str(info.get("error") or "未找到可启动向导的安装包直链")
                    emit(
                        ActionEvent(
                            item_key=item.key,
                            item_name=item.name,
                            action="interactive",
                            stage="failed",
                            message=msg,
                            index=idx,
                            count=total,
                            ok=False,
                        )
                    )
                    results.append(
                        ActionResult(
                            item_key=item.key,
                            item_name=item.name,
                            action_kind=item.action_kind,
                            ok=False,
                            message=msg,
                            method=method,
                            open_url=item.release_url,
                        )
                    )
                    continue

                dl_res = _download_url_atomic(
                    item,
                    url=url,
                    target_dir=get_target_dir(),
                    idx=idx,
                    total_items=total,
                    used_names=used_names,
                    emit=emit,
                    opener=opener,
                    token=token,
                    expected_sha256=str(info.get("sha256") or ""),
                    preferred_filename=str(info.get("filename") or ""),
                    installer_type=str(info.get("installer_type") or ""),
                    action_name="interactive",
                    method=method,
                    throttle_seconds=throttle_seconds,
                    emit_final_success=False,
                )
                if not dl_res.ok:
                    results.append(dl_res)
                    continue

                dl_path = Path(dl_res.output_path)
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="interactive",
                        stage="install",
                        message=f"正在启动安装向导：{dl_path.name}",
                        index=idx,
                        count=total,
                        output_path=str(dl_path),
                    )
                )
                inst_ok, inst_msg = installer_fn(dl_path, wait=True, token=token)
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="interactive",
                        stage="success" if inst_ok else "failed",
                        message=inst_msg,
                        index=idx,
                        count=total,
                        ok=inst_ok,
                        output_path=str(dl_path),
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=inst_ok,
                        message=inst_msg,
                        output_path=str(dl_path),
                        sha256_verified=dl_res.sha256_verified,
                        method=method,
                        installer_kind=dl_res.installer_kind,
                        open_url=item.release_url,
                    )
                )

        # ---- 3. DOWNLOAD ----
        elif method == UpdateMethod.DOWNLOAD.value:
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="download",
                    stage="resolve",
                    message=f"正在解析 {item.name} 的官方安装包下载地址…",
                    index=idx,
                    count=total,
                )
            )
            try:
                info = _resolve_download_source(
                    item,
                    storage=storage,
                    token=token,
                    installer_resolver=installer_resolver,
                    github_asset_resolver=github_asset_resolver,
                )
            except CancelledError:
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message="下载已取消",
                        cancelled=True,
                        method=method,
                    )
                )
                continue
            except Exception as exc:
                msg = f"获取安装器信息失败：{exc}"
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="download",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        method=method,
                    )
                )
                continue

            url = str(info.get("url") or "").strip()
            if not url:
                is_store = bool(info.get("is_store", False))
                if is_store or item.action_kind == ActionKind.OPEN_STORE:
                    msg = "该软件来自微软商店，无独立安装包直链，请通过微软商店更新"
                    ikind = "store"
                elif info.get("error"):
                    msg = str(info["error"])
                    ikind = ""
                else:
                    msg = "未找到官方安装包下载地址"
                    ikind = ""
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="download",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        method=method,
                        installer_kind=ikind,
                        open_url=item.release_url,
                    )
                )
                continue

            results.append(
                _download_url_atomic(
                    item,
                    url=url,
                    target_dir=get_target_dir(),
                    idx=idx,
                    total_items=total,
                    used_names=used_names,
                    emit=emit,
                    opener=opener,
                    token=token,
                    expected_sha256=str(info.get("sha256") or ""),
                    preferred_filename=str(info.get("filename") or ""),
                    installer_type=str(info.get("installer_type") or ""),
                    action_name="download",
                    method=method,
                    throttle_seconds=throttle_seconds,
                    emit_final_success=True,
                )
            )

        # ---- 4. GITHUB_ASSET ----
        elif method == UpdateMethod.GITHUB_ASSET.value:
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="github_asset",
                    stage="resolve",
                    message=f"正在匹配 {item.name} 的 GitHub Releases Windows 安装包…",
                    index=idx,
                    count=total,
                )
            )
            try:
                if github_asset_resolver is not None:
                    asset, err_msg = github_asset_resolver(item, token)
                else:
                    asset, err_msg = _resolve_github_asset_default(
                        item, storage=storage, token=token
                    )
            except CancelledError:
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message="操作已取消",
                        cancelled=True,
                        method=method,
                    )
                )
                continue
            except Exception as exc:
                asset, err_msg = None, f"解析 GitHub 资产异常：{exc}"

            if asset is None or not asset.download_url:
                msg = err_msg or "未匹配到适用的 GitHub Windows 安装包，请打开发布页手动下载"
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="github_asset",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        method=method,
                        installer_kind="release",
                        open_url=item.release_url,
                    )
                )
                continue

            item.github_asset_name = asset.name
            dl_res = _download_url_atomic(
                item,
                url=asset.download_url,
                target_dir=get_target_dir(),
                idx=idx,
                total_items=total,
                used_names=used_names,
                emit=emit,
                opener=opener,
                token=token,
                expected_sha256=asset.sha256,
                preferred_filename=asset.name,
                installer_type=asset.content_type,
                action_name="github_asset",
                method=method,
                throttle_seconds=throttle_seconds,
                emit_final_success=False,
            )
            if not dl_res.ok:
                results.append(dl_res)
                continue

            dl_path = Path(dl_res.output_path)
            ikind = dl_res.installer_kind or _infer_installer_kind(dl_path.name, asset.content_type)

            if ikind in ("exe", "msi", "msix"):
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="github_asset",
                        stage="install",
                        message=f"正在启动安装器：{dl_path.name}",
                        index=idx,
                        count=total,
                        output_path=str(dl_path),
                    )
                )
                inst_ok, inst_msg = installer_fn(dl_path, wait=True, token=token)
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="github_asset",
                        stage="success" if inst_ok else "failed",
                        message=inst_msg,
                        index=idx,
                        count=total,
                        ok=inst_ok,
                        output_path=str(dl_path),
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=inst_ok,
                        message=inst_msg,
                        output_path=str(dl_path),
                        sha256_verified=dl_res.sha256_verified,
                        method=method,
                        installer_kind=ikind,
                        open_url=item.release_url,
                    )
                )
            elif ikind == "zip":
                revealed = reveal_in_explorer(dl_path)
                sha_note = (
                    "（SHA256 校验通过）"
                    if dl_res.sha256_verified is True
                    else "（源未提供 SHA256 哈希）"
                )
                zip_msg = (
                    f"便携压缩包已下载{sha_note}，已在资源管理器中定位，请解压覆盖更新"
                    if revealed
                    else f"便携压缩包已下载至 {dl_path}{sha_note}，请手动解压覆盖更新"
                )
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="github_asset",
                        stage="success",
                        message=zip_msg,
                        index=idx,
                        count=total,
                        ok=True,
                        output_path=str(dl_path),
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=True,
                        message=zip_msg,
                        output_path=str(dl_path),
                        sha256_verified=dl_res.sha256_verified,
                        method=method,
                        installer_kind="zip",
                        open_url=item.release_url,
                    )
                )
            else:
                reveal_in_explorer(dl_path)
                other_msg = f"已下载至 {dl_path}，请在资源管理器中检查后手动安装"
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="github_asset",
                        stage="success",
                        message=other_msg,
                        index=idx,
                        count=total,
                        ok=True,
                        output_path=str(dl_path),
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=True,
                        message=other_msg,
                        output_path=str(dl_path),
                        sha256_verified=dl_res.sha256_verified,
                        method=method,
                        installer_kind=ikind,
                        open_url=item.release_url,
                    )
                )

        # ---- 5. OWNER_COMMAND ----
        elif method == UpdateMethod.OWNER_COMMAND.value:
            allowed, deny_reason = is_safe_owner_command(item.upgrade_command)
            if allowed:
                results.append(
                    _exec_upgrade_cmd(
                        item,
                        list(item.upgrade_command),
                        idx,
                        total,
                        token,
                        emit,
                        stream_runner,
                        is_winget=False,
                        method=method,
                        installer_kind="command",
                        action_name="command",
                    )
                )
            else:
                cmd_preview = (
                    " ".join(item.upgrade_command)
                    if item.upgrade_command
                    else item.upgrade_hint
                )
                msg = f"{deny_reason}：{cmd_preview}" if cmd_preview else deny_reason
                emit(
                    ActionEvent(
                        item_key=item.key,
                        item_name=item.name,
                        action="command",
                        stage="failed",
                        message=msg,
                        index=idx,
                        count=total,
                        ok=False,
                        detail=cmd_preview,
                    )
                )
                results.append(
                    ActionResult(
                        item_key=item.key,
                        item_name=item.name,
                        action_kind=item.action_kind,
                        ok=False,
                        message=msg,
                        method=method,
                        installer_kind="command",
                    )
                )

        # ---- 6. OPEN_RELEASE ----
        elif method == UpdateMethod.OPEN_RELEASE.value:
            url = (
                item.release_url
                or (f"https://github.com/{item.github_repo}/releases" if item.github_repo else "")
            )
            opened = open_release_page(url)
            msg = (
                f"已打开发布页：{url}"
                if opened
                else "无法打开发布页（缺少有效 http/https 链接）"
            )
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="open_release",
                    stage="success" if opened else "failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=opened,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=opened,
                    message=msg,
                    method=method,
                    installer_kind="release",
                    open_url=url,
                )
            )

        # ---- 7. OPEN_STORE ----
        elif method == UpdateMethod.OPEN_STORE.value:
            opened = open_ms_store_updates()
            msg = "已打开微软商店「下载和更新」页面" if opened else "无法打开微软商店"
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action="open_store",
                    stage="success" if opened else "failed",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=opened,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=opened,
                    message=msg,
                    method=method,
                    installer_kind="store",
                    open_url=MS_STORE_UPDATES_URI,
                )
            )

        # ---- 8. SELF_MANAGED / READ_ONLY ----
        else:
            default_hint = (
                "该软件由内置更新器自维护，请在应用内检查更新"
                if method == UpdateMethod.SELF_MANAGED.value
                else "该软件仅提供版本提醒，不支持自动覆盖更新"
            )
            msg = item.upgrade_hint or item.status_detail or default_hint
            emit(
                ActionEvent(
                    item_key=item.key,
                    item_name=item.name,
                    action=method,
                    stage="skipped",
                    message=msg,
                    index=idx,
                    count=total,
                    ok=False,
                )
            )
            results.append(
                ActionResult(
                    item_key=item.key,
                    item_name=item.name,
                    action_kind=item.action_kind,
                    ok=False,
                    message=msg,
                    method=method,
                    open_url=item.release_url,
                )
            )

    emit(
        ActionEvent(
            item_key="",
            action=clean_override or "execute",
            stage="done",
            message=f"批量执行完成：成功 {sum(1 for r in results if r.ok)}/{total}",
            index=total,
            count=total,
            ok=all(r.ok for r in results),
        )
    )
    return results
