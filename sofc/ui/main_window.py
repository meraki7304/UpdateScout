# -*- coding: utf-8 -*-
"""Main application window, pure UI view logic, and async task state machine.

Zero third-party dependencies — built on `tkinter` / `tkinter.ttk` +
`sofc.ui.theme`, `sofc.ui.markdown_view`, `sofc.ui.dialogs`, `sofc.providers`,
and `sofc.actions`.
"""
from __future__ import annotations

from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Sequence

from sofc import actions
from sofc.cache import AppSettings, AppStorage, StandaloneWatchEntry
from sofc.models import (
    ActionEvent,
    ActionKind,
    ActionResult,
    CancellationToken,
    CancelledError,
    Category,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
)
from sofc.providers import ScanEngine, ScanResult
from sofc.ui.dialogs import (
    BindGitHubDialog,
    CommandPreviewDialog,
    DownloadInstallDialog,
    StandaloneWatchDialog,
)
from sofc.ui.markdown_view import MarkdownText
from sofc.ui.theme import (
    ThemeContext,
    apply_theme,
    configure_tree_tags,
    enable_dpi_awareness,
)

APP_TITLE = "UpdateScout · 软件更新检查"

FILTER_UPDATABLE = "updatable"
FILTER_ALL = "all"
FILTER_REVIEW = "review"
FILTER_IGNORED = "ignored"

CAT_ALL = "all"

STATUS_PILLS: tuple[tuple[str, str], ...] = (
    (FILTER_UPDATABLE, "待更新"),
    (FILTER_ALL, "全部"),
    (FILTER_REVIEW, "待确认"),
    (FILTER_IGNORED, "已忽略"),
)

CATEGORY_LABELS: dict[str, str] = {
    CAT_ALL: "全部",
    Category.DESKTOP.value: "桌面应用",
    Category.DEV_ENV.value: "开发环境",
    Category.CLI_TOOL.value: "CLI 工具",
    Category.SYSTEM.value: "系统组件",
}

TREE_COLUMNS: tuple[str, ...] = (
    "check",
    "name",
    "version",
    "source",
    "status",
    "action",
)

DEFAULT_COLUMN_WIDTHS_DP: dict[str, int] = {
    "check": 44,
    "name": 240,
    "version": 265,
    "source": 116,
    "status": 148,
    "action": 86,
}

SEARCH_PLACEHOLDER = "搜索软件、来源或 ID... (Ctrl+F)"

_GEOMETRY_RE = re.compile(r"^(\d+)x(\d+)(?:([+-]\d+)([+-]\d+))?$")


# ---------------------------------------------------------------------------
# Pure UI logic & concurrency guard (directly unit-testable without Tk)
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


def is_item_auto_selectable(item: PackageItem) -> bool:
    """Return True iff `item` is safe to auto-select in tri-state Select All."""
    if not item.auto_selectable:
        return False
    if item.status == PackageStatus.MISMATCH_BLOCKED:
        return False
    if item.action_kind == ActionKind.OWNER_COMMAND:
        allowed, _ = actions.is_safe_owner_command(item.upgrade_command)
        return allowed
    return True


def compute_status_counts(
    items: Sequence[PackageItem], *, show_noise: bool = False
) -> dict[str, int]:
    """Compute pill badge counts & hidden system-extension noise count."""
    hidden_noise = 0
    updatable = 0
    total_visible = 0
    review = 0
    ignored = 0

    for it in items:
        if it.is_noise and not show_noise:
            hidden_noise += 1
            continue
        total_visible += 1
        if it.status == PackageStatus.UPDATABLE:
            updatable += 1
        elif it.status in (PackageStatus.NEEDS_REVIEW, PackageStatus.MISMATCH_BLOCKED):
            review += 1
        elif it.status == PackageStatus.IGNORED:
            ignored += 1

    return {
        FILTER_UPDATABLE: updatable,
        FILTER_ALL: total_visible,
        FILTER_REVIEW: review,
        FILTER_IGNORED: ignored,
        "hidden_noise": hidden_noise,
    }


def compute_available_categories(
    items: Sequence[PackageItem], *, show_noise: bool = False
) -> list[str]:
    """Return ordered list of distinct categories present (excluding empty/folded noise)."""
    present: set[str] = set()
    for it in items:
        if it.is_noise and not show_noise:
            continue
        cat_val = it.category.value
        if cat_val == Category.SYSTEM.value and not show_noise:
            continue
        present.add(cat_val)

    ordered = [
        Category.DESKTOP.value,
        Category.DEV_ENV.value,
        Category.CLI_TOOL.value,
        Category.SYSTEM.value,
    ]
    return [c for c in ordered if c in present]


def filter_items(
    items: Sequence[PackageItem],
    *,
    status_filter: str = FILTER_UPDATABLE,
    category_filter: str = CAT_ALL,
    query: str = "",
    show_noise: bool = False,
) -> list[PackageItem]:
    """Filter items by noise toggle, primary status pill, category pill, and search query."""
    needle = (query or "").strip().lower()
    out: list[PackageItem] = []

    for it in items:
        if it.is_noise and not show_noise:
            continue

        if status_filter == FILTER_UPDATABLE:
            if it.status != PackageStatus.UPDATABLE:
                continue
        elif status_filter == FILTER_REVIEW:
            if it.status not in (
                PackageStatus.NEEDS_REVIEW,
                PackageStatus.MISMATCH_BLOCKED,
            ):
                continue
        elif status_filter == FILTER_IGNORED:
            if it.status != PackageStatus.IGNORED:
                continue

        if category_filter and category_filter != CAT_ALL:
            if it.category.value != category_filter:
                continue

        if needle:
            haystack = " ".join(
                (
                    it.name,
                    it.id,
                    it.source,
                    it.owner,
                    it.provider,
                    it.publisher,
                    it.github_repo,
                    it.status_detail,
                )
            ).lower()
            if needle not in haystack:
                continue

        out.append(it)
    return out


def format_name_cell(item: PackageItem) -> str:
    """Format Column #2 (Name) with security / major-upgrade indicators."""
    base = item.name or item.id or "未知软件"
    tags: list[str] = []
    if item.is_security_update and item.status == PackageStatus.UPDATABLE:
        tags.append("🛡 安全")
    if item.is_major_upgrade and item.status == PackageStatus.UPDATABLE:
        tags.append("⚠ 主版本")
    if item.is_pinned and item.status == PackageStatus.UPDATABLE:
        tags.append("📌 已锁定")
    return f"{base}  {' '.join(tags)}" if tags else base


def format_version_cell(item: PackageItem) -> str:
    """Format Column #3 (Version) with zero dangling arrows."""
    inst = (item.installed or "").strip()
    avail = (item.available or "").strip()
    if item.status == PackageStatus.UPDATABLE and avail:
        return f"{inst} → {avail}" if inst else avail
    if item.status in (PackageStatus.NEEDS_REVIEW, PackageStatus.MISMATCH_BLOCKED) and avail:
        return f"{inst or '未知'} → {avail}"
    return inst or "未知"


_OWNER_LABELS: dict[str, str] = {
    "nvm": "NVM 托管",
    "fnm": "fnm 托管",
    "volta": "Volta 托管",
    "uv": "uv 托管",
    "bun": "Bun 自管",
    "deno": "Deno 自管",
    "rustup": "rustup 托管",
    "npm": "npm 全局",
    "pnpm": "pnpm 全局",
    "pip": "pip 工具",
    "scoop": "Scoop",
    "choco": "Chocolatey",
    "msstore": "MSIX 商店",
    "self": "自维护",
    "portable": "便携监控",
    "vswhere": "VS Installer",
    "dotnet": ".NET SDK",
    "java": "JDK 环境",
    "cuda": "CUDA 工具包",
    "wsl": "WSL",
}


def format_source_cell(item: PackageItem) -> str:
    """Format Column #4 (Source / true owner)."""
    if item.via_github:
        return "GitHub 新版"
    owner_low = (item.owner or "").strip().lower()
    if owner_low in _OWNER_LABELS:
        return _OWNER_LABELS[owner_low]
    prov_low = (item.provider or "").strip().lower()
    if prov_low in _OWNER_LABELS:
        return _OWNER_LABELS[prov_low]
    src_low = (item.source or "").strip().lower()
    if src_low == "msstore":
        return "MSIX 商店"
    if src_low == "winget":
        return "winget"
    if item.source:
        return item.source
    if item.id.startswith("MSIX\\"):
        return "MSIX 应用"
    if item.id.startswith("ARP\\"):
        return "本地安装"
    if item.action_kind == ActionKind.SELF_MANAGED:
        return "自维护"
    return item.provider or "本地"


