# -*- coding: utf-8 -*-
"""Unit tests for sofc.providers.winget parsers, ARP/PE helpers, and WinGetProvider."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from sofc.cache import AppStorage
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    Category,
    PackageItem,
    PackageStatus,
)
from sofc.providers.winget import (
    ArpEntry,
    WinGetProvider,
    WinGetRawRow,
    is_msix_noise_package,
    parse_list_output,
    parse_pin_list_output,
    parse_show_output,
    publishers_conflict,
    read_pe_version_info,
    run_command_cancellable,
)


class TestParseListOutput(unittest.TestCase):
    def test_simplified_chinese_five_columns_with_footer_and_spinner(self) -> None:
        raw = (
            "\x1b[?25l   - \r   \\ \r   | \r   / \r   \r"
            "\ufeff名称                         ID                             版本       可用       源\r\n"
            "--------------------------------------------------------------------------------------------\r\n"
            "Clash Verge                  ClashVergeRev.ClashVergeRev    2.1.1      2.2.3      winget\r\n"
            "微信                         Tencent.WeChat                 3.9.12                winget\r\n"
            "NVIDIA CUDA Toolkit 13.3     Nvidia.CUDA                    13.3       13.5       winget\r\n"
            "NVIDIA CUDA Toolkit 13.5     Nvidia.CUDA                    13.5                  winget\r\n"
            "有 2 个程序包具有无法确定的版本号。使用 --include-unknown 选项可查看所有结果。\r\n"
            "2 个升级可用。\r\n"
        )
        rows = parse_list_output(raw)
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            rows[0],
            WinGetRawRow("Clash Verge", "ClashVergeRev.ClashVergeRev", "2.1.1", "2.2.3", "winget"),
        )
        self.assertEqual(
            rows[1],
            WinGetRawRow("微信", "Tencent.WeChat", "3.9.12", "", "winget"),
        )
        # Side-by-side multi-version CUDA rows preserved
        self.assertEqual(rows[2].id, "Nvidia.CUDA")
        self.assertEqual(rows[2].installed, "13.3")
        self.assertEqual(rows[2].available, "13.5")
        self.assertEqual(rows[3].id, "Nvidia.CUDA")
        self.assertEqual(rows[3].installed, "13.5")
        self.assertEqual(rows[3].available, "")

    def test_simplified_chinese_four_columns_no_available(self) -> None:
        raw = (
            "名称                         ID                             版本       源\n"
            "---------------------------------------------------------------------------\n"
            "7-Zip                        7zip.7zip                      24.09      winget\n"
            "本地工具                     ARP\\Machine\\X64\\LocalTool      1.0.0\n"
        )
        rows = parse_list_output(raw)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], WinGetRawRow("7-Zip", "7zip.7zip", "24.09", "", "winget"))
        self.assertEqual(
            rows[1],
            WinGetRawRow("本地工具", r"ARP\Machine\X64\LocalTool", "1.0.0", "", ""),
        )

    def test_traditional_chinese_five_and_four_columns(self) -> None:
        raw_5 = (
            "名稱                     識別碼                     版本       可用       來源\n"
            "--------------------------------------------------------------------------------\n"
            "7-Zip                    7zip.7zip                  24.08      24.09      winget\n"
            "1 個升級可用。\n"
        )
        rows_5 = parse_list_output(raw_5)
        self.assertEqual(len(rows_5), 1)
        self.assertEqual(rows_5[0], WinGetRawRow("7-Zip", "7zip.7zip", "24.08", "24.09", "winget"))

        raw_4 = (
            "名稱                     識別碼                     版本       來源\n"
            "----------------------------------------------------------------------\n"
            "Git                      Git.Git                    2.48.1     winget\n"
            "有 1 個套件具有無法確定的版本號碼。\n"
        )
        rows_4 = parse_list_output(raw_4)
        self.assertEqual(len(rows_4), 1)
        self.assertEqual(rows_4[0], WinGetRawRow("Git", "Git.Git", "2.48.1", "", "winget"))

    def test_english_case_insensitive_id_header_five_and_four_columns(self) -> None:
        # Real English Windows prints mixed-case "Id", NOT "ID".
        raw_5 = (
            "Name                        Id                           Version    Available  Source\n"
            "---------------------------------------------------------------------------------------\n"
            "Git                         Git.Git                      2.47.1     2.48.1     winget\n"
            "1Password                   1Password.1Password          8.10.50               winget\n"
            "1 upgrades available.\n"
            "2 package(s) have version numbers that cannot be determined. Use --include-unknown to see all results.\n"
            "The following packages have an upgrade available, but require explicit targeting for upgrade:\n"
            "ShouldNotBeParsed           Fake.Pkg                     1.0.0      2.0.0      winget\n"
        )
        rows_5 = parse_list_output(raw_5)
        self.assertEqual(len(rows_5), 2)
        self.assertEqual(rows_5[0], WinGetRawRow("Git", "Git.Git", "2.47.1", "2.48.1", "winget"))
        self.assertEqual(rows_5[1], WinGetRawRow("1Password", "1Password.1Password", "8.10.50", "", "winget"))

        raw_4 = (
            "Name                        Id                           Version    Source\n"
            "----------------------------------------------------------------------------\n"
            "Visual Studio Code          Microsoft.VisualStudioCode   1.96.2     winget\n"
        )
        rows_4 = parse_list_output(raw_4)
        self.assertEqual(len(rows_4), 1)
        self.assertEqual(
            rows_4[0],
            WinGetRawRow("Visual Studio Code", "Microsoft.VisualStudioCode", "1.96.2", "", "winget"),
        )

    def test_combining_and_zero_width_characters_preserve_column_alignment(self) -> None:
        # Header "Name" (4) + 14 spaces -> Id starts at display column 18.
        # "Cafe\u0301" has display width 4 (combining acute Mn is width 0) -> needs 14 spaces.
        # "App\u200bOne" has display width 6 (ZWSP Cf is width 0) -> needs 12 spaces.
        # "1\u20ddBox" has display width 4 (enclosing mark Me is width 0) -> needs 14 spaces.
        # "中文工具" has display width 8 (4 * 2) -> needs 10 spaces.
        raw = (
            "\ufeffName              Id                 Version    Available  Source\n"
            "-------------------------------------------------------------------\n"
            "Cafe\u0301              Acme.Cafe          1.0.0      1.1.0      winget\n"
            "App\u200bOne            Acme.AppOne        2.0.0      2.1.0      winget\n"
            "1\u20ddBox              Acme.Box           1.5.0      1.6.0      winget\n"
            "中文工具          Acme.ZhTool        3.0.0      3.1.0      winget\n"
        )
        rows = parse_list_output(raw)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0], WinGetRawRow("Cafe\u0301", "Acme.Cafe", "1.0.0", "1.1.0", "winget"))
        self.assertEqual(rows[1], WinGetRawRow("App\u200bOne", "Acme.AppOne", "2.0.0", "2.1.0", "winget"))
        self.assertEqual(rows[2], WinGetRawRow("1\u20ddBox", "Acme.Box", "1.5.0", "1.6.0", "winget"))
        self.assertEqual(rows[3], WinGetRawRow("中文工具", "Acme.ZhTool", "3.0.0", "3.1.0", "winget"))

    def test_footer_does_not_misclassify_numeric_software_names(self) -> None:
        raw = (
            "Name              Id                 Version    Available  Source\n"
            "-------------------------------------------------------------------\n"
            "7-Zip             7zip.7zip          24.08      24.09      winget\n"
            "360 Security      Qihoo.360          14.0.0                winget\n"
            "1 upgrade available.\n"
        )
        rows = parse_list_output(raw)
        self.assertEqual([r.id for r in rows], ["7zip.7zip", "Qihoo.360"])


class TestParseShowOutput(unittest.TestCase):
    def test_inline_single_line_release_notes_and_fields(self) -> None:
        raw = (
            "已找到 Clash Verge [ClashVergeRev.ClashVergeRev]\n"
            "版本: 2.2.3\n"
            "发布者: Clash Verge Rev\n"
            "主页: https://clash-verge-rev.github.io\n"
            "包 URL: https://github.com/clash-verge-rev/clash-verge-rev\n"
            "发行说明: 修复了代理切换崩溃并提升启动速度\n"
            "发行说明 URL: https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.2.3\n"
            "安装程序:\n"
            "  安装程序类型: nullsoft\n"
            "  安装程序 URL: https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.2.3/setup.exe\n"
            "  安装程序 SHA256: " + "a" * 64 + "\n"
            "  范围: machine\n"
        )
        info = parse_show_output(raw)
        self.assertEqual(info.publisher, "Clash Verge Rev")
        self.assertEqual(info.homepage, "https://clash-verge-rev.github.io")
        self.assertEqual(info.package_url, "https://github.com/clash-verge-rev/clash-verge-rev")
        self.assertEqual(info.release_notes, "修复了代理切换崩溃并提升启动速度")
        self.assertEqual(
            info.release_notes_url,
            "https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.2.3",
        )
        self.assertEqual(info.installer_type, "nullsoft")
        self.assertEqual(info.installer_sha256, "a" * 64)
        self.assertEqual(info.scope, "machine")
        self.assertEqual(info.github_repo, "clash-verge-rev/clash-verge-rev")

    def test_multiline_release_notes_survives_blank_lines_until_top_level_key(self) -> None:
        raw = (
            "Found Demo App [Acme.Demo]\n"
            "Version: 3.1.0\n"
            "Publisher: Acme Corp\n"
            "Homepage: https://github.com/microsoft/winget-pkgs\n"
            "Package Url: https://github.com/acme/demo-app\n"
            "Release Notes:\n"
            "  ## Highlights\n"
            "  - Added dark theme\n"
            "\n"
            "  ## Bug Fixes\n"
            "  - Fixed memory leak on idle\n"
            "  - Key: value inside indented note should stay in notes\n"
            "\n"
            "Release Notes Url: https://github.com/acme/demo-app/releases/tag/v3.1.0\n"
            "Installer:\n"
            "  Installer Type: zip\n"
            "  Installer Url: https://github.com/acme/demo-app/releases/download/v3.1.0/demo.zip\n"
            "  Installer SHA256: " + "B" * 64 + "\n"
            "  Scope: user\n"
        )
        info = parse_show_output(raw)
        self.assertIn("## Highlights", info.release_notes)
        self.assertIn("## Bug Fixes", info.release_notes)
        self.assertIn("Key: value inside indented note should stay in notes", info.release_notes)
        self.assertNotIn("Release Notes Url", info.release_notes)
        self.assertEqual(info.release_notes_url, "https://github.com/acme/demo-app/releases/tag/v3.1.0")
        self.assertEqual(info.installer_type, "zip")
        self.assertEqual(info.installer_sha256, "b" * 64)
        self.assertEqual(info.scope, "user")
        # winget-pkgs in homepage is excluded; real repo extracted from release_notes_url/package_url
        self.assertEqual(info.github_repo, "acme/demo-app")

    def test_inline_english_case_insensitive_release_notes(self) -> None:
        raw = (
            "Publisher: Example Inc.\n"
            "release notes: Quick security patch for CVE-2026-0001\n"
            "Homepage: https://example.com\n"
        )
        info = parse_show_output(raw)
        self.assertEqual(info.release_notes, "Quick security patch for CVE-2026-0001")
        self.assertEqual(info.homepage, "https://example.com")
        self.assertEqual(info.github_repo, "")


class TestParsePinListOutput(unittest.TestCase):
    def test_english_and_chinese_pin_tables(self) -> None:
        raw_en = (
            "Name             Id                Version   Source  Pin type  Pinned version\n"
            "------------------------------------------------------------------------------\n"
            "Node.js          OpenJS.NodeJS     20.17.0   winget  Pinning   20.*\n"
            "CUDA Toolkit     Nvidia.CUDA       13.3      winget  Blocking\n"
        )
        self.assertEqual(parse_pin_list_output(raw_en), {"OpenJS.NodeJS", "Nvidia.CUDA"})

        raw_zh = (
            "名称             ID                版本      源      固定类型  固定版本\n"
            "------------------------------------------------------------------------\n"
            "Python 3.12      Python.Python.3.12 3.12.7   winget  固定      3.12.*\n"
        )
        self.assertEqual(parse_pin_list_output(raw_zh), {"Python.Python.3.12"})

        raw_empty = "当前没有配置任何固定。\n"
        self.assertEqual(parse_pin_list_output(raw_empty), set())


class TestPublishersConflict(unittest.TestCase):
    def test_real_world_conflicts_and_matches(self) -> None:
        # Must detect real mismatch cases (OpenAI Translator & Magpie)
        self.assertTrue(publishers_conflict("yetone", "newdee"))
        self.assertTrue(publishers_conflict("yetone", "dfine.tech"))
        self.assertTrue(publishers_conflict("Blinue", "MagpieLabs Inc."))
        self.assertTrue(publishers_conflict("Blinue", "SomeOtherAuthor"))

        # Must NOT flag equivalent corporate variants
        self.assertFalse(publishers_conflict("Microsoft Corporation", "Microsoft"))
        self.assertFalse(publishers_conflict("Microsoft Corp.", "Microsoft Corporation"))
        self.assertFalse(publishers_conflict("Google LLC", "Google Inc."))
        self.assertFalse(publishers_conflict("JetBrains s.r.o.", "JetBrains"))
        self.assertFalse(publishers_conflict("NVIDIA Corporation", "Nvidia"))
        self.assertFalse(publishers_conflict("Clash Verge Rev", "ClashVergeRev"))
        self.assertFalse(publishers_conflict("Tencent Technology (Shenzhen) Company Limited", "Tencent"))

        # Missing / unknown side cannot prove conflict
        self.assertFalse(publishers_conflict("", "Microsoft"))
        self.assertFalse(publishers_conflict("yetone", ""))
        self.assertFalse(publishers_conflict("Unknown", "newdee"))


class TestPeAndCommandHelpers(unittest.TestCase):
    def test_read_pe_version_info_on_real_and_missing_files(self) -> None:
        # Missing file returns ("", "") safely
        self.assertEqual(read_pe_version_info(Path(r"C:\nonexistent_sofc_test_12345.exe")), ("", ""))

        # Non-PE text file returns ("", "") safely
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "not_pe.exe"
            fake.write_text("hello", encoding="utf-8")
            self.assertEqual(read_pe_version_info(fake), ("", ""))

        if os.name == "nt":
            # In uv/venv environments sys.executable can be a thin launcher shim lacking
            # a VS_VERSIONINFO resource; prefer the underlying base interpreter or cmd.exe.
            candidates = [
                Path(getattr(sys, "_base_executable", "") or ""),
                Path(sys.executable),
                Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe",
            ]
            target_exe = next((p for p in candidates if str(p) and p.is_file() and read_pe_version_info(p)[0]), Path(sys.executable))
            ver, company = read_pe_version_info(target_exe)
            self.assertTrue(bool(ver), f"Expected PE version from {target_exe}")
            self.assertTrue(bool(company), f"Expected CompanyName from {target_exe}")

    def test_run_command_cancellable_success_and_cancel(self) -> None:
        rc, out, err = run_command_cancellable(
            [sys.executable, "-c", "print('sofc-ok')"],
            timeout=10,
        )
        self.assertEqual(rc, 0)
        self.assertIn("sofc-ok", out)
        self.assertEqual(err.strip(), "")

        token = CancellationToken()
        timer = threading.Timer(0.15, token.cancel)
        timer.start()
        try:
            with self.assertRaises(CancelledError):
                run_command_cancellable(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    timeout=10,
                    token=token,
                )
        finally:
            timer.cancel()


class TestWinGetProviderScan(unittest.TestCase):
    def test_github_catalogue_discovery_without_upgrade_or_mapping(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from sofc.cache import WatchConfig
        from sofc.models import PackageItem
        from sofc.providers.github import GitHubEnricher

        with TemporaryDirectory() as tmp:
            with AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage:
                provider = WinGetProvider()
                def item(pkg_id="Vendor.Demo", publisher="Example Labs", **flags):
                    return PackageItem(key="", id=pkg_id, name="Demo", installed="1.0.0",
                        provider="winget", source="winget", publisher=publisher,
                        action_kind=ActionKind.READ_ONLY, status=PackageStatus.UP_TO_DATE, **flags)

                good, conflicting, pinned = item(), item(publisher="Unrelated Corp"), item("Other.Pinned", is_pinned=True)
                show = ("Publisher: Example Labs\n"
                        "Release Notes Url: https://github.com/example/demo/releases/tag/v1.0.0\n"
                        "Installer Url: https://github.com/example/demo/releases/download/v1.0.0/setup.exe\n")
                with patch.object(provider, "_run_winget", return_value=(0, show, "")) as run:
                    provider.populate_github_metadata([good, conflicting, pinned], storage)
                    from_cache = item()
                    provider.populate_github_metadata([from_cache], storage)
                    run.assert_called_once()
                    call = run.call_args.args[0]
                    self.assertEqual(call[:7], ["show", "--id", "Vendor.Demo", "--exact", "--source", "winget", "--accept-source-agreements"])
                self.assertEqual(good.github_repo, "example/demo")
                self.assertEqual(good.metadata["github_manifest_installer_repo"], "example/demo")
                self.assertEqual(from_cache.github_repo, "example/demo")
                self.assertFalse(conflicting.github_repo)
                self.assertFalse(pinned.github_repo)
                watch = WatchConfig()
                with patch("sofc.providers.github.probe_latest_tag_302", return_value=(
                    "v1.1.0", "https://github.com/example/demo/releases/tag/v1.1.0"
                )):
                    GitHubEnricher().enrich_items([good], watch, storage)
                self.assertEqual(good.available, "v1.1.0")
                self.assertTrue(good.via_github)
                self.assertTrue(good.metadata["github_preferred"])

    def test_scan_unknown_mismatch_barrier_cuda_msix_self_managed_and_pins(self) -> None:
        list_stdout = (
            "Name                        Id                                                    Version    Available  Source\n"
            "----------------------------------------------------------------------------------------------------------------\n"
            "OpenAI Translator           newdee.OpenAITranslator                               Unknown               winget\n"
            "Magpie                      OtherVendor.Magpie                                    Unknown    1.2.0      winget\n"
            "Verified Tool               Acme.VerifiedTool                                     Unknown    2.1.0      winget\n"
            "Inexact App                 Vendor.Inexact                                        < 1.8.12   1.9.0      winget\n"
            "NVIDIA CUDA Toolkit 13.3    Nvidia.CUDA                                           13.3       13.5       winget\n"
            "NVIDIA CUDA Toolkit 13.5    Nvidia.CUDA                                           13.5                  winget\n"
            "Node.js                     OpenJS.NodeJS                                         20.17.0    22.11.0    winget\n"
            "Microsoft.VCLibs.140.00     MSIX\\Microsoft.VCLibs.140.00_14.0.33519_x64__8wekyb3  14.0.33519\n"
            "Blender                     MSIX\\BlenderFoundation.Blender_4.3.0.0_x64__ppwjx1n5  4.3.0.0\n"
            "Google Chrome               ARP\\Machine\\X64\\Google Chrome                         131.0.0.0\n"
            "PyCharm Professional        ARP\\User\\X64\\PyCharm                                  2024.3\n"
            "4 upgrades available.\n"
        )
        upgrade_stdout = (
            "Name                        Id                                                    Version    Available  Source\n"
            "----------------------------------------------------------------------------------------------------------------\n"
            "OpenAI Translator           newdee.OpenAITranslator                               Unknown    0.4.30     winget\n"
            "Magpie                      OtherVendor.Magpie                                    Unknown    1.2.0      winget\n"
            "Verified Tool               Acme.VerifiedTool                                     Unknown    2.1.0      winget\n"
            "Inexact App                 Vendor.Inexact                                        < 1.8.12   1.9.0      winget\n"
            "NVIDIA CUDA Toolkit 13.3    Nvidia.CUDA                                           13.3       13.5       winget\n"
            "Node.js                     OpenJS.NodeJS                                         20.17.0    22.11.0    winget\n"
        )
        pin_stdout = (
            "Name                        Id                                                    Version    Source     Pin type\n"
            "----------------------------------------------------------------------------------------------------------------\n"
            "Node.js                     OpenJS.NodeJS                                         20.17.0    winget     Pinning\n"
        )
        show_map = {
            "newdee.OpenAITranslator": "Publisher: dfine.tech\nHomepage: https://dfine.tech\n",
            "OtherVendor.Magpie": (
                "Publisher: newdee\n"
                "Homepage: https://github.com/newdee/magpie\n"
                "Release Notes Url: https://github.com/newdee/magpie/releases/tag/v0.6.12\n"
            ),
            "Acme.VerifiedTool": "Publisher: Acme Corporation\n",
            "Vendor.Inexact": "Publisher: Vendor Inc.\n",
        }
        arp_entries = [
            ArpEntry(
                display_name="OpenAI Translator",
                display_version="0.4.25",
                publisher="yetone",
                key_name="OpenAI Translator",
            ),
            ArpEntry(
                display_name="Magpie",
                display_version="0.11.1",
                publisher="Blinue",
                key_name="Magpie",
            ),
            ArpEntry(
                display_name="Verified Tool",
                display_version="2.0.0",
                publisher="Acme",
                key_name="VerifiedTool",
            ),
            ArpEntry(
                display_name="Inexact App",
                display_version="",
                publisher="Vendor",
                key_name="InexactApp",
            ),
            ArpEntry(
                display_name="Google Chrome",
                display_version="131.0.0.0",
                publisher="Google LLC",
                key_name="Google Chrome",
            ),
            ArpEntry(
                display_name="PyCharm Professional",
                display_version="2024.3",
                publisher="JetBrains s.r.o.",
                install_location=r"C:\Users\dev\AppData\Local\JetBrains\Toolbox\apps\PyCharm",
                key_name="PyCharm",
            ),
        ]
        msix_map = {
            "Microsoft.VCLibs.140.00_8wekyb3": {
                "IsFramework": True,
                "IsResourcePackage": False,
                "SignatureKind": "Store",
                "PackageFamilyName": "Microsoft.VCLibs.140.00_8wekyb3",
            },
            "BlenderFoundation.Blender_ppwjx1n5": {
                "IsFramework": False,
                "IsResourcePackage": False,
                "SignatureKind": "Store",
                "PackageFamilyName": "BlenderFoundation.Blender_ppwjx1n5",
            },
        }

        def fake_run(cmd: list[str], timeout: int = 120, token: CancellationToken | None = None):
            if cmd[:2] == ["winget", "list"]:
                return 0, list_stdout, ""
            if cmd[:2] == ["winget", "upgrade"]:
                return 0, upgrade_stdout, ""
            if cmd[:3] == ["winget", "pin", "list"]:
                return 0, pin_stdout, ""
            if cmd[:2] == ["winget", "show"]:
                pkg_id = cmd[cmd.index("--id") + 1]
                return 0, show_map.get(pkg_id, ""), ""
            return 1, "", "unexpected command"

        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                provider = WinGetProvider()
                with (
                    mock.patch("sofc.providers.winget.run_command_cancellable", side_effect=fake_run),
                    mock.patch("sofc.providers.winget.read_arp_entries", return_value=arp_entries),
                    mock.patch("sofc.providers.winget.classify_msix_packages", return_value=msix_map),
                ):
                    items, warnings = provider.scan(storage)

                self.assertEqual(warnings, [])
                by_id_list: dict[str, list[PackageItem]] = {}
                for it in items:
                    by_id_list.setdefault(it.id, []).append(it)

                # 1. OpenAI Translator (yetone vs dfine.tech) auto-unbound from mis-correlated winget ID!
                self.assertNotIn("newdee.OpenAITranslator", by_id_list)
                translator = by_id_list[r"ARP\Local\OpenAI Translator"][0]
                self.assertEqual(translator.status, PackageStatus.UNTRACKED)
                self.assertEqual(translator.action_kind, ActionKind.READ_ONLY)
                self.assertEqual(translator.source, "")
                self.assertEqual(translator.available, "")
                self.assertEqual(translator.installed, "0.4.25")
                self.assertEqual(translator.metadata.get("unbound_winget_id"), "newdee.OpenAITranslator")
                self.assertIn("自动解绑", translator.status_detail)
                self.assertFalse(translator.updatable)

                # 2. Magpie (Blinue vs newdee) auto-unbound AND must NOT leak conflicting repo/release links!
                self.assertNotIn("OtherVendor.Magpie", by_id_list)
                magpie = by_id_list[r"ARP\Local\Magpie"][0]
                self.assertEqual(magpie.status, PackageStatus.UNTRACKED)
                self.assertEqual(magpie.action_kind, ActionKind.READ_ONLY)
                self.assertEqual(magpie.source, "")
                self.assertEqual(magpie.available, "")
                self.assertEqual(magpie.installed, "0.11.1")
                self.assertFalse(magpie.auto_selectable)
                self.assertEqual(magpie.github_repo, "")
                self.assertEqual(magpie.release_url, "")
                self.assertNotIn("homepage", magpie.metadata)
                self.assertNotIn("release_notes_url", magpie.metadata)
                self.assertEqual(magpie.metadata.get("unbound_winget_id"), "OtherVendor.Magpie")
                # Unbound ARP item must not fetch notes or installer info from mismatched winget manifest
                unbound_notes = provider.fetch_release_notes(magpie, storage)
                self.assertEqual(unbound_notes.text, "")
                self.assertEqual(unbound_notes.release_url, "")
                self.assertEqual(provider.fetch_installer_info(magpie)["url"], "")

                # 3. Verified Tool (Acme vs Acme Corporation, local 2.0.0 < 2.1.0) -> UPDATABLE!
                verified = by_id_list["Acme.VerifiedTool"][0]
                self.assertEqual(verified.installed, "2.0.0")
                self.assertEqual(verified.available, "2.1.0")
                self.assertEqual(verified.status, PackageStatus.UPDATABLE)
                self.assertEqual(verified.action_kind, ActionKind.WINGET_UPGRADE)

                # 4. Inexact `< 1.8.12` with unrecoverable local version -> NEEDS_REVIEW (NOT UPDATABLE!)
                inexact = by_id_list["Vendor.Inexact"][0]
                self.assertEqual(inexact.status, PackageStatus.NEEDS_REVIEW)
                self.assertEqual(inexact.action_kind, ActionKind.READ_ONLY)
                self.assertFalse(inexact.updatable)

                # 5. CUDA 13.3 and 13.5 BOTH preserved with distinct keys & safety notes
                cuda_items = by_id_list["Nvidia.CUDA"]
                self.assertEqual(len(cuda_items), 2)
                self.assertEqual(len({c.key for c in cuda_items}), 2)
                for c in cuda_items:
                    self.assertEqual(c.category, Category.DEV_ENV)
                    self.assertIn("CUDA", c.status_detail)

                # 6. Pinned + major upgrade on Node.js
                node = by_id_list["OpenJS.NodeJS"][0]
                self.assertTrue(node.is_pinned)
                self.assertTrue(node.is_major_upgrade)
                self.assertFalse(node.auto_selectable)

                # 7. MSIX noise vs real MSIX desktop app
                vclibs = by_id_list[r"MSIX\Microsoft.VCLibs.140.00_14.0.33519_x64__8wekyb3"][0]
                self.assertTrue(vclibs.is_noise)
                self.assertEqual(vclibs.category, Category.SYSTEM)

                blender = by_id_list[r"MSIX\BlenderFoundation.Blender_4.3.0.0_x64__ppwjx1n5"][0]
                self.assertFalse(blender.is_noise)
                self.assertEqual(blender.owner, "msstore")
                self.assertEqual(blender.action_kind, ActionKind.OPEN_STORE)

                # 8. Self-managed untracked apps (Chrome & PyCharm)
                chrome = by_id_list[r"ARP\Machine\X64\Google Chrome"][0]
                self.assertEqual(chrome.owner, "self")
                self.assertEqual(chrome.action_kind, ActionKind.SELF_MANAGED)

                pycharm = by_id_list[r"ARP\User\X64\PyCharm"][0]
                self.assertEqual(pycharm.owner, "toolbox")
                self.assertEqual(pycharm.action_kind, ActionKind.SELF_MANAGED)
                self.assertEqual(pycharm.category, Category.DEV_ENV)
            finally:
                storage.close()

    def test_scan_reports_nonzero_winget_failure_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                provider = WinGetProvider()
                with (
                    mock.patch(
                        "sofc.providers.winget.run_command_cancellable",
                        return_value=(1, "", "Source failed to open"),
                    ),
                    mock.patch("sofc.providers.winget.read_arp_entries", return_value=[]),
                    mock.patch("sofc.providers.winget.classify_msix_packages", return_value={}),
                ):
                    items, warnings = provider.scan(storage)
                self.assertEqual(items, [])
                self.assertTrue(any("返回码" in w or "失败" in w for w in warnings))
            finally:
                storage.close()

    def test_msix_noise_fallback_name_rules(self) -> None:
        noise_ids = [
            r"MSIX\Microsoft.WindowsAppRuntime.1.5_1.5.0_x64__8wekyb3",
            "Microsoft.WindowsAppRuntime.1.8",
            "Microsoft.WindowsAppRuntime.2",
            "Microsoft.VCLibs.Desktop.14",
            "Microsoft.UI.Xaml.2.8",
            "Microsoft.DotNet.Native.Runtime",
            r"MSIX\Microsoft.AVCEncoderVideoExtension_1.1.0_x64__8wekyb3d8bbwe",
            r"MSIX\PowerToys.FileLocksmithContextMenu_0.86.0_x64__abc",
            r"MSIX\PowerToys.SparseApp_0.86.0_x64__abc",
            r"MSIX\Tencent.QQExtension_1.0.0_x64__abc",
            r"MSIX\Tencent.WeixinShare_1.0.0_x64__abc",
            r"MSIX\Lenovo.LegionZoneExt_1.0.0_x64__abc",
            r"MSIX\Microsoft.Office.ActionsServer_16.0_x64__8wekyb3d8bbwe",
            r"MSIX\Microsoft.OfficePushNotificationUtility_16.0_x64__8wekyb3d8bbwe",
            r"MSIX\Foo.ShellExtension_1.0_x64__abc",
            r"MSIX\Foo.ShareTarget_1.0_x64__abc",
            r"MSIX\Foo.NarratorExtension_1.0_x64__abc",
        ]
        for pid in noise_ids:
            with self.subTest(pid=pid):
                self.assertTrue(is_msix_noise_package(pid))

        real_apps = [
            (r"MSIX\Raycast.Raycast_1.0.0_x64__xyz", "Raycast"),
            ("Microsoft.PowerToys", "PowerToys"),
            ("Tencent.QQ", "QQ"),
            ("Tencent.WeChat", "WeChat"),
            ("Microsoft.DotNet.SDK.8", ".NET SDK 8"),
        ]
        for pid, name in real_apps:
            with self.subTest(pid=pid):
                self.assertFalse(is_msix_noise_package(pid, name))

    def test_scan_folds_winget_tracked_frameworks_and_extensions_as_noise(self) -> None:
        list_stdout = (
            "Name                                Id                                                    Version    Available  Source\n"
            "------------------------------------------------------------------------------------------------------------------------\n"
            "Windows App Runtime 1.8             Microsoft.WindowsAppRuntime.1.8                       < 1.8.12   1.8.14     winget\n"
            "Microsoft.VCLibs.Desktop.14         Microsoft.VCLibs.Desktop.14                           14.0.33728            winget\n"
            "Microsoft.UI.Xaml.2.8               Microsoft.UI.Xaml.2.8                                 8.2501.0              winget\n"
            "Microsoft.DotNet.Native.Runtime     Microsoft.DotNet.Native.Runtime                       2.2.28604             winget\n"
            "PowerToys ContextMenu               MSIX\\PowerToys.ImageResizerContextMenu_0.86_x64__a    0.86.0\n"
            "PowerToys                           Microsoft.PowerToys                                   0.86.0     0.87.0     winget\n"
        )

        def fake_run(cmd: list[str], timeout: int = 120, token: CancellationToken | None = None):
            if cmd[:2] == ["winget", "list"]:
                return 0, list_stdout, ""
            if cmd[:2] == ["winget", "upgrade"]:
                return 0, "", ""
            if cmd[:3] == ["winget", "pin", "list"]:
                return 0, "", ""
            raise AssertionError(f"Should not invoke winget show for framework noise: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                provider = WinGetProvider()
                with (
                    mock.patch("sofc.providers.winget.run_command_cancellable", side_effect=fake_run),
                    mock.patch("sofc.providers.winget.read_arp_entries", return_value=[]),
                    mock.patch("sofc.providers.winget.classify_msix_packages", return_value={}),
                ):
                    items, warnings = provider.scan(storage)

                self.assertEqual(warnings, [])
                by_id = {it.id: it for it in items}

                for noise_id in (
                    "Microsoft.WindowsAppRuntime.1.8",
                    "Microsoft.VCLibs.Desktop.14",
                    "Microsoft.UI.Xaml.2.8",
                    "Microsoft.DotNet.Native.Runtime",
                    r"MSIX\PowerToys.ImageResizerContextMenu_0.86_x64__a",
                ):
                    it = by_id[noise_id]
                    self.assertTrue(it.is_noise, noise_id)
                    self.assertEqual(it.category, Category.SYSTEM, noise_id)
                    self.assertEqual(it.status, PackageStatus.UNTRACKED, noise_id)
                    self.assertEqual(it.action_kind, ActionKind.READ_ONLY, noise_id)
                    self.assertEqual(it.available, "", noise_id)

                # Real PowerToys remains normal updatable desktop app!
                pt = by_id["Microsoft.PowerToys"]
                self.assertFalse(pt.is_noise)
                self.assertEqual(pt.status, PackageStatus.UPDATABLE)
            finally:
                storage.close()

    def test_fetch_installer_info_distinguishes_zip_and_store(self) -> None:
        provider = WinGetProvider()
        zip_item = PackageItem(
            key="winget:Acme.ZipApp:1.0",
            provider="winget",
            id="Acme.ZipApp",
            name="ZipApp",
            installed="1.0",
            available="2.0",
            source="winget",
        )
        show_zip = (
            "Installer:\n"
            "  Installer Type: zip\n"
            "  Installer Url: https://example.com/app-2.0.zip\n"
            "  Installer SHA256: " + "c" * 64 + "\n"
            "  Scope: user\n"
        )
        with mock.patch("sofc.providers.winget.run_command_cancellable", return_value=(0, show_zip, "")):
            info = provider.fetch_installer_info(zip_item)
        self.assertEqual(info["url"], "https://example.com/app-2.0.zip")
        self.assertEqual(info["sha256"], "c" * 64)
        self.assertEqual(info["installer_type"], "zip")
        self.assertTrue(info["is_portable"])
        self.assertFalse(info["is_store"])
        self.assertEqual(info["scope"], "user")

        store_item = PackageItem(
            key="winget:9NBLGGH4NNS1:1.0",
            provider="winget",
            id="9NBLGGH4NNS1",
            name="StoreApp",
            installed="1.0",
            source="msstore",
            owner="msstore",
            action_kind=ActionKind.OPEN_STORE,
        )
        store_info = provider.fetch_installer_info(store_item)
        self.assertTrue(store_info["is_store"])
        self.assertFalse(store_info["is_portable"])

    def test_fetch_release_notes_and_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                provider = WinGetProvider()
                item = PackageItem(
                    key="winget:Acme.App:1.0.0",
                    provider="winget",
                    id="Acme.App",
                    name="Acme App",
                    installed="1.0.0",
                    available="1.1.0",
                    source="winget",
                )
                show_text = (
                    "Publisher: Acme\n"
                    "Homepage: https://acme.example\n"
                    "Release Notes:\n"
                    "  Line 1\n"
                    "\n"
                    "  Line 2\n"
                    "Release Notes Url: https://github.com/acme/app/releases/tag/v1.1.0\n"
                )
                with mock.patch(
                    "sofc.providers.winget.run_command_cancellable",
                    return_value=(0, show_text, ""),
                ) as run_mock:
                    notes1 = provider.fetch_release_notes(item, storage)
                    notes2 = provider.fetch_release_notes(item, storage)

                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(notes1.text, "Line 1\n\nLine 2")
                self.assertEqual(notes1.release_url, "https://github.com/acme/app/releases/tag/v1.1.0")
                self.assertEqual(notes2.text, notes1.text)
                self.assertEqual(notes2.source, "cache")
                self.assertEqual(storage.get_discovered_repo(item.key), "acme/app")
            finally:
                storage.close()

    def test_scan_branch3_known_version_conflict_auto_unbinds_and_recovers_local_github(self) -> None:
        list_stdout = (
            "Name        Id              Version  Available  Source\n"
            "------------------------------------------------------\n"
            "Magpie      newdee.Magpie   0.1.5089 0.6.12     winget\n"
            "Good Tool   Acme.GoodTool   1.0.0    1.1.0      winget\n"
            "Dup App     Wrong.DupApp    1.0.0    2.0.0      winget\n"
            "Dup App     ARP\\User\\X64\\DupApp 1.0.0\n"
        )
        show_map = {
            "newdee.Magpie": (
                "Publisher: dfine\n"
                "Homepage: https://github.com/newdee/magpie\n"
                "Release Notes Url: https://github.com/newdee/magpie/releases/tag/v0.6.12\n"
            ),
            "Acme.GoodTool": (
                "Publisher: Acme Corporation\n"
                "Homepage: https://github.com/acme/goodtool\n"
            ),
            "Wrong.DupApp": "Publisher: OtherCo\n",
        }
        arp_entries = [
            ArpEntry(
                display_name="Magpie",
                display_version="0.1.5089",
                publisher="Magpie",
                url_info_about="https://github.com/yetone/magpie",
                key_name="Magpie",
                scope_prefix=r"User\X64",
            ),
            ArpEntry(
                display_name="Good Tool",
                display_version="1.0.0",
                publisher="Acme",
                key_name="GoodTool",
                scope_prefix=r"Machine\X64",
            ),
            ArpEntry(
                display_name="Dup App",
                display_version="1.0.0",
                publisher="RealVendor",
                key_name="DupApp",
                scope_prefix=r"User\X64",
            ),
        ]

        def fake_run(cmd: list[str], timeout: int = 120, token: CancellationToken | None = None):
            if cmd[:2] == ["winget", "list"]:
                return 0, list_stdout, ""
            if cmd[:2] == ["winget", "upgrade"]:
                return 0, "", ""
            if cmd[:3] == ["winget", "pin", "list"]:
                return 0, "", ""
            if cmd[:2] == ["winget", "show"]:
                pkg_id = cmd[cmd.index("--id") + 1]
                return 0, show_map.get(pkg_id, ""), ""
            return 1, "", "unexpected"

        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                provider = WinGetProvider()
                with (
                    mock.patch("sofc.providers.winget.run_command_cancellable", side_effect=fake_run),
                    mock.patch("sofc.providers.winget.read_arp_entries", return_value=arp_entries),
                    mock.patch("sofc.providers.winget.classify_msix_packages", return_value={}),
                ):
                    items, warnings = provider.scan(storage)

                self.assertEqual(warnings, [])
                by_id = {it.id: it for it in items}

                # Known-version Branch 3 conflict auto-unbinds and recovers real local GitHub repo.
                self.assertNotIn("newdee.Magpie", by_id)
                magpie = by_id[r"ARP\User\X64\Magpie"]
                self.assertEqual(magpie.status, PackageStatus.UNTRACKED)
                self.assertEqual(magpie.source, "")
                self.assertEqual(magpie.available, "")
                self.assertEqual(magpie.installed, "0.1.5089")
                self.assertEqual(magpie.github_repo, "yetone/magpie")
                self.assertEqual(magpie.release_url, "")
                self.assertEqual(magpie.metadata.get("unbound_winget_id"), "newdee.Magpie")
                self.assertEqual(magpie.metadata.get("unbound_winget_publisher"), "dfine")

                # Known-version Branch 3 with matching publisher stays UPDATABLE.
                good = by_id["Acme.GoodTool"]
                self.assertEqual(good.status, PackageStatus.UPDATABLE)
                self.assertEqual(good.action_kind, ActionKind.WINGET_UPGRADE)
                self.assertEqual(good.github_repo, "acme/goodtool")

                # Duplicate existing ARP row avoids emitting a second entry on conflict unbind.
                self.assertNotIn("Wrong.DupApp", by_id)
                dup_items = [it for it in items if it.id == r"ARP\User\X64\DupApp"]
                self.assertEqual(len(dup_items), 1)
            finally:
                storage.close()

    def test_match_arp_tightened_prefix_and_tail_fallbacks(self) -> None:
        from sofc.providers.winget import WinGetRawRow

        arp_entries = [
            ArpEntry(display_name="PowerShell 7.4.0-x64", display_version="7.4.0", publisher="Microsoft", key_name="ps74"),
            ArpEntry(display_name="PowerShell 7.6.10.0-x64", display_version="7.6.10.0", publisher="Microsoft", key_name="ps76"),
            ArpEntry(display_name="Client Manager", display_version="5.1.0", publisher="OtherCo", key_name="clientmgr"),
            ArpEntry(display_name="Viewer", display_version="9.0.0", publisher="OtherCo", key_name="viewer9"),
            ArpEntry(display_name="Super Long Tool 2.0", display_version="2.0.0", publisher="Acme", key_name="slt2"),
            ArpEntry(display_name="Super Long Tool 3.0", display_version="3.0.0", publisher="Acme", key_name="slt3"),
        ]
        by_key, by_name = WinGetProvider._build_arp_indexes(arp_entries)

        # Step 3: truncated `…` prefix prefers matching version.
        row_trunc = WinGetRawRow(name="Super Long Tool…", id="Acme.SLT", installed="3.0.0", source="winget")
        matched_trunc = WinGetProvider._match_arp(row_trunc, arp_entries, by_key, by_name)
        self.assertIsNotNone(matched_trunc)
        assert matched_trunc is not None
        self.assertEqual(matched_trunc.key_name, "slt3")

        # Step 4: version/arch suffix matches exact versioned PowerShell entry.
        row_ps = WinGetRawRow(name="PowerShell 7-x64", id="Microsoft.PowerShell", installed="7.6.10.0", source="winget")
        matched_ps = WinGetProvider._match_arp(row_ps, arp_entries, by_key, by_name)
        self.assertIsNotNone(matched_ps)
        assert matched_ps is not None
        self.assertEqual(matched_ps.key_name, "ps76")

        # Step 4: rejects unrelated non-version suffix (`Client Manager` for `Acme.Client`).
        row_unrelated = WinGetRawRow(name="Acme Client", id="Acme.Client", installed="2.0.0", source="winget")
        self.assertIsNone(WinGetProvider._match_arp(row_unrelated, arp_entries, by_key, by_name))

        # Step 4: rejects version-mismatched single candidate (`Viewer 9.0.0` vs `1.0.0`).
        row_mismatch = WinGetRawRow(name="Acme Viewer", id="Acme.Viewer", installed="1.0.0", source="winget")
        self.assertIsNone(WinGetProvider._match_arp(row_mismatch, arp_entries, by_key, by_name))

        # Step 4: rejects ambiguous multiple candidates when installed version is Unknown.
        row_ambig = WinGetRawRow(name="PowerShell", id="Microsoft.PowerShell", installed="Unknown", source="winget")
        self.assertIsNone(WinGetProvider._match_arp(row_ambig, arp_entries, by_key, by_name))


if __name__ == "__main__":
    unittest.main()
