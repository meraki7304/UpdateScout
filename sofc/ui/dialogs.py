# -*- coding: utf-8 -*-
"""Dialogs for download installation, GitHub binding, command preview, and portable watch.

Zero third-party dependencies — built on `tkinter` / `tkinter.ttk` + `sofc.ui.theme`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import queue
import re
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Mapping, Sequence

from sofc import actions
from sofc.cache import AppStorage, StandaloneWatchEntry
from sofc.models import (
    ActionEvent,
    ActionKind,
    ActionResult,
    CancellationToken,
    Category,
    PackageItem,
)
from sofc.providers.github import extract_github_repo
from sofc.ui.theme import (
    ThemeContext,
    apply_app_icon,
    apply_titlebar_theme,
)

_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_ARCHIVE_EXTS = frozenset({".zip", ".7z", ".cab"})
_DIRECT_INSTALL_EXTS = frozenset(
    {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle"}
)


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


def _format_version_label(item: PackageItem | None) -> str:
    if item is None:
        return ""
    inst = (item.installed or "").strip()
    avail = (item.available or "").strip()
    if inst and avail:
        return f"{inst} → {avail}"
    return avail or inst


def _verify_badge_for_result(res: ActionResult) -> tuple[str, str]:
    """Return `(badge_text, palette_color_key)` reflecting honest SHA256 status."""
    if res.sha256_verified is True:
        return "✓ SHA256 已校验", "success"
    if res.sha256_verified is False:
        return "✗ 校验失败", "danger"
    if res.ok:
        return "⚠ 源未提供哈希", "warning"
    return "✗ 未下载", "danger"


@dataclass
class _DownloadRowState:
    result: ActionResult
    item: PackageItem | None
    path: Path | None
    status_var: tk.StringVar
    status_label: tk.Label
    action_btn: ttk.Button | None
    launched: bool = False
    installed_ok: bool = False
    cleaned: bool = False


# ---------------------------------------------------------------- DownloadInstallDialog


class DownloadInstallDialog(tk.Toplevel):
    """Scrollable download result & sequential installer dialog with pinned footer."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: ThemeContext,
        results: Sequence[ActionResult],
        items_by_key: Mapping[str, PackageItem] | None = None,
        *,
        dest_dir: Path | None = None,
        on_rescan: Callable[[], None] | None = None,
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.results = list(results)
        self.items_by_key = dict(items_by_key or {})
        self.dest_dir = Path(dest_dir) if dest_dir is not None else actions.get_downloads_dir()
        self._on_rescan = on_rescan
        self._on_log = on_log

        self._rows: list[_DownloadRowState] = []
        self._row_by_path: dict[str, _DownloadRowState] = {}
        self._install_token: CancellationToken | None = None
        self._installing: bool = False
        self._event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._poll_job: str | None = None
        self._destroyed: bool = False

        p = theme.palette
        dp = theme.scaler.dp

        self.title("安装包下载完成")
        self.configure(bg=p["bg"])
        self.transient(parent)

        # 1. Header (top)
        self.header_frame = ttk.Frame(self, padding=(dp(16), dp(14), dp(16), dp(10)))
        self.header_frame.pack(side=tk.TOP, fill=tk.X)

        ok_count = sum(1 for r in self.results if r.ok)
        fail_count = len(self.results) - ok_count
        summary_text = f"下载完成：成功 {ok_count} 项"
        if fail_count > 0:
            summary_text += f"，失败或跳过 {fail_count} 项"
        ttk.Label(self.header_frame, text=summary_text, style="Heading.TLabel").pack(anchor="w")
        ttk.Label(
            self.header_frame,
            text=f"保存位置：{self.dest_dir}",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(dp(2), 0))

        # 2. Footer MUST be packed with side=tk.BOTTOM BEFORE the scrollable body!
        self.footer_frame = ttk.Frame(self, padding=(dp(16), dp(10), dp(16), dp(14)))
        self.footer_frame.pack(side=tk.BOTTOM, fill=tk.X)

        self.footer_sep = ttk.Separator(self, orient=tk.HORIZONTAL)
        self.footer_sep.pack(side=tk.BOTTOM, fill=tk.X)

        self.footer_status_var = tk.StringVar(
            value="提示：点击「顺序全部安装」可逐个安装，避免 UAC 并发冲突与 MSI 1618 错误。"
        )
        self.footer_status_label = ttk.Label(
            self.footer_frame,
            textvariable=self.footer_status_var,
            style="Muted.TLabel",
        )
        self.footer_status_label.pack(side=tk.TOP, anchor="w", pady=(0, dp(8)))

        btn_bar = ttk.Frame(self.footer_frame)
        btn_bar.pack(side=tk.TOP, fill=tk.X)

        self.btn_install_all = ttk.Button(
            btn_bar,
            text="顺序全部安装",
            style="Primary.TButton",
            command=self._on_install_all_click,
        )
        self.btn_install_all.pack(side=tk.LEFT, padx=(0, dp(8)))

        self.btn_cleanup = ttk.Button(
            btn_bar,
            text="清理已安装包",
            command=self._on_cleanup_click,
        )
        self.btn_cleanup.pack(side=tk.LEFT, padx=(0, dp(8)))

        self.btn_open_dir = ttk.Button(
            btn_bar,
            text="打开下载目录",
            command=self._on_open_dir_click,
        )
        self.btn_open_dir.pack(side=tk.LEFT, padx=(0, dp(8)))

        self.btn_close = ttk.Button(btn_bar, text="关闭", command=self._on_close_click)
        self.btn_close.pack(side=tk.RIGHT)

        self.btn_rescan = ttk.Button(
            btn_bar,
            text="安装后重新检测",
            command=self._on_rescan_click,
        )
        self.btn_rescan.pack(side=tk.RIGHT, padx=(0, dp(8)))

        # 3. Scrollable middle body (packed LAST so it never pushes footer off-screen)
        self.body_container = ttk.Frame(
            self,
            style="Card.TFrame",
            padding=(dp(1), dp(1)),
        )
        self.body_container.pack(
            side=tk.TOP,
            fill=tk.BOTH,
            expand=True,
            padx=dp(16),
            pady=(0, dp(10)),
        )
        self.body_container.columnconfigure(0, weight=1)
        self.body_container.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(
            self.body_container,
            background=p["surface"],
            highlightthickness=0,
            borderwidth=0,
        )
        self.scrollbar = ttk.Scrollbar(
            self.body_container,
            orient=tk.VERTICAL,
            command=self.canvas.yview,
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")

        self.rows_frame = ttk.Frame(self.canvas, style="Surface.TFrame")
        self._canvas_window = self.canvas.create_window(
            (0, 0), window=self.rows_frame, anchor="nw"
        )

        self.rows_frame.bind("<Configure>", self._on_rows_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_mousewheel)
        self.canvas.bind("<Leave>", self._unbind_mousewheel)

        self._populate_rows()
        self._refresh_footer_buttons()

        self.protocol("WM_DELETE_WINDOW", self._on_close_click)
        self.bind("<Escape>", lambda _e: self._on_close_click())

        # DPI-scaled window geometry, centered relative to parent, clamped to work area
        desired_h = min(640, max(360, 210 + len(self.results) * 58))
        theme.scaler.center_window(
            self, 720, desired_h, min_w=600, min_h=340, parent=parent
        )
        apply_titlebar_theme(self, theme.is_dark)
        apply_app_icon(self, p)

    # -- Scroll helpers -------------------------------------------------------

    def _on_rows_configure(self, _event: tk.Event[Any]) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event[Any]) -> None:
        self.canvas.itemconfigure(self._canvas_window, width=event.width)

    def _bind_mousewheel(self, _event: tk.Event[Any]) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def _unbind_mousewheel(self, _event: tk.Event[Any]) -> None:
        try:
            self.canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass

    def _on_mousewheel(self, event: tk.Event[Any]) -> None:
        if self._destroyed:
            return
        try:
            delta = int(-1 * (event.delta / 120)) if event.delta else 0
            if delta:
                self.canvas.yview_scroll(delta, "units")
        except tk.TclError:
            pass

    # -- Row population -------------------------------------------------------

    def _populate_rows(self) -> None:
        p = self.theme.palette
        dp = self.theme.scaler.dp
        fonts = self.theme.fonts

        if not self.results:
            empty = tk.Label(
                self.rows_frame,
                text="没有可显示的下载条目。",
                bg=p["surface"],
                fg=p["fg_muted"],
                font=fonts["body"],
                padx=dp(16),
                pady=dp(24),
            )
            empty.pack(fill=tk.X)
            return

        for idx, res in enumerate(self.results):
            row_bg = p["surface"] if idx % 2 == 0 else p["surface_alt"]
            item = self.items_by_key.get(res.item_key)
            path = Path(res.output_path) if res.output_path else None

            row = tk.Frame(self.rows_frame, bg=row_bg, padx=dp(12), pady=dp(8))
            row.pack(fill=tk.X)
            row.columnconfigure(0, weight=1)

            # Left info block
            info = tk.Frame(row, bg=row_bg)
            info.grid(row=0, column=0, sticky="ew", padx=(0, dp(10)))

            ver_label = _format_version_label(item)
            display_name = (item.name if item else res.item_name) or res.item_key
            title_text = f"{display_name}  {ver_label}" if ver_label else display_name

            tk.Label(
                info,
                text=title_text,
                bg=row_bg,
                fg=p["fg"],
                font=fonts["body_bold"],
                anchor="w",
                justify="left",
            ).pack(fill=tk.X)

            meta_line = tk.Frame(info, bg=row_bg)
            meta_line.pack(fill=tk.X, pady=(dp(2), 0))

            badge_text, badge_color_key = _verify_badge_for_result(res)
            badge_lbl = tk.Label(
                meta_line,
                text=badge_text,
                bg=row_bg,
                fg=p[badge_color_key],
                font=fonts["small_bold"],
                anchor="nw",
            )
            badge_lbl.pack(side=tk.LEFT, anchor="nw", padx=(0, dp(8)))

            initial_detail = res.message
            if res.ok and path is not None:
                initial_detail = path.name
            status_var = tk.StringVar(value=initial_detail)
            status_fg = p["fg_muted"] if res.ok else p["danger"]
            status_lbl = tk.Label(
                meta_line,
                textvariable=status_var,
                bg=row_bg,
                fg=status_fg,
                font=fonts["small"],
                anchor="nw",
                justify="left",
                wraplength=dp(390),
            )
            status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

            def _sync_wrap(
                event: tk.Event[Any],
                b_lbl: tk.Label = badge_lbl,
                s_lbl: tk.Label = status_lbl,
            ) -> None:
                badge_w = max(b_lbl.winfo_width(), b_lbl.winfo_reqwidth())
                avail = max(dp(180), event.width - badge_w - dp(14))
                try:
                    s_lbl.configure(wraplength=avail)
                except tk.TclError:
                    pass

            meta_line.bind("<Configure>", _sync_wrap)

            # Right action button
            action_btn: ttk.Button | None = None
            if res.ok and path is not None:
                ext = path.suffix.lower()
                if ext in _DIRECT_INSTALL_EXTS:
                    btn_text = "安装"
                elif ext in _ARCHIVE_EXTS:
                    btn_text = "打开压缩包"
                else:
                    btn_text = "定位文件"
                action_btn = ttk.Button(row, text=btn_text, width=10)
                action_btn.grid(row=0, column=1, sticky="e")
            elif item is not None and item.action_kind == ActionKind.OPEN_STORE:
                action_btn = ttk.Button(
                    row,
                    text="打开商店",
                    width=10,
                    command=actions.open_ms_store_updates,
                )
                action_btn.grid(row=0, column=1, sticky="e")
            elif item is not None and item.release_url and actions.is_safe_http_url(item.release_url):
                url = item.release_url
                action_btn = ttk.Button(
                    row,
                    text="打开发布页",
                    width=10,
                    command=lambda u=url: actions.open_release_page(u),
                )
                action_btn.grid(row=0, column=1, sticky="e")
            else:
                tk.Label(
                    row,
                    text="不可安装",
                    bg=row_bg,
                    fg=p["fg_muted"],
                    font=fonts["small"],
                    padx=dp(6),
                ).grid(row=0, column=1, sticky="e")

            state = _DownloadRowState(
                result=res,
                item=item,
                path=path,
                status_var=status_var,
                status_label=status_lbl,
                action_btn=action_btn,
            )
            if action_btn is not None and res.ok and path is not None:
                action_btn.configure(command=lambda st=state: self._on_single_install(st))

            self._rows.append(state)
            if path is not None:
                self._row_by_path[str(path)] = state

            if idx < len(self.results) - 1:
                ttk.Separator(self.rows_frame, orient=tk.HORIZONTAL).pack(fill=tk.X)

    def _installable_rows(self) -> list[_DownloadRowState]:
        return [
            r
            for r in self._rows
            if r.result.ok
            and r.path is not None
            and not r.cleaned
            and not r.installed_ok
            and r.path.exists()
        ]

    def _refresh_footer_buttons(self) -> None:
        if self._installing:
            self.btn_install_all.configure(text="✕ 取消顺序安装", state="normal")
            self.btn_cleanup.configure(state="disabled")
            self.btn_rescan.configure(state="disabled")
            return

        installable = self._installable_rows()
        self.btn_install_all.configure(
            text=f"顺序全部安装 ({len(installable)})" if installable else "顺序全部安装",
            state="normal" if installable else "disabled",
        )
        self.btn_cleanup.configure(state="normal")
        self.btn_rescan.configure(state="normal")

    # -- Actions --------------------------------------------------------------

    def _log(self, text: str, level: str = "info") -> None:
        if self._on_log is not None:
            try:
                self._on_log(text, level)
            except Exception:
                pass

    def _on_single_install(self, row: _DownloadRowState) -> None:
        if row.path is None or row.cleaned:
            return
        ok, msg = actions.install_file(row.path, wait=False)
        p = self.theme.palette
        if ok:
            row.launched = True
            row.status_var.set(msg)
            row.status_label.configure(fg=p["success"])
            if row.action_btn is not None:
                ext = row.path.suffix.lower()
                row.action_btn.configure(text="再次打开" if ext in _ARCHIVE_EXTS else "重新启动")
            self._log(f"[安装] {row.result.item_name}: {msg}", "success")
        else:
            row.status_var.set(msg)
            row.status_label.configure(fg=p["danger"])
            self._log(f"[安装] {row.result.item_name}: {msg}", "error")

    def _on_install_all_click(self) -> None:
        if self._installing:
            if self._install_token is not None:
                self._install_token.cancel()
            self.footer_status_var.set("正在取消后续顺序安装…")
            return

        rows = self._installable_rows()
        if not rows:
            self.footer_status_var.set("没有待安装的本地安装包。")
            self._refresh_footer_buttons()
            return

        paths = [r.path for r in rows if r.path is not None]
        self._installing = True
        self._install_token = CancellationToken()
        for r in rows:
            if r.action_btn is not None:
                r.action_btn.configure(state="disabled")
        self._refresh_footer_buttons()
        self.footer_status_var.set(f"正在顺序安装 0/{len(paths)}…")

        token = self._install_token

        def worker() -> None:
            def on_evt(ev: ActionEvent) -> None:
                self._event_queue.put(("event", ev))

            res = actions.install_files_sequential(paths, on_event=on_evt, token=token)
            self._event_queue.put(("done", res))

        threading.Thread(target=worker, daemon=True).start()
        self._schedule_poll()

    def _schedule_poll(self) -> None:
        if self._destroyed:
            return
        self._poll_job = self.after(50, self._poll_install_events)

    def _poll_install_events(self) -> None:
        self._poll_job = None
        if self._destroyed:
            return
        p = self.theme.palette
        keep_polling = self._installing

        while True:
            try:
                kind, payload = self._event_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "event":
                ev: ActionEvent = payload
                row = self._row_by_path.get(ev.output_path or ev.item_key)
                if ev.stage == "start":
                    self.footer_status_var.set(ev.message)
                    if row is not None:
                        row.status_var.set("正在安装…")
                        row.status_label.configure(fg=p["accent"])
                    self._log(f"[顺序安装] {ev.message}", "info")
                elif ev.stage == "success":
                    if row is not None:
                        row.launched = True
                        row.installed_ok = True
                        row.status_var.set(f"✓ {ev.message}")
                        row.status_label.configure(fg=p["success"])
                        if row.action_btn is not None:
                            row.action_btn.configure(text="已完成", state="disabled")
                    self._log(f"[顺序安装] {ev.item_name}: {ev.message}", "success")
                elif ev.stage in ("failed", "cancelled"):
                    if row is not None:
                        row.status_var.set(ev.message)
                        row.status_label.configure(
                            fg=p["warning"] if ev.stage == "cancelled" else p["danger"]
                        )
                        if row.action_btn is not None:
                            row.action_btn.configure(state="normal")
                    self._log(f"[顺序安装] {ev.item_name}: {ev.message}", "warning" if ev.stage == "cancelled" else "error")
                elif ev.stage == "done":
                    self.footer_status_var.set(ev.message)
            elif kind == "done":
                self._installing = False
                self._install_token = None
                keep_polling = False
                for r in self._rows:
                    if r.action_btn is not None and not r.installed_ok and not r.cleaned:
                        r.action_btn.configure(state="normal")
                self._refresh_footer_buttons()

        if keep_polling:
            self._schedule_poll()

    def _on_cleanup_click(self) -> None:
        # Prefer cleaning packages already launched/installed; otherwise allow explicit confirmation
        launched_existing = [
            r
            for r in self._rows
            if r.result.ok
            and r.path is not None
            and not r.cleaned
            and (r.launched or r.installed_ok)
            and r.path.exists()
        ]
        all_existing = [
            r
            for r in self._rows
            if r.result.ok and r.path is not None and not r.cleaned and r.path.exists()
        ]

        targets = launched_existing
        if not targets:
            if not all_existing:
                msg = "无可清理的安装包（0 个文件留在磁盘）。"
                self.footer_status_var.set(msg)
                messagebox.showinfo("清理安装包", msg, parent=self)
                return
            if not messagebox.askyesno(
                "清理安装包",
                f"当前有 {len(all_existing)} 个尚未标记为已安装的安装包。\n确定要全部删除吗？",
                parent=self,
            ):
                self.footer_status_var.set("已取消清理（0 个文件被删除）。")
                return
            targets = all_existing

        deleted = 0
        failed = 0
        freed_bytes = 0
        p = self.theme.palette

        for row in targets:
            assert row.path is not None
            try:
                size = row.path.stat().st_size
                row.path.unlink()
                deleted += 1
                freed_bytes += size
                row.cleaned = True
                row.status_var.set("已清理安装包")
                row.status_label.configure(fg=p["fg_muted"])
                if row.action_btn is not None:
                    row.action_btn.configure(text="已清理", state="disabled")
            except OSError:
                failed += 1

        if failed == 0:
            summary = f"清理完成：已删除 {deleted} 个安装包，释放 {_format_bytes(freed_bytes)}。"
        else:
            summary = (
                f"已删除 {deleted} 个安装包（释放 {_format_bytes(freed_bytes)}），"
                f"{failed} 个文件正被占用未能删除。"
            )
        self.footer_status_var.set(summary)
        self._log(f"[清理] {summary}", "info")
        self._refresh_footer_buttons()

    def _on_open_dir_click(self) -> None:
        actions.reveal_in_explorer(self.dest_dir)

    def _on_rescan_click(self) -> None:
        cb = self._on_rescan
        self._on_close_click()
        if cb is not None and self._destroyed:
            cb()

    def _on_close_click(self) -> None:
        if self._installing:
            if not messagebox.askyesno(
                "顺序安装进行中",
                "当前正在等待安装向导完成，确定要停止等待并关闭窗口吗？",
                parent=self,
            ):
                return
            if self._install_token is not None:
                self._install_token.cancel()
        self._destroyed = True
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        self._unbind_mousewheel(None)  # type: ignore[arg-type]
        try:
            self.destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------- BindGitHubDialog


