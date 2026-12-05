# -*- coding: utf-8 -*-
"""Comprehensive unit tests for WebBridge, Win11 host helpers, and launcher entry."""
from __future__ import annotations

import inspect
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from sofc import actions
from sofc.cache import AppStorage
from sofc.models import (
    ActionEvent,
    ActionKind,
    ActionResult,
    CancellationToken,
    CancelledError,
    Category,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    UPDATE_METHOD_META,
    UpdateMethod,
)
from sofc.providers import ScanEngine, ScanResult
from sofc.ui import web_app
from sofc.ui.web_app import (
    ScanGeneration,
    WebBridge,
    build_app_icon_ico,
    compute_initial_window_rect,
    copy_text_win32,
    ensure_app_icon_file,
    format_safe_window_geometry,
    parse_github_repo_input,
    resolve_effective_dark,
)


class FakeWindow:
    """Lightweight test double for `webview.Window`."""

    def __init__(self, *, fail_eval: bool = False, dialog_result: object = None) -> None:
        self.fail_eval = fail_eval
        self.dialog_result = dialog_result
        self.scripts: list[str] = []
        self.events: list[dict] = []
        self.dialog_calls: list[tuple] = []
        self._lock = threading.Lock()
        self._event_cond = threading.Condition(self._lock)

    def evaluate_js(self, script: str) -> None:
        if self.fail_eval:
            raise RuntimeError("window already destroyed")
        with self._event_cond:
            self.scripts.append(script)
            prefix = "window.__sofcEmit && window.__sofcEmit("
            if script.startswith(prefix) and script.endswith(")"):
                raw_json = script[len(prefix) : -1]
                self.events.append(json.loads(raw_json))
            self._event_cond.notify_all()

    def create_file_dialog(self, dialog_type: object = 10, **kwargs: object) -> object:
        self.dialog_calls.append((dialog_type, kwargs))
        if isinstance(self.dialog_result, Exception):
            raise self.dialog_result
        return self.dialog_result

    def wait_for_event(self, event_type: str, timeout: float = 3.0) -> dict | None:
        deadline = time.monotonic() + timeout
        with self._event_cond:
            while True:
                for ev in self.events:
                    if ev.get("type") == event_type:
                        return ev
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._event_cond.wait(remaining)

    def wait_for_event_predicate(
        self, predicate, timeout: float = 3.0
    ) -> dict | None:
        deadline = time.monotonic() + timeout
        with self._event_cond:
            while True:
                for ev in self.events:
                    if predicate(ev):
                        return ev
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._event_cond.wait(remaining)


def _make_sample_items() -> list[PackageItem]:
    winget_app = PackageItem(
        key="winget:7zip.7zip:24.08",
        provider="winget",
        id="7zip.7zip",
        name="7-Zip",
        installed="24.08",
        available="24.09",
        source="winget",
        category=Category.DESKTOP,
        status=PackageStatus.UPDATABLE,
        action_kind=ActionKind.WINGET_UPGRADE,
        owner="winget",
        release_url="https://github.com/ip7z/7zip/releases/tag/24.09",
        github_repo="ip7z/7zip",
    )
    store_app = PackageItem(
        key="winget:MSIX\\Microsoft.WindowsTerminal:1.21",
        provider="winget",
        id="MSIX\\Microsoft.WindowsTerminal",
        name="Windows Terminal",
        installed="1.21",
        available="1.22",
        source="msstore",
        category=Category.DESKTOP,
        status=PackageStatus.UPDATABLE,
        action_kind=ActionKind.OPEN_STORE,
        owner="msstore",
    )
    blocked_app = PackageItem(
        key="winget:Magpie.Conflict:0.10",
        provider="winget",
        id="Magpie.Conflict",
        name="Magpie",
        installed="0.10",
        available="0.11",
        source="winget",
        category=Category.DESKTOP,
        status=PackageStatus.MISMATCH_BLOCKED,
        action_kind=ActionKind.READ_ONLY,
        status_detail="Publisher 冲突已拦截",
    )
    gh_app = PackageItem(
        key="winget:ClashVergeRev.ClashVergeRev:2.5.9",
        provider="winget",
        id="ClashVergeRev.ClashVergeRev",
        name="Clash Verge",
        installed="2.5.9",
        available="2.5.10",
        source="winget",
        category=Category.DESKTOP,
        status=PackageStatus.UPDATABLE,
        action_kind=ActionKind.OPEN_RELEASE,
        owner="winget",
        github_repo="clash-verge-rev/clash-verge-rev",
        via_github=True,
        release_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.5.10",
    )
    return [winget_app, store_app, blocked_app, gh_app]


class TestWebBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name) / "app"
        self.data_dir = Path(self._tmp.name) / "data"
        self.downloads_dir = Path(self._tmp.name) / "downloads"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        self.storage = AppStorage(base_dir=self.base_dir, data_dir=self.data_dir)
        self.engine = ScanEngine(self.storage, base_dir=self.base_dir)
        self.window = FakeWindow()
        self.theme_events: list[bool] = []
        self.bridge = WebBridge(
            self.storage,
            self.engine,
            base_dir=self.base_dir,
            window=self.window,
            downloads_dir=self.downloads_dir,
            on_theme_applied=self.theme_events.append,
        )

    def tearDown(self) -> None:
        self.bridge.cancel_task()
        self.bridge._mark_closed()
        self.storage.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------ Reflection hygiene

    def test_public_api_only_exposes_rpc_methods(self) -> None:
        expected_methods = {
            "get_initial_state",
            "start_scan",
            "cancel_task",
            "fetch_notes",
            "resolve_github_asset",
            "set_global_update_method",
            "set_package_update_method",
            "execute_updates",
            "install_downloaded",
            "cleanup_downloaded",
            "open_downloads_dir",
            "open_url",
            "open_store_updates",
            "reveal_file",
            "copy_text",
            "ignore_version",
            "ignore_forever",
            "unignore",
            "bind_github_repo",
            "pick_executable_file",
            "add_standalone_watch",
            "update_settings",
        }
        public_attrs = {name for name in dir(self.bridge) if not name.startswith("_")}
        self.assertEqual(public_attrs, expected_methods)
        for name in public_attrs:
            attr = getattr(self.bridge, name)
            self.assertTrue(inspect.ismethod(attr), f"{name} must be a method, not an object")
            spec = inspect.getfullargspec(attr)
            self.assertEqual(spec.kwonlyargs, [], f"{name} should avoid kw-only args for JS RPC")

    # ------------------------------------------------------------ Initial state & methods

    def test_get_initial_state_loads_snapshot_and_resolves_methods(self) -> None:
        items = _make_sample_items()
        ts = self.storage.save_scan_snapshot(items, scanned_at=1700000000.0)
        self.storage.update_settings(theme="dark", show_noise=True)

        with mock.patch.object(web_app, "detect_system_dark_mode", return_value=False):
            state = self.bridge.get_initial_state()

        self.assertEqual(state["scanned_at"], ts)
        self.assertFalse(state["system_dark"])
        self.assertTrue(state["effective_dark"])
        self.assertEqual(state["settings"]["theme"], "dark")
        self.assertTrue(state["settings"]["show_noise"])
        self.assertEqual(state["method_meta"], UPDATE_METHOD_META)
        self.assertEqual(state["watch_error"], "")
        self.assertEqual(len(state["items"]), 4)

        by_id = {it["id"]: it for it in state["items"]}
        self.assertIn("silent", by_id["7zip.7zip"]["supported_methods"])
        self.assertIn("interactive", by_id["7zip.7zip"]["supported_methods"])
        self.assertIn("github_asset", by_id["7zip.7zip"]["supported_methods"])
        self.assertEqual(by_id["7zip.7zip"]["preferred_method"], UpdateMethod.SILENT.value)
        self.assertTrue(by_id["7zip.7zip"]["updatable"])
        self.assertTrue(by_id["7zip.7zip"]["selectable"])
        self.assertEqual(by_id["MSIX\\Microsoft.WindowsTerminal"]["supported_methods"], ["open_store"])
        self.assertEqual(by_id["Magpie.Conflict"]["supported_methods"], ["read_only"])
        self.assertEqual(
            by_id["ClashVergeRev.ClashVergeRev"]["preferred_method"],
            UpdateMethod.GITHUB_ASSET.value,
        )

    def test_set_global_and_package_update_method_and_reset(self) -> None:
        self.storage.save_scan_snapshot(_make_sample_items())
        self.bridge.get_initial_state()

        # Global switch to interactive
        res_global = self.bridge.set_global_update_method("interactive")
        self.assertTrue(res_global["ok"])
        self.assertEqual(res_global["settings"]["default_update_method"], "interactive")
        by_id = {it["id"]: it for it in res_global["items"]}
        self.assertEqual(by_id["7zip.7zip"]["preferred_method"], "interactive")
        # Safety boundary: MSIX store app stays open_store, blocked stays read_only
        self.assertEqual(by_id["MSIX\\Microsoft.WindowsTerminal"]["preferred_method"], "open_store")
        self.assertEqual(by_id["Magpie.Conflict"]["preferred_method"], "read_only")

        # Per-package override to github_asset
        res_pkg = self.bridge.set_package_update_method("winget:7zip.7zip:24.08", "github_asset")
        self.assertTrue(res_pkg["ok"])
        self.assertEqual(res_pkg["item"]["preferred_method"], "github_asset")
        self.assertTrue(res_pkg["item"]["method_overridden"])
        self.assertEqual(
            res_pkg["settings"]["package_update_methods"].get("7zip.7zip"),
            "github_asset",
        )

        # Reject unsupported method for MSIX store app
        res_bad = self.bridge.set_package_update_method(
            "winget:MSIX\\Microsoft.WindowsTerminal:1.21",
            "silent",
        )
        self.assertFalse(res_bad["ok"])
        self.assertIn("不支持", res_bad["error"])

        # Clear per-package override -> falls back to global ("interactive")
        res_reset = self.bridge.set_package_update_method("winget:7zip.7zip:24.08", "")
        self.assertTrue(res_reset["ok"])
        self.assertEqual(res_reset["item"]["preferred_method"], "interactive")
        self.assertFalse(res_reset["item"]["method_overridden"])
        self.assertNotIn("7zip.7zip", res_reset["settings"]["package_update_methods"])

    # ------------------------------------------------------------ Async scan & anti-race

    def test_start_scan_emits_progress_partial_done_and_guards_reentrancy(self) -> None:
        items = _make_sample_items()
        gate = threading.Event()

        def fake_scan(token=None, on_progress=None, on_partial_items=None):
            if on_progress:
                on_progress(ScanProgress(stage="winget", message="正在扫描 WinGet…", completed=1, total=2))
            if on_partial_items:
                on_partial_items(items[:2])
            gate.wait(timeout=2.0)
            self.engine.resolve_update_methods(items)
            return ScanResult(items=items, warnings=["提示A"], scanned_at=1700001234.0, watch_error="")

        with mock.patch.object(self.engine, "scan", side_effect=fake_scan):
            first = self.bridge.start_scan()
            self.assertTrue(first["started"])
            second = self.bridge.start_scan()
            self.assertFalse(second["started"])
            gate.set()

            done_ev = self.window.wait_for_event("scan_done", timeout=3.0)

        self.assertIsNotNone(done_ev)
        assert done_ev is not None
        self.assertFalse(done_ev["cancelled"])
        self.assertEqual(len(done_ev["items"]), 4)
        self.assertEqual(done_ev["warnings"], ["提示A"])
        self.assertEqual(done_ev["scanned_at"], 1700001234.0)

        ev_types = [ev["type"] for ev in self.window.events]
        self.assertIn("scan_progress", ev_types)
        self.assertIn("scan_partial", ev_types)
        self.assertIn("scan_done", ev_types)

    def test_cancel_scan_and_generation_isolation(self) -> None:
        started_evt = threading.Event()

        def slow_scan(token=None, on_progress=None, on_partial_items=None):
            started_evt.set()
            assert token is not None
            token.wait(timeout=3.0)
            token.raise_if_cancelled("测试取消")
            return ScanResult()

        with mock.patch.object(self.engine, "scan", side_effect=slow_scan):
            res = self.bridge.start_scan()
            self.assertTrue(res["started"])
            self.assertTrue(started_evt.wait(timeout=2.0))
            cancel_res = self.bridge.cancel_task()
            self.assertTrue(cancel_res["cancelled"])
            done_ev = self.window.wait_for_event("scan_done", timeout=3.0)

        self.assertIsNotNone(done_ev)
        assert done_ev is not None
        self.assertTrue(done_ev["cancelled"])

    def test_scan_generation_drops_stale_callbacks(self) -> None:
        gen_guard = ScanGeneration()
        g1 = gen_guard.next()
        self.assertTrue(gen_guard.is_current(g1))
        g2 = gen_guard.next()
        self.assertFalse(gen_guard.is_current(g1))
        self.assertTrue(gen_guard.is_current(g2))
        gen_guard.invalidate()
        self.assertFalse(gen_guard.is_current(g2))

    # ------------------------------------------------------------ Execute updates

    def test_execute_updates_passes_method_override_and_emits_events(self) -> None:
        self.storage.save_scan_snapshot(_make_sample_items())
        self.bridge.get_initial_state()

        captured_calls: list[dict] = []

        def fake_execute(selected, *, method_override="", storage=None, dest_dir=None, token=None, on_event=None):
            captured_calls.append(
                {
                    "keys": [it.key for it in selected],
                    "method_override": method_override,
                    "storage": storage,
                    "dest_dir": dest_dir,
                    "has_token": isinstance(token, CancellationToken),
                }
            )
            if on_event:
                on_event(
                    ActionEvent(
                        item_key=selected[0].key,
                        item_name=selected[0].name,
                        action="download",
                        stage="progress",
                        message="正在下载 50%",
                        progress_done=512,
                        progress_total=1024,
                        index=1,
                        count=1,
                    )
                )
                on_event(
                    ActionEvent(
                        item_key=selected[0].key,
                        item_name=selected[0].name,
                        action="download",
                        stage="success",
                        message="下载完成",
                        index=1,
                        count=1,
                        ok=True,
                        output_path=str(self.downloads_dir / "7z2409-x64.exe"),
                    )
                )
            return [
                ActionResult(
                    item_key=selected[0].key,
                    item_name=selected[0].name,
                    action_kind=selected[0].action_kind,
                    ok=True,
                    message="下载完成",
                    output_path=str(self.downloads_dir / "7z2409-x64.exe"),
                    sha256_verified=True,
                    method="download",
                    installer_kind="exe",
                )
            ]

        with mock.patch.object(actions, "execute_items", side_effect=fake_execute):
            res = self.bridge.execute_updates(["winget:7zip.7zip:24.08"], "download")
            self.assertTrue(res["started"])
            done_ev = self.window.wait_for_event("action_done", timeout=3.0)

        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(captured_calls[0]["method_override"], "download")
        self.assertIs(captured_calls[0]["storage"], self.storage)
        self.assertEqual(captured_calls[0]["dest_dir"], self.downloads_dir)
        self.assertTrue(captured_calls[0]["has_token"])

        self.assertIsNotNone(done_ev)
        assert done_ev is not None
        self.assertEqual(done_ev["mode"], "download")
        self.assertFalse(done_ev["cancelled"])
        self.assertEqual(len(done_ev["results"]), 1)
        self.assertEqual(done_ev["results"][0]["method"], "download")
        self.assertEqual(done_ev["results"][0]["installer_kind"], "exe")
        self.assertTrue(done_ev["results"][0]["sha256_verified"])

        action_events = [e for e in self.window.events if e["type"] == "action_event"]
        self.assertEqual(len(action_events), 2)
        self.assertEqual(action_events[0]["progress"], 512)
        self.assertEqual(action_events[0]["total"], 1024)
        self.assertEqual(action_events[1]["level"], "success")

    def test_execute_updates_rejects_empty_selection(self) -> None:
        res = self.bridge.execute_updates(["nonexistent:key"])
        self.assertFalse(res["started"])
        self.assertTrue(res["error"])

    # ------------------------------------------------------------ Install & cleanup

    def test_install_downloaded_sequential_and_cleanup(self) -> None:
        f1 = self.downloads_dir / "pkg1.exe"
        f2 = self.downloads_dir / "pkg2.msi"
        f1.write_bytes(b"A" * 2048)
        f2.write_bytes(b"B" * 4096)

        def fake_seq(paths, on_event=None, token=None):
            for idx, p in enumerate(paths, 1):
                if on_event:
                    on_event(
                        ActionEvent(
                            item_key=str(p),
                            item_name=p.name,
                            action="install",
                            stage="start",
                            message=f"正在安装 {p.name}",
                            index=idx,
                            count=len(paths),
                            output_path=str(p),
                        )
                    )
                    on_event(
                        ActionEvent(
                            item_key=str(p),
                            item_name=p.name,
                            action="install",
                            stage="success",
                            message="安装完成",
                            index=idx,
                            count=len(paths),
                            ok=True,
                            output_path=str(p),
                        )
                    )
            if on_event:
                on_event(
                    ActionEvent(
                        item_key="",
                        action="install",
                        stage="done",
                        message="顺序安装结束",
                        index=len(paths),
                        count=len(paths),
                        ok=True,
                    )
                )
            return []

        with mock.patch.object(actions, "install_files_sequential", side_effect=fake_seq):
            res = self.bridge.install_downloaded([str(f1), str(f2)], sequential=True)
            self.assertTrue(res["started"])
            done_ev = self.window.wait_for_event_predicate(
                lambda e: e.get("type") == "install_progress" and e.get("done") is True,
                timeout=3.0,
            )

        self.assertIsNotNone(done_ev)
        install_events = [e for e in self.window.events if e["type"] == "install_progress"]
        # Verify "start" stage is normalized to "installing" for frontend row status
        self.assertTrue(any(e["status"] == "installing" for e in install_events))
        self.assertTrue(any(e["status"] == "success" for e in install_events))

        # Cleanup existing files
        clean_res = self.bridge.cleanup_downloaded([str(f1), str(f2)])
        self.assertEqual(clean_res["removed"], 2)
        self.assertEqual(clean_res["failed"], 0)
        self.assertIn("2", clean_res["message"])
        self.assertFalse(f1.exists())
        self.assertFalse(f2.exists())

        # Cleanup again with 0 files remaining
        empty_res = self.bridge.cleanup_downloaded([str(f1)])
        self.assertEqual(empty_res["removed"], 0)
        self.assertEqual(empty_res["failed"], 0)
        self.assertIn("0", empty_res["message"])

    # ------------------------------------------------------------ Notes & GitHub asset

    def test_fetch_notes_and_resolve_github_asset(self) -> None:
        self.storage.save_scan_snapshot(_make_sample_items())
        self.bridge.get_initial_state()

        fake_notes = ReleaseNotes(
            text="## v2.5.10\n- Fixed bug #12",
            release_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.5.10",
            homepage="https://github.com/clash-verge-rev/clash-verge-rev",
            source="github_rest",
            version="v2.5.10",
        )
        with mock.patch.object(self.engine, "fetch_notes", return_value=fake_notes):
            notes_res = self.bridge.fetch_notes("winget:ClashVergeRev.ClashVergeRev:2.5.9")
        self.assertTrue(notes_res["ok"])
        self.assertIn("Fixed bug", notes_res["text"])
        self.assertEqual(notes_res["github_repo"], "clash-verge-rev/clash-verge-rev")

        fake_asset = GitHubAsset(
            name="Clash.Verge_2.5.10_x64-setup.exe",
            download_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.5.10/Clash.Verge_2.5.10_x64-setup.exe",
            size=19293798,
            sha256="a" * 64,
            tag="v2.5.10",
        )
        with mock.patch.object(self.engine, "resolve_github_asset", return_value=(fake_asset, "")):
            asset_res = self.bridge.resolve_github_asset("winget:ClashVergeRev.ClashVergeRev:2.5.9")
        self.assertTrue(asset_res["ok"])
        self.assertEqual(asset_res["asset_name"], "Clash.Verge_2.5.10_x64-setup.exe")
        self.assertEqual(asset_res["asset_size"], 19293798)
        self.assertTrue(asset_res["sha256_available"])
        self.assertEqual(
            self.bridge._get_item("winget:ClashVergeRev.ClashVergeRev:2.5.9").github_asset_name,
            "Clash.Verge_2.5.10_x64-setup.exe",
        )

        # Missing key error
        miss = self.bridge.fetch_notes("missing:key")
        self.assertFalse(miss["ok"])

    # ------------------------------------------------------------ Ignore rules

    def test_ignore_version_forever_and_unignore(self) -> None:
        self.storage.save_scan_snapshot(_make_sample_items())
        self.bridge.get_initial_state()
        key = "winget:7zip.7zip:24.08"

        r1 = self.bridge.ignore_version(key)
        self.assertTrue(r1["ok"])
        item_map = {it["key"]: it for it in r1["items"]}
        self.assertEqual(item_map[key]["status"], PackageStatus.IGNORED.value)

        r2 = self.bridge.unignore(key)
        self.assertTrue(r2["ok"])
        item_map = {it["key"]: it for it in r2["items"]}
        self.assertEqual(item_map[key]["status"], PackageStatus.UPDATABLE.value)

        r3 = self.bridge.ignore_forever(key)
        self.assertTrue(r3["ok"])
        item_map = {it["key"]: it for it in r3["items"]}
        self.assertEqual(item_map[key]["status"], PackageStatus.IGNORED.value)

        r4 = self.bridge.unignore(key)
        self.assertTrue(r4["ok"])
        item_map = {it["key"]: it for it in r4["items"]}
        self.assertEqual(item_map[key]["status"], PackageStatus.UPDATABLE.value)

    def test_ignore_forever_on_mismatch_blocked_preserves_safety_barriers(self) -> None:
        from sofc.cache import WatchConfig
        from sofc.providers.github import GitHubEnricher

        self.storage.save_scan_snapshot(_make_sample_items())
        self.bridge.get_initial_state()
        key = "winget:Magpie.Conflict:0.10"

        # Single-version skip is rejected for mismatch-blocked items (wrong upstream package).
        skip_res = self.bridge.ignore_version(key)
        self.assertFalse(skip_res["ok"])
        self.assertIn("永久忽略", skip_res["error"])

        # Permanent ignore moves it to IGNORED while keeping _orig_status and read_only barrier.
        ign_res = self.bridge.ignore_forever(key)
        self.assertTrue(ign_res["ok"])
        item_map = {it["key"]: it for it in ign_res["items"]}
        blocked_ui = item_map[key]
        self.assertEqual(blocked_ui["status"], PackageStatus.IGNORED.value)
        self.assertEqual(
            blocked_ui["metadata"].get("_orig_status"),
            PackageStatus.MISMATCH_BLOCKED.value,
        )
        self.assertEqual(blocked_ui["supported_methods"], [UpdateMethod.READ_ONLY.value])
        self.assertFalse(blocked_ui["selectable"])

        # Persists across reload and still blocks binding, method switch, notes leak, and execution.
        reloaded = self.bridge.get_initial_state()
        reloaded_map = {it["key"]: it for it in reloaded["items"]}
        self.assertEqual(reloaded_map[key]["status"], PackageStatus.IGNORED.value)
        self.assertEqual(reloaded_map[key]["supported_methods"], [UpdateMethod.READ_ONLY.value])

        bind_res = self.bridge.bind_github_repo(key, "newdee/magpie")
        self.assertFalse(bind_res["ok"])

        method_res = self.bridge.set_package_update_method(key, "silent")
        self.assertFalse(method_res["ok"])

        asset_res = self.bridge.resolve_github_asset(key)
        self.assertFalse(asset_res["ok"])

        with mock.patch.object(self.engine.winget_provider, "fetch_release_notes") as mock_wg_notes:
            notes_res = self.bridge.fetch_notes(key)
            mock_wg_notes.assert_not_called()
        self.assertTrue(notes_res["ok"])
        self.assertEqual(notes_res["release_url"], "")
        self.assertEqual(notes_res["homepage"], "")
        self.assertEqual(notes_res["github_repo"], "")
        self.assertIn("Publisher 冲突", notes_res["text"])

        ignored_item = self.bridge._get_item(key)
        self.assertIsNotNone(ignored_item)
        assert ignored_item is not None
        self.assertTrue(ignored_item.is_mismatch_blocked)

        exec_results = actions.execute_items([ignored_item], method_override="download")
        self.assertEqual(len(exec_results), 1)
        self.assertFalse(exec_results[0].ok)
        self.assertIn("Publisher 冲突", exec_results[0].message)

        upg_results = actions.upgrade_items([ignored_item])
        self.assertEqual(len(upg_results), 1)
        self.assertFalse(upg_results[0].ok)
        self.assertIn("Publisher 冲突", upg_results[0].message)

        dl_results = actions.download_items([ignored_item], dest_dir=self.downloads_dir)
        self.assertEqual(len(dl_results), 1)
        self.assertFalse(dl_results[0].ok)

        enricher = GitHubEnricher()
        watch = WatchConfig(repo_map={"winget:Magpie.Conflict": "newdee/magpie"})
        with mock.patch.object(enricher, "discover_repo") as mock_discover:
            enricher.enrich_items([ignored_item], watch, self.storage)
            mock_discover.assert_not_called()

        # Unignoring cleanly restores MISMATCH_BLOCKED and original conflict detail.
        unign_res = self.bridge.unignore(key)
        self.assertTrue(unign_res["ok"])
        restored = {it["key"]: it for it in unign_res["items"]}[key]
        self.assertEqual(restored["status"], PackageStatus.MISMATCH_BLOCKED.value)
        self.assertEqual(restored["status_detail"], "Publisher 冲突已拦截")

    # ------------------------------------------------------------ Bind repo & standalone watch

    def test_bind_github_repo_valid_invalid_and_clear(self) -> None:
        items = _make_sample_items()
        items[0].github_repo = ""
        self.storage.save_scan_snapshot(items)
        self.bridge.get_initial_state()
        key = "winget:7zip.7zip:24.08"

        bad = self.bridge.bind_github_repo(key, "https://github.com/microsoft/winget-pkgs")
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["error"])

        ok = self.bridge.bind_github_repo(key, "https://github.com/ip7z/7zip/releases")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["repo"], "ip7z/7zip")
        self.assertEqual(ok["item"]["github_repo"], "ip7z/7zip")
        self.assertIn("github_asset", ok["item"]["supported_methods"])
        self.assertEqual(self.storage.get_discovered_repo(key), "ip7z/7zip")

        watch = self.storage.load_watch_config(self.base_dir)
        self.assertEqual(watch.repo_map.get("winget:7zip.7zip"), "ip7z/7zip")

        cleared = self.bridge.bind_github_repo(key, "")
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["repo"], "")
        self.assertEqual(cleared["item"]["github_repo"], "")

    def test_pick_executable_file_and_add_standalone_watch(self) -> None:
        self.window.dialog_result = (r"C:\Tools\Magpie\Magpie.exe",)
        with mock.patch(
            "sofc.providers.winget.read_pe_version_info",
            return_value=("0.11.1", "Blinue"),
        ):
            picked = self.bridge.pick_executable_file()
        self.assertTrue(picked["ok"])
        self.assertEqual(picked["path"], r"C:\Tools\Magpie\Magpie.exe")
        self.assertEqual(picked["version"], "0.11.1")
        self.assertEqual(picked["company"], "Blinue")
        self.assertEqual(len(self.window.dialog_calls), 1)

        # Cancelled picker returns ok=False without raising
        self.window.dialog_result = None
        cancelled = self.bridge.pick_executable_file()
        self.assertFalse(cancelled["ok"])
        self.assertEqual(cancelled["path"], "")

        # Save standalone watch with flag-only version_cmd
        added = self.bridge.add_standalone_watch(
            "Magpie",
            r"C:\Tools\Magpie\Magpie.exe",
            "https://github.com/Blinue/Magpie",
            "--version",
        )
        self.assertTrue(added["ok"])
        self.assertEqual(added["repo"], "Blinue/Magpie")
        watch = self.storage.load_watch_config(self.base_dir)
        entries = {e.key: e for e in watch.standalone}
        self.assertIn("standalone:magpie", entries)
        self.assertEqual(
            entries["standalone:magpie"].version_cmd,
            [r"C:\Tools\Magpie\Magpie.exe", "--version"],
        )

        # Invalid repo rejected
        bad = self.bridge.add_standalone_watch("App", r"C:\a.exe", "not-a-repo")
        self.assertFalse(bad["ok"])

    # ------------------------------------------------------------ Settings & theme

    def test_update_settings_persists_and_refreshes_titlebar_theme(self) -> None:
        with mock.patch.object(web_app, "detect_system_dark_mode", return_value=False):
            res = self.bridge.update_settings(
                {
                    "theme": "dark",
                    "show_noise": True,
                    "auto_refresh_on_start": False,
                    "pane_ratio": 0.72,
                    "default_update_method": "download",
                }
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["effective_dark"])
        self.assertEqual(self.theme_events, [True])

        reloaded = self.storage.load_settings()
        self.assertEqual(reloaded.theme, "dark")
        self.assertTrue(reloaded.show_noise)
        self.assertFalse(reloaded.auto_refresh_on_start)
        self.assertAlmostEqual(reloaded.pane_ratio, 0.72, places=3)
        self.assertEqual(reloaded.default_update_method, "download")

        with mock.patch.object(web_app, "detect_system_dark_mode", return_value=False):
            res_light = self.bridge.update_settings({"theme": "auto"})
        self.assertFalse(res_light["effective_dark"])
        self.assertEqual(self.theme_events, [True, False])

    # ------------------------------------------------------------ Emit safety & helpers

    def test_emit_escapes_unicode_and_swallows_closed_window_errors(self) -> None:
        ok = self.bridge._emit({"type": "ping", "msg": "你好\u2028世界\n\"quoted\""})
        self.assertTrue(ok)
        self.assertEqual(self.window.events[-1]["msg"], "你好\u2028世界\n\"quoted\"")

        # Destroyed window does not raise
        self.window.fail_eval = True
        self.assertFalse(self.bridge._emit({"type": "ping"}))

        # Marked closed does not call evaluate_js
        self.window.fail_eval = False
        self.bridge._mark_closed()
        self.assertFalse(self.bridge._emit({"type": "ping"}))

    def test_win32_clipboard_helper_no_crash_and_mocked_utf16le(self) -> None:
        # Mocked Win32 path verifies exact UTF-16LE encoding and no tkinter usage
        allocated: list[int] = []
        written_buf = bytearray()

        fake_user32 = mock.MagicMock()
        fake_user32.OpenClipboard.return_value = 1
        fake_user32.EmptyClipboard.return_value = 1
        fake_user32.SetClipboardData.return_value = 0x12345678
        fake_user32.CloseClipboard.return_value = 1

        fake_kernel32 = mock.MagicMock()
        fake_kernel32.GlobalAlloc.side_effect = lambda flags, size: (allocated.append(size) or 0xCAFEBABE)
        fake_kernel32.GlobalLock.return_value = 0x1000
        fake_kernel32.GlobalUnlock.return_value = 1

        def fake_windll(name, **kwargs):
            return fake_user32 if name == "user32" else fake_kernel32

        def fake_memmove(dst, src, count):
            written_buf.extend(src[:count])

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(web_app.ctypes, "WinDLL", side_effect=fake_windll),
            mock.patch.object(web_app.ctypes, "memmove", side_effect=fake_memmove),
        ):
            ok, err = copy_text_win32("winget upgrade 7zip 中文")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual(bytes(written_buf), ("winget upgrade 7zip 中文\x00").encode("utf-16-le"))
        fake_user32.CloseClipboard.assert_called_once()
        fake_kernel32.GlobalFree.assert_not_called()

        # Simulate OpenClipboard failure -> graceful error tuple, never crashes
        fake_user32.OpenClipboard.return_value = 0
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(web_app.ctypes, "WinDLL", side_effect=fake_windll),
            mock.patch.object(web_app.time, "sleep"),
        ):
            res = self.bridge.copy_text("test")
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])

    def test_icon_ico_builder_and_geometry_helpers(self) -> None:
        ico = build_app_icon_ico(sizes=(16, 32))
        reserved, kind, count = struct.unpack("<HHH", ico[:6])
        self.assertEqual((reserved, kind, count), (0, 1, 2))
        self.assertIn(b"\x89PNG\r\n\x1a\n", ico)

        ico_path = ensure_app_icon_file(self.data_dir)
        self.assertIsNotNone(ico_path)
        assert ico_path is not None
        self.assertTrue(ico_path.is_file())

        # Geometry clamping at 150% DPI on 2560x1528 physical work area (~1707x1019 logical)
        w, h, x, y = compute_initial_window_rect(
            "1120x740",
            work_area_px=(0, 0, 2560, 1528),
            dpi_scale=1.5,
        )
        self.assertGreaterEqual(w, 960)
        self.assertLessEqual(w, 1707)
        self.assertGreaterEqual(h, 620)
        self.assertLessEqual(h, 1019)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)

        # Minimized Win32 sentinel (-32000, -32000) is rejected on save
        self.assertIsNone(format_safe_window_geometry(1200, 760, -32000, -32000))
        self.assertEqual(format_safe_window_geometry(1200, 760, 120, 80), "1200x760+120+80")

        # Repo parsing & theme resolution helpers
        self.assertEqual(parse_github_repo_input("owner/repo"), "owner/repo")
        self.assertEqual(parse_github_repo_input("https://github.com/owner/repo.git"), "owner/repo")
        self.assertEqual(parse_github_repo_input("microsoft/winget-pkgs"), "")
        self.assertTrue(resolve_effective_dark("dark", False))
        self.assertFalse(resolve_effective_dark("light", True))
        self.assertTrue(resolve_effective_dark("auto", True))

    def test_os_helpers_and_single_install_delegation(self) -> None:
        installer = self.downloads_dir / "single.exe"
        installer.write_bytes(b"MZ")

        with (
            mock.patch.object(actions, "reveal_in_explorer", return_value=True) as mock_reveal,
            mock.patch.object(actions, "open_release_page", return_value=True) as mock_open,
            mock.patch.object(actions, "open_ms_store_updates", return_value=True) as mock_store,
        ):
            self.assertTrue(self.bridge.open_downloads_dir()["ok"])
            self.assertTrue(self.bridge.open_url("https://github.com/astral-sh/uv")["ok"])
            self.assertTrue(self.bridge.open_store_updates()["ok"])
            self.assertTrue(self.bridge.reveal_file(str(installer))["ok"])
            self.assertFalse(self.bridge.reveal_file("")["ok"])

        self.assertEqual(mock_reveal.call_count, 2)
        mock_open.assert_called_once_with("https://github.com/astral-sh/uv")
        mock_store.assert_called_once()

        with mock.patch.object(actions, "install_file", return_value=(True, "已启动安装程序")) as mock_inst:
            res = self.bridge.install_downloaded([str(installer)], sequential=False)
            self.assertTrue(res["started"])
            done_ev = self.window.wait_for_event_predicate(
                lambda e: e.get("type") == "install_progress" and e.get("done") is True,
                timeout=3.0,
            )

        self.assertIsNotNone(done_ev)
        mock_inst.assert_called_once()
        self.assertFalse(mock_inst.call_args.kwargs.get("wait"))

    def test_launch_web_app_wires_window_events_theme_and_closing(self) -> None:
        class _EventSlot:
            def __init__(self) -> None:
                self.handlers: list = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

            def fire(self) -> None:
                for fn in list(self.handlers):
                    fn()

        class _MockEvents:
            def __init__(self) -> None:
                self.shown = _EventSlot()
                self.loaded = _EventSlot()
                self.closing = _EventSlot()

        class _MockWebviewWindow:
            def __init__(self) -> None:
                self.events = _MockEvents()
                self.native = SimpleNamespace(
                    Handle=SimpleNamespace(ToInt64=lambda: 0x123456)
                )
                self.width = 1280
                self.height = 800
                self.x = 140
                self.y = 90

            def evaluate_js(self, script: str) -> None:
                pass

        self.storage.update_settings(theme="dark")
        mock_win = _MockWebviewWindow()
        ready_called = threading.Event()
        captured_create: dict = {}
        captured_start: dict = {}

        def fake_create_window(*args, **kwargs):
            captured_create["args"] = args
            captured_create["kwargs"] = kwargs
            return mock_win

        def fake_start(**kwargs):
            captured_start.update(kwargs)
            mock_win.events.shown.fire()
            mock_win.events.loaded.fire()
            ready_called.wait(timeout=2.0)
            mock_win.events.closing.fire()

        fake_webview_mod = SimpleNamespace(
            create_window=fake_create_window,
            start=fake_start,
        )

        with (
            mock.patch.dict(sys.modules, {"webview": fake_webview_mod}),
            mock.patch.object(web_app, "enable_dpi_awareness"),
            mock.patch.object(web_app, "detect_system_dark_mode", return_value=False),
            mock.patch.object(web_app, "apply_hwnd_titlebar_theme", return_value=True) as mock_dwm,
            mock.patch.object(web_app, "apply_window_icon", return_value=True) as mock_icon,
        ):
            bridge = web_app.launch_web_app(
                storage=self.storage,
                engine=self.engine,
                base_dir=self.base_dir,
                debug=True,
                on_ready=lambda w, b: ready_called.set(),
            )

        self.assertIsInstance(bridge, WebBridge)
        self.assertTrue(ready_called.is_set())
        self.assertEqual(captured_create["kwargs"]["background_color"], web_app.DARK_BG_HEX)
        self.assertEqual(captured_create["kwargs"]["min_size"], (960, 620))
        self.assertTrue(captured_create["kwargs"]["url"].startswith("file:///"))
        self.assertEqual(captured_start["gui"], "edgechromium")
        self.assertTrue(captured_start["debug"])
        self.assertTrue(Path(captured_start["icon"]).is_file())
        mock_dwm.assert_called_once_with(0x123456, True, rounded_corners=True)
        mock_icon.assert_called_once()
        # Closing handler persisted validated logical geometry
        self.assertEqual(self.storage.load_settings().window_geometry, "1280x800+140+90")


