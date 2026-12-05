# -*- coding: utf-8 -*-
"""Core domain models, events, and cancellation primitives for SOFC."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import re
import threading
import time
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit


class Category(str, Enum):
    """Logical category of an installed software package."""

    DESKTOP = "desktop"
    DEV_ENV = "dev_env"
    CLI_TOOL = "cli_tool"
    SYSTEM = "system"


class PackageStatus(str, Enum):
    """Lifecycle / update evaluation status of a package item."""

    UPDATABLE = "updatable"
    UP_TO_DATE = "up_to_date"
    NEEDS_REVIEW = "needs_review"
    MISMATCH_BLOCKED = "mismatch_blocked"
    UNTRACKED = "untracked"
    IGNORED = "ignored"


class ActionKind(str, Enum):
    """Safe action strategy determined by the package's true owner."""

    WINGET_UPGRADE = "winget_upgrade"
    OWNER_COMMAND = "owner_command"
    OPEN_RELEASE = "open_release"
    OPEN_STORE = "open_store"
    SELF_MANAGED = "self_managed"
    READ_ONLY = "read_only"


class UpdateMethod(str, Enum):
    """Unified user-facing and execution-level update method."""

    SILENT = "silent"
    INTERACTIVE = "interactive"
    DOWNLOAD = "download"
    GITHUB_ASSET = "github_asset"
    OWNER_COMMAND = "owner_command"
    OPEN_RELEASE = "open_release"
    OPEN_STORE = "open_store"
    SELF_MANAGED = "self_managed"
    READ_ONLY = "read_only"


GLOBAL_UPDATE_METHOD_OPTIONS: tuple[str, ...] = (
    "auto",
    "silent",
    "interactive",
    "download",
    "github_asset",
    "open_release",
)

UPDATE_METHOD_META: dict[str, dict[str, str]] = {
    "auto": {
        "label": "智能推荐",
        "description": "按每个软件的真实来源自动选择最安全高效的方式",
        "tone": "accent",
    },
    UpdateMethod.SILENT.value: {
        "label": "静默升级",
        "description": "后台无打扰自动升级（WinGet 静默或安全白名单命令）",
        "tone": "accent",
    },
    UpdateMethod.INTERACTIVE.value: {
        "label": "向导升级",
        "description": "启动官方安装向导，可自选安装目录与组件",
        "tone": "info",
    },
    UpdateMethod.DOWNLOAD.value: {
        "label": "仅下载安装包",
        "description": "原子下载官方安装包并校验 SHA256，不自动安装",
        "tone": "neutral",
    },
    UpdateMethod.GITHUB_ASSET.value: {
        "label": "GitHub 直装",
        "description": "自动匹配 GitHub Releases Windows 安装包、校验并安装",
        "tone": "success",
    },
    UpdateMethod.OWNER_COMMAND.value: {
        "label": "原生命令",
        "description": "通过所属版本管理器或工具链原生命令升级",
        "tone": "info",
    },
    UpdateMethod.OPEN_RELEASE.value: {
        "label": "打开发布页",
        "description": "在默认浏览器打开官方发布页查看并下载",
        "tone": "neutral",
    },
    UpdateMethod.OPEN_STORE.value: {
        "label": "微软商店",
        "description": "打开 Microsoft Store「下载和更新」页面更新",
        "tone": "info",
    },
    UpdateMethod.SELF_MANAGED.value: {
        "label": "应用内更新",
        "description": "由软件内置更新器或安装器维护，避免外部覆盖",
        "tone": "muted",
    },
    UpdateMethod.READ_ONLY.value: {
        "label": "仅提醒",
        "description": "仅检测并提示版本状态，不执行自动替换",
        "tone": "warning",
    },
}


@dataclass
class GitHubAsset:
    """A downloadable release asset from GitHub Releases."""

    name: str
    download_url: str
    size: int = 0
    content_type: str = ""
    sha256: str = ""
    tag: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "download_url": self.download_url,
            "size": int(self.size or 0),
            "content_type": self.content_type,
            "sha256": self.sha256,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GitHubAsset:
        try:
            size_val = int(data.get("size") or 0)
        except (TypeError, ValueError):
            size_val = 0
        return cls(
            name=str(data.get("name") or ""),
            download_url=str(data.get("download_url") or ""),
            size=max(0, size_val),
            content_type=str(data.get("content_type") or ""),
            sha256=str(data.get("sha256") or "").strip().lower(),
            tag=str(data.get("tag") or "").strip(),
        )


_WS_RE = re.compile(r"\s+")