class BindGitHubDialog(tk.Toplevel):
    """Visually bind or update a software item's GitHub repository mapping."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: ThemeContext,
        item: PackageItem,
        storage: AppStorage,
        base_dir: Path,
        *,
        on_saved: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.item = item
        self.storage = storage
        self.base_dir = Path(base_dir)
        self._on_saved = on_saved
        self.watch_key = f"{item.provider or 'winget'}:{item.id}"
        self.result_repo: str | None = None

        p = theme.palette
        dp = theme.scaler.dp

        self.title("关联 GitHub 仓库")
        self.configure(bg=p["bg"])
        self.transient(parent)
        self.resizable(False, False)

        body = ttk.Frame(self, padding=(dp(18), dp(14)))
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=f"软件：{item.name}", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(
            body,
            text=f"配置键：{self.watch_key}",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(dp(2), dp(10)))

        ttk.Label(
            body,
            text="输入 GitHub 仓库（owner/repo 或粘贴完整 GitHub URL）：",
            style="TLabel",
        ).pack(anchor="w")

        self.repo_var = tk.StringVar(value=item.github_repo or "")
        self.entry = ttk.Entry(body, textvariable=self.repo_var)
        self.entry.pack(fill=tk.X, pady=(dp(6), dp(6)))
        self.repo_var.trace_add("write", lambda *_: self._update_preview())

        self.preview_var = tk.StringVar(value="")
        self.preview_label = tk.Label(
            body,
            textvariable=self.preview_var,
            bg=p["bg"],
            fg=p["fg_muted"],
            font=theme.fonts["small"],
            anchor="w",
        )
        self.preview_label.pack(fill=tk.X, pady=(0, dp(12)))

        footer = ttk.Frame(body)
        footer.pack(fill=tk.X)

        self.btn_save = ttk.Button(
            footer,
            text="保存绑定",
            style="Primary.TButton",
            command=self._on_save,
        )
        self.btn_save.pack(side=tk.RIGHT)

        ttk.Button(footer, text="取消", command=self.destroy).pack(
            side=tk.RIGHT, padx=(0, dp(8))
        )

        if item.github_repo:
            ttk.Button(
                footer,
                text="清除绑定",
                style="Ghost.TButton",
                command=self._on_clear,
            ).pack(side=tk.LEFT)

        self._update_preview()
        self.entry.focus_set()
        self.entry.selection_range(0, tk.END)
        self.bind("<Return>", lambda _e: self._on_save())
        self.bind("<Escape>", lambda _e: self.destroy())

        theme.scaler.center_window(self, 480, 220, parent=parent)
        apply_titlebar_theme(self, theme.is_dark)
        apply_app_icon(self, p)

    def _update_preview(self) -> None:
        raw = self.repo_var.get().strip()
        p = self.theme.palette
        if not raw:
            self.preview_var.set("留空将不绑定仓库（可点击「清除绑定」移除现有映射）")
            self.preview_label.configure(fg=p["fg_muted"])
            return
        parsed = parse_github_repo_input(raw)
        if parsed:
            self.preview_var.set(f"✓ 识别为：https://github.com/{parsed}")
            self.preview_label.configure(fg=p["success"])
        else:
            self.preview_var.set("✗ 格式无效，请输入 owner/repo 或有效 GitHub 项目地址")
            self.preview_label.configure(fg=p["danger"])

    def _on_save(self) -> None:
        parsed = parse_github_repo_input(self.repo_var.get())
        if not parsed:
            messagebox.showwarning(
                "格式无效",
                "请输入有效的 GitHub 仓库（例如 astral-sh/uv 或完整项目 URL）。",
                parent=self,
            )
            return
        try:
            self.storage.save_watch_mapping(self.base_dir, self.watch_key, parsed)
            self.storage.set_discovered_repo(self.item.key, parsed)
        except Exception as exc:
            messagebox.showerror("保存失败", f"写入 github_watch.json 失败：\n{exc}", parent=self)
            return
        self.result_repo = parsed
        if self._on_saved is not None:
            self._on_saved(parsed)
        self.destroy()

    def _on_clear(self) -> None:
        try:
            self.storage.save_watch_mapping(self.base_dir, self.watch_key, "")
            self.storage.set_discovered_repo(self.item.key, "")
        except Exception as exc:
            messagebox.showerror("清除失败", f"更新 github_watch.json 失败：\n{exc}", parent=self)
            return
        self.result_repo = ""
        if self._on_saved is not None:
            self._on_saved("")
        self.destroy()


# ---------------------------------------------------------------- CommandPreviewDialog


class CommandPreviewDialog(tk.Toplevel):
    """Safety explanation & one-click copyable upgrade command preview dialog."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: ThemeContext,
        item: PackageItem,
        *,
        command_text: str = "",
        reason: str = "",
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.item = item
        self.command_text = (
            command_text.strip()
            or (" ".join(item.upgrade_command).strip() if item.upgrade_command else "")
            or item.upgrade_hint.strip()
        )
        p = theme.palette
        dp = theme.scaler.dp

        self.title("更新命令与安全说明")
        self.configure(bg=p["bg"])
        self.transient(parent)
        self.resizable(False, False)

        body = ttk.Frame(self, padding=(dp(18), dp(14)))
        body.pack(fill=tk.BOTH, expand=True)

        ver = _format_version_label(item)
        header = f"{item.name}  {ver}" if ver else item.name
        ttk.Label(body, text=header, style="Heading.TLabel").pack(anchor="w")

        owner_line = f"管理方：{item.owner or item.source or item.provider}"
        ttk.Label(body, text=owner_line, style="Muted.TLabel").pack(
            anchor="w", pady=(dp(2), dp(8))
        )

        # Risk / safety notice banner
        notice = reason.strip()
        if not notice:
            if item.is_major_upgrade:
                notice = "⚠ 检测到跨主版本更新，可能包含不兼容改动；建议确认后再手动执行或前往发布页查看变更。"
            elif item.upgrade_hint:
                notice = item.upgrade_hint
            else:
                notice = "该软件由外部版本管理器或专用环境托管，为避免破坏多版本共存环境，请复制以下命令到终端确认执行。"

        notice_frame = tk.Frame(
            body,
            bg=p["warning_bg"],
            highlightbackground=p["warning"],
            highlightthickness=1,
            padx=dp(10),
            pady=dp(8),
        )
        notice_frame.pack(fill=tk.X, pady=(0, dp(10)))
        tk.Label(
            notice_frame,
            text=notice,
            bg=p["warning_bg"],
            fg=p["warning"],
            font=theme.fonts["small"],
            justify="left",
            wraplength=dp(470),
            anchor="w",
        ).pack(fill=tk.X)

        if self.command_text:
            ttk.Label(body, text="建议执行的原生命令：", style="Muted.TLabel").pack(
                anchor="w", pady=(0, dp(4))
            )
            cmd_box = tk.Text(
                body,
                height=3,
                wrap="word",
                bg=p["code_bg"],
                fg=p.get("code_fg", p["fg"]),
                selectbackground=p["selection_bg"],
                selectforeground=p["selection_fg"],
                font=theme.fonts["mono"],
                relief="flat",
                borderwidth=0,
                padx=dp(10),
                pady=dp(8),
            )
            cmd_box.insert("1.0", self.command_text)
            cmd_box.configure(state="disabled")
            cmd_box.pack(fill=tk.X, pady=(0, dp(12)))
            self.cmd_box = cmd_box
        else:
            self.cmd_box = None

        footer = ttk.Frame(body)
        footer.pack(fill=tk.X)

        self.btn_copy = ttk.Button(
            footer,
            text="一键复制命令",
            style="Primary.TButton",
            command=self._on_copy,
            state="normal" if self.command_text else "disabled",
        )
        self.btn_copy.pack(side=tk.RIGHT)

        ttk.Button(footer, text="关闭", command=self.destroy).pack(
            side=tk.RIGHT, padx=(0, dp(8))
        )

        if item.release_url and actions.is_safe_http_url(item.release_url):
            ttk.Button(
                footer,
                text="打开发布页",
                command=lambda: actions.open_release_page(item.release_url),
            ).pack(side=tk.LEFT)

        self.bind("<Escape>", lambda _e: self.destroy())
        theme.scaler.center_window(self, 540, 290 if self.command_text else 220, parent=parent)
        apply_titlebar_theme(self, theme.is_dark)
        apply_app_icon(self, p)

    def _on_copy(self) -> None:
        if not self.command_text:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(self.command_text)
            self.update_idletasks()
            self.btn_copy.configure(text="✓ 已复制到剪贴板")
        except tk.TclError:
            pass