class TestUpdateCheckerLauncher(unittest.TestCase):
    def test_tk_flag_launches_tk_ui(self) -> None:
        import update_checker

        with mock.patch.object(update_checker, "_launch_tk_ui") as mock_tk:
            update_checker.main(["--tk"])
        mock_tk.assert_called_once()

    def test_auto_reexec_into_local_venv_when_pywebview_missing(self) -> None:
        import update_checker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_venv_py = root / ".venv" / "Scripts" / "python.exe"
            fake_venv_py.parent.mkdir(parents=True, exist_ok=True)
            fake_venv_py.write_bytes(b"")

            with (
                mock.patch.dict("os.environ", {}, clear=False),
                mock.patch.object(update_checker, "_has_pywebview", return_value=False),
                mock.patch.object(update_checker.subprocess, "call", return_value=0) as mock_call,
            ):
                rc = update_checker._maybe_reexec_into_venv(["--debug"], project_root=root)

        self.assertEqual(rc, 0)
        mock_call.assert_called_once()
        cmd = mock_call.call_args.args[0]
        self.assertEqual(Path(cmd[0]), fake_venv_py)
        self.assertIn("--debug", cmd)

    def test_fallback_to_tk_when_no_venv_and_no_pywebview(self) -> None:
        import update_checker

        with (
            mock.patch.object(update_checker, "_maybe_reexec_into_venv", return_value=None),
            mock.patch.object(update_checker, "_has_pywebview", return_value=False),
            mock.patch.object(update_checker, "_launch_tk_ui") as mock_tk,
        ):
            update_checker.main([])
        mock_tk.assert_called_once()


if __name__ == "__main__":
    unittest.main()
