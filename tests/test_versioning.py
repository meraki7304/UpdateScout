# -*- coding: utf-8 -*-
"""Unit tests for sofc.versioning, sofc.models, and sofc.cache."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from sofc.cache import (
    AppSettings,
    AppStorage,
    DEFAULT_GITHUB_PRESET,
    StandaloneWatchEntry,
    is_portable_mode,
    load_watch_config,
    resolve_data_dir,
    save_standalone_watch,
    save_watch_mapping,
)
from sofc.models import (
    ActionEvent,
    ActionKind,
    ActionResult,
    CancellationToken,
    CancelledError,
    Category,
    GLOBAL_UPDATE_METHOD_OPTIONS,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    UPDATE_METHOD_META,
    UpdateMethod,
    make_package_key,
)
from sofc.versioning import (
    clean_version,
    compare_versions,
    extract_major,
    extract_minor,
    is_calver,
    is_major_upgrade,
    is_unknown_version,
    parse_version,
)


class TestVersioning(unittest.TestCase):
    def test_unknown_versions(self) -> None:
        unknown_samples = [
            "",
            "   ",
            "Unknown",
            "unknown",
            "UNKNOWN",
            "未知",
            "N/A",
            "n/a",
            "none",
            "null",
            "-",
            "—",
            "?",
            "< 1.8.12",
            "<1.8.12",
            "<= 1.8.12",
            "> 2.0.0",
            ">= 2.0.0",
            "~1.2.3",
            "^1.2.3",
            "latest",
            "stable",
            "abc",
            "release-foo",
            "rc1",
            "有 1 个程序包具有无法确定的版本号",
            "1.2.3-",
            "1.2.3+",
        ]
        for sample in unknown_samples:
            with self.subTest(sample=sample):
                self.assertTrue(is_unknown_version(sample))
                self.assertIsNone(parse_version(sample))
                self.assertIsNone(compare_versions(sample, "1.0.0"))
                self.assertIsNone(compare_versions("1.0.0", sample))

        # Non-string defensive handling
        self.assertTrue(is_unknown_version(None))  # type: ignore[arg-type]
        self.assertIsNone(parse_version(None))  # type: ignore[arg-type]

    def test_clean_version_prefixes_and_inexact_markers(self) -> None:
        self.assertEqual(clean_version("v1.2.3"), "1.2.3")
        self.assertEqual(clean_version("V2.0.0-rc.1"), "2.0.0-rc.1")
        self.assertEqual(clean_version("ver1.2.3"), "1.2.3")
        self.assertEqual(clean_version("ver-1.2.3"), "1.2.3")
        self.assertEqual(clean_version("version 1.2.3"), "1.2.3")
        self.assertEqual(clean_version("release-1.0"), "1.0")
        self.assertEqual(clean_version("release_2.3.4"), "2.3.4")
        self.assertEqual(clean_version("release-v1.5.0"), "1.5.0")
        self.assertEqual(clean_version("r24"), "24")
        self.assertEqual(clean_version("r1.2.3"), "1.2.3")
        self.assertEqual(clean_version("bun-v1.2.10"), "1.2.10")
        self.assertEqual(clean_version("cli/v2.65.0"), "2.65.0")
        self.assertEqual(clean_version("jq-1.7.1"), "1.7.1")
        self.assertEqual(clean_version("go1.24.1"), "1.24.1")
        self.assertEqual(clean_version("3.13.16 (64-bit)"), "3.13.16")
        self.assertEqual(clean_version("v1.2.3+build.45"), "1.2.3+build.45")

        # Inexact inequality markers return empty uncomparable marker
        self.assertEqual(clean_version("< 1.8.12"), "")
        self.assertEqual(clean_version("<1.8.12"), "")
        self.assertEqual(clean_version("> 2.0.0"), "")
        self.assertEqual(clean_version("Unknown"), "")
        self.assertEqual(clean_version("未知"), "")

    def test_prerelease_ordering_and_build_metadata(self) -> None:
        chain = [
            "1.2.3-dev.1",
            "1.2.3-alpha",
            "1.2.3-alpha.1",
            "1.2.3-alpha.2",
            "1.2.3-alpha.10",
            "1.2.3-beta",
            "1.2.3-beta.1",
            "1.2.3-preview.1",
            "1.2.3-rc.1",
            "1.2.3-rc.2",
            "1.2.3-1",
            "1.2.3-2",
            "1.2.3-10",
            "1.2.3",
            "1.2.3.post1",
            "1.2.4",
        ]
        for i in range(len(chain) - 1):
            a, b = chain[i], chain[i + 1]
            with self.subTest(a=a, b=b):
                self.assertEqual(compare_versions(a, b), -1)
                self.assertEqual(compare_versions(b, a), 1)
                self.assertEqual(compare_versions(a, a), 0)

        # Build metadata ignored per SemVer
        self.assertEqual(compare_versions("1.2.3+build.45", "1.2.3"), 0)
        self.assertEqual(compare_versions("1.2.3+20260101", "1.2.3+sha.abcdef"), 0)
        self.assertEqual(compare_versions("v2.0.0-rc.1+build.7", "2.0.0-rc.1"), 0)
        self.assertEqual(compare_versions("v2.0.0-rc.1", "2.0.0"), -1)
        pa = parse_version("1.2.3+build.45")
        pb = parse_version("1.2.3")
        self.assertIsNotNone(pa)
        self.assertIsNotNone(pb)
        assert pa is not None and pb is not None
        self.assertEqual(pa.build, "build.45")
        self.assertEqual(pa, pb)
        self.assertEqual(hash(pa), hash(pb))

    def test_windows_multi_segment_and_special_formats(self) -> None:
        self.assertEqual(compare_versions("release-1.0", "1.0.0"), 0)
        self.assertEqual(compare_versions("release-1.0", "1.0.1"), -1)
        self.assertEqual(compare_versions("1.2", "1.2.0.0"), 0)
        self.assertEqual(compare_versions("24.09", "24.9"), 0)
        self.assertEqual(compare_versions("24.09", "24.10"), -1)
        self.assertEqual(compare_versions("158.0.8127.89", "158.0.8127.100"), -1)
        self.assertEqual(compare_versions("2026.3.0.1", "2026.3.0.0"), 1)
        self.assertEqual(compare_versions("1.8.0_412", "1.8.0_422"), -1)
        self.assertEqual(compare_versions("1.2.3a1", "1.2.3b1"), -1)
        self.assertEqual(compare_versions("1.2.3rc1", "1.2.3"), -1)
        self.assertEqual(compare_versions("1.2.3rc1", "1.2.3-rc.1"), 0)

        # Git for Windows format
        self.assertEqual(compare_versions("2.47.1", "2.47.1.windows.1"), -1)
        self.assertEqual(compare_versions("2.47.1.windows.1", "2.47.1.windows.2"), -1)
        self.assertEqual(compare_versions("2.47.1.windows.1", "2.47.1.2"), -1)
        self.assertEqual(compare_versions("2.47.1.windows.2", "2.48.0.windows.1"), -1)

        # Zero version is still a valid parsed version (not None)
        self.assertFalse(is_unknown_version("0.0.0"))
        self.assertEqual(compare_versions("0.0.0", "0.0.1"), -1)

    def test_calver_and_is_major_upgrade(self) -> None:
        self.assertTrue(is_calver("2026.3.0.1"))
        self.assertTrue(is_calver("2025.12"))
        self.assertTrue(is_calver("20260301"))
        self.assertFalse(is_calver("20.17.0"))
        self.assertFalse(is_calver("2.1.0"))
        self.assertFalse(is_calver("Unknown"))

        # Clear major upgrades
        self.assertTrue(is_major_upgrade("20.17", "22.11"))
        self.assertTrue(is_major_upgrade("2.1", "3.0"))
        self.assertTrue(is_major_upgrade("v1.9.5", "v2.0.0"))
        self.assertTrue(is_major_upgrade("1.9.5", "2.0.0-rc.1"))

        # Not major upgrades
        self.assertFalse(is_major_upgrade("2.1", "2.9.9"))
        self.assertFalse(is_major_upgrade("3.0", "2.0"))
        self.assertFalse(is_major_upgrade("2.0", "2.0.0"))
        self.assertFalse(is_major_upgrade("0.9.0", "1.0.0"))
        self.assertFalse(is_major_upgrade("2025.12", "2026.1"))
        self.assertFalse(is_major_upgrade("2025.3.2", "2026.1.0"))
        self.assertFalse(is_major_upgrade("2026.1.0", "2026.3.0.1"))
        self.assertFalse(is_major_upgrade("20250101", "20260101"))
        self.assertFalse(is_major_upgrade("Unknown", "2.0.0"))
        self.assertFalse(is_major_upgrade("< 1.8.12", "2.0.0"))

    def test_extract_major_and_minor(self) -> None:
        self.assertEqual(extract_major("v20.17.1"), 20)
        self.assertEqual(extract_minor("v20.17.1"), (20, 17))
        self.assertEqual(extract_major("r24"), 24)
        self.assertEqual(extract_minor("r24"), (24, 0))
        self.assertEqual(extract_major("2026.3.0.1"), 2026)
        self.assertEqual(extract_minor("2026.3.0.1"), (2026, 3))
        self.assertIsNone(extract_major("Unknown"))
        self.assertIsNone(extract_minor("< 1.8.12"))


class TestModels(unittest.TestCase):
    def test_composite_key_and_side_by_side(self) -> None:
        k1 = make_package_key("winget", "Nvidia.CUDA", "12.6")
        k2 = make_package_key("winget", "Nvidia.CUDA", "13.5")
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, "winget:Nvidia.CUDA:12.6")
        k3 = make_package_key("winget", "Nvidia.CUDA", "12.6", disambiguator="user")
        self.assertEqual(k3, "winget:Nvidia.CUDA:12.6:user")

    def test_package_item_properties_and_roundtrip(self) -> None:
        item = PackageItem(
            key="winget:Git.Git:2.47.1",
            provider="winget",
            id="Git.Git",
            name="Git",
            installed="2.47.1",
            available="2.48.1",
            source="winget",
            category=Category.DEV_ENV,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            owner="winget",
            upgrade_command=["winget", "upgrade", "--id", "Git.Git", "--exact"],
            upgrade_hint="winget upgrade --id Git.Git --exact",
            is_major_upgrade=False,
            is_security_update=True,
            publisher="The Git Development Community",
            install_location=r"C:\Program Files\Git",
            release_url="https://github.com/git-for-windows/git/releases/tag/v2.48.1.windows.1",
            release_notes="Bug fixes",
            github_repo="git-for-windows/git",
            via_github=False,
            status_detail="有新版本可用",
            metadata={"scope": "machine"},
        )
        self.assertTrue(item.updatable)
        self.assertTrue(item.auto_selectable)
        self.assertTrue(item.selectable)

        serialized = item.to_dict()
        # JSON round-trip
        json_text = json.dumps(serialized, ensure_ascii=False)
        restored = PackageItem.from_dict(json.loads(json_text))
        self.assertEqual(restored, item)

        # Mutating serialized copy must not mutate original
        serialized["upgrade_command"].append("--force")
        serialized["metadata"]["scope"] = "user"
        self.assertNotIn("--force", item.upgrade_command)
        self.assertEqual(item.metadata["scope"], "machine")

    def test_auto_selectable_safety_rules(self) -> None:
        major_item = PackageItem(
            key="nvm:node:20.17.0",
            provider="nvm",
            id="node",
            name="Node.js",
            installed="20.17.0",
            available="22.11.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            is_major_upgrade=True,
        )
        self.assertTrue(major_item.updatable)
        self.assertFalse(major_item.auto_selectable)
        self.assertTrue(major_item.selectable)

        github_item = PackageItem(
            key="winget:Kuingsmile.PicList:2.8.0",
            provider="winget",
            id="Kuingsmile.PicList",
            name="PicList",
            installed="2.8.0",
            available="2.9.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_RELEASE,
            via_github=True,
        )
        self.assertTrue(github_item.updatable)
        self.assertFalse(github_item.auto_selectable)
        self.assertTrue(github_item.selectable)

        blocked_item = PackageItem(
            key="winget:newdee.Magpie:unknown",
            provider="winget",
            id="newdee.Magpie",
            name="Magpie",
            installed="Unknown",
            available="0.11.0",
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.READ_ONLY,
            status_detail="Publisher 冲突：本地 yetone ≠ winget newdee",
        )
        self.assertFalse(blocked_item.updatable)
        self.assertFalse(blocked_item.auto_selectable)
        self.assertFalse(blocked_item.selectable)

        pinned_item = PackageItem(
            key="winget:Foo.Bar:1.0.0",
            provider="winget",
            id="Foo.Bar",
            name="Foo",
            installed="1.0.0",
            available="1.1.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            is_pinned=True,
        )
        self.assertFalse(pinned_item.auto_selectable)
        self.assertFalse(pinned_item.selectable)

        # Fallback for unknown enum strings in older/newer cache snapshots
        tolerant = PackageItem.from_dict(
            {
                "provider": "winget",
                "id": "Test.App",
                "name": "Test",
                "installed": "1.0",
                "category": "future_category",
                "status": "future_status",
                "action_kind": "future_action",
            }
        )
        self.assertEqual(tolerant.key, "winget:Test.App:1.0")
        self.assertEqual(tolerant.category, Category.DESKTOP)
        self.assertEqual(tolerant.status, PackageStatus.UNTRACKED)
        self.assertEqual(tolerant.action_kind, ActionKind.READ_ONLY)

    def test_cancellation_token_and_process_termination(self) -> None:
        class FakeProc:
            def __init__(self, alive: bool = True) -> None:
                self.alive = alive
                self.terminated = False
                self.killed = False

            def poll(self) -> int | None:
                return None if self.alive else 0

            def terminate(self) -> None:
                self.terminated = True
                self.alive = False

            def kill(self) -> None:
                self.killed = True
                self.alive = False

        token = CancellationToken()
        self.assertFalse(token.is_cancelled)
        token.raise_if_cancelled()

        running = FakeProc(alive=True)
        finished = FakeProc(alive=False)
        token.register_process(running)
        token.register_process(finished)

        with token.track_process(FakeProc(alive=True)) as scoped:
            self.assertFalse(scoped.terminated)
        self.assertFalse(scoped.terminated)  # unregistered on context exit

        token.cancel()
        self.assertTrue(token.is_cancelled)
        self.assertTrue(running.terminated)
        self.assertFalse(finished.terminated)
        self.assertTrue(token.wait(timeout=0.01))

        with self.assertRaises(CancelledError):
            token.raise_if_cancelled()

        # Registering after cancel immediately terminates
        late_proc = FakeProc(alive=True)
        token.register_process(late_proc)
        self.assertTrue(late_proc.terminated)

    def test_lightweight_events(self) -> None:
        prog = ScanProgress(stage="winget", message="scanning", completed=2, total=4)
        self.assertAlmostEqual(prog.fraction or 0.0, 0.5)
        indeterminate = ScanProgress(stage="winget", message="scanning")
        self.assertIsNone(indeterminate.fraction)

        ev = ActionEvent(item_key="k1", item_name="App", action="download", stage="progress")
        self.assertEqual(ev.item_key, "k1")
        res = ActionResult(
            item_key="k1",
            item_name="App",
            action_kind=ActionKind.WINGET_UPGRADE,
            ok=True,
            sha256_verified=True,
        )
        self.assertTrue(res.sha256_verified)
        rn = ReleaseNotes(text="notes", release_url="https://example.com")
        self.assertEqual(rn.text, "notes")

    def test_update_method_meta_github_asset_ui_dict_and_action_result_to_dict(self) -> None:
        # All 9 UpdateMethod enum values and metadata present
        expected_methods = {
            "silent",
            "interactive",
            "download",
            "github_asset",
            "owner_command",
            "open_release",
            "open_store",
            "self_managed",
            "read_only",
        }
        self.assertEqual({m.value for m in UpdateMethod}, expected_methods)
        self.assertEqual(
            GLOBAL_UPDATE_METHOD_OPTIONS,
            ("auto", "silent", "interactive", "download", "github_asset", "open_release"),
        )
        for m in UpdateMethod:
            meta = UPDATE_METHOD_META[m.value]
            self.assertTrue(bool(meta["label"]))
            self.assertTrue(bool(meta["description"]))
            self.assertTrue(bool(meta["tone"]))
        self.assertIn("auto", UPDATE_METHOD_META)

        # PackageItem new fields round-trip + to_ui_dict()
        item = PackageItem(
            key="winget:ClashVergeRev.ClashVergeRev:2.1.1",
            provider="winget",
            id="ClashVergeRev.ClashVergeRev",
            name="Clash Verge",
            installed="2.1.1",
            available="v2.2.3",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_RELEASE,
            github_repo="clash-verge-rev/clash-verge-rev",
            via_github=True,
            supported_methods=["github_asset", "download", "open_release"],
            preferred_method="github_asset",
            method_overridden=True,
            github_asset_name="Clash.Verge_2.2.3_x64-setup.exe",
        )
        restored = PackageItem.from_dict(item.to_dict())
        self.assertEqual(restored, item)
        self.assertEqual(restored.supported_methods, ["github_asset", "download", "open_release"])
        self.assertEqual(restored.preferred_method, "github_asset")
        self.assertTrue(restored.method_overridden)
        self.assertEqual(restored.github_asset_name, "Clash.Verge_2.2.3_x64-setup.exe")

        ui_dict = item.to_ui_dict()
        self.assertTrue(ui_dict["updatable"])
        self.assertTrue(ui_dict["selectable"])
        self.assertFalse(ui_dict["auto_selectable"])
        self.assertEqual(ui_dict["preferred_method"], "github_asset")

        # Backward compatibility: legacy snapshot dict without new fields loads cleanly
        legacy = PackageItem.from_dict(
            {
                "key": "winget:7zip.7zip:24.08",
                "provider": "winget",
                "id": "7zip.7zip",
                "name": "7-Zip",
                "installed": "24.08",
            }
        )
        self.assertEqual(legacy.supported_methods, [])
        self.assertEqual(legacy.preferred_method, "")
        self.assertFalse(legacy.method_overridden)
        self.assertEqual(legacy.github_asset_name, "")

        # GitHubAsset serialization round-trip
        asset = GitHubAsset(
            name="Clash.Verge_2.2.3_x64-setup.exe",
            download_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.2.3/Clash.Verge_2.2.3_x64-setup.exe",
            size=19_200_000,
            content_type="application/octet-stream",
            sha256="a" * 64,
            tag="v2.2.3",
        )
        self.assertEqual(GitHubAsset.from_dict(asset.to_dict()), asset)

        # ActionResult extended fields & to_dict()
        res = ActionResult(
            item_key=item.key,
            item_name=item.name,
            action_kind=ActionKind.OPEN_RELEASE,
            ok=True,
            message="安装完成",
            output_path=r"C:\Downloads\Clash.Verge_2.2.3_x64-setup.exe",
            sha256_verified=True,
            method="github_asset",
            installer_kind="exe",
            open_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.2.3",
        )
        self.assertEqual(res.downloaded_path, res.output_path)
        res_dict = res.to_dict()
        self.assertEqual(res_dict["method"], "github_asset")
        self.assertEqual(res_dict["installer_kind"], "exe")
        self.assertEqual(res_dict["downloaded_path"], res.output_path)
        self.assertEqual(res_dict["output_path"], res.output_path)
        self.assertEqual(res_dict["open_url"], res.open_url)
        self.assertEqual(res_dict["action_kind"], "open_release")


class TestCacheAndStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base_dir = self.root / "app"
        self.data_dir = self.root / "data"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_portable_vs_localappdata_path_resolution(self) -> None:
        fake_local = self.root / "LocalAppData"
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}):
            self.assertFalse(is_portable_mode(self.base_dir))
            resolved, degraded, _ = resolve_data_dir(self.base_dir)
            self.assertFalse(degraded)
            self.assertEqual(resolved, fake_local / "UpdateChecker")

            (self.base_dir / "portable.flag").write_text("", encoding="utf-8")
            self.assertTrue(is_portable_mode(self.base_dir))
            resolved_p, degraded_p, _ = resolve_data_dir(self.base_dir)
            self.assertFalse(degraded_p)
            self.assertEqual(resolved_p, self.base_dir)

    def test_wal_mode_and_scan_snapshot_roundtrip(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            self.assertFalse(storage.degraded)
            mode = storage._conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")

            items, ts = storage.load_scan_snapshot()
            self.assertEqual(items, [])
            self.assertIsNone(ts)

            sample = [
                PackageItem(
                    key="winget:Nvidia.CUDA:12.6",
                    provider="winget",
                    id="Nvidia.CUDA",
                    name="NVIDIA CUDA Toolkit 12.6",
                    installed="12.6",
                    available="13.5",
                    category=Category.DEV_ENV,
                    status=PackageStatus.UNTRACKED,
                    action_kind=ActionKind.READ_ONLY,
                ),
                PackageItem(
                    key="winget:Nvidia.CUDA:13.5",
                    provider="winget",
                    id="Nvidia.CUDA",
                    name="NVIDIA CUDA Toolkit 13.5",
                    installed="13.5",
                    category=Category.DEV_ENV,
                    status=PackageStatus.UP_TO_DATE,
                    action_kind=ActionKind.READ_ONLY,
                ),
            ]
            saved_ts = storage.save_scan_snapshot(sample, scanned_at=1700000000.5)
            self.assertEqual(saved_ts, 1700000000.5)

            loaded, loaded_ts = storage.load_scan_snapshot()
            self.assertEqual(loaded_ts, 1700000000.5)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded, sample)

    def test_http_cache_etag_and_ttl(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            self.assertIsNone(storage.get_http_cache("gh:owner/repo"))

            storage.set_http_cache(
                "gh:owner/repo",
                etag='W/"abc123"',
                tag="v2.1.0",
                url="https://github.com/owner/repo/releases/tag/v2.1.0",
                notes="Release notes",
                ttl_seconds=600,
                updated_at=1000.0,
            )

            fresh = storage.get_http_cache("gh:owner/repo", now=1200.0)
            self.assertIsNotNone(fresh)
            assert fresh is not None
            self.assertTrue(fresh.is_fresh)
            self.assertEqual(fresh.etag, 'W/"abc123"')
            self.assertEqual(fresh.tag, "v2.1.0")

            stale = storage.get_http_cache("gh:owner/repo", now=1700.0)
            self.assertIsNotNone(stale)
            assert stale is not None
            self.assertFalse(stale.is_fresh)
            self.assertTrue(stale.expired)
            self.assertEqual(stale.etag, 'W/"abc123"')

            self.assertIsNone(
                storage.get_http_cache("gh:owner/repo", allow_expired=False, now=1700.0)
            )

            # 304 Not Modified touch refreshes TTL while preserving tag/url/notes
            self.assertTrue(storage.touch_http_cache("gh:owner/repo", updated_at=1700.0))
            refreshed = storage.get_http_cache("gh:owner/repo", now=1800.0)
            self.assertIsNotNone(refreshed)
            assert refreshed is not None
            self.assertTrue(refreshed.is_fresh)
            self.assertEqual(refreshed.notes, "Release notes")

    def test_discovered_repo_and_notes_cache(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            self.assertIsNone(storage.get_discovered_repo("winget:Foo.Bar"))
            storage.set_discovered_repo("winget:Foo.Bar", "foo/bar")
            self.assertEqual(storage.get_discovered_repo("winget:Foo.Bar"), "foo/bar")
            # Negative cache distinct from None
            storage.set_discovered_repo("winget:No.Repo", "")
            self.assertEqual(storage.get_discovered_repo("winget:No.Repo"), "")

            self.assertIsNone(storage.get_notes("winget:Foo.Bar", "1.2.3"))
            storage.set_notes("winget:Foo.Bar", "1.2.3", "## Changes\n- Fix bug")
            self.assertEqual(
                storage.get_notes("winget:Foo.Bar", "1.2.3"),
                "## Changes\n- Fix bug",
            )
            self.assertIsNone(storage.get_notes("winget:Foo.Bar", "1.2.4"))

    def test_ignore_rules(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            self.assertEqual(storage.is_ignored("App.One", "2.0.0"), (False, ""))

            storage.ignore_version("App.One", "2.0.0")
            ignored, reason = storage.is_ignored("App.One", "2.0.0")
            self.assertTrue(ignored)
            self.assertIn("2.0.0", reason)
            # Tag prefix equivalent is also ignored
            self.assertTrue(storage.is_ignored("App.One", "v2.0.0")[0])
            # Newer version breaks out of skip-version rule
            self.assertFalse(storage.is_ignored("App.One", "2.1.0")[0])

            storage.ignore_forever("App.Two", reason="公司固定版本")
            ignored2, reason2 = storage.is_ignored("App.Two", "99.0.0")
            self.assertTrue(ignored2)
            self.assertEqual(reason2, "公司固定版本")

            rules = storage.list_ignores()
            self.assertEqual({r.pkg_id for r in rules}, {"App.One", "App.Two"})

            self.assertTrue(storage.unignore("App.One"))
            self.assertFalse(storage.unignore("App.One"))
            self.assertEqual(storage.is_ignored("App.One", "2.0.0"), (False, ""))

    def test_settings_persistence(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            defaults = storage.load_settings()
            self.assertEqual(defaults.theme, "auto")
            self.assertFalse(defaults.show_noise)

            custom = AppSettings(
                window_geometry="1280x800+50+50",
                column_widths={"name": 320, "installed": 120},
                pane_ratio=0.72,
                theme="dark",
                show_noise=True,
            )
            self.assertTrue(storage.save_settings(custom))

            loaded = storage.load_settings()
            self.assertEqual(loaded.window_geometry, "1280x800+50+50")
            self.assertEqual(loaded.column_widths, {"name": 320, "installed": 120})
            self.assertAlmostEqual(loaded.pane_ratio, 0.72)
            self.assertEqual(loaded.theme, "dark")
            self.assertTrue(loaded.show_noise)

            # Invalid theme / extreme pane_ratio safely normalized
            updated = storage.update_settings(theme="neon", pane_ratio=9.9)
            self.assertEqual(updated.theme, "auto")
            self.assertEqual(updated.pane_ratio, 0.85)

    def test_update_method_preferences_persistence_and_legacy_compat(self) -> None:
        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            # Legacy settings.json without update-method keys loads with safe defaults
            storage.settings_path.write_text(
                json.dumps({"theme": "dark", "show_noise": True}),
                encoding="utf-8",
            )
            legacy = storage.load_settings()
            self.assertEqual(legacy.theme, "dark")
            self.assertEqual(legacy.default_update_method, "auto")
            self.assertEqual(legacy.package_update_methods, {})

            # Set valid global update method
            s1 = storage.set_default_update_method("interactive")
            self.assertEqual(s1.default_update_method, "interactive")
            self.assertEqual(storage.load_settings().default_update_method, "interactive")

            # Invalid global update method normalizes back to "auto"
            s_bad = storage.set_default_update_method("unknown_method")
            self.assertEqual(s_bad.default_update_method, "auto")

            # Per-package override set / lookup / clear via "" and "auto"
            storage.set_package_update_method("Git.Git", "interactive")
            storage.set_package_update_method("winget:7zip.7zip:24.08", "download")
            self.assertEqual(storage.get_package_update_method("Git.Git"), "interactive")
            self.assertEqual(
                storage.get_package_update_method("7zip.7zip", "winget:7zip.7zip:24.08"),
                "download",
            )
            self.assertEqual(storage.get_package_update_method("Missing.Pkg"), "")

            storage.set_package_update_method("Git.Git", "auto")
            self.assertEqual(storage.get_package_update_method("Git.Git"), "")
            storage.set_package_update_method("winget:7zip.7zip:24.08", "")
            self.assertEqual(
                storage.get_package_update_method("7zip.7zip", "winget:7zip.7zip:24.08"),
                "",
            )

    def test_watch_config_flat_standalone_and_syntax_error(self) -> None:
        # Missing file returns built-in presets cleanly
        cfg0 = load_watch_config(self.base_dir)
        self.assertTrue(cfg0.ok)
        self.assertEqual(cfg0.repo_map, DEFAULT_GITHUB_PRESET)
        self.assertEqual(cfg0.standalone, [])

        # Flat + standalone mixed file
        watch_path = self.base_dir / "github_watch.json"
        watch_path.write_text(
            json.dumps(
                {
                    "winget:Kuingsmile.PicList": "Kuingsmile/PicList",
                    "name:Ruff": "astral-sh/ruff",
                    "standalone:clash": {
                        "name": "Clash Meta",
                        "exe": r"D:\Tools\mihomo.exe",
                        "version_cmd": [r"D:\Tools\mihomo.exe", "-v"],
                        "repo": "MetaCubeX/mihomo",
                        "category": "cli_tool",
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        cfg = load_watch_config(self.base_dir)
        self.assertTrue(cfg.ok)
        self.assertEqual(cfg.repo_map["name:Ruff"], "astral-sh/ruff")
        self.assertIn("winget:Kuingsmile.PicList", cfg.repo_map)
        self.assertEqual(len(cfg.standalone), 1)
        st = cfg.standalone[0]
        self.assertEqual(st.key, "standalone:clash")
        self.assertEqual(st.name, "Clash Meta")
        self.assertEqual(st.repo, "MetaCubeX/mihomo")
        self.assertEqual(st.version_cmd, [r"D:\Tools\mihomo.exe", "-v"])

        # save_watch_mapping preserves standalone entries
        saved_path = save_watch_mapping(self.base_dir, "winget:Foo.Bar", "foo/bar")
        self.assertEqual(saved_path, watch_path)
        cfg2 = load_watch_config(self.base_dir)
        self.assertTrue(cfg2.ok)
        self.assertEqual(cfg2.repo_map["winget:Foo.Bar"], "foo/bar")
        self.assertEqual(len(cfg2.standalone), 1)

        # save_standalone_watch adds a second standalone entry
        save_standalone_watch(
            self.base_dir,
            StandaloneWatchEntry(
                key="standalone:demo",
                name="Demo Portable",
                repo="demo/demo",
                exe=r"C:\Tools\demo.exe",
            ),
        )
        cfg3 = load_watch_config(self.base_dir)
        self.assertEqual({e.key for e in cfg3.standalone}, {"standalone:clash", "standalone:demo"})

        # Syntax error must NOT be silently swallowed
        watch_path.write_text('{"winget:Bad": "owner/repo",}', encoding="utf-8")
        bad_cfg = load_watch_config(self.base_dir)
        self.assertFalse(bad_cfg.ok)
        self.assertIn("语法错误", bad_cfg.error)
        # Presets still preserved so app doesn't crash
        self.assertEqual(bad_cfg.repo_map, DEFAULT_GITHUB_PRESET)

        # save_watch_mapping refuses to overwrite corrupt JSON silently
        with self.assertRaises(ValueError):
            save_watch_mapping(self.base_dir, "winget:New.App", "new/app")

    def test_corrupt_sqlite_recovery_and_thread_safety(self) -> None:
        corrupt_db = self.data_dir / "cache.sqlite"
        corrupt_db.write_bytes(b"not a valid sqlite database header")

        with AppStorage(base_dir=self.base_dir, data_dir=self.data_dir) as storage:
            # Corrupt DB moved aside and recreated cleanly
            self.assertTrue((self.data_dir / "cache.sqlite.corrupt").exists())

            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(15):
                        key = f"gh:repo-{idx}-{j}"
                        storage.set_http_cache(key, f"etag-{j}", f"v1.{j}", "", "", 300)
                        entry = storage.get_http_cache(key)
                        assert entry is not None and entry.tag == f"v1.{j}"
                        storage.set_discovered_repo(f"pkg:{idx}:{j}", f"org/repo-{j}")
                        storage.set_notes(f"pkg:{idx}:{j}", f"1.{j}", f"notes-{j}")
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

    def test_unwritable_db_graceful_degradation_and_storage_watch_methods(self) -> None:
        # Passing a directory path as db_path forces SQLite open failure -> degrades to :memory:
        dir_as_db = self.root / "db_is_a_directory"
        dir_as_db.mkdir()
        with AppStorage(
            base_dir=self.base_dir,
            data_dir=self.data_dir,
            db_path=dir_as_db,
        ) as storage:
            self.assertTrue(storage.degraded)
            self.assertTrue(bool(storage.degraded_reason))
            storage.ignore_forever("Demo.Pkg")
            self.assertTrue(storage.is_ignored("Demo.Pkg", "1.0")[0])

            saved = storage.save_watch_mapping(self.base_dir, "winget:Demo.Pkg", "demo/pkg")
            self.assertEqual(saved, self.base_dir / "github_watch.json")
            cfg = storage.load_watch_config(self.base_dir)
            self.assertTrue(cfg.ok)
            self.assertEqual(cfg.repo_map["winget:Demo.Pkg"], "demo/pkg")

    def test_top_level_package_exports(self) -> None:
        import sofc

        for symbol in sofc.__all__:
            self.assertTrue(hasattr(sofc, symbol), msg=f"Missing export: {symbol}")

    def test_real_workspace_watch_file_compatible(self) -> None:
        workspace_root = Path(__file__).resolve().parent.parent
        cfg = load_watch_config(workspace_root)
        self.assertTrue(cfg.ok, msg=cfg.error)
        self.assertEqual(cfg.repo_map, {})
        self.assertEqual(cfg.standalone, [])


class TestSoftwareDisplayFacts(unittest.TestCase):
    def test_publisher_type_and_update_source_are_independent(self) -> None:
        from sofc.models import ActionKind, Category, PackageItem, PackageStatus

        def app(**kwargs):
            values = dict(key="", id="Microsoft.VisualStudioCode", name="Visual Studio Code",
                          provider="winget", source="winget", installed="1.0")
            values.update(kwargs)
            return PackageItem(**values)

        microsoft = app(publisher="Microsoft Corporation", preferred_method="silent")
        self.assertEqual(microsoft.to_ui_dict()["display_facts"], {
            "type": "普通应用", "publisher": "Microsoft Corporation", "update_source": "WinGet",
        })
        module = app(category=Category.SYSTEM, publisher="Microsoft Corporation", is_noise=True)
        self.assertEqual(module.display_facts()["type"], "系统组件")
        self.assertEqual(module.display_facts()["update_source"], "仅查看")
        github = app(github_repo="example/demo", via_github=True, preferred_method="github_asset")
        self.assertEqual(github.display_facts()["update_source"], "GitHub")
        self.assertEqual(github.display_facts()["publisher"], "未知")
        github.preferred_method = "silent"
        self.assertEqual(github.display_facts()["update_source"], "WinGet")
        github.status = PackageStatus.MISMATCH_BLOCKED
        self.assertEqual(github.display_facts()["update_source"], "已拦截")
        store = app(action_kind=ActionKind.OPEN_STORE)
        self.assertEqual(store.display_facts()["update_source"], "微软商店")
        unknown = app(provider="portable", source="")
        self.assertEqual(unknown.display_facts()["update_source"], "未知")


if __name__ == "__main__":
    unittest.main()