def make_package_key(
    provider: str,
    pkg_id: str,
    installed: str = "",
    disambiguator: str = "",
) -> str:
    """Build a globally unique composite key for a PackageItem.

    Avoids losing side-by-side installations (e.g. multiple CUDA or JDK versions)
    that share the same bare package ID.
    """
    prov = (provider or "unknown").strip().lower()
    pid = (pkg_id or "").strip()
    inst_norm = _WS_RE.sub("_", (installed or "").strip().lower())
    parts = [prov, pid, inst_norm]
    if disambiguator:
        parts.append(_WS_RE.sub("_", disambiguator.strip().lower()))
    return ":".join(parts)


def _coerce_enum(value: Any, enum_cls: type[Enum], default: Enum) -> Any:
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        try:
            return enum_cls(value)
        except ValueError:
            return default
    return default


@dataclass
class PackageItem:
    """Unified software item contract shared by providers, actions, cache, and UI."""

    key: str
    provider: str
    id: str
    name: str
    installed: str
    available: str = ""
    source: str = ""
    category: Category = Category.DESKTOP
    status: PackageStatus = PackageStatus.UNTRACKED
    action_kind: ActionKind = ActionKind.READ_ONLY
    owner: str = ""
    upgrade_command: list[str] = field(default_factory=list)
    upgrade_hint: str = ""
    is_major_upgrade: bool = False
    is_security_update: bool = False
    is_noise: bool = False
    is_pinned: bool = False
    publisher: str = ""
    install_location: str = ""
    release_url: str = ""
    release_notes: str = ""
    github_repo: str = ""
    via_github: bool = False
    status_detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    supported_methods: list[str] = field(default_factory=list)
    preferred_method: str = ""
    method_overridden: bool = False
    github_asset_name: str = ""

    def __post_init__(self) -> None:
        self.category = _coerce_enum(self.category, Category, Category.DESKTOP)
        self.status = _coerce_enum(self.status, PackageStatus, PackageStatus.UNTRACKED)
        self.action_kind = _coerce_enum(self.action_kind, ActionKind, ActionKind.READ_ONLY)
        if not self.key:
            self.key = make_package_key(self.provider, self.id, self.installed)
        if not isinstance(self.upgrade_command, list):
            self.upgrade_command = [str(x) for x in self.upgrade_command]
        if not isinstance(self.metadata, dict):
            self.metadata = dict(self.metadata) if self.metadata else {}
        if not isinstance(self.supported_methods, list):
            self.supported_methods = [str(x) for x in self.supported_methods if str(x)]
        else:
            self.supported_methods = [str(x) for x in self.supported_methods if str(x)]
        self.preferred_method = str(self.preferred_method or "")
        self.method_overridden = bool(self.method_overridden)
        self.github_asset_name = str(self.github_asset_name or "")

    @property
    def is_mismatch_blocked(self) -> bool:
        """Whether this package is (or was before ignoring) blocked for a Publisher mismatch."""
        if self.status == PackageStatus.MISMATCH_BLOCKED:
            return True
        orig = str(self.metadata.get("_orig_status") or "").strip().lower()
        return orig == PackageStatus.MISMATCH_BLOCKED.value

    @property
    def updatable(self) -> bool:
        """Whether this package has a confirmed, actionable update."""
        return self.status == PackageStatus.UPDATABLE

    @property
    def auto_selectable(self) -> bool:
        """Whether this package is safe to include in 'Select All'."""
        return (
            self.status == PackageStatus.UPDATABLE
            and not self.is_major_upgrade
            and not self.is_pinned
            and self.action_kind in (ActionKind.WINGET_UPGRADE, ActionKind.OWNER_COMMAND)
        )

    @property
    def selectable(self) -> bool:
        """Whether the user may manually check this row for batch actions."""
        return (
            self.status == PackageStatus.UPDATABLE
            and not self.is_pinned
            and self.action_kind
            in (
                ActionKind.WINGET_UPGRADE,
                ActionKind.OWNER_COMMAND,
                ActionKind.OPEN_RELEASE,
                ActionKind.OPEN_STORE,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dict for SQLite snapshot storage."""
        return {
            "key": self.key,
            "provider": self.provider,
            "id": self.id,
            "name": self.name,
            "installed": self.installed,
            "available": self.available,
            "source": self.source,
            "category": self.category.value,
            "status": self.status.value,
            "action_kind": self.action_kind.value,
            "owner": self.owner,
            "upgrade_command": list(self.upgrade_command),
            "upgrade_hint": self.upgrade_hint,
            "is_major_upgrade": bool(self.is_major_upgrade),
            "is_security_update": bool(self.is_security_update),
            "is_noise": bool(self.is_noise),
            "is_pinned": bool(self.is_pinned),
            "publisher": self.publisher,
            "install_location": self.install_location,
            "release_url": self.release_url,
            "release_notes": self.release_notes,
            "github_repo": self.github_repo,
            "via_github": bool(self.via_github),
            "status_detail": self.status_detail,
            "metadata": dict(self.metadata),
            "supported_methods": list(self.supported_methods),
            "preferred_method": self.preferred_method,
            "method_overridden": bool(self.method_overridden),
            "github_asset_name": self.github_asset_name,
        }

    def display_facts(self) -> dict[str, str]:
        """Independent presentation labels; publisher is not a component classifier."""
        component = self.is_noise or self.category == Category.SYSTEM
        method = self.preferred_method
        source = "未知"
        if self.is_mismatch_blocked:
            source = "已拦截"
        elif component:
            source = "仅查看"
        elif self.action_kind == ActionKind.OPEN_STORE:
            source = "微软商店"
        elif self.action_kind == ActionKind.SELF_MANAGED:
            source = "应用内更新"
        elif self.action_kind == ActionKind.OWNER_COMMAND and method != UpdateMethod.GITHUB_ASSET.value:
            source = f"工具链（{self.owner}）" if self.owner else "工具链"
        elif method == UpdateMethod.GITHUB_ASSET.value and self.github_repo:
            source = "GitHub"
        elif (
            method in (UpdateMethod.SILENT.value, UpdateMethod.INTERACTIVE.value)
            and self.provider.casefold() == self.source.casefold() == "winget"
            and self.id and not self.id.upper().startswith(("ARP" + chr(92), "MSIX" + chr(92)))
        ):
            source = "WinGet"
        elif self.github_repo and (self.via_github or self.metadata.get("github_tag")):
            source = "GitHub"
        elif self.provider.casefold() == self.source.casefold() == "winget":
            source = "WinGet"
        elif self.source.casefold() == "msstore":
            source = "微软商店"
        elif self.release_url:
            try:
                release = urlsplit(self.release_url)
                if release.scheme in ("https", "http") and release.hostname:
                    source = "GitHub" if release.hostname in ("github.com", "www.github.com") else "发布页"
            except ValueError:
                pass
        return {
            "type": "系统组件" if component else "普通应用",
            "publisher": self.publisher.strip() or "未知",
            "update_source": source,
        }

    def to_ui_dict(self) -> dict[str, Any]:
        """Serialize to a dict enriched with computed UI capability flags."""
        payload = self.to_dict()
        payload["updatable"] = self.updatable
        payload["selectable"] = self.selectable
        payload["auto_selectable"] = self.auto_selectable
        payload["display_facts"] = self.display_facts()
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackageItem:
        """Deserialize from a cached dict, tolerating missing or unknown enum values."""
        raw_cmd = data.get("upgrade_command")
        if isinstance(raw_cmd, (list, tuple)):
            upgrade_command = [str(part) for part in raw_cmd]
        else:
            upgrade_command = []

        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        raw_methods = data.get("supported_methods")
        if isinstance(raw_methods, (list, tuple)):
            supported_methods = [str(m) for m in raw_methods if str(m)]
        else:
            supported_methods = []

        provider = str(data.get("provider", ""))
        pkg_id = str(data.get("id", ""))
        installed = str(data.get("installed", ""))
        key = str(data.get("key", "")) or make_package_key(provider, pkg_id, installed)

        return cls(
            key=key,
            provider=provider,
            id=pkg_id,
            name=str(data.get("name", "")),
            installed=installed,
            available=str(data.get("available", "")),
            source=str(data.get("source", "")),
            category=_coerce_enum(data.get("category"), Category, Category.DESKTOP),
            status=_coerce_enum(data.get("status"), PackageStatus, PackageStatus.UNTRACKED),
            action_kind=_coerce_enum(data.get("action_kind"), ActionKind, ActionKind.READ_ONLY),
            owner=str(data.get("owner", "")),
            upgrade_command=upgrade_command,
            upgrade_hint=str(data.get("upgrade_hint", "")),
            is_major_upgrade=bool(data.get("is_major_upgrade", False)),
            is_security_update=bool(data.get("is_security_update", False)),
            is_noise=bool(data.get("is_noise", False)),
            is_pinned=bool(data.get("is_pinned", False)),
            publisher=str(data.get("publisher", "")),
            install_location=str(data.get("install_location", "")),
            release_url=str(data.get("release_url", "")),
            release_notes=str(data.get("release_notes", "")),
            github_repo=str(data.get("github_repo", "")),
            via_github=bool(data.get("via_github", False)),
            status_detail=str(data.get("status_detail", "")),
            metadata=metadata,
            supported_methods=supported_methods,
            preferred_method=str(data.get("preferred_method", "")),
            method_overridden=bool(data.get("method_overridden", False)),
            github_asset_name=str(data.get("github_asset_name", "")),
        )


class CancelledError(Exception):
    """Raised when an operation is aborted via a CancellationToken."""


class CancellationToken:
    """Thread-safe cancellation token that tracks and terminates child subprocesses."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._processes: set[Any] = set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self, message: str = "操作已取消") -> None:
        if self._event.is_set():
            raise CancelledError(message)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until cancelled or timeout elapses; returns True if cancelled."""
        return self._event.wait(timeout)

    def register_process(self, proc: Any) -> None:
        """Register a running subprocess so cancel() can terminate it safely.

        If the token is already cancelled, the process is terminated immediately.
        """
        if proc is None:
            return
        terminate_now = False
        with self._lock:
            if self._event.is_set():
                terminate_now = True
            else:
                self._processes.add(proc)
        if terminate_now:
            self._safe_terminate(proc)

    def unregister_process(self, proc: Any) -> None:
        """Remove a finished subprocess from tracking."""
        if proc is None:
            return
        with self._lock:
            self._processes.discard(proc)

    @contextmanager
    def track_process(self, proc: Any) -> Iterator[Any]:
        """Context manager that registers a subprocess and unregisters it on exit."""
        self.register_process(proc)
        try:
            yield proc
        finally:
            self.unregister_process(proc)

    def cancel(self) -> None:
        """Mark token cancelled and non-blockingly terminate all tracked subprocesses."""
        with self._lock:
            self._event.set()
            procs = list(self._processes)
            self._processes.clear()

        still_alive: list[Any] = []
        for proc in procs:
            if self._safe_terminate(proc):
                still_alive.append(proc)

        if still_alive:
            threading.Thread(
                target=self._escalate_kill,
                args=(still_alive, 1.5),
                daemon=True,
            ).start()

    @staticmethod
    def _safe_terminate(proc: Any) -> bool:
        """Terminate a single process if still running; returns True if terminate was sent."""
        try:
            poll = getattr(proc, "poll", None)
            if callable(poll) and poll() is not None:
                return False
            terminate = getattr(proc, "terminate", None)
            if callable(terminate):
                terminate()
                return True
        except OSError:
            pass
        return False

    @staticmethod
    def _escalate_kill(procs: list[Any], grace_seconds: float) -> None:
        time.sleep(grace_seconds)
        for proc in procs:
            try:
                poll = getattr(proc, "poll", None)
                kill = getattr(proc, "kill", None)
                if callable(poll) and poll() is None and callable(kill):
                    kill()
            except OSError:
                pass


@dataclass
class ScanProgress:
    """Progress notification emitted during multi-provider scanning."""

    stage: str
    message: str
    completed: int = 0
    total: int = 0
    provider: str = ""
    items_found: int = 0
    done: bool = False
    error: str = ""

    @property
    def fraction(self) -> float | None:
        if self.total <= 0:
            return None
        return max(0.0, min(1.0, self.completed / self.total))


@dataclass
class ActionEvent:
    """Progress / log event emitted while executing upgrades or downloads."""

    item_key: str
    item_name: str = ""
    action: str = ""
    stage: str = ""
    message: str = ""
    progress_done: int = 0
    progress_total: int = 0
    index: int = 0
    count: int = 0
    ok: bool | None = None
    output_path: str = ""
    returncode: int | None = None
    detail: str = ""
    timestamp: float = field(default_factory=time.time)


@dataclass
class ActionResult:
    """Final outcome for a single package upgrade/download action."""

    item_key: str
    item_name: str
    action_kind: ActionKind
    ok: bool
    message: str = ""
    output_path: str = ""
    sha256_verified: bool | None = None
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    cancelled: bool = False
    method: str = ""
    installer_kind: str = ""
    open_url: str = ""

    @property
    def downloaded_path(self) -> str:
        """Alias for `output_path` when an installer/archive was downloaded."""
        return self.output_path

    def to_dict(self) -> dict[str, Any]:
        """Serialize action outcome to a JSON-compatible dictionary for UI bridges."""
        kind_val = (
            self.action_kind.value
            if isinstance(self.action_kind, ActionKind)
            else str(self.action_kind)
        )
        return {
            "item_key": self.item_key,
            "item_name": self.item_name,
            "action_kind": kind_val,
            "ok": bool(self.ok),
            "message": self.message,
            "output_path": self.output_path,
            "downloaded_path": self.output_path,
            "sha256_verified": self.sha256_verified,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "cancelled": bool(self.cancelled),
            "method": self.method,
            "installer_kind": self.installer_kind,
            "open_url": self.open_url,
        }


@dataclass
class ReleaseNotes:
    """Structured release notes payload fetched from GitHub, winget, or cache."""

    text: str = ""
    release_url: str = ""
    homepage: str = ""
    source: str = ""
    version: str = ""