def format_status_cell(item: PackageItem) -> str:
    """Format Column #5 (Human-readable status semantics)."""
    if item.status == PackageStatus.MISMATCH_BLOCKED:
        return "⚠ Publisher 冲突"
    if item.status == PackageStatus.NEEDS_REVIEW:
        return "待确认版本"
    if item.status == PackageStatus.IGNORED:
        detail = (item.status_detail or "").strip()
        return detail if detail else "已忽略"
    if item.status == PackageStatus.UPDATABLE:
        if item.is_pinned:
            return "已锁定 (pin)"
        if item.via_github:
            return "上游领先"
        if item.action_kind == ActionKind.WINGET_UPGRADE:
            return "可静默更新"
        if item.action_kind == ActionKind.OWNER_COMMAND:
            allowed, _ = actions.is_safe_owner_command(item.upgrade_command)
            return "可命令更新" if allowed else "需确认命令"
        if item.action_kind == ActionKind.OPEN_RELEASE:
            return "前往发布页"
        if item.action_kind == ActionKind.OPEN_STORE:
            return "商店更新"
        if item.action_kind == ActionKind.SELF_MANAGED:
            return "应用内更新"
        return "有新版本"
    if item.status == PackageStatus.UP_TO_DATE:
        return "已是最新"
    if item.action_kind == ActionKind.SELF_MANAGED:
        return "自维护"
    if item.action_kind == ActionKind.READ_ONLY:
        return "只读环境"
    return "未追踪"


def format_action_cell(item: PackageItem) -> str:
    """Format Column #6 (Single direct action button text)."""
    if item.status == PackageStatus.MISMATCH_BLOCKED:
        return "查看"
    if item.status == PackageStatus.IGNORED:
        return "查看"
    if item.status == PackageStatus.NEEDS_REVIEW:
        return "发布页" if actions.is_safe_http_url(item.release_url) else "查看"
    if item.status == PackageStatus.UPDATABLE:
        if item.is_pinned:
            return "查看"
        if item.action_kind == ActionKind.WINGET_UPGRADE:
            return "更新"
        if item.action_kind == ActionKind.OWNER_COMMAND:
            allowed, _ = actions.is_safe_owner_command(item.upgrade_command)
            return "执行命令" if allowed else "复制命令"
        if item.action_kind == ActionKind.OPEN_RELEASE:
            return "发布页"
        if item.action_kind == ActionKind.OPEN_STORE:
            return "商店"
        return "查看"
    if actions.is_safe_http_url(item.release_url):
        return "发布页"
    return "—"


def format_check_cell(item: PackageItem, checked_keys: set[str]) -> str:
    """Format Column #1 (Check glyph; non-selectable rows show `—`, never fake `☐`)."""
    if not item.selectable:
        return "—"
    return "☑" if item.key in checked_keys else "☐"


def compute_check_header_state(
    visible_items: Sequence[PackageItem], checked_keys: set[str]
) -> str:
    """Compute tri-state header checkbox glyph (`☐`, `▣`, or `☑`) for visible safe items."""
    auto_keys = [it.key for it in visible_items if is_item_auto_selectable(it)]
    if not auto_keys:
        return "☐"
    selected = sum(1 for k in auto_keys if k in checked_keys)
    if selected == 0:
        return "☐"
    if selected == len(auto_keys):
        return "☑"
    return "▣"


def toggle_select_all_visible(
    visible_items: Sequence[PackageItem], checked_keys: set[str]
) -> set[str]:
    """Toggle selection of visible safe auto-selectable items while preserving other views."""
    result = set(checked_keys)
    auto_keys = [it.key for it in visible_items if is_item_auto_selectable(it)]
    if not auto_keys:
        return result
    if all(k in result for k in auto_keys):
        for k in auto_keys:
            result.discard(k)
    else:
        for k in auto_keys:
            result.add(k)
    return result


def row_tags_for_item(item: PackageItem, row_index: int) -> tuple[str, ...]:
    """Build Treeview tag tuple combining semantic emphasis with zebra fallback."""
    zebra = "even" if row_index % 2 == 0 else "odd"
    if item.status == PackageStatus.MISMATCH_BLOCKED:
        return ("blocked", zebra)
    if item.status == PackageStatus.NEEDS_REVIEW:
        return ("needs_review", zebra)
    if item.status == PackageStatus.IGNORED:
        return ("ignored", zebra)
    if item.status == PackageStatus.UPDATABLE:
        if item.is_major_upgrade:
            return ("major_warn", zebra)
        return ("updatable", zebra)
    return ("muted", zebra)


def format_relative_time(ts: float | None, *, now: float | None = None) -> str:
    """Format a POSIX timestamp into concise Chinese relative text."""
    if ts is None or ts <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0.0, cur - float(ts))
    if diff < 60:
        return "刚刚检测"
    if diff < 3600:
        return f"{int(diff // 60)} 分钟前检测"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时前检测"
    return f"{int(diff // 86400)} 天前检测"


def build_status_summary(
    items: Sequence[PackageItem],
    *,
    show_noise: bool = False,
    scanned_at: float | None = None,
    now: float | None = None,
) -> str:
    """Build dynamic statusbar summary recalculated from live items."""
    counts = compute_status_counts(items, show_noise=show_noise)
    total = counts[FILTER_ALL]
    updatable = counts[FILTER_UPDATABLE]
    review = counts[FILTER_REVIEW]
    hidden_noise = counts["hidden_noise"]

    parts: list[str] = []
    if hidden_noise > 0:
        parts.append(f"共 {total} 项（已折叠 {hidden_noise} 项系统扩展）")
    else:
        parts.append(f"共 {total} 项")

    if updatable > 0:
        parts.append(f"{updatable} 个可更新")
    elif total > 0 and review == 0:
        parts.append("全部为最新 ✓")

    if review > 0:
        parts.append(f"{review} 个待确认")

    rel = format_relative_time(scanned_at, now=now)
    if rel:
        parts.append(rel)

    return " · ".join(parts)


def parse_geometry_string(geom: str) -> tuple[int, int, int | None, int | None] | None:
    """Parse `WxH+X+Y` or `WxH` Tk geometry string."""
    m = _GEOMETRY_RE.match((geom or "").strip())
    if not m:
        return None
    w = int(m.group(1))
    h = int(m.group(2))
    x = int(m.group(3)) if m.group(3) is not None else None
    y = int(m.group(4)) if m.group(4) is not None else None
    return w, h, x, y


# ---------------------------------------------------------------------------
# MainWindow
# ---------------------------------------------------------------------------


