# -*- coding: utf-8 -*-
"""Unified ScanEngine orchestrating WinGet, DevToolchain, and GitHub providers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Callable

from sofc.cache import AppSettings, AppStorage, WatchConfig
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    UpdateMethod,
)
from sofc.providers.dev_env import DevToolchainProvider
from sofc.versioning import (
    clean_version,
    compare_versions,
    extract_minor,
    is_major_upgrade,
    is_unknown_version,
    matches_concrete_version,
)


@dataclass
class ScanResult:
    """Result payload returned by ScanEngine.scan()."""

    items: list[PackageItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scanned_at: float = 0.0
    watch_error: str = ""


# ---------------------------------------------------------------------------
# Owner-Aware priority & deduplication
# ---------------------------------------------------------------------------

_OWNER_HIGH_PRIORITY = frozenset(
    {"nvm", "fnm", "volta", "uv", "bun", "deno", "rustup", "npm", "pnpm", "pip"}
)
_OWNER_PKG_MANAGERS = frozenset({"scoop", "choco"})
_DEDICATED_PROVIDERS = frozenset(
    {"vswhere", "self", "java", "dotnet", "cuda", "dev_env", "wsl"}
)


def owner_priority(item: PackageItem) -> int:
    """Compute Owner-Aware precedence score (higher wins when merging duplicates).

    Order:
      version managers / self-managed CLIs (500)
      > Scoop / Chocolatey (400)
      > WinGet tracked (300)
      > dedicated probes / self-managed (250)
      > GitHub standalone portable (200)
      > pure ARP / MSIX / untracked (100)
    """
    owner = (item.owner or "").strip().lower()
    prov = (item.provider or "").strip().lower()
    src = (item.source or "").strip().lower()
    pid = item.id or ""

    if owner in _OWNER_HIGH_PRIORITY or prov in _OWNER_HIGH_PRIORITY:
        return 500
    if owner in _OWNER_PKG_MANAGERS or prov in _OWNER_PKG_MANAGERS:
        return 400
    if (
        prov == "winget"
        and src in {"winget", "msstore"}
        and not pid.startswith(("ARP\\", "MSIX\\"))
    ):
        return 300
    if prov in _DEDICATED_PROVIDERS:
        return 250
    if prov == "portable":
        return 200
    return 100


_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)

_JAVA_WINGET_PREFIXES = (
    "jdk-",
    "oracle.jdk.",
    "eclipseadoptium.",
    "adoptopenjdk.",
    "microsoft.openjdk.",
    "azul.zulu.",
    "amazon.corretto.",
    "bellsoft.liberica.",
    "sap.sapmachine.",
    "redhat.openjdk.",
)

_VS_EXCLUDE_TOKENS = (
    "visual studio code",
    "code - insiders",
    "installer",
    "redistributable",
    "c++",
    "tools for office",
    "tools for applications",
    "vcruntimes",
)


def _norm_token(s: str) -> str:
    return _NON_WORD_RE.sub("", (s or "").lower()).replace("_", "")


def _dedup_bucket(item: PackageItem) -> tuple[str, ...]:
    """Map a PackageItem to its Owner-Aware deduplication bucket.

    Side-by-side multi-version toolchains (CUDA, Python, JDK, .NET, Visual Studio)
    embed their version/branch into the bucket so coexisting versions are NEVER lost.
    """
    if item.is_mismatch_blocked:
        return ("blocked", item.key)

    pid_low = (item.id or "").strip().lower()
    name_low = (item.name or "").strip().lower()
    prov_low = (item.provider or "").strip().lower()
    cleaned_ver = clean_version(item.installed)

    # --- Single-instance canonical product families ---
    if pid_low in {"bun", "oven-sh.bun"} or name_low == "bun" or pid_low.endswith("\\bun"):
        return ("family", "bun")
    if pid_low in {"deno", "denoland.deno"} or name_low == "deno":
        return ("family", "deno")
    if pid_low in {"uv", "astral-sh.uv"} or name_low == "uv":
        return ("family", "uv")
    if pid_low in {"pnpm", "npm:pnpm", "pnpm.pnpm"} or name_low == "pnpm":
        return ("family", "pnpm")
    if (
        pid_low in {"node.js", "nodejs", "node", "openjs.nodejs", "openjs.nodejs.lts"}
        or name_low in {"node.js", "nodejs"}
        or (prov_low in {"nvm", "fnm", "volta"} and "node" in pid_low)
    ):
        return ("family", "nodejs")
    if pid_low in {"golang.go", "go"} or name_low in {"go", "go programming language"}:
        return ("family", "go")
    if (
        pid_low in {"git-lfs", "github.gitlfs", "git.lfs"}
        or name_low in {"git lfs", "git-lfs"}
        or name_low.startswith("git lfs ")
    ):
        return ("family", "git-lfs")
    if pid_low in {"github.cli", "gh"} or name_low in {"github cli", "github cli (gh)"}:
        return ("family", "gh")
    if pid_low in {"rustlang.rustup", "rustup:rustup"} or name_low == "rustup":
        return ("family", "rustup")
    if pid_low == "google.chrome" or name_low == "google chrome" or pid_low.endswith("\\google chrome"):
        return ("family", "google-chrome")

    # --- Multi-version side-by-side families (preserve distinct versions!) ---
    if (
        pid_low == "nvidia.cuda"
        or prov_low == "cuda"
        or "cuda toolkit" in name_low
        or name_low.startswith("nvidia cuda")
    ):
        mm = extract_minor(item.installed)
        branch = f"{mm[0]}.{mm[1]}" if mm else (cleaned_ver or item.installed.lower())
        return ("multi", "cuda", branch)

    if (
        pid_low.startswith(("python.python.", "python-"))
        or (prov_low in {"uv", "dev_env"} and pid_low.startswith("python"))
        or re.match(r"^python\s+\d+\.\d+", name_low)
    ):
        ver_part = cleaned_ver or item.installed.lower()
        return ("multi", "python", ver_part)

    if (
        prov_low == "java"
        or pid_low.startswith(_JAVA_WINGET_PREFIXES)
        or (
            "java" in name_low
            and ("development kit" in name_low or "jdk" in name_low)
        )
        or any(tok in name_low for tok in ("openjdk", "temurin jdk", "corretto", "zulu jdk"))
    ):
        ver_part = cleaned_ver or item.installed.lower()
        return ("multi", "java", ver_part)

    if prov_low == "dotnet" or pid_low.startswith("microsoft.dotnet."):
        ver_part = cleaned_ver or item.installed.lower()
        kind = "sdk" if "sdk" in pid_low or "sdk" in name_low else "runtime"
        return ("multi", "dotnet", kind, ver_part)

    is_vs_product = (
        prov_low == "vswhere"
        or (
            pid_low.startswith("microsoft.visualstudio.")
            and not any(tok in pid_low or tok in name_low for tok in _VS_EXCLUDE_TOKENS)
        )
        or (
            name_low.startswith("visual studio ")
            and not any(tok in name_low for tok in _VS_EXCLUDE_TOKENS)
        )
    )
    if is_vs_product:
        ver_part = cleaned_ver or item.installed.lower()
        return ("multi", "vs", _norm_token(item.name), ver_part)

    # Default: composite key preserves side-by-side installs cleanly
    return ("key", item.key)


def _item_richness(item: PackageItem) -> tuple[int, int, int, int]:
    """Tie-breaker when two items in the same bucket share equal owner priority."""
    known_ver = 0 if is_unknown_version(item.installed) else 1
    has_avail = 1 if item.available else 0
    has_cmd = 1 if item.upgrade_command else 0
    has_repo = 1 if item.github_repo else 0
    return (known_ver, has_avail, has_cmd, has_repo)


def _merge_pair(winner: PackageItem, loser: PackageItem) -> PackageItem:
    """Enrich `winner` with non-conflicting metadata from `loser` without losing ownership."""
    merged_ids: list[str] = list(winner.metadata.get("merged_ids", []))
    for cid in (loser.id, *loser.metadata.get("merged_ids", [])):
        if cid and cid != winner.id and cid not in merged_ids:
            merged_ids.append(cid)
    if merged_ids:
        winner.metadata["merged_ids"] = merged_ids

    if is_unknown_version(winner.installed) and not is_unknown_version(loser.installed):
        winner.installed = loser.installed

    if not winner.publisher and loser.publisher:
        winner.publisher = loser.publisher
    if not winner.install_location and loser.install_location:
        winner.install_location = loser.install_location
    if not winner.github_repo and loser.github_repo:
        winner.github_repo = loser.github_repo
    if not winner.release_url and loser.release_url:
        winner.release_url = loser.release_url
    if not winner.release_notes and loser.release_notes:
        winner.release_notes = loser.release_notes
    if loser.is_pinned:
        winner.is_pinned = True

    # Preserve non-colliding metadata keys from loser
    for k, v in loser.metadata.items():
        if k not in winner.metadata and k != "merged_ids":
            winner.metadata[k] = v

    # Enrich available version if winner lacked one (e.g. offline dev probe + winget update)
    if (
        not winner.available
        and loser.available
        and loser.status == PackageStatus.UPDATABLE
        and winner.status in (PackageStatus.UP_TO_DATE, PackageStatus.UNTRACKED)
        and not is_unknown_version(winner.installed)
    ):
        cmp_res = compare_versions(winner.installed, loser.available)
        if cmp_res is not None and cmp_res < 0:
            winner.available = loser.available
            winner.status = PackageStatus.UPDATABLE
            winner.is_major_upgrade = is_major_upgrade(winner.installed, loser.available)
            if not winner.status_detail or "暂未联机" in winner.status_detail:
                winner.status_detail = loser.status_detail or "检测到新版本"

    return winner


def deduplicate_items(items: list[PackageItem]) -> list[PackageItem]:
    """Deduplicate items using Owner-Aware priority while preserving multi-version installs."""
    buckets: dict[tuple[str, ...], PackageItem] = {}
    order: list[tuple[str, ...]] = []

    for item in items:
        bucket = _dedup_bucket(item)
        existing = buckets.get(bucket)
        if existing is None:
            buckets[bucket] = item
            order.append(bucket)
            continue

        new_score = (owner_priority(item), _item_richness(item))
        old_score = (owner_priority(existing), _item_richness(existing))
        if new_score > old_score:
            buckets[bucket] = _merge_pair(item, existing)
        else:
            buckets[bucket] = _merge_pair(existing, item)

    return [buckets[b] for b in order]


_STATUS_SORT_ORDER: dict[PackageStatus, int] = {
    PackageStatus.UPDATABLE: 0,
    PackageStatus.MISMATCH_BLOCKED: 1,
    PackageStatus.NEEDS_REVIEW: 2,
    PackageStatus.UP_TO_DATE: 3,
    PackageStatus.UNTRACKED: 4,
    PackageStatus.IGNORED: 5,
}


def _sort_items(items: list[PackageItem]) -> list[PackageItem]:
    return sorted(
        items,
        key=lambda it: (
            1 if it.is_noise else 0,
            _STATUS_SORT_ORDER.get(it.status, 9),
            1 if it.is_major_upgrade else 0,
            (it.name or it.id).lower(),
            it.installed.lower(),
        ),
    )


# ---------------------------------------------------------------------------
# Safe update method calculation & preference resolution
# ---------------------------------------------------------------------------

_SAFE_SELF_UPGRADE_OWNERS = frozenset(
    {"uv", "bun", "deno", "npm", "pnpm", "pip", "scoop", "choco", "rustup"}
)
_CONFIRM_ONLY_OWNERS = frozenset({"nvm", "fnm", "volta", "pyenv", "conda"})
_PROTECTED_READONLY_PROVIDERS = frozenset({"cuda", "java", "dotnet", "wsl"})
_PROTECTED_READONLY_OWNERS = frozenset({"git", "msix_system", "system"})


def _is_safe_owner_command_item(item: PackageItem) -> bool:
    """Determine if an OWNER_COMMAND item is eligible for safe one-click `silent` upgrade."""
    owner = (item.owner or "").strip().lower()
    prov = (item.provider or "").strip().lower()
    if owner in _CONFIRM_ONLY_OWNERS or prov in _CONFIRM_ONLY_OWNERS:
        return False
    if item.upgrade_command:
        from sofc.actions import is_safe_owner_command

        allowed, _ = is_safe_owner_command(item.upgrade_command)
        return allowed
    return owner in _SAFE_SELF_UPGRADE_OWNERS or prov in _SAFE_SELF_UPGRADE_OWNERS


def _is_protected_readonly_item(item: PackageItem) -> bool:
    """Return True for toolchains/components that must remain strictly read-only."""
    orig_status = str(item.metadata.get("_orig_status") or "").strip().lower()
    if (
        item.status == PackageStatus.NEEDS_REVIEW
        or orig_status == PackageStatus.NEEDS_REVIEW.value
    ):
        return True

    prov = (item.provider or "").strip().lower()
    owner = (item.owner or "").strip().lower()
    pid_low = (item.id or "").strip().lower()
    name_low = (item.name or "").strip().lower()

    if prov in _PROTECTED_READONLY_PROVIDERS or owner in _PROTECTED_READONLY_OWNERS:
        return True
    if prov == "dev_env" and pid_low.startswith("python"):
        return True
    if (
        pid_low == "nvidia.cuda"
        or "cuda toolkit" in name_low
        or name_low.startswith("nvidia cuda")
    ):
        return True
    if (
        pid_low.startswith(_JAVA_WINGET_PREFIXES)
        or ("java" in name_low and ("development kit" in name_low or "jdk" in name_low))
        or any(tok in name_low for tok in ("openjdk", "temurin jdk", "corretto", "zulu jdk"))
    ):
        return True
    return False


def _append_unique(methods: list[str], method: str) -> None:
    if method and method not in methods:
        methods.append(method)


def compute_supported_methods(item: PackageItem) -> list[str]:
    """Compute the strictly safe, ordered list of `UpdateMethod` values for `item`."""
    # Hard safety barriers: Publisher mismatch & system noise are strictly read-only.
    if item.is_mismatch_blocked or item.is_noise:
        return [UpdateMethod.READ_ONLY.value]

    has_release_url = bool((item.release_url or "").strip())
    has_github_repo = bool((item.github_repo or "").strip())
    methods: list[str] = []

    if item.action_kind == ActionKind.READ_ONLY:
        if not _is_protected_readonly_item(item):
            prov = (item.provider or "").strip().lower()
            src = (item.source or "").strip().lower()
            pid_upper = (item.id or "").strip().upper()
            is_manageable_winget = (
                prov == "winget"
                and src == "winget"
                and bool(pid_upper)
                and not pid_upper.startswith(("ARP\\", "MSIX\\"))
                and item.status in (PackageStatus.UP_TO_DATE, PackageStatus.IGNORED)
            )
            if is_manageable_winget:
                _append_unique(methods, UpdateMethod.SILENT.value)
                _append_unique(methods, UpdateMethod.INTERACTIVE.value)
                _append_unique(methods, UpdateMethod.DOWNLOAD.value)
                if has_github_repo:
                    _append_unique(methods, UpdateMethod.GITHUB_ASSET.value)
                if has_release_url or has_github_repo:
                    _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
                return methods
            if has_github_repo:
                _append_unique(methods, UpdateMethod.GITHUB_ASSET.value)
                _append_unique(methods, UpdateMethod.DOWNLOAD.value)
                _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
                return methods

        _append_unique(methods, UpdateMethod.READ_ONLY.value)
        if has_release_url:
            _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        return methods

    if item.action_kind == ActionKind.OPEN_STORE:
        return [UpdateMethod.OPEN_STORE.value]

    if item.action_kind == ActionKind.SELF_MANAGED:
        _append_unique(methods, UpdateMethod.SELF_MANAGED.value)
        if has_release_url:
            _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        return methods

    if item.action_kind == ActionKind.WINGET_UPGRADE:
        _append_unique(methods, UpdateMethod.SILENT.value)
        _append_unique(methods, UpdateMethod.INTERACTIVE.value)
        _append_unique(methods, UpdateMethod.DOWNLOAD.value)
        if has_github_repo:
            _append_unique(methods, UpdateMethod.GITHUB_ASSET.value)
        if has_release_url or has_github_repo:
            _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        return methods

    if item.action_kind == ActionKind.OWNER_COMMAND:
        if _is_safe_owner_command_item(item):
            _append_unique(methods, UpdateMethod.SILENT.value)
            _append_unique(methods, UpdateMethod.OWNER_COMMAND.value)
            if has_github_repo:
                _append_unique(methods, UpdateMethod.GITHUB_ASSET.value)
            if has_release_url:
                _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        else:
            # Version-manager controlled (e.g. NVM/fnm/Volta): NEVER expose silent/winget override.
            _append_unique(methods, UpdateMethod.OWNER_COMMAND.value)
            if has_release_url:
                _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        return methods

    if item.action_kind == ActionKind.OPEN_RELEASE:
        if has_github_repo:
            _append_unique(methods, UpdateMethod.GITHUB_ASSET.value)
            _append_unique(methods, UpdateMethod.DOWNLOAD.value)
            has_winget_upgrade = (
                (item.provider or "").strip().lower() == "winget"
                and (item.source or "").strip().lower() == "winget"
                and not (item.id or "").upper().startswith(("ARP\\", "MSIX\\"))
                and (
                    bool(item.metadata.get("winget_available"))
                    or (
                        bool(item.upgrade_command)
                        and str(item.upgrade_command[0]).strip().lower() == "winget"
                    )
                )
            )
            if has_winget_upgrade:
                _append_unique(methods, UpdateMethod.SILENT.value)
                _append_unique(methods, UpdateMethod.INTERACTIVE.value)
            _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        else:
            _append_unique(methods, UpdateMethod.OPEN_RELEASE.value)
        return methods

    return [UpdateMethod.READ_ONLY.value]


def resolve_preferred_method(
    item: PackageItem,
    settings: AppSettings,
) -> tuple[str, bool]:
    """Resolve `(preferred_method, is_overridden)` for `item` under `settings`.

    Priority:
      1. Per-package override (if still within `supported_methods`)
      2. Global `settings.default_update_method` (if not `"auto"` and in `supported_methods`)
      3. Smart default (`supported_methods[0]`)
    """
    supported = list(item.supported_methods) if item.supported_methods else compute_supported_methods(item)
    if not supported:
        return UpdateMethod.READ_ONLY.value, False

    overrides = settings.package_update_methods or {}
    pkg_override = ""
    if item.id and item.id in overrides:
        pkg_override = overrides[item.id]
    elif item.key and item.key in overrides:
        pkg_override = overrides[item.key]

    if pkg_override and pkg_override in supported:
        return pkg_override, True

    global_pref = (settings.default_update_method or "auto").strip().lower()
    if global_pref != "auto" and global_pref in supported:
        return global_pref, False

    return supported[0], False


# ---------------------------------------------------------------------------
# ScanEngine
# ---------------------------------------------------------------------------


def _load_default_winget_provider() -> Any | None:
    try:
        from sofc.providers.winget import WinGetProvider

        return WinGetProvider()
    except ImportError:
        return None


def _load_default_github_enricher() -> Any | None:
    try:
        from sofc.providers.github import GitHubEnricher

        return GitHubEnricher()
    except ImportError:
        return None


class ScanEngine:
    """Unified multi-provider scan orchestrator, ignore manager, and notes router."""

    def __init__(
        self,
        storage: AppStorage,
        base_dir: Path | None = None,
        *,
        winget_provider: Any | None = None,
        dev_provider: Any | None = None,
        github_enricher: Any | None = None,
    ) -> None:
        self.storage = storage
        self.base_dir = Path(base_dir) if base_dir is not None else storage.base_dir
        self._winget = winget_provider
        self._dev = dev_provider if dev_provider is not None else DevToolchainProvider()
        self._github = github_enricher

    @property
    def winget_provider(self) -> Any | None:
        if self._winget is None:
            self._winget = _load_default_winget_provider()
        return self._winget

    @property
    def github_enricher(self) -> Any | None:
        if self._github is None:
            self._github = _load_default_github_enricher()
        return self._github

    def scan(
        self,
        token: CancellationToken | None = None,
        on_progress: Callable[[ScanProgress], None] | None = None,
        on_partial_items: Callable[[list[PackageItem]], None] | None = None,
    ) -> ScanResult:
        """Run Stage 1 (parallel WinGet + DevEnv + Standalone) and Stage 2 (GitHub)."""
        if token is not None:
            token.raise_if_cancelled()

        def emit(stage: str, msg: str, *, done: bool = False, items_found: int = 0) -> None:
            if on_progress is not None:
                on_progress(
                    ScanProgress(
                        stage=stage,
                        message=msg,
                        items_found=items_found,
                        done=done,
                    )
                )

        warnings: list[str] = []
        watch: WatchConfig = self.storage.load_watch_config(self.base_dir)
        watch_error = watch.error
        if watch_error:
            warnings.append(watch_error)
        warnings.extend(watch.warnings)

        emit("scan", "正在并发扫描 WinGet、本机开发环境与便携软件…")

        wg_provider = self.winget_provider
        gh_enricher = self.github_enricher

        def run_winget() -> tuple[list[PackageItem], list[str]]:
            if wg_provider is None:
                return [], ["WinGetProvider 模块不可用，已跳过 WinGet 扫描"]
            return wg_provider.scan(self.storage, token=token, on_progress=on_progress)

        def run_dev() -> tuple[list[PackageItem], list[str]]:
            if self._dev is None:
                return [], []
            return self._dev.scan(self.storage, token=token, on_progress=on_progress)

        def run_standalone() -> list[PackageItem]:
            if gh_enricher is None or not watch.standalone:
                return []
            return gh_enricher.scan_standalone_watches(watch, self.storage, token=token)

        raw_items: list[PackageItem] = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_wg = pool.submit(run_winget)
            f_dev = pool.submit(run_dev)
            f_st = pool.submit(run_standalone)

            for label, fut, is_pair in (
                ("WinGet", f_wg, True),
                ("开发环境", f_dev, True),
                ("便携软件", f_st, False),
            ):
                try:
                    res = fut.result()
                except CancelledError:
                    raise
                except Exception as exc:
                    warnings.append(f"{label} 扫描异常：{exc}")
                    continue

                if is_pair:
                    items_part, warn_part = res
                    raw_items.extend(items_part)
                    warnings.extend(warn_part)
                else:
                    raw_items.extend(res)

        if token is not None:
            token.raise_if_cancelled()

        emit("merge", "正在合并多源结果并执行 Owner-Aware 去重…")
        merged = _sort_items(deduplicate_items(raw_items))
        self.apply_ignore_rules(merged)
        self.resolve_update_methods(merged)

        if on_partial_items is not None:
            on_partial_items(list(merged))

        # Stage 2: GitHub zero-quota enrichment
        if gh_enricher is not None:
            emit("github", "正在通过 GitHub 零配额通道校验上游版本…", items_found=len(merged))
            try:
                discover = getattr(gh_enricher, "discover_repo", None)
                populate = getattr(self._winget, "populate_github_metadata", None)
                if callable(discover) and callable(populate):
                    unresolved = [
                        item for item in merged
                        if item.provider.lower() == "winget"
                        and item.source.lower() == "winget"
                        and not item.is_mismatch_blocked
                        and (
                            not discover(item, self.storage, watch=watch)
                            or not item.metadata.get("github_manifest_installer_repo")
                        )
                    ]
                    if unresolved:
                        emit("github", "正在从 WinGet 官方软件包清单识别 GitHub 仓库…",
                             items_found=len(unresolved))
                        populate(unresolved, self.storage, token=token)
                gh_warnings = gh_enricher.enrich_items(
                    merged,
                    watch,
                    self.storage,
                    token=token,
                    on_progress=on_progress,
                )
                if gh_warnings:
                    warnings.extend(gh_warnings)
            except CancelledError:
                raise
            except Exception as exc:
                warnings.append(f"GitHub 上游校验异常：{exc}")

        if token is not None:
            token.raise_if_cancelled()

        # Re-apply ignore rules (in case GitHub updated `available`), resolve update methods, and sort
        self.apply_ignore_rules(merged)
        self.resolve_update_methods(merged)
        merged = _sort_items(merged)

        scanned_at = self.storage.save_scan_snapshot(merged, scanned_at=time.time())
        emit("done", f"扫描完成：共 {len(merged)} 项", done=True, items_found=len(merged))

        return ScanResult(
            items=merged,
            warnings=warnings,
            scanned_at=scanned_at,
            watch_error=watch_error,
        )

    def apply_ignore_rules(self, items: list[PackageItem]) -> list[PackageItem]:
        """Apply persisted ignore/skip rules to `items`, supporting clean unignore restore."""
        for item in items:
            candidate_ids = [item.id, item.key]
            merged_ids = item.metadata.get("merged_ids")
            if isinstance(merged_ids, list):
                candidate_ids.extend(str(x) for x in merged_ids if x)

            ignored = False
            reason = ""
            for cid in candidate_ids:
                if not cid:
                    continue
                is_ign, ign_reason = self.storage.is_ignored(cid, item.available)
                if is_ign:
                    ignored = True
                    reason = ign_reason
                    break

            if ignored:
                if item.status != PackageStatus.IGNORED:
                    item.metadata["_orig_status"] = item.status.value
                    item.metadata["_orig_status_detail"] = item.status_detail
                item.status = PackageStatus.IGNORED
                item.status_detail = reason
            elif item.status == PackageStatus.IGNORED and "_orig_status" in item.metadata:
                orig_raw = str(item.metadata.pop("_orig_status"))
                try:
                    item.status = PackageStatus(orig_raw)
                except ValueError:
                    item.status = (
                        PackageStatus.UPDATABLE if item.available else PackageStatus.UP_TO_DATE
                    )
                item.status_detail = str(item.metadata.pop("_orig_status_detail", ""))
        return items

    def fetch_notes(
        self,
        item: PackageItem,
        token: CancellationToken | None = None,
    ) -> ReleaseNotes:
        """Smart release notes routing: cache -> inline -> GitHub -> WinGet -> hint."""
        if token is not None:
            token.raise_if_cancelled()

        target_ver = item.available or item.installed or "latest"
        homepage = str(item.metadata.get("homepage") or "")

        # Hard safety barrier: never fetch or expose conflicting manifest notes/links.
        if item.is_mismatch_blocked:
            orig_detail = str(item.metadata.get("_orig_status_detail") or "").strip()
            msg = orig_detail or item.status_detail or "检测到发布者冲突，已禁止拉取上游更新日志。"
            return ReleaseNotes(
                text=msg,
                release_url="",
                homepage="",
                source="hint",
                version=target_ver,
            )

        # 1. Local SQLite release notes cache
        cached = self.storage.get_notes(item.key, target_ver)
        if cached is None and item.id != item.key:
            cached = self.storage.get_notes(item.id, target_ver)
        if cached:
            return ReleaseNotes(
                text=cached,
                release_url=item.release_url,
                homepage=homepage,
                source="cache",
                version=target_ver,
            )

        # 2. Inline release_notes already attached to the item
        if item.release_notes:
            self.storage.set_notes(item.key, target_ver, item.release_notes)
            return ReleaseNotes(
                text=item.release_notes,
                release_url=item.release_url,
                homepage=homepage,
                source="inline",
                version=target_ver,
            )

        # 3. GitHub repository (first-party notes)
        gh = self.github_enricher
        if item.github_repo and gh is not None:
            try:
                rn = gh.fetch_notes(
                    item.github_repo,
                    self.storage,
                    target_tag=item.available,
                    token=token,
                )
                if rn and rn.text:
                    self.storage.set_notes(item.key, target_ver, rn.text)
                    return rn
            except CancelledError:
                raise
            except Exception:
                pass

        # 4. WinGet manifest show
        wg = self.winget_provider
        if (
            item.provider == "winget"
            and wg is not None
            and not item.id.startswith(("ARP\\", "MSIX\\"))
        ):
            try:
                rn = wg.fetch_release_notes(item, self.storage, token=token)
                if rn and rn.text:
                    self.storage.set_notes(item.key, target_ver, rn.text)
                    return rn
            except CancelledError:
                raise
            except Exception:
                pass

        # 5. Informative fallback (status detail + upgrade hint)
        parts: list[str] = []
        if item.status_detail:
            parts.append(f"状态说明：{item.status_detail}")
        if item.upgrade_hint:
            parts.append(f"更新指引：{item.upgrade_hint}")
        if not parts:
            parts.append(
                f"「{item.name}」暂未提供在线发行说明，可点击发布页链接或应用内检查更新查看详情。"
            )
        return ReleaseNotes(
            text="\n\n".join(parts),
            release_url=item.release_url,
            homepage=homepage,
            source="hint",
            version=target_ver,
        )

    def resolve_update_methods(
        self,
        items: list[PackageItem],
        *,
        settings: AppSettings | None = None,
    ) -> list[PackageItem]:
        """Populate `supported_methods`, `preferred_method`, and `method_overridden` on `items`."""
        cfg = settings if settings is not None else self.storage.load_settings()
        for item in items:
            item.supported_methods = compute_supported_methods(item)
            preferred, overridden = resolve_preferred_method(item, cfg)
            item.preferred_method = preferred
            item.method_overridden = overridden
        return items

    def resolve_github_asset(
        self,
        item: PackageItem,
        token: CancellationToken | None = None,
    ) -> tuple[GitHubAsset | None, str]:
        """Resolve the best Windows installer asset from GitHub Releases for `item`."""
        gh = self.github_enricher
        if gh is None:
            return None, "GitHub 资产解析模块不可用"
        return gh.resolve_windows_asset(item, self.storage, token=token)


__all__ = [
    "DevToolchainProvider",
    "ScanEngine",
    "ScanResult",
    "compute_supported_methods",
    "deduplicate_items",
    "owner_priority",
    "resolve_preferred_method",
]
