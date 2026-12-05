# -*- coding: utf-8 -*-
"""Unit & headless Tk tests for UI pure logic, dialogs, MainWindow, and entry point."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest import mock

from sofc.cache import AppStorage
from sofc.models import (
    ActionKind,
    ActionResult,
    Category,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    make_package_key,
)
from sofc.providers import ScanEngine, ScanResult
from sofc.ui.dialogs import (
    BindGitHubDialog,
    CommandPreviewDialog,
    DownloadInstallDialog,
    StandaloneWatchDialog,
    parse_github_repo_input,
)
from sofc.ui.main_window import (
    CAT_ALL,
    DEFAULT_COLUMN_WIDTHS_DP,
    FILTER_ALL,
    FILTER_IGNORED,
    FILTER_REVIEW,
    FILTER_UPDATABLE,
    MainWindow,
    ScanGeneration,
    build_status_summary,
    compute_available_categories,
    compute_check_header_state,
    compute_status_counts,
    filter_items,
    format_action_cell,
    format_check_cell,
    format_name_cell,
    format_source_cell,
    format_status_cell,
    format_version_cell,
    is_item_auto_selectable,
    row_tags_for_item,
    toggle_select_all_visible,
)
from sofc.ui.theme import apply_theme, enable_dpi_awareness


def _sample_items() -> list[PackageItem]:
    return [
        PackageItem(
            key=make_package_key("winget", "Git.Git", "2.46.0"),
            provider="winget",
            id="Git.Git",
            name="Git",
            installed="2.46.0",
            available="2.47.1",
            source="winget",
            category=Category.DEV_ENV,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            owner="winget",
            release_url="https://github.com/git-for-windows/git/releases/tag/v2.47.1",
            github_repo="git-for-windows/git",
        ),
        PackageItem(
            key=make_package_key("uv", "uv", "0.13.8"),
            provider="uv",
            id="uv",
            name="uv",
            installed="0.13.8",
            available="0.13.10",
            source="uv",
            category=Category.CLI_TOOL,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            owner="uv",
            upgrade_command=["uv", "self", "update"],
            is_security_update=True,
            github_repo="astral-sh/uv",
            release_url="https://github.com/astral-sh/uv/releases/tag/0.13.10",
        ),
        PackageItem(
            key=make_package_key("winget", "App.Major", "1.9.0"),
            provider="winget",
            id="App.Major",
            name="MajorApp",
            installed="1.9.0",
            available="2.0.0",
            source="winget",
            category=Category.DESKTOP,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            owner="winget",
            is_major_upgrade=True,
        ),
        PackageItem(
            key=make_package_key("nvm", "nodejs", "20.17.0"),
            provider="nvm",
            id="nodejs",
            name="Node.js",
            installed="20.17.0",
            available="20.18.1",
            source="nvm",
            category=Category.DEV_ENV,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            owner="nvm",
            upgrade_command=["nvm", "install", "20.18.1"],
            upgrade_hint="由 NVM 托管，请在终端确认执行",
        ),
        PackageItem(
            key=make_package_key("winget", "App.Pinned", "3.0.0"),
            provider="winget",
            id="App.Pinned",
            name="PinnedApp",
            installed="3.0.0",
            available="3.1.0",
            source="winget",
            category=Category.DESKTOP,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            owner="winget",
            is_pinned=True,
        ),
        PackageItem(
            key=make_package_key("winget", "Magpie.Conflict", "Unknown"),
            provider="winget",
            id="Magpie.Conflict",
            name="Magpie",
            installed="Unknown",
            available="0.11.0",
            source="winget",
            category=Category.DESKTOP,
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.READ_ONLY,
            status_detail="Publisher 冲突：本地 yetone ≠ winget newdee",
        ),
        PackageItem(
            key=make_package_key("winget", "Unknown.App", "Unknown"),
            provider="winget",
            id="Unknown.App",
            name="ReviewApp",
            installed="Unknown",
            available="1.5.0",
            source="winget",
            category=Category.DESKTOP,
            status=PackageStatus.NEEDS_REVIEW,
            action_kind=ActionKind.OPEN_RELEASE,
            release_url="https://example.com/releases",
        ),
        PackageItem(
            key=make_package_key("winget", "Clean.UpToDate", "2.9.2"),
            provider="winget",
            id="Clean.UpToDate",
            name="UpToDateApp",
            installed="2.9.2",
            available="",
            source="winget",
            category=Category.DESKTOP,
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
        ),
        PackageItem(
            key=make_package_key("winget", "MSIX\\Microsoft.VCLibs.140", "14.0.0"),
            provider="winget",
            id="MSIX\\Microsoft.VCLibs.140",
            name="VCLibs Framework",
            installed="14.0.0",
            available="",
            source="",
            category=Category.SYSTEM,
            status=PackageStatus.UNTRACKED,
            action_kind=ActionKind.READ_ONLY,
            is_noise=True,
        ),
    ]


class TestUiPureLogic(unittest.TestCase):
    def test_status_counts_and_noise_folding(self) -> None:
        items = _sample_items()
        c_folded = compute_status_counts(items, show_noise=False)
        self.assertEqual(c_folded[FILTER_UPDATABLE], 5)
        self.assertEqual(c_folded[FILTER_REVIEW], 2)  # MISMATCH_BLOCKED + NEEDS_REVIEW
        self.assertEqual(c_folded[FILTER_IGNORED], 0)
        self.assertEqual(c_folded[FILTER_ALL], 8)
        self.assertEqual(c_folded["hidden_noise"], 1)

        c_all = compute_status_counts(items, show_noise=True)
        self.assertEqual(c_all[FILTER_ALL], 9)
        self.assertEqual(c_all["hidden_noise"], 0)

    def test_progressive_category_disclosure(self) -> None:
        items = _sample_items()
        cats = compute_available_categories(items, show_noise=False)
        self.assertEqual(cats, ["desktop", "dev_env", "cli_tool"])

        desktop_only = [it for it in items if it.category == Category.DESKTOP]
        self.assertEqual(compute_available_categories(desktop_only), ["desktop"])

    def test_filter_items_status_category_and_query(self) -> None:
        items = _sample_items()
        upd = filter_items(items, status_filter=FILTER_UPDATABLE)
        self.assertEqual(len(upd), 5)

        dev_upd = filter_items(
            items, status_filter=FILTER_UPDATABLE, category_filter=Category.DEV_ENV.value
        )
        self.assertEqual({it.name for it in dev_upd}, {"Git", "Node.js"})

        review = filter_items(items, status_filter=FILTER_REVIEW)
        self.assertEqual({it.name for it in review}, {"Magpie", "ReviewApp"})

        searched = filter_items(items, status_filter=FILTER_ALL, query="astral-sh")
        self.assertEqual([it.name for it in searched], ["uv"])

    def test_version_formatting_never_has_dangling_arrow(self) -> None:
        items = {it.name: it for it in _sample_items()}
        self.assertEqual(format_version_cell(items["Git"]), "2.46.0 → 2.47.1")
        self.assertEqual(format_version_cell(items["UpToDateApp"]), "2.9.2")
        self.assertNotIn("→", format_version_cell(items["UpToDateApp"]))
        self.assertEqual(format_version_cell(items["Magpie"]), "Unknown → 0.11.0")

        empty_item = PackageItem(
            key="winget:empty",
            provider="winget",
            id="empty",
            name="EmptyVer",
            installed="",
            available="",
            status=PackageStatus.UNTRACKED,
        )
        self.assertEqual(format_version_cell(empty_item), "未知")
        self.assertNotIn("→", format_version_cell(empty_item))

        # Updatable with empty installed should show available cleanly without leading arrow
        only_avail = PackageItem(
            key="winget:avail",
            provider="winget",
            id="avail",
            name="AvailOnly",
            installed="",
            available="1.2.3",
            status=PackageStatus.UPDATABLE,
        )
        self.assertEqual(format_version_cell(only_avail), "1.2.3")
        self.assertNotIn("→", format_version_cell(only_avail))

    def test_tristate_select_all_excludes_major_blocked_pinned_and_unsafe_cmd(self) -> None:
        items = _sample_items()
        visible = filter_items(items, status_filter=FILTER_ALL)
        by_name = {it.name: it for it in visible}

        # Only Git (safe winget) and uv (safe owner command) are auto-selectable
        self.assertTrue(is_item_auto_selectable(by_name["Git"]))
        self.assertTrue(is_item_auto_selectable(by_name["uv"]))
        self.assertFalse(is_item_auto_selectable(by_name["MajorApp"]))
        self.assertFalse(is_item_auto_selectable(by_name["Node.js"]))  # nvm command denied
        self.assertFalse(is_item_auto_selectable(by_name["PinnedApp"]))
        self.assertFalse(is_item_auto_selectable(by_name["Magpie"]))
        self.assertFalse(is_item_auto_selectable(by_name["ReviewApp"]))
        self.assertFalse(is_item_auto_selectable(by_name["UpToDateApp"]))

        checked: set[str] = set()
        self.assertEqual(compute_check_header_state(visible, checked), "☐")

        # Click header -> selects ONLY Git and uv
        checked = toggle_select_all_visible(visible, checked)
        self.assertEqual(checked, {by_name["Git"].key, by_name["uv"].key})
        self.assertEqual(compute_check_header_state(visible, checked), "☑")

        # Uncheck one -> partial state ▣
        checked.discard(by_name["uv"].key)
        self.assertEqual(compute_check_header_state(visible, checked), "▣")

        # Select all on CLI subset only; preserves Git checked in DEV_ENV!
        cli_only = filter_items(
            items, status_filter=FILTER_ALL, category_filter=Category.CLI_TOOL.value
        )
        checked = toggle_select_all_visible(cli_only, checked)
        self.assertEqual(checked, {by_name["Git"].key, by_name["uv"].key})
        # Toggle again on CLI subset -> unchecks uv while keeping Git!
        checked = toggle_select_all_visible(cli_only, checked)
        self.assertEqual(checked, {by_name["Git"].key})

    def test_cell_formatters_and_status_summary(self) -> None:
        items = _sample_items()
        by_name = {it.name: it for it in items}

        self.assertIn("🛡 安全", format_name_cell(by_name["uv"]))
        self.assertIn("⚠ 主版本", format_name_cell(by_name["MajorApp"]))
        self.assertEqual(format_source_cell(by_name["Node.js"]), "NVM 托管")
        self.assertEqual(format_source_cell(by_name["uv"]), "uv 托管")
        self.assertEqual(format_status_cell(by_name["Magpie"]), "⚠ Publisher 冲突")
        self.assertEqual(format_action_cell(by_name["Git"]), "更新")
        self.assertEqual(format_action_cell(by_name["uv"]), "执行命令")
        self.assertEqual(format_action_cell(by_name["Node.js"]), "复制命令")
        self.assertEqual(format_action_cell(by_name["UpToDateApp"]), "—")

        # Non-selectable rows show `—`, never fake checkbox
        self.assertEqual(format_check_cell(by_name["Magpie"], set()), "—")
        self.assertEqual(format_check_cell(by_name["UpToDateApp"], set()), "—")
        self.assertEqual(format_check_cell(by_name["Git"], set()), "☐")
        self.assertEqual(format_check_cell(by_name["Git"], {by_name["Git"].key}), "☑")

        now = 1_700_000_000.0
        summary = build_status_summary(items, show_noise=False, scanned_at=now - 180, now=now)
        self.assertIn("共 8 项（已折叠 1 项系统扩展）", summary)
        self.assertIn("5 个可更新", summary)
        self.assertIn("2 个待确认", summary)
        self.assertIn("3 分钟前检测", summary)

    def test_scan_generation_isolates_stale_callbacks(self) -> None:
        sg = ScanGeneration()
        g1 = sg.next()
        self.assertTrue(sg.is_current(g1))
        g2 = sg.next()
        self.assertFalse(sg.is_current(g1))
        self.assertTrue(sg.is_current(g2))
        sg.invalidate()
        self.assertFalse(sg.is_current(g2))

    def test_parse_github_repo_input(self) -> None:
        self.assertEqual(parse_github_repo_input("astral-sh/uv"), "astral-sh/uv")
        self.assertEqual(
            parse_github_repo_input("https://github.com/astral-sh/uv/releases/tag/0.13.10"),
            "astral-sh/uv",
        )
        self.assertEqual(
            parse_github_repo_input("git@github.com:clash-verge-rev/clash-verge-rev.git"),
            "clash-verge-rev/clash-verge-rev",
        )
        self.assertEqual(parse_github_repo_input("microsoft/winget-pkgs"), "")
        self.assertEqual(parse_github_repo_input("not a repo"), "")


class TestDialogsHeadlessTk(unittest.TestCase):
    def setUp(self) -> None:
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()
        self.theme = apply_theme(self.root, mode="light")
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.tmp.cleanup()

    def test_download_install_dialog_footer_pinned_before_canvas_with_30_rows(self) -> None:
        items: dict[str, PackageItem] = {}
        results: list[ActionResult] = []
        for i in range(30):
            key = f"winget:App.{i}:1.0"
            is_zip = i % 5 == 0
            is_store = i == 28
            is_hash_fail = i == 29
            item = PackageItem(
                key=key,
                provider="winget",
                id=f"App.{i}",
                name=f"Software {i}",
                installed="1.0.0",
                available="1.1.0",
                status=PackageStatus.UPDATABLE,
                action_kind=ActionKind.OPEN_STORE if is_store else ActionKind.WINGET_UPGRADE,
            )
            items[key] = item
            if is_store:
                results.append(
                    ActionResult(
                        item_key=key,
                        item_name=item.name,
                        action_kind=ActionKind.OPEN_STORE,
                        ok=False,
                        message="该软件来自微软商店，无独立安装包直链，请通过微软商店更新",
                    )
                )
            elif is_hash_fail:
                results.append(
                    ActionResult(
                        item_key=key,
                        item_name=item.name,
                        action_kind=ActionKind.WINGET_UPGRADE,
                        ok=False,
                        message="SHA256 校验失败，已删除临时文件",
                        sha256_verified=False,
                    )
                )
            else:
                ext = ".zip" if is_zip else ".exe"
                fake_file = self.tmp_path / f"pkg_{i}{ext}"
                fake_file.write_bytes(b"dummy")
                results.append(
                    ActionResult(
                        item_key=key,
                        item_name=item.name,
                        action_kind=ActionKind.WINGET_UPGRADE,
                        ok=True,
                        message="下载完成",
                        output_path=str(fake_file),
                        sha256_verified=None if is_zip else True,
                    )
                )

        dlg = DownloadInstallDialog(
            self.root,
            self.theme,
            results,
            items,
            dest_dir=self.tmp_path,
        )
        dlg.withdraw()
        dlg.update_idletasks()

        # Iron rule: footer MUST be packed with side="bottom" BEFORE body_container!
        slaves = dlg.pack_slaves()
        self.assertLess(slaves.index(dlg.footer_frame), slaves.index(dlg.body_container))
        self.assertEqual(dlg.footer_frame.pack_info()["side"], "bottom")
        self.assertIsInstance(dlg.canvas, tk.Canvas)
        self.assertEqual(len(dlg._rows), 30)

        # Verify distinct action labels for .zip vs .exe vs Store and wrapped error labels
        self.assertEqual(dlg._rows[0].action_btn.cget("text"), "打开压缩包")  # i=0 (.zip)
        self.assertEqual(dlg._rows[1].action_btn.cget("text"), "安装")        # i=1 (.exe)
        self.assertEqual(dlg._rows[28].action_btn.cget("text"), "打开商店")   # store item
        self.assertIsNone(dlg._rows[29].action_btn)                          # sha256 fail
        self.assertGreater(int(dlg._rows[29].status_label.cget("wraplength")), 0)

        dlg._on_close_click()

    def test_download_install_dialog_cleanup_zero_and_launched_feedback(self) -> None:
        # Case 1: 0 files on disk -> explicit feedback
        dlg_empty = DownloadInstallDialog(
            self.root,
            self.theme,
            [
                ActionResult(
                    item_key="k1",
                    item_name="MissingApp",
                    action_kind=ActionKind.WINGET_UPGRADE,
                    ok=True,
                    output_path=str(self.tmp_path / "nonexistent.exe"),
                )
            ],
            dest_dir=self.tmp_path,
        )
        dlg_empty.withdraw()
        with mock.patch("sofc.ui.dialogs.messagebox.showinfo") as m_info:
            dlg_empty._on_cleanup_click()
            m_info.assert_called_once()
            self.assertIn("0", dlg_empty.footer_status_var.get())
        dlg_empty._on_close_click()

        # Case 2: launched file exists -> deleted with freed bytes feedback
        pkg = self.tmp_path / "setup.exe"
        pkg.write_bytes(b"x" * 2048)
        dlg = DownloadInstallDialog(
            self.root,
            self.theme,
            [
                ActionResult(
                    item_key="k2",
                    item_name="RealApp",
                    action_kind=ActionKind.WINGET_UPGRADE,
                    ok=True,
                    output_path=str(pkg),
                    sha256_verified=True,
                )
            ],
            dest_dir=self.tmp_path,
        )
        dlg.withdraw()
        dlg._rows[0].launched = True
        dlg._on_cleanup_click()
        self.assertFalse(pkg.exists())
        self.assertIn("已删除 1 个安装包", dlg.footer_status_var.get())
        dlg._on_close_click()

    def test_bind_github_command_preview_and_standalone_dialogs(self) -> None:
        storage = AppStorage(base_dir=self.tmp_path, data_dir=self.tmp_path / "data")
        try:
            item = _sample_items()[3]  # NVM Node.js

            # BindGitHubDialog parses pasted URL & persists
            saved_repos: list[str] = []
            bind_dlg = BindGitHubDialog(
                self.root,
                self.theme,
                item,
                storage,
                self.tmp_path,
                on_saved=saved_repos.append,
            )
            bind_dlg.withdraw()
            bind_dlg.repo_var.set("https://github.com/nodejs/node/releases/tag/v20.18.1")
            bind_dlg._on_save()
            self.assertEqual(saved_repos, ["nodejs/node"])
            self.assertEqual(storage.get_discovered_repo(item.key), "nodejs/node")
            watch = storage.load_watch_config(self.tmp_path)
            self.assertEqual(watch.repo_map.get("nvm:nodejs"), "nodejs/node")

            # CommandPreviewDialog displays & copies command
            cmd_dlg = CommandPreviewDialog(self.root, self.theme, item)
            cmd_dlg.withdraw()
            cmd_dlg._on_copy()
            self.assertEqual(self.root.clipboard_get(), "nvm install 20.18.1")
            self.assertIn("已复制", cmd_dlg.btn_copy.cget("text"))
            cmd_dlg.destroy()

            # StandaloneWatchDialog persists portable entry
            exe_file = self.tmp_path / "MyTool.exe"
            exe_file.write_bytes(b"MZ")
            st_dlg = StandaloneWatchDialog(self.root, self.theme, storage, self.tmp_path)
            st_dlg.withdraw()
            st_dlg.exe_var.set(str(exe_file))
            st_dlg.name_var.set("MyTool")
            st_dlg.repo_var.set("https://github.com/example/mytool")
            st_dlg._on_save()
            watch2 = storage.load_watch_config(self.tmp_path)
            self.assertEqual(len(watch2.standalone), 1)
            self.assertEqual(watch2.standalone[0].name, "MyTool")
            self.assertEqual(watch2.standalone[0].repo, "example/mytool")
        finally:
            storage.close()


class _FakeEngine:
    """Offline deterministic stand-in for ScanEngine in MainWindow smoke tests."""

    def __init__(self, storage: AppStorage, items: list[PackageItem]) -> None:
        self.storage = storage
        self._items = items
        self._real = ScanEngine(storage, winget_provider=None, dev_provider=None, github_enricher=None)

    def apply_ignore_rules(self, items: list[PackageItem]) -> list[PackageItem]:
        return self._real.apply_ignore_rules(items)

    def scan(self, token=None, on_progress=None, on_partial_items=None) -> ScanResult:
        return ScanResult(items=list(self._items), warnings=[], scanned_at=time.time())

    def fetch_notes(self, item: PackageItem, token=None) -> ReleaseNotes:
        return ReleaseNotes(
            text=f"## {item.name}\n\n- Mock release note #1",
            release_url=item.release_url,
            source="mock",
            version=item.available or item.installed,
        )


class TestMainWindowHeadlessTk(unittest.TestCase):
    def setUp(self) -> None:
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.storage = AppStorage(base_dir=self.tmp_path, data_dir=self.tmp_path / "data")

    def tearDown(self) -> None:
        try:
            self.storage.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.tmp.cleanup()

    def test_snapshot_view_switch_preserves_checked_and_stale_gen_ignored(self) -> None:
        items = _sample_items()
        self.storage.save_scan_snapshot(items, scanned_at=time.time() - 120)
        fake_engine = _FakeEngine(self.storage, items)

        win = MainWindow(
            self.root,
            storage=self.storage,
            engine=fake_engine,  # type: ignore[arg-type]
            base_dir=self.tmp_path,
            auto_start=False,
        )
        self.root.update_idletasks()

        # Startup defaulted to 待更新 with 5 rows
        self.assertEqual(win.status_filter, FILTER_UPDATABLE)
        self.assertEqual(len(win.visible_items), 5)
        self.assertTrue(win._row2_visible)  # multiple categories present

        # Header tri-state select-all selects only safe items (Git + uv)
        win._on_header_check_click()
        git_key = make_package_key("winget", "Git.Git", "2.46.0")
        uv_key = make_package_key("uv", "uv", "0.13.8")
        self.assertEqual(win.checked, {git_key, uv_key})
        self.assertEqual(win.btn_primary_cta.cget("text"), "一键更新 (2)")

        # Switching views MUST preserve checked set!
        win.set_status_filter(FILTER_ALL)
        self.assertEqual(win.checked, {git_key, uv_key})
        win.set_status_filter(FILTER_REVIEW)
        self.assertEqual(len(win.visible_items), 2)
        self.assertEqual(win.checked, {git_key, uv_key})
        win.set_status_filter(FILTER_UPDATABLE)
        self.assertEqual(win.checked, {git_key, uv_key})

        # Stale scan events from an invalidated generation MUST NOT clobber active download!
        old_gen = win._scan_gen.next()
        win._scan_gen.invalidate()
        win._enter_busy("download", indeterminate=False, status_text="正在下载…")
        win._handle_event(
            "scan_done",
            (old_gen, ScanResult(items=[], warnings=[], scanned_at=time.time())),
        )
        self.assertEqual(win._op_kind, "download")
        self.assertEqual(len(win.all_items), len(items))
        win._exit_busy()

        # Ignore & unignore recalculates status & pill counts cleanly
        git_item = win.items_by_key[git_key]
        win._ignore_item_version(git_item)
        self.assertEqual(win.items_by_key[git_key].status, PackageStatus.IGNORED)
        self.assertNotIn(git_key, win.checked)
        self.assertIn("4 个可更新", win._summary_text)

        win._unignore_item(git_item)
        self.assertEqual(win.items_by_key[git_key].status, PackageStatus.UPDATABLE)
        self.assertIn("5 个可更新", win._summary_text)

        # Verify default column widths accommodate 4-segment versions and semantic tag order
        self.assertGreaterEqual(DEFAULT_COLUMN_WIDTHS_DP["version"], 260)
        self.assertGreaterEqual(DEFAULT_COLUMN_WIDTHS_DP["status"], 148)
        self.assertEqual(row_tags_for_item(items[0], 1), ("updatable", "odd"))
        self.assertEqual(row_tags_for_item(items[5], 0), ("blocked", "even"))

        # MISMATCH_BLOCKED detail deduplication when hint repeats status_detail
        magpie_item = win.items_by_key[make_package_key("winget", "Magpie.Conflict", "Unknown")]
        win._render_notes(
            magpie_item,
            ReleaseNotes(
                text=f"状态说明：{magpie_item.status_detail}\n\n更新指引：请前往官方渠道手动核对",
                source="hint",
                version="0.11.0",
            ),
        )
        rendered_magpie = win.markdown_view.get_plain_text()
        self.assertEqual(rendered_magpie.count(magpie_item.status_detail), 1)
        self.assertIn("请前往官方渠道手动核对", rendered_magpie)

        # Theme switch works dynamically
        win.switch_theme("dark")
        self.assertTrue(win.theme.is_dark)
        win.switch_theme("light")
        self.assertFalse(win.theme.is_dark)

        # Clean close persists settings
        win._on_close(force=True)
        reloaded = AppStorage(base_dir=self.tmp_path, data_dir=self.tmp_path / "data")
        try:
            saved_settings = reloaded.load_settings()
            self.assertEqual(saved_settings.theme, "light")
        finally:
            reloaded.close()

    def test_update_checker_entry_module_exports(self) -> None:
        import update_checker

        self.assertEqual(update_checker.APP_TITLE, "本机软件更新检测器")
        self.assertTrue(callable(update_checker.main))


if __name__ == "__main__":
    unittest.main()