# ---------------------------------------------------------------- StandaloneWatchDialog


class StandaloneWatchDialog(tk.Toplevel):
    """Add a local portable `.exe` + GitHub repo into `github_watch.json`."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: ThemeContext,
        storage: AppStorage,
        base_dir: Path,
        *,
        on_saved: Callable[[StandaloneWatchEntry], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.storage = storage
        self.base_dir = Path(base_dir)
        self._on_saved = on_saved
        self.result_entry: StandaloneWatchEntry | None = None

        p = theme.palette
        dp = theme.scaler.dp

        self.title("添加便携软件监控")
        self.configure(bg=p["bg"])
        self.transient(parent)
        self.resizable(False, False)

        body = ttk.Frame(self, padding=(dp(18), dp(14)))
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            body,
            text="为绿色便携软件绑定本地 .exe 与 GitHub 仓库，自动检测新版。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, dp(10)))

        # Exe path picker
        ttk.Label(body, text="本地程序路径 (.exe)：").pack(anchor="w")
        exe_row = ttk.Frame(body)
        exe_row.pack(fill=tk.X, pady=(dp(4), dp(8)))
        self.exe_var = tk.StringVar()
        ttk.Entry(exe_row, textvariable=self.exe_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, dp(6))
        )
        ttk.Button(exe_row, text="浏览…", command=self._on_browse_exe).pack(side=tk.RIGHT)

        # Software name
        ttk.Label(body, text="显示名称：").pack(anchor="w")
        self.name_var = tk.StringVar()
        ttk.Entry(body, textvariable=self.name_var).pack(fill=tk.X, pady=(dp(4), dp(8)))

        # GitHub repo
        ttk.Label(body, text="GitHub 仓库（owner/repo 或完整 URL）：").pack(anchor="w")
        self.repo_var = tk.StringVar()
        ttk.Entry(body, textvariable=self.repo_var).pack(fill=tk.X, pady=(dp(4), dp(4)))
        self.repo_var.trace_add("write", lambda *_: self._update_repo_hint())

        self.repo_hint_var = tk.StringVar(value="")
        self.repo_hint_label = tk.Label(
            body,
            textvariable=self.repo_hint_var,
            bg=p["bg"],
            fg=p["fg_muted"],
            font=theme.fonts["small"],
            anchor="w",
        )
        self.repo_hint_label.pack(fill=tk.X, pady=(0, dp(8)))

        # Category
        cat_row = ttk.Frame(body)
        cat_row.pack(fill=tk.X, pady=(0, dp(12)))
        ttk.Label(cat_row, text="分类：").pack(side=tk.LEFT, padx=(0, dp(8)))
        self._cat_labels = {
            "桌面应用": Category.DESKTOP.value,
            "CLI 工具": Category.CLI_TOOL.value,
            "开发环境": Category.DEV_ENV.value,
        }
        self.cat_var = tk.StringVar(value="桌面应用")
        ttk.Combobox(
            cat_row,
            textvariable=self.cat_var,
            values=list(self._cat_labels.keys()),
            state="readonly",
            width=14,
        ).pack(side=tk.LEFT)

        footer = ttk.Frame(body)
        footer.pack(fill=tk.X)
        ttk.Button(
            footer,
            text="添加监控",
            style="Primary.TButton",
            command=self._on_save,
        ).pack(side=tk.RIGHT)
        ttk.Button(footer, text="取消", command=self.destroy).pack(
            side=tk.RIGHT, padx=(0, dp(8))
        )

        self.bind("<Return>", lambda _e: self._on_save())
        self.bind("<Escape>", lambda _e: self.destroy())
        theme.scaler.center_window(self, 520, 330, parent=parent)
        apply_titlebar_theme(self, theme.is_dark)
        apply_app_icon(self, p)

    def _on_browse_exe(self) -> None:
        chosen = filedialog.askopenfilename(
            parent=self,
            title="选择便携软件可执行文件",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        self.exe_var.set(chosen)
        if not self.name_var.get().strip():
            self.name_var.set(Path(chosen).stem)

    def _update_repo_hint(self) -> None:
        raw = self.repo_var.get().strip()
        p = self.theme.palette
        if not raw:
            self.repo_hint_var.set("")
            return
        parsed = parse_github_repo_input(raw)
        if parsed:
            self.repo_hint_var.set(f"✓ https://github.com/{parsed}")
            self.repo_hint_label.configure(fg=p["success"])
        else:
            self.repo_hint_var.set("✗ 请输入有效的 owner/repo 或 GitHub 地址")
            self.repo_hint_label.configure(fg=p["danger"])

    def _on_save(self) -> None:
        exe_path = self.exe_var.get().strip()
        name = self.name_var.get().strip() or (Path(exe_path).stem if exe_path else "")
        repo = parse_github_repo_input(self.repo_var.get())

        if not name:
            messagebox.showwarning("缺少名称", "请填写软件名称或选择本地 .exe 文件。", parent=self)
            return
        if not repo:
            messagebox.showwarning("仓库无效", "请输入有效的 GitHub 仓库地址。", parent=self)
            return

        slug = _SLUG_RE.sub("-", name.lower()).strip("-") or "app"
        entry = StandaloneWatchEntry(
            key=f"standalone:{slug}",
            name=name,
            repo=repo,
            exe=exe_path,
            category=self._cat_labels.get(self.cat_var.get(), Category.DESKTOP.value),
        )
        try:
            self.storage.save_standalone_watch(self.base_dir, entry)
        except Exception as exc:
            messagebox.showerror("保存失败", f"写入 github_watch.json 失败：\n{exc}", parent=self)
            return

        self.result_entry = entry
        if self._on_saved is not None:
            self._on_saved(entry)
        self.destroy()