class MainWindow:
    """Win11 Fluent-styled desktop update checker main window."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        storage: AppStorage | None = None,
        engine: ScanEngine | None = None,
        base_dir: Path | None = None,
        auto_start: bool | None = None,
    ) -> None:
        self.root = root
        self.storage = storage if storage is not None else AppStorage(base_dir=base_dir)
        self.base_dir = Path(base_dir) if base_dir is not None else self.storage.base_dir
        self.engine = engine if engine is not None else ScanEngine(self.storage, base_dir=self.base_dir)
        self.settings: AppSettings = self.storage.load_settings()

        self.theme: ThemeContext = apply_theme(self.root, mode=self.settings.theme)
        self.root.title(APP_TITLE)

        # Core state
        self.all_items: list[PackageItem] = []
        self.items_by_key: dict[str, PackageItem] = {}
        self.visible_items: list[PackageItem] = []
        self.checked: set[str] = set()
        self.scanned_at: float | None = None

        self.status_filter: str = FILTER_UPDATABLE
        self.category_filter: str = CAT_ALL
        self.show_noise: bool = bool(self.settings.show_noise)
        self._sort_col: str = ""
        self._sort_desc: bool = False
        self._search_placeholder_active: bool = True

        # Async state machine
        self._op_kind: str = "idle"  # "idle" | "scan" | "upgrade" | "download"
        self._op_token: CancellationToken | None = None
        self._scan_gen = ScanGeneration()
        self._notes_gen = ScanGeneration()
        self._notes_debounce_job: str | None = None
        self._selected_key: str = ""
        self._unread_log_count: int = 0
        self._summary_text: str = "准备就绪"
        self._hover_url_active: bool = False
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._poll_job: str | None = None
        self._closed: bool = False

        # Tk variables
        self.theme_var = tk.StringVar(value=self.settings.theme)
        self.show_noise_var = tk.BooleanVar(value=self.show_noise)
        self.status_var = tk.StringVar(value=self._summary_text)
        self.detail_info_var = tk.StringVar(value="选择任意软件查看更新日志与操作建议")

        self._restore_window_geometry()
        self._build_ui()
        self._bind_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Load cached snapshot immediately for zero-friction startup
        self._load_initial_snapshot()
        self.root.after_idle(self._restore_pane_ratio)
        self._schedule_event_poll()

        should_refresh = (
            self.settings.auto_refresh_on_start if auto_start is None else bool(auto_start)
        )
        if should_refresh:
            self.root.after(150, self.start_scan)

    # ------------------------------------------------------------ Layout & UI

    def _restore_window_geometry(self) -> None:
        scaler = self.theme.scaler
        parsed = parse_geometry_string(self.settings.window_geometry)
        min_w = scaler.dp(760)
        min_h = scaler.dp(500)

        if parsed is not None and parsed[2] is not None and parsed[3] is not None:
            w, h, x, y = scaler.clamp_geometry(
                parsed[0],
                parsed[1],
                parsed[2],
                parsed[3],
                root=self.root,
                min_w=min_w,
                min_h=min_h,
            )
            self.root.geometry(f"{w}x{h}+{x}+{y}")
            self.root.minsize(min(w, min_w), min(h, min_h))
        else:
            logical_w = parsed[0] if parsed else 1080
            logical_h = parsed[1] if parsed else 720
            scaler.center_window(
                self.root,
                logical_w,
                logical_h,
                min_w=760,
                min_h=500,
            )

    def _build_ui(self) -> None:
        dp = self.theme.scaler.dp
        p = self.theme.palette

        # -- Top control region (Row 1 always visible; Row 2 progressive) --
        self.top_frame = ttk.Frame(
            self.root, style="Toolbar.TFrame", padding=(dp(14), dp(10), dp(14), dp(6))
        )
        self.top_frame.pack(side=tk.TOP, fill=tk.X)

        # Row 1
        self.row1 = ttk.Frame(self.top_frame, style="Toolbar.TFrame")
        self.row1.pack(side=tk.TOP, fill=tk.X)

        # Left side of Row 1: Search box + Status pills
        search_box = ttk.Frame(self.row1, style="Toolbar.TFrame")
        search_box.pack(side=tk.LEFT, padx=(0, dp(10)))

        self.search_var = tk.StringVar(value=SEARCH_PLACEHOLDER)
        self.search_entry = ttk.Entry(search_box, textvariable=self.search_var, width=28)
        self.search_entry.pack(side=tk.LEFT)
        self.search_entry.configure(foreground=p["fg_muted"])
        self.search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self.search_entry.bind("<FocusOut>", self._on_search_focus_out)
        self.search_var.trace_add("write", lambda *_: self._on_search_changed())

        self.btn_clear_search = ttk.Button(
            search_box,
            text="✕",
            style="Ghost.TButton",
            width=2,
            command=self._clear_search,
        )
        # Packed dynamically only when query is non-empty

        self.status_pills_frame = ttk.Frame(self.row1, style="Toolbar.TFrame")
        self.status_pills_frame.pack(side=tk.LEFT)

        self._status_pill_buttons: dict[str, ttk.Button] = {}
        for key, label in STATUS_PILLS:
            btn = ttk.Button(
                self.status_pills_frame,
                text=f"{label} (0)",
                style="ActivePill.TButton" if key == self.status_filter else "Pill.TButton",
                command=lambda k=key: self.set_status_filter(k),
            )
            btn.pack(side=tk.LEFT, padx=(0, dp(5)))
            self._status_pill_buttons[key] = btn

        # Right side of Row 1: <= 3 core controls (Refresh, Primary CTA + Dropdown)
        right_actions = ttk.Frame(self.row1, style="Toolbar.TFrame")
        right_actions.pack(side=tk.RIGHT)

        self.btn_refresh = ttk.Button(
            right_actions,
            text="↻ 重新检测",
            command=self._on_refresh_button,
        )
        self.btn_refresh.pack(side=tk.LEFT, padx=(0, dp(8)))

        cta_group = ttk.Frame(right_actions, style="Toolbar.TFrame")
        cta_group.pack(side=tk.LEFT)

        self.btn_primary_cta = ttk.Button(
            cta_group,
            text="一键更新 (0)",
            style="Primary.TButton",
            command=self.start_batch_upgrade,
            state="disabled",
        )
        self.btn_primary_cta.pack(side=tk.LEFT)

        self.btn_more = ttk.Button(
            cta_group,
            text="▾",
            width=3,
            command=self._show_more_menu,
        )
        self.btn_more.pack(side=tk.LEFT, padx=(dp(2), 0))

        self.more_menu = tk.Menu(self.root, tearoff=False)
        self._rebuild_more_menu()

        # Row 2 (progressive disclosure: category filter pills, hidden when <= 1 category)
        self.row2 = ttk.Frame(self.top_frame, style="Toolbar.TFrame")
        self._category_pill_buttons: dict[str, ttk.Button] = {}
        self._row2_visible: bool = False

        # -- Bottom statusbar (packed BEFORE Panedwindow so it is always pinned) --
        self.status_sep = ttk.Separator(self.root, orient=tk.HORIZONTAL)
        self.status_sep.pack(side=tk.BOTTOM, fill=tk.X)

        self.statusbar = ttk.Frame(
            self.root, style="Statusbar.TFrame", padding=(dp(14), dp(6), dp(14), dp(6))
        )
        self.statusbar.pack(side=tk.BOTTOM, fill=tk.X)

        self.status_label = ttk.Label(
            self.statusbar,
            textvariable=self.status_var,
            style="Statusbar.TLabel",
            anchor="w",
        )
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_cancel_op = ttk.Button(
            self.statusbar,
            text="取消",
            style="Ghost.TButton",
            command=self.cancel_current_op,
        )
        # Shown only while an operation is active

        self.progress = ttk.Progressbar(
            self.statusbar,
            orient=tk.HORIZONTAL,
            mode="determinate",
            length=dp(160),
            maximum=100,
        )
        # Shown while scanning / upgrading / downloading

        # -- Central draggable vertical PanedWindow (65% list / 35% details) --
        self.paned = ttk.Panedwindow(self.root, orient=tk.VERTICAL)
        self.paned.pack(
            side=tk.TOP,
            fill=tk.BOTH,
            expand=True,
            padx=dp(14),
            pady=(dp(4), dp(8)),
        )

        # Top pane: Treeview + vertical Scrollbar inside clean Card.TFrame
        self.tree_card = ttk.Frame(self.paned, style="Card.TFrame", padding=(dp(1), dp(1)))
        self.tree_card.columnconfigure(0, weight=1)
        self.tree_card.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            self.tree_card,
            columns=TREE_COLUMNS,
            show="headings",
            selectmode="browse",
        )
        self.tree_scroll = ttk.Scrollbar(
            self.tree_card, orient=tk.VERTICAL, command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=self.tree_scroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree_scroll.grid(row=0, column=1, sticky="ns")

        self._configure_tree_columns()
        configure_tree_tags(self.tree, self.theme.palette, fonts=self.theme.fonts)

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-Button-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_tree_context_menu)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        self.tree_menu = tk.Menu(self.tree, tearoff=False)

        # Bottom pane: Notebook with 2 tabs (更新日志 + 执行日志)
        self.notebook = ttk.Notebook(self.paned)

        # Tab 1: Release notes
        self.notes_tab = ttk.Frame(self.notebook, style="Surface.TFrame")
        self.notes_tab.columnconfigure(0, weight=1)
        self.notes_tab.rowconfigure(2, weight=1)

        self.notes_bar = ttk.Frame(
            self.notes_tab,
            style="Surface.TFrame",
            padding=(dp(12), dp(6), dp(12), dp(6)),
        )
        self.notes_bar.grid(row=0, column=0, sticky="ew")

        self.detail_info_label = ttk.Label(
            self.notes_bar,
            textvariable=self.detail_info_var,
            style="SurfaceMuted.TLabel",
            anchor="w",
        )
        self.detail_info_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_note_copy_cmd = ttk.Button(
            self.notes_bar,
            text="复制命令",
            style="SurfaceGhost.TButton",
            command=self._on_selected_copy_cmd,
        )
        self.btn_note_release = ttk.Button(
            self.notes_bar,
            text="打开发布页",
            style="SurfaceGhost.TButton",
            command=self._on_selected_open_release,
        )
        self.btn_note_skip = ttk.Button(
            self.notes_bar,
            text="跳过此版本",
            style="SurfaceGhost.TButton",
            command=self._on_selected_skip_version,
        )

        ttk.Separator(self.notes_tab, orient=tk.HORIZONTAL).grid(
            row=1, column=0, sticky="ew"
        )

        self.markdown_view = MarkdownText(
            self.notes_tab,
            palette=self.theme.palette,
            scaler=self.theme.scaler,
            fonts=self.theme.fonts,
            on_link_hover=self._on_markdown_link_hover,
        )
        self.markdown_view.grid(row=2, column=0, sticky="nsew")
        self.markdown_view.set_plain("点击列表中任意软件查看更新日志与安全提示。", muted=True)

        self.notebook.add(self.notes_tab, text="更新日志")

        # Tab 2: Execution log
        self.log_tab = ttk.Frame(self.notebook, style="Surface.TFrame")
        self.log_tab.columnconfigure(0, weight=1)
        self.log_tab.rowconfigure(2, weight=1)

        log_bar = ttk.Frame(
            self.log_tab,
            style="Surface.TFrame",
            padding=(dp(12), dp(5), dp(12), dp(5)),
        )
        log_bar.grid(row=0, column=0, sticky="ew")

        ttk.Label(
            log_bar,
            text="升级与下载实时输出",
            style="SurfaceMuted.TLabel",
        ).pack(side=tk.LEFT)

        ttk.Button(
            log_bar,
            text="清空",
            style="SurfaceGhost.TButton",
            command=self.clear_exec_log,
        ).pack(side=tk.RIGHT)
        ttk.Button(
            log_bar,
            text="复制日志",
            style="SurfaceGhost.TButton",
            command=self.copy_exec_log,
        ).pack(side=tk.RIGHT, padx=(0, dp(4)))

        ttk.Separator(self.log_tab, orient=tk.HORIZONTAL).grid(
            row=1, column=0, sticky="ew"
        )

        log_body = ttk.Frame(self.log_tab, style="Surface.TFrame")
        log_body.grid(row=2, column=0, sticky="nsew")
        log_body.columnconfigure(0, weight=1)
        log_body.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_body,
            wrap="word",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            undo=False,
            takefocus=True,
            state="disabled",
        )
        self.log_scroll = ttk.Scrollbar(
            log_body, orient=tk.VERTICAL, command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=self.log_scroll.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_scroll.grid(row=0, column=1, sticky="ns")

        self.log_text.bind("<Button-1>", lambda _e: self.log_text.focus_set(), add=True)
        self.log_text.bind("<Control-c>", self._on_log_copy_shortcut)
        self.log_text.bind("<Control-C>", self._on_log_copy_shortcut)
        self._style_exec_log()

        self.notebook.add(self.log_tab, text="执行日志")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.paned.add(self.tree_card, weight=65)
        self.paned.add(self.notebook, weight=35)

    def _configure_tree_columns(self) -> None:
        dp = self.theme.scaler.dp
        saved = self.settings.column_widths or {}

        specs = {
            "check": ("☐", "center", False, dp(36)),
            "name": ("软件名称", "w", True, dp(160)),
            "version": ("版本", "w", False, dp(165)),
            "source": ("来源 / 管理方", "center", False, dp(90)),
            "status": ("状态", "w", False, dp(110)),
            "action": ("操作", "center", False, dp(72)),
        }
        for col in TREE_COLUMNS:
            heading, anchor, stretch, minwidth = specs[col]
            width = saved.get(col)
            if not width or width < minwidth:
                width = dp(DEFAULT_COLUMN_WIDTHS_DP[col])
            self.tree.column(
                col,
                width=int(width),
                minwidth=minwidth,
                anchor=anchor,
                stretch=stretch,
            )
            if col == "check":
                self.tree.heading(
                    col,
                    text=heading,
                    anchor=anchor,
                    command=self._on_header_check_click,
                )
            else:
                self.tree.heading(
                    col,
                    text=heading,
                    anchor=anchor,
                    command=lambda c=col: self._on_header_sort(c),
                )

    def _rebuild_more_menu(self) -> None:
        self.more_menu.delete(0, "end")
        self.more_menu.add_command(
            label="仅下载安装包（校验 SHA256）",
            command=self.start_batch_download,
        )
        self.more_menu.add_command(
            label="打开所选发布页",
            command=self._open_checked_release_pages,
        )
        self.more_menu.add_command(
            label="打开微软商店更新",
            command=actions.open_ms_store_updates,
        )
        self.more_menu.add_separator()
        self.more_menu.add_command(
            label="添加便携软件监控…",
            command=self._open_standalone_watch_dialog,
        )
        self.more_menu.add_separator()
        self.more_menu.add_radiobutton(
            label="主题：跟随系统",
            variable=self.theme_var,
            value="auto",
            command=lambda: self.switch_theme("auto"),
        )
        self.more_menu.add_radiobutton(
            label="主题：浅色",
            variable=self.theme_var,
            value="light",
            command=lambda: self.switch_theme("light"),
        )
        self.more_menu.add_radiobutton(
            label="主题：深色",
            variable=self.theme_var,
            value="dark",
            command=lambda: self.switch_theme("dark"),
        )
        self.more_menu.add_separator()
        self.more_menu.add_checkbutton(
            label="显示系统扩展噪声",
            variable=self.show_noise_var,
            command=self._on_toggle_show_noise,
        )
        self._style_tk_menu(self.more_menu)

    def _style_tk_menu(self, menu: tk.Menu) -> None:
        p = self.theme.palette
        try:
            menu.configure(
                background=p["surface"],
                foreground=p["fg"],
                activebackground=p["selection_bg"],
                activeforeground=p["selection_fg"],
                disabledforeground=p.get("disabled_fg", p["fg_muted"]),
                selectcolor=p["accent"],
                font=self.theme.fonts["body"],
            )
        except tk.TclError:
            pass

    def _style_exec_log(self) -> None:
        p = self.theme.palette
        dp = self.theme.scaler.dp
        self.log_text.configure(
            background=p["surface"],
            foreground=p["fg"],
            selectbackground=p["selection_bg"],
            selectforeground=p["selection_fg"],
            inactiveselectbackground=p["selection_bg"],
            font=self.theme.fonts["mono"],
            padx=dp(12),
            pady=dp(8),
        )
        self.log_text.tag_configure("info", foreground=p["fg"])
        self.log_text.tag_configure("success", foreground=p["success"])
        self.log_text.tag_configure("warning", foreground=p["warning"])
        self.log_text.tag_configure("error", foreground=p["danger"])
        self.log_text.tag_configure("muted", foreground=p["fg_muted"])
        self.log_text.tag_configure("cmd", foreground=p["accent"])

    def _restore_pane_ratio(self) -> None:
        if self._closed:
            return
        try:
            self.root.update_idletasks()
            total_h = self.paned.winfo_height()
            if total_h > 120:
                pos = int(total_h * self.settings.pane_ratio)
                self.paned.sashpos(0, pos)
        except tk.TclError:
            pass

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-f>", self._on_shortcut_search)
        self.root.bind("<Control-F>", self._on_shortcut_search)
        self.root.bind("<F5>", lambda _e: self.start_scan())
        self.root.bind("<Control-r>", lambda _e: self.start_scan())
        self.root.bind("<Control-R>", lambda _e: self.start_scan())
        self.root.bind("<Escape>", self._on_shortcut_escape)

        self.tree.bind("<space>", self._on_tree_space)
        self.tree.bind("<Control-a>", self._on_tree_select_all)
        self.tree.bind("<Control-A>", self._on_tree_select_all)

    # ------------------------------------------------------------ Data & Rendering

    def _load_initial_snapshot(self) -> None:
        items, scanned_at = self.storage.load_scan_snapshot()
        if items:
            self.engine.apply_ignore_rules(items)
            self._set_items(items, scanned_at=scanned_at, preserve_checked=False)
            self._auto_select_initial_filter()
            self._refresh_view()
        else:
            self._refresh_view()

    def _auto_select_initial_filter(self) -> None:
        counts = compute_status_counts(self.all_items, show_noise=self.show_noise)
        if counts[FILTER_UPDATABLE] > 0:
            self.status_filter = FILTER_UPDATABLE
        elif counts[FILTER_REVIEW] > 0 and counts[FILTER_ALL] > 0:
            self.status_filter = FILTER_ALL
        else:
            self.status_filter = FILTER_ALL

    def _set_items(
        self,
        items: Sequence[PackageItem],
        *,
        scanned_at: float | None = None,
        preserve_checked: bool = True,
    ) -> None:
        self.all_items = list(items)
        self.items_by_key = {it.key: it for it in self.all_items}
        if scanned_at is not None:
            self.scanned_at = scanned_at

        if preserve_checked:
            self.checked = {
                k
                for k in self.checked
                if k in self.items_by_key and self.items_by_key[k].selectable
            }
        else:
            self.checked.clear()

    def _current_search_query(self) -> str:
        if self._search_placeholder_active:
            return ""
        return self.search_var.get().strip()

    def _refresh_view(self) -> None:
        """Recompute pills, category bar, visible rows, header tri-state, CTA, and summary."""
        counts = compute_status_counts(self.all_items, show_noise=self.show_noise)

        # Update Row 1 status pills
        for key, label in STATUS_PILLS:
            btn = self._status_pill_buttons[key]
            btn.configure(
                text=f"{label} ({counts[key]})",
                style="ActivePill.TButton" if key == self.status_filter else "Pill.TButton",
            )

        # Progressive disclosure for Row 2 category pills
        cats = compute_available_categories(self.all_items, show_noise=self.show_noise)
        if self.category_filter != CAT_ALL and self.category_filter not in cats:
            self.category_filter = CAT_ALL
        self._update_category_pills(cats)

        # Filter & sort visible rows (WITHOUT clearing self.checked!)
        filtered = filter_items(
            self.all_items,
            status_filter=self.status_filter,
            category_filter=self.category_filter,
            query=self._current_search_query(),
            show_noise=self.show_noise,
        )
        if self._sort_col:
            filtered = self._sort_visible(filtered, self._sort_col, self._sort_desc)
        self.visible_items = filtered

        # Refill Treeview
        prev_selected = self._selected_key
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)

        for idx, item in enumerate(self.visible_items):
            values = (
                format_check_cell(item, self.checked),
                format_name_cell(item),
                format_version_cell(item),
                format_source_cell(item),
                format_status_cell(item),
                format_action_cell(item),
            )
            tags = row_tags_for_item(item, idx)
            self.tree.insert("", "end", iid=item.key, values=values, tags=tags)

        if prev_selected and self.tree.exists(prev_selected):
            self.tree.selection_set(prev_selected)
            self.tree.focus(prev_selected)

        # Update header tri-state & sort markers
        self._update_tree_headings()
        self._update_cta_button()
        self._update_summary()
        self._update_selected_detail_bar()

    def _update_category_pills(self, categories: list[str]) -> None:
        dp = self.theme.scaler.dp
        if len(categories) <= 1:
            if self._row2_visible:
                self.row2.pack_forget()
                self._row2_visible = False
            return

        keys = [CAT_ALL, *categories]
        if list(self._category_pill_buttons.keys()) != keys:
            for child in self.row2.winfo_children():
                child.destroy()
            self._category_pill_buttons.clear()
            ttk.Label(self.row2, text="分类：", style="Muted.TLabel").pack(
                side=tk.LEFT, padx=(0, dp(4))
            )
            for key in keys:
                label = CATEGORY_LABELS.get(key, key)
                btn = ttk.Button(
                    self.row2,
                    text=label,
                    style="ActivePill.TButton" if key == self.category_filter else "Pill.TButton",
                    command=lambda k=key: self.set_category_filter(k),
                )
                btn.pack(side=tk.LEFT, padx=(0, dp(5)))
                self._category_pill_buttons[key] = btn
        else:
            for key, btn in self._category_pill_buttons.items():
                btn.configure(
                    style="ActivePill.TButton" if key == self.category_filter else "Pill.TButton"
                )

        if not self._row2_visible:
            self.row2.pack(side=tk.TOP, fill=tk.X, pady=(dp(6), 0))
            self._row2_visible = True

    def _sort_visible(
        self, items: list[PackageItem], col: str, descending: bool
    ) -> list[PackageItem]:
        def key_fn(it: PackageItem) -> Any:
            if col == "name":
                return (it.name or it.id).lower()
            if col == "version":
                return format_version_cell(it).lower()
            if col == "source":
                return format_source_cell(it).lower()
            if col == "status":
                return format_status_cell(it).lower()
            if col == "action":
                return format_action_cell(it).lower()
            return (it.name or "").lower()

        return sorted(items, key=key_fn, reverse=descending)

    def _update_tree_headings(self) -> None:
        header_glyph = compute_check_header_state(self.visible_items, self.checked)
        self.tree.heading("check", text=header_glyph)

        base_titles = {
            "name": "软件名称",
            "version": "版本",
            "source": "来源 / 管理方",
            "status": "状态",
            "action": "操作",
        }
        for col, title in base_titles.items():
            if col == self._sort_col:
                arrow = " ▼" if self._sort_desc else " ▲"
                self.tree.heading(col, text=f"{title}{arrow}")
            else:
                self.tree.heading(col, text=title)

    def _update_cta_button(self) -> None:
        count = len(self.checked)
        busy = self._op_kind != "idle"
        self.btn_primary_cta.configure(
            text=f"一键更新 ({count})",
            state="normal" if (count > 0 and not busy) else "disabled",
        )
        if self._op_kind == "scan":
            self.btn_refresh.configure(text="✕ 取消", state="normal")
        else:
            self.btn_refresh.configure(
                text="↻ 重新检测",
                state="disabled" if busy else "normal",
            )

    def _update_summary(self, override: str | None = None) -> None:
        if override is not None:
            self._summary_text = override
        else:
            self._summary_text = build_status_summary(
                self.all_items,
                show_noise=self.show_noise,
                scanned_at=self.scanned_at,
            )
        if not self._hover_url_active:
            self.status_var.set(self._summary_text)

    # ------------------------------------------------------------ Filter & Search

    def set_status_filter(self, status_key: str) -> None:
        if status_key not in (FILTER_UPDATABLE, FILTER_ALL, FILTER_REVIEW, FILTER_IGNORED):
            return
        self.status_filter = status_key
        self._refresh_view()

    def set_category_filter(self, category_key: str) -> None:
        self.category_filter = category_key or CAT_ALL
        self._refresh_view()

    def _on_search_focus_in(self, _event: tk.Event[Any]) -> None:
        if self._search_placeholder_active:
            self._search_placeholder_active = False
            self.search_var.set("")
            self.search_entry.configure(foreground=self.theme.palette["fg"])

    def _on_search_focus_out(self, _event: tk.Event[Any]) -> None:
        if not self.search_var.get().strip():
            self._search_placeholder_active = True
            self.search_var.set(SEARCH_PLACEHOLDER)
            self.search_entry.configure(foreground=self.theme.palette["fg_muted"])
            self.btn_clear_search.pack_forget()

    def _on_search_changed(self) -> None:
        if self._search_placeholder_active:
            return
        query = self.search_var.get()
        if query:
            if not self.btn_clear_search.winfo_ismapped():
                self.btn_clear_search.pack(side=tk.LEFT, padx=(self.theme.scaler.dp(2), 0))
        else:
            self.btn_clear_search.pack_forget()
        self._refresh_view()

    def _clear_search(self) -> None:
        self._search_placeholder_active = False
        self.search_var.set("")
        self.btn_clear_search.pack_forget()
        self.search_entry.configure(foreground=self.theme.palette["fg"])
        self._refresh_view()

    def _on_shortcut_search(self, _event: tk.Event[Any]) -> str:
        self.search_entry.focus_set()
        if not self._search_placeholder_active:
            self.search_entry.selection_range(0, tk.END)
        return "break"

    def _on_shortcut_escape(self, _event: tk.Event[Any]) -> str:
        if self._op_kind != "idle":
            self.cancel_current_op()
            return "break"
        if self._current_search_query():
            self._clear_search()
            return "break"
        return ""

    # ------------------------------------------------------------ Tree interactions

    def _on_header_check_click(self) -> None:
        self.checked = toggle_select_all_visible(self.visible_items, self.checked)
        self._sync_check_column_display()

    def _on_header_sort(self, col: str) -> None:
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            self._sort_desc = False
        self._refresh_view()

    def _sync_check_column_display(self) -> None:
        for item in self.visible_items:
            if self.tree.exists(item.key):
                self.tree.set(item.key, "check", format_check_cell(item, self.checked))
        self._update_tree_headings()
        self._update_cta_button()

    def toggle_item_checked(self, key: str) -> bool:
        item = self.items_by_key.get(key)
        if item is None or not item.selectable:
            return False
        if key in self.checked:
            self.checked.discard(key)
        else:
            self.checked.add(key)
        if self.tree.exists(key):
            self.tree.set(key, "check", format_check_cell(item, self.checked))
        self._update_tree_headings()
        self._update_cta_button()
        return True

    def _on_tree_click(self, event: tk.Event[Any]) -> str | None:
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return None
        col = self.tree.identify_column(event.x)
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return None

        # Column #1 (check) and #6 (action) MUST NOT trigger redundant release notes fetch
        if col == "#1":
            self.toggle_item_checked(row_id)
            return "break"
        if col == "#6":
            item = self.items_by_key.get(row_id)
            if item is not None:
                self._execute_single_action(item)
            return "break"
        return None

    def _on_tree_double_click(self, event: tk.Event[Any]) -> str | None:
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return None
        col = self.tree.identify_column(event.x)
        if col in ("#1", "#6"):
            return "break"
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.toggle_item_checked(row_id)
            return "break"
        return None

    def _on_tree_space(self, _event: tk.Event[Any]) -> str:
        focus_id = self.tree.focus()
        if not focus_id:
            sel = self.tree.selection()
            focus_id = sel[0] if sel else ""
        if focus_id:
            self.toggle_item_checked(focus_id)
        return "break"

    def _on_tree_select_all(self, _event: tk.Event[Any]) -> str:
        self._on_header_check_click()
        return "break"

    def _on_tree_select(self, _event: tk.Event[Any]) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        key = sel[0]
        if key == self._selected_key and self._notes_debounce_job is None:
            return
        self._selected_key = key
        self._update_selected_detail_bar()

        if self._notes_debounce_job is not None:
            try:
                self.root.after_cancel(self._notes_debounce_job)
            except tk.TclError:
                pass
            self._notes_debounce_job = None

        item = self.items_by_key.get(key)
        if item is None:
            return

        # Fast-path cached notes (instant display, zero debounce wait!)
        target_ver = item.available or item.installed or "latest"
        cached = self.storage.get_notes(item.key, target_ver)
        if cached:
            self._render_notes(
                item,
                ReleaseNotes(
                    text=cached,
                    release_url=item.release_url,
                    homepage=str(item.metadata.get("homepage") or ""),
                    source="cache",
                    version=target_ver,
                ),
            )
            return

        self.markdown_view.set_plain(f"正在加载「{item.name}」的更新日志…", muted=True)
        self._notes_debounce_job = self.root.after(
            250, lambda k=key: self._start_notes_fetch(k)
        )

    def _start_notes_fetch(self, key: str) -> None:
        self._notes_debounce_job = None
        item = self.items_by_key.get(key)
        if item is None:
            return
        gen = self._notes_gen.next()

        def worker() -> None:
            try:
                rn = self.engine.fetch_notes(item)
                # Always persist non-empty fetched notes to cache even if user moved selection!
                if rn and rn.text and rn.source not in ("cache", "hint"):
                    target_ver = item.available or item.installed or "latest"
                    self.storage.set_notes(item.key, target_ver, rn.text)
                self._events.put(("notes_ready", (gen, key, rn)))
            except Exception as exc:
                self._events.put(("notes_error", (gen, key, str(exc))))

        threading.Thread(target=worker, daemon=True).start()

    def _render_notes(self, item: PackageItem, rn: ReleaseNotes) -> None:
        ver_text = format_version_cell(item)
        src_text = format_source_cell(item)
        # Avoid repeating the conflict detail across subtitle, alert quote, and hint body
        subtitle_detail = (
            ""
            if item.status == PackageStatus.MISMATCH_BLOCKED
            else item.status_detail
        )
        subtitle_parts = [p for p in (ver_text, src_text, subtitle_detail) if p]
        subtitle = " · ".join(subtitle_parts)

        body_parts: list[str] = []
        if item.status == PackageStatus.MISMATCH_BLOCKED:
            body_parts.append(
                f"> **安全拦截**：{item.status_detail or '本地软件与软件源 Publisher 冲突，已阻止自动更新。'}"
            )
        elif item.is_major_upgrade and item.status == PackageStatus.UPDATABLE:
            body_parts.append(
                "> **跨主版本提示**：该更新跨越主版本号，可能存在破坏性变更，请确认后再更新。"
            )

        notes_text = (rn.text or "").strip()
        if (
            notes_text
            and item.status == PackageStatus.MISMATCH_BLOCKED
            and rn.source == "hint"
            and item.status_detail
        ):
            # Deduplicate repeated status_detail already highlighted in the alert blockquote
            detail_clean = item.status_detail.strip()
            dedup_paras = [
                para
                for para in notes_text.split("\n\n")
                if para.strip() not in (detail_clean, f"状态说明：{detail_clean}")
            ]
            notes_text = "\n\n".join(dedup_paras).strip()

        if notes_text:
            body_parts.append(notes_text)
        elif item.upgrade_hint and not body_parts:
            body_parts.append(item.upgrade_hint)
        elif item.upgrade_hint and item.upgrade_hint.strip() not in "\n".join(body_parts):
            body_parts.append(item.upgrade_hint)

        combined = "\n\n".join(body_parts).strip()
        if combined:
            self.markdown_view.set_markdown(
                combined,
                github_repo=item.github_repo,
                header_title=item.name,
                header_subtitle=subtitle,
            )
        else:
            self.markdown_view.set_plain(f"「{item.name}」暂无可用更新日志。", muted=True)

        # Backfill release_url if discovered while fetching notes
        if rn.release_url and not item.release_url:
            item.release_url = rn.release_url
            self._update_selected_detail_bar()

    def _update_selected_detail_bar(self) -> None:
        dp = self.theme.scaler.dp
        item = self.items_by_key.get(self._selected_key)
        for btn in (self.btn_note_skip, self.btn_note_release, self.btn_note_copy_cmd):
            btn.pack_forget()

        if item is None:
            self.detail_info_var.set("选择任意软件查看更新日志与操作建议")
            return

        facts = item.display_facts()
        info_parts = [item.name, format_version_cell(item), f"类型：{facts['type']}",
                      f"发布者：{facts['publisher']}", f"更新来源：{facts['update_source']}"]
        self.detail_info_var.set(" · ".join(p for p in info_parts if p))

        if item.upgrade_command:
            self.btn_note_copy_cmd.pack(side=tk.RIGHT, padx=(dp(4), 0))
        if actions.is_safe_http_url(item.release_url):
            self.btn_note_release.pack(side=tk.RIGHT, padx=(dp(4), 0))
        if item.available and item.status != PackageStatus.IGNORED:
            self.btn_note_skip.configure(text="跳过此版本")
            self.btn_note_skip.pack(side=tk.RIGHT, padx=(dp(4), 0))
        elif item.status == PackageStatus.IGNORED:
            self.btn_note_skip.configure(text="取消忽略")
            self.btn_note_skip.pack(side=tk.RIGHT, padx=(dp(4), 0))

    # ------------------------------------------------------------ Context Menu

    def _on_tree_context_menu(self, event: tk.Event[Any]) -> None:
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        self.tree.selection_set(row_id)
        self.tree.focus(row_id)
        item = self.items_by_key.get(row_id)
        if item is None:
            return

        menu = self.tree_menu
        menu.delete(0, "end")
        self._style_tk_menu(menu)

        busy = self._op_kind != "idle"
        can_exec = (
            item.status == PackageStatus.UPDATABLE
            and not item.is_pinned
            and item.action_kind
            in (
                ActionKind.WINGET_UPGRADE,
                ActionKind.OWNER_COMMAND,
                ActionKind.OPEN_RELEASE,
                ActionKind.OPEN_STORE,
            )
        )
        menu.add_command(
            label="立即更新 / 执行此项",
            state="normal" if (can_exec and not busy) else "disabled",
            command=lambda it=item: self._execute_single_action(it),
        )

        can_download = (
            not item.is_mismatch_blocked
            and item.provider == "winget"
            and not item.id.startswith(("ARP\\", "MSIX\\"))
            and item.action_kind != ActionKind.OPEN_STORE
        )
        menu.add_command(
            label="仅下载安装包",
            state="normal" if (can_download and not busy) else "disabled",
            command=lambda it=item: self._start_download_items([it]),
        )

        if item.upgrade_command:
            cmd_str = " ".join(item.upgrade_command)
            menu.add_command(
                label="复制升级命令",
                command=lambda s=cmd_str, n=item.name: self._copy_text_with_feedback(
                    s, f"已复制「{n}」升级命令：{s}"
                ),
            )

        if actions.is_safe_http_url(item.release_url):
            menu.add_command(
                label="打开发布页",
                command=lambda u=item.release_url: actions.open_release_page(u),
            )

        menu.add_separator()

        if item.status == PackageStatus.IGNORED:
            menu.add_command(
                label="取消忽略",
                command=lambda it=item: self._unignore_item(it),
            )
        else:
            if item.available and not item.is_mismatch_blocked:
                menu.add_command(
                    label=f"跳过此版本 ({item.available})",
                    command=lambda it=item: self._ignore_item_version(it),
                )
            menu.add_command(
                label="永久忽略此软件",
                command=lambda it=item: self._ignore_item_forever(it),
            )

        menu.add_command(
            label="关联 GitHub 仓库…",
            command=lambda it=item: self._open_bind_github_dialog(it),
        )
        menu.add_separator()
        menu.add_command(
            label="复制软件名与包 ID",
            command=lambda it=item: self._copy_text_with_feedback(
                f"{it.name} ({it.id})", f"已复制：{it.name} ({it.id})"
            ),
        )

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _show_more_menu(self) -> None:
        self._rebuild_more_menu()
        x = self.btn_more.winfo_rootx()
        y = self.btn_more.winfo_rooty() + self.btn_more.winfo_height()
        try:
            self.more_menu.tk_popup(x, y)
        finally:
            self.more_menu.grab_release()

    # ------------------------------------------------------------ Single & Ignore Actions

    def _execute_single_action(self, item: PackageItem) -> None:
        if item.status == PackageStatus.MISMATCH_BLOCKED:
            CommandPreviewDialog(
                self.root,
                self.theme,
                item,
                reason=item.status_detail
                or "检测到本地软件与软件源 Publisher 冲突，系统已自动拦截升级以防张冠李戴覆盖。",
            )
            return

        if item.status == PackageStatus.UPDATABLE and item.action_kind == ActionKind.WINGET_UPGRADE:
            if self._op_kind != "idle":
                messagebox.showinfo("任务进行中", "当前有任务正在执行，请等待完成或先取消。", parent=self.root)
                return
            if item.is_major_upgrade:
                if not messagebox.askyesno(
                    "跨主版本更新确认",
                    f"「{item.name}」为跨主版本更新（{format_version_cell(item)}），"
                    "可能存在破坏性变更。\n确定要执行静默更新吗？",
                    parent=self.root,
                ):
                    return
            self._start_upgrade_items([item])
            return

        if item.status == PackageStatus.UPDATABLE and item.action_kind == ActionKind.OWNER_COMMAND:
            allowed, deny_reason = actions.is_safe_owner_command(item.upgrade_command)
            if not allowed:
                CommandPreviewDialog(
                    self.root,
                    self.theme,
                    item,
                    reason=deny_reason or item.upgrade_hint,
                )
                return
            if self._op_kind != "idle":
                messagebox.showinfo("任务进行中", "当前有任务正在执行，请等待完成或先取消。", parent=self.root)
                return
            if item.is_major_upgrade:
                if not messagebox.askyesno(
                    "跨主版本命令确认",
                    f"「{item.name}」将执行命令：\n{' '.join(item.upgrade_command)}\n确定继续吗？",
                    parent=self.root,
                ):
                    return
            self._start_upgrade_items([item])
            return

        if item.action_kind == ActionKind.OPEN_STORE:
            actions.open_ms_store_updates()
            self.append_exec_log(f"[商店] 已为「{item.name}」打开微软商店更新页", "info")
            return

        if actions.is_safe_http_url(item.release_url):
            actions.open_release_page(item.release_url)
            self.append_exec_log(f"[发布页] 已打开 {item.release_url}", "info")
            return

        if item.upgrade_command or item.upgrade_hint:
            CommandPreviewDialog(self.root, self.theme, item)
            return

        # Fallback: select row to inspect details
        if self.tree.exists(item.key):
            self.tree.selection_set(item.key)
            self.tree.focus(item.key)

    def _ignore_item_version(self, item: PackageItem) -> None:
        if not item.available:
            return
        self.storage.ignore_version(item.id or item.key, item.available)
        self.checked.discard(item.key)
        self.engine.apply_ignore_rules(self.all_items)
        self.storage.save_scan_snapshot(self.all_items, scanned_at=self.scanned_at)
        self._refresh_view()
        self.append_exec_log(f"[忽略] 已跳过 {item.name} {item.available}", "muted")

    def _ignore_item_forever(self, item: PackageItem) -> None:
        reason = "已永久忽略（发布者冲突）" if item.is_mismatch_blocked else ""
        self.storage.ignore_forever(item.id or item.key, reason=reason)
        self.checked.discard(item.key)
        self.engine.apply_ignore_rules(self.all_items)
        self.storage.save_scan_snapshot(self.all_items, scanned_at=self.scanned_at)
        self._refresh_view()
        self.append_exec_log(f"[忽略] 已永久忽略 {item.name}", "muted")

    def _unignore_item(self, item: PackageItem) -> None:
        candidates = [item.id, item.key]
        merged = item.metadata.get("merged_ids")
        if isinstance(merged, list):
            candidates.extend(str(x) for x in merged if x)
        for cid in candidates:
            if cid:
                self.storage.unignore(cid)
        self.engine.apply_ignore_rules(self.all_items)
        self.storage.save_scan_snapshot(self.all_items, scanned_at=self.scanned_at)
        self._refresh_view()
        self.append_exec_log(f"[恢复] 已取消忽略 {item.name}", "info")

    def _on_selected_skip_version(self) -> None:
        item = self.items_by_key.get(self._selected_key)
        if item is None:
            return
        if item.status == PackageStatus.IGNORED:
            self._unignore_item(item)
        else:
            self._ignore_item_version(item)

    def _on_selected_open_release(self) -> None:
        item = self.items_by_key.get(self._selected_key)
        if item and actions.is_safe_http_url(item.release_url):
            actions.open_release_page(item.release_url)

    def _on_selected_copy_cmd(self) -> None:
        item = self.items_by_key.get(self._selected_key)
        if item and item.upgrade_command:
            cmd = " ".join(item.upgrade_command)
            self._copy_text_with_feedback(cmd, f"已复制命令：{cmd}")

    def _open_bind_github_dialog(self, item: PackageItem) -> None:
        def on_saved(repo: str) -> None:
            item.github_repo = repo
            if repo:
                self.append_exec_log(f"[GitHub] 已为「{item.name}」绑定仓库 {repo}", "success")
            else:
                self.append_exec_log(f"[GitHub] 已清除「{item.name}」的仓库绑定", "muted")
            if self._op_kind == "idle":
                self.start_scan()

        BindGitHubDialog(
            self.root,
            self.theme,
            item,
            self.storage,
            self.base_dir,
            on_saved=on_saved,
        )

    def _open_standalone_watch_dialog(self) -> None:
        def on_saved(entry: StandaloneWatchEntry) -> None:
            self.append_exec_log(
                f"[便携监控] 已添加「{entry.name}」-> {entry.repo}", "success"
            )
            if self._op_kind == "idle":
                self.start_scan()

        StandaloneWatchDialog(
            self.root,
            self.theme,
            self.storage,
            self.base_dir,
            on_saved=on_saved,
        )

    def _open_checked_release_pages(self) -> None:
        targets = [
            self.items_by_key[k]
            for k in self.checked
            if k in self.items_by_key
            and actions.is_safe_http_url(self.items_by_key[k].release_url)
        ]
        if not targets:
            sel_item = self.items_by_key.get(self._selected_key)
            if sel_item and actions.is_safe_http_url(sel_item.release_url):
                targets = [sel_item]
        if not targets:
            messagebox.showinfo("打开发布页", "当前勾选或选中项没有可用的发布页链接。", parent=self.root)
            return
        for it in targets:
            actions.open_release_page(it.release_url)

    def _copy_text_with_feedback(self, text: str, status_msg: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            self._update_summary(status_msg)
        except tk.TclError:
            pass

    # ------------------------------------------------------------ Scan / Upgrade / Download State Machine

    def _on_refresh_button(self) -> None:
        if self._op_kind == "scan":
            self.cancel_current_op()
        else:
            self.start_scan()

    def _enter_busy(self, kind: str, *, indeterminate: bool, status_text: str) -> CancellationToken:
        self._op_kind = kind
        token = CancellationToken()
        self._op_token = token
        dp = self.theme.scaler.dp

        self.progress.stop()
        self.progress.configure(
            mode="indeterminate" if indeterminate else "determinate",
            value=0,
        )
        if not self.btn_cancel_op.winfo_ismapped():
            self.btn_cancel_op.pack(side=tk.RIGHT, padx=(dp(6), 0))
        if not self.progress.winfo_ismapped():
            self.progress.pack(side=tk.RIGHT, padx=(dp(8), 0))
        if indeterminate:
            self.progress.start(12)

        self._update_summary(status_text)
        self._update_cta_button()
        return token

    def _exit_busy(self) -> None:
        self._op_kind = "idle"
        self._op_token = None
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.progress.pack_forget()
        self.btn_cancel_op.pack_forget()
        self._update_cta_button()

    def cancel_current_op(self) -> None:
        if self._op_kind == "idle":
            return
        kind = self._op_kind
        if kind == "scan":
            self._scan_gen.invalidate()
        if self._op_token is not None:
            self._op_token.cancel()
        self._update_summary("正在取消当前任务…")
        self.append_exec_log(f"[取消] 用户请求取消当前 {kind} 任务", "warning")

    def start_scan(self) -> None:
        if self._op_kind != "idle":
            return
        gen = self._scan_gen.next()
        token = self._enter_busy("scan", indeterminate=True, status_text="正在检测本机软件与开发环境…")

        def worker() -> None:
            try:
                def on_progress(prog: ScanProgress) -> None:
                    self._events.put(("scan_progress", (gen, prog)))

                def on_partial(partial_items: list[PackageItem]) -> None:
                    self._events.put(("scan_partial", (gen, partial_items)))

                result = self.engine.scan(
                    token=token,
                    on_progress=on_progress,
                    on_partial_items=on_partial,
                )
                self._events.put(("scan_done", (gen, result)))
            except CancelledError:
                self._events.put(("scan_cancelled", gen))
            except Exception as exc:
                self._events.put(("scan_error", (gen, str(exc))))

        threading.Thread(target=worker, daemon=True).start()

    def start_batch_upgrade(self) -> None:
        if self._op_kind != "idle":
            return
        selected = [
            self.items_by_key[k] for k in self.checked if k in self.items_by_key
        ]
        if not selected:
            return

        # Warn explicitly if user manually checked any major-version upgrade
        majors = [it for it in selected if it.is_major_upgrade]
        if majors:
            names = "、".join(it.name for it in majors[:5])
            if len(majors) > 5:
                names += f" 等 {len(majors)} 项"
            if not messagebox.askyesno(
                "包含跨主版本更新",
                f"以下软件为跨主版本更新，可能引入破坏性变更：\n{names}\n\n确定继续批量更新吗？",
                parent=self.root,
            ):
                return

        self._start_upgrade_items(selected)

    def _start_upgrade_items(self, items: list[PackageItem]) -> None:
        if self._op_kind != "idle" or not items:
            return
        # Invalidate any stale scan callbacks so they cannot stop upgrade progress bar
        self._scan_gen.invalidate()
        token = self._enter_busy(
            "upgrade",
            indeterminate=False,
            status_text=f"正在执行更新 0/{len(items)}…",
        )
        self.notebook.select(self.log_tab)
        self.append_exec_log(f"=== 开始批量更新（共 {len(items)} 项）===", "cmd")

        def worker() -> None:
            def on_evt(ev: ActionEvent) -> None:
                self._events.put(("upgrade_event", ev))

            results = actions.upgrade_items(items, token=token, on_event=on_evt)
            self._events.put(("upgrade_done", results))

        threading.Thread(target=worker, daemon=True).start()

    def start_batch_download(self) -> None:
        if self._op_kind != "idle":
            messagebox.showinfo("任务进行中", "当前有任务正在执行，请先等待完成或取消。", parent=self.root)
            return
        targets = [
            self.items_by_key[k] for k in self.checked if k in self.items_by_key
        ]
        if not targets:
            sel = self.items_by_key.get(self._selected_key)
            if sel is not None:
                targets = [sel]
        if not targets:
            messagebox.showinfo("下载安装包", "请先勾选或选中至少一个软件。", parent=self.root)
            return
        self._start_download_items(targets)

    def _start_download_items(self, items: list[PackageItem]) -> None:
        if self._op_kind != "idle" or not items:
            return
        self._scan_gen.invalidate()
        dest_dir = actions.get_downloads_dir()
        token = self._enter_busy(
            "download",
            indeterminate=False,
            status_text=f"正在下载安装包 0/{len(items)}…",
        )
        self.append_exec_log(f"=== 开始下载安装包（共 {len(items)} 项 -> {dest_dir}）===", "cmd")

        def worker() -> None:
            def on_evt(ev: ActionEvent) -> None:
                self._events.put(("download_event", ev))

            results = actions.download_items(
                items, dest_dir=dest_dir, token=token, on_event=on_evt
            )
            self._events.put(("download_done", (dest_dir, results)))

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ Queue Pump

    def _schedule_event_poll(self) -> None:
        if self._closed:
            return
        self._poll_job = self.root.after(40, self._poll_events)

    def _poll_events(self) -> None:
        self._poll_job = None
        if self._closed:
            return
        processed = 0
        while processed < 80:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            processed += 1
            self._handle_event(kind, payload)

        if not self._closed:
            self._schedule_event_poll()

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "scan_progress":
            gen, prog = payload
            if not self._scan_gen.is_current(gen) or self._op_kind != "scan":
                return
            self._update_summary(prog.message)
            return

        if kind == "scan_partial":
            gen, partial_items = payload
            if not self._scan_gen.is_current(gen) or self._op_kind != "scan":
                return
            self._set_items(partial_items, preserve_checked=True)
            self._refresh_view()
            self._update_summary(f"已发现 {len(partial_items)} 项，正在通过 GitHub 校验上游版本…")
            return

        if kind == "scan_done":
            gen, result = payload
            if not self._scan_gen.is_current(gen):
                return
            res: ScanResult = result
            self._set_items(res.items, scanned_at=res.scanned_at, preserve_checked=True)
            self._exit_busy()
            self._refresh_view()
            if res.watch_error:
                self.append_exec_log(f"[配置错误] {res.watch_error}", "error")
            for warn in res.warnings:
                if warn != res.watch_error:
                    self.append_exec_log(f"[扫描提示] {warn}", "warning")
            return

        if kind == "scan_cancelled":
            gen = payload
            if self._op_kind == "scan" and (
                self._scan_gen.is_current(gen) or self._op_token is None or self._op_token.is_cancelled
            ):
                self._exit_busy()
                self._refresh_view()
                self._update_summary(f"已取消检测 · {build_status_summary(self.all_items, show_noise=self.show_noise, scanned_at=self.scanned_at)}")
            return

        if kind == "scan_error":
            gen, err_msg = payload
            if not self._scan_gen.is_current(gen):
                return
            self._exit_busy()
            self._update_summary(f"检测异常：{err_msg}")
            self.append_exec_log(f"[检测异常] {err_msg}", "error")
            return

        if kind == "upgrade_event":
            ev: ActionEvent = payload
            if ev.count > 0:
                if ev.stage in ("success", "failed", "cancelled"):
                    pct = (ev.index / ev.count) * 100.0
                elif ev.stage == "start":
                    pct = ((ev.index - 1) / ev.count) * 100.0
                else:
                    pct = float(self.progress["value"])
                self.progress.configure(value=min(100.0, max(0.0, pct)))

            if ev.stage == "start":
                self._update_summary(ev.message)
                self.append_exec_log(f"▶ {ev.message}", "cmd")
            elif ev.stage == "log":
                self.append_exec_log(f"  {ev.message}", "muted")
            elif ev.stage == "success":
                self.append_exec_log(f"✓ {ev.item_name}: {ev.message}", "success")
            elif ev.stage == "failed":
                self.append_exec_log(f"✗ {ev.item_name}: {ev.message}", "error")
            elif ev.stage == "cancelled":
                self.append_exec_log(f"⚠ {ev.item_name}: {ev.message}", "warning")
            elif ev.stage == "done":
                self.append_exec_log(f"=== {ev.message} ===", "info")
            return

        if kind == "upgrade_done":
            results: list[ActionResult] = payload
            self._exit_busy()
            ok_cnt = sum(1 for r in results if r.ok)
            fail_cnt = sum(1 for r in results if not r.ok and not r.cancelled)
            cancel_cnt = sum(1 for r in results if r.cancelled)

            for r in results:
                if r.ok:
                    self.checked.discard(r.item_key)

            self._refresh_view()
            summary = f"批量更新结束：成功 {ok_cnt}"
            if fail_cnt:
                summary += f"，失败 {fail_cnt}"
            if cancel_cnt:
                summary += f"，取消 {cancel_cnt}"
            self._update_summary(summary)
            if ok_cnt > 0 and cancel_cnt == 0:
                # Re-scan automatically after successful upgrades to reflect true post-upgrade versions
                self.root.after(400, self.start_scan)
            return

        if kind == "download_event":
            ev = payload
            if ev.count > 0:
                if ev.stage == "progress" and ev.progress_total > 0:
                    item_frac = min(1.0, ev.progress_done / ev.progress_total)
                    pct = ((ev.index - 1 + item_frac) / ev.count) * 100.0
                    self.progress.configure(value=min(100.0, pct))
                    self._update_summary(
                        f"正在下载 ({ev.index}/{ev.count}) {ev.item_name} — {int(item_frac * 100)}%"
                    )
                elif ev.stage == "start":
                    pct = ((ev.index - 1) / ev.count) * 100.0
                    self.progress.configure(value=min(100.0, pct))
                    self._update_summary(ev.message)
                    self.append_exec_log(f"⬇ {ev.message}", "info")
                elif ev.stage in ("success", "failed", "cancelled"):
                    pct = (ev.index / ev.count) * 100.0
                    self.progress.configure(value=min(100.0, pct))
                    lvl = "success" if ev.stage == "success" else ("warning" if ev.stage == "cancelled" else "error")
                    self.append_exec_log(f"  {ev.item_name}: {ev.message}", lvl)
            return

        if kind == "download_done":
            dest_dir, results = payload
            self._exit_busy()
            self._refresh_view()
            ok_cnt = sum(1 for r in results if r.ok)
            self._update_summary(f"下载完成：成功 {ok_cnt}/{len(results)} 项")
            if results:
                DownloadInstallDialog(
                    self.root,
                    self.theme,
                    results,
                    self.items_by_key,
                    dest_dir=dest_dir,
                    on_rescan=self.start_scan,
                    on_log=self.append_exec_log,
                )
            return

        if kind == "notes_ready":
            gen, key, rn = payload
            if not self._notes_gen.is_current(gen) or key != self._selected_key:
                return
            item = self.items_by_key.get(key)
            if item is not None:
                self._render_notes(item, rn)
            return

        if kind == "notes_error":
            gen, key, err_msg = payload
            if not self._notes_gen.is_current(gen) or key != self._selected_key:
                return
            self.markdown_view.set_plain(f"加载更新日志失败：{err_msg}", muted=True)

    # ------------------------------------------------------------ Execution Log & Theme

    def append_exec_log(self, text: str, level: str = "info") -> None:
        ts = time.strftime("%H:%M:%S")
        tag = level if level in ("info", "success", "warning", "error", "muted", "cmd") else "info"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] ", ("muted",))
        self.log_text.insert("end", f"{text}\n", (tag,))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

        try:
            current_tab = self.notebook.select()
            if current_tab != str(self.log_tab):
                self._unread_log_count += 1
                self.notebook.tab(self.log_tab, text=f"执行日志 ({self._unread_log_count})")
        except tk.TclError:
            pass

    def clear_exec_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._unread_log_count = 0
        try:
            self.notebook.tab(self.log_tab, text="执行日志")
        except tk.TclError:
            pass

    def copy_exec_log(self) -> None:
        content = self.log_text.get("1.0", "end-1c")
        if content:
            self._copy_text_with_feedback(content, "已复制全部执行日志到剪贴板")

    def _on_log_copy_shortcut(self, _event: tk.Event[Any]) -> str:
        try:
            selected = self.log_text.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            self._copy_text_with_feedback(selected, "已复制选中的执行日志")
        return "break"

    def _on_tab_changed(self, _event: tk.Event[Any]) -> None:
        try:
            if self.notebook.select() == str(self.log_tab):
                self._unread_log_count = 0
                self.notebook.tab(self.log_tab, text="执行日志")
        except tk.TclError:
            pass

    def _on_markdown_link_hover(self, url: str) -> None:
        if url:
            self._hover_url_active = True
            self.status_var.set(f"打开链接：{url}")
        else:
            self._hover_url_active = False
            self.status_var.set(self._summary_text)

    def switch_theme(self, mode: str) -> None:
        self.theme = apply_theme(self.root, mode=mode, scaler=self.theme.scaler)
        self.theme_var.set(self.theme.mode)
        self.settings.theme = self.theme.mode
        configure_tree_tags(self.tree, self.theme.palette, fonts=self.theme.fonts)
        self.markdown_view.apply_palette(
            self.theme.palette, self.theme.scaler, fonts=self.theme.fonts
        )
        self._style_exec_log()
        self._style_tk_menu(self.more_menu)
        self._style_tk_menu(self.tree_menu)
        if self._search_placeholder_active:
            self.search_entry.configure(foreground=self.theme.palette["fg_muted"])
        else:
            self.search_entry.configure(foreground=self.theme.palette["fg"])
        self.storage.save_settings(self.settings)

    def _on_toggle_show_noise(self) -> None:
        self.show_noise = bool(self.show_noise_var.get())
        self.settings.show_noise = self.show_noise
        self.storage.save_settings(self.settings)
        self._refresh_view()

    # ------------------------------------------------------------ Safe Close

    def _capture_layout_settings(self) -> AppSettings:
        try:
            geom = self.root.geometry()
            if parse_geometry_string(geom):
                self.settings.window_geometry = geom
        except tk.TclError:
            pass

        widths: dict[str, int] = {}
        for col in TREE_COLUMNS:
            try:
                w = int(self.tree.column(col, "width"))
                if w > 0:
                    widths[col] = w
            except (tk.TclError, ValueError):
                pass
        if widths:
            self.settings.column_widths = widths

        try:
            total_h = self.paned.winfo_height()
            if total_h > 120:
                sash_y = self.paned.sashpos(0)
                if 0 < sash_y < total_h:
                    self.settings.pane_ratio = max(0.15, min(0.85, sash_y / total_h))
        except tk.TclError:
            pass

        self.settings.theme = self.theme.mode
        self.settings.show_noise = self.show_noise
        return self.settings

    def _on_close(self, *, force: bool = False) -> None:
        if self._op_kind != "idle" and not force:
            if not messagebox.askyesno(
                "确认退出",
                "当前仍有任务正在后台运行，确定要取消并退出吗？",
                parent=self.root,
            ):
                return
        if self._op_token is not None:
            self._op_token.cancel()

        self._closed = True
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        if self._notes_debounce_job is not None:
            try:
                self.root.after_cancel(self._notes_debounce_job)
            except tk.TclError:
                pass
            self._notes_debounce_job = None

        self._capture_layout_settings()
        self.storage.save_settings(self.settings)
        self.storage.close()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main() -> None:
    """Application GUI entry point."""
    enable_dpi_awareness()
    root = tk.Tk()
    MainWindow(root)
    root.mainloop()
