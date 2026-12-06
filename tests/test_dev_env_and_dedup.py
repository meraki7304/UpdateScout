# -*- coding: utf-8 -*-
"""Unit tests for DevToolchainProvider, ScanEngine deduplication, and actions."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sofc.actions import (
    download_items,
    execute_items,
    explain_winget_exit_code,
    extract_download_filename,
    get_downloads_dir,
    install_file,
    install_files_sequential,
    is_safe_owner_command,
    is_winget_success_code,
    open_release_page,
    upgrade_items,
)
from sofc.cache import AppSettings, AppStorage
from sofc.models import (
    ActionEvent,
    ActionKind,
    CancellationToken,
    Category,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    UpdateMethod,
    make_package_key,
)
from sofc.providers import (
    ScanEngine,
    compute_supported_methods,
    deduplicate_items,
    owner_priority,
    resolve_preferred_method,
)
from sofc.providers.dev_env import (
    DevToolchainProvider,
    detect_node_owner,
    parse_choco_outdated,
    parse_chrome_versionhistory,
    parse_deno_version,
    parse_dotnet_runtimes,
    parse_dotnet_sdks,
    parse_gh_version,
    parse_git_lfs_version,
    parse_go_version,
    parse_nodejs_index,
    parse_npm_global_ls,
    parse_nvcc_version,
    parse_pip_version,
    parse_pnpm_global_ls,
    parse_rustup_check,
    parse_uv_python_list,
    parse_uv_version,
    parse_vswhere_output,
    parse_wsl_list,
    scan_scoop_apps,
)


class _FakeHTTPResponse:
    """Minimal urllib-like response supporting chunked reads and headers."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        headers: dict[str, str] | None = None,
        final_url: str = "https://example.com/setup.exe",
    ) -> None:
        self._chunks = list(chunks)
        self.headers = headers or {}
        self._url = final_url

    def geturl(self) -> str:
        return self._url

    def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestOwnerAwareDedup(unittest.TestCase):
    def test_bun_untracked_winget_merged_into_dev_owner(self) -> None:
        wg_bun = PackageItem(
            key=make_package_key("winget", "ARP\\User\\X64\\Bun", "Unknown"),
            provider="winget",
            id="ARP\\User\\X64\\Bun",
            name="Bun",
            installed="Unknown",
            source="",
            status=PackageStatus.NEEDS_REVIEW,
            action_kind=ActionKind.READ_ONLY,
            publisher="Oven",
            install_location=r"C:\Users\demo\.bun\bin",
        )
        dev_bun = PackageItem(
            key=make_package_key("bun", "bun", "1.2.4"),
            provider="bun",
            id="bun",
            name="Bun",
            installed="1.2.4",
            available="1.2.10",
            source="Bun 自管",
            category=Category.DEV_ENV,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            owner="bun",
            upgrade_command=["bun", "upgrade"],
            upgrade_hint="bun upgrade",
            github_repo="oven-sh/bun",
        )
        merged = deduplicate_items([wg_bun, dev_bun])
        self.assertEqual(len(merged), 1)
        winner = merged[0]
        self.assertEqual(winner.owner, "bun")
        self.assertEqual(winner.installed, "1.2.4")
        self.assertEqual(winner.available, "1.2.10")
        self.assertEqual(winner.action_kind, ActionKind.OWNER_COMMAND)
        self.assertEqual(winner.upgrade_command, ["bun", "upgrade"])
        # Metadata preserved from winget entry
        self.assertEqual(winner.publisher, "Oven")
        self.assertEqual(winner.install_location, r"C:\Users\demo\.bun\bin")
        self.assertIn("ARP\\User\\X64\\Bun", winner.metadata.get("merged_ids", []))

    def test_nvm_node_overrides_winget_node_for_safety(self) -> None:
        wg_node = PackageItem(
            key=make_package_key("winget", "OpenJS.NodeJS", "20.17.0"),
            provider="winget",
            id="OpenJS.NodeJS",
            name="Node.js",
            installed="20.17.0",
            available="22.11.0",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            owner="winget",
        )
        nvm_node = PackageItem(
            key=make_package_key("nvm", "Node.js", "20.17.0"),
            provider="nvm",
            id="Node.js",
            name="Node.js",
            installed="20.17.0",
            available="20.19.0",
            source="NVM 托管",
            category=Category.DEV_ENV,
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            owner="nvm",
            upgrade_command=["nvm", "install", "20.19.0"],
        )
        self.assertGreater(owner_priority(nvm_node), owner_priority(wg_node))
        merged = deduplicate_items([wg_node, nvm_node])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].owner, "nvm")
        self.assertEqual(merged[0].action_kind, ActionKind.OWNER_COMMAND)

    def test_cuda_and_python_side_by_side_preserved(self) -> None:
        cuda_133 = PackageItem(
            key=make_package_key("winget", "Nvidia.CUDA", "13.3"),
            provider="winget",
            id="Nvidia.CUDA",
            name="NVIDIA CUDA Toolkit 13.3",
            installed="13.3",
            source="winget",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
        )
        cuda_135_wg = PackageItem(
            key=make_package_key("winget", "Nvidia.CUDA", "13.5"),
            provider="winget",
            id="Nvidia.CUDA",
            name="NVIDIA CUDA Toolkit 13.5",
            installed="13.5",
            source="winget",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
        )
        cuda_135_nvcc = PackageItem(
            key=make_package_key("cuda", "Nvidia.CUDA", "13.5.1"),
            provider="cuda",
            id="Nvidia.CUDA",
            name="NVIDIA CUDA Toolkit 13.5.1",
            installed="13.5.1",
            source="CUDA 驱动绑定",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
            owner="self",
        )
        py_312 = PackageItem(
            key=make_package_key("uv", "python-3.12", "3.12.15"),
            provider="uv",
            id="python-3.12",
            name="Python 3.12",
            installed="3.12.15",
            owner="uv",
            category=Category.DEV_ENV,
        )
        py_313 = PackageItem(
            key=make_package_key("uv", "python-3.13", "3.13.16"),
            provider="uv",
            id="python-3.13",
            name="Python 3.13",
            installed="3.13.16",
            owner="uv",
            category=Category.DEV_ENV,
        )

        merged = deduplicate_items([cuda_133, cuda_135_wg, cuda_135_nvcc, py_312, py_313])
        # CUDA 13.3 + merged CUDA 13.5 + Python 3.12 + Python 3.13 = 4 distinct items
        self.assertEqual(len(merged), 4)
        cuda_vers = {it.installed for it in merged if "cuda" in it.id.lower()}
        self.assertEqual(len(cuda_vers), 2)
        self.assertIn("13.3", cuda_vers)
        py_vers = {it.installed for it in merged if "python" in it.id.lower()}
        self.assertEqual(py_vers, {"3.12.15", "3.13.16"})

    def test_jdk_and_vs_same_version_dedup_while_preserving_coexistence(self) -> None:
        jdk25_java = PackageItem(
            key=make_package_key("java", "jdk-25", "25.0.5.1"),
            provider="java",
            id="jdk-25",
            name="Java JDK 25 (Oracle Corporation)",
            installed="25.0.5.1",
            source="JDK 多版本",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
            owner="self",
        )
        jdk25_winget = PackageItem(
            key=make_package_key("winget", "Oracle.JDK.25", "25.0.5.1"),
            provider="winget",
            id="Oracle.JDK.25",
            name="Java(TM) SE Development Kit 25 (64-bit)",
            installed="25.0.5.1",
            source="winget",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
            owner="winget",
        )
        jdk21_temurin = PackageItem(
            key=make_package_key("winget", "EclipseAdoptium.Temurin.21.JDK", "21.0.5.11"),
            provider="winget",
            id="EclipseAdoptium.Temurin.21.JDK",
            name="Eclipse Temurin JDK with Hotspot 21.0.5+11 (x64)",
            installed="21.0.5.11",
            source="winget",
            category=Category.DEV_ENV,
            action_kind=ActionKind.READ_ONLY,
            owner="winget",
        )

        vs_vswhere = PackageItem(
            key=make_package_key("vswhere", "Microsoft.VisualStudio.Product.BuildTools", "18.11.0"),
            provider="vswhere",
            id="Microsoft.VisualStudio.Product.BuildTools",
            name="Visual Studio 生成工具 2026",
            installed="18.11.0",
            source="VS Installer",
            category=Category.DEV_ENV,
            action_kind=ActionKind.SELF_MANAGED,
            owner="self",
        )
        vs_arp = PackageItem(
            key=make_package_key("winget", r"ARP\Machine\X86\2a9e36ad", "18.11.0"),
            provider="winget",
            id=r"ARP\Machine\X86\2a9e36ad",
            name="Visual Studio 生成工具 2026",
            installed="18.11.0",
            source="",
            category=Category.DESKTOP,
            action_kind=ActionKind.READ_ONLY,
        )
        vs_community = PackageItem(
            key=make_package_key("vswhere", "Microsoft.VisualStudio.Product.Community", "18.11.0"),
            provider="vswhere",
            id="Microsoft.VisualStudio.Product.Community",
            name="Visual Studio 社区版 2026",
            installed="18.11.0",
            source="VS Installer",
            category=Category.DEV_ENV,
            action_kind=ActionKind.SELF_MANAGED,
            owner="self",
        )
        vscode = PackageItem(
            key=make_package_key("winget", "Microsoft.VisualStudioCode", "1.99.0"),
            provider="winget",
            id="Microsoft.VisualStudioCode",
            name="Visual Studio Code",
            installed="1.99.0",
            source="winget",
        )

        merged = deduplicate_items(
            [jdk25_java, jdk25_winget, jdk21_temurin, vs_vswhere, vs_arp, vs_community, vscode]
        )
        # Expect 5 distinct items: merged JDK 25, JDK 21, merged VS BuildTools 2026, VS Community 2026, VS Code
        self.assertEqual(len(merged), 5)
        jdk_items = [it for it in merged if "25.0.5.1" in it.installed or "21.0.5.11" in it.installed]
        self.assertEqual({it.installed for it in jdk_items}, {"25.0.5.1", "21.0.5.11"})
        vs_bt_items = [it for it in merged if it.name == "Visual Studio 生成工具 2026"]
        self.assertEqual(len(vs_bt_items), 1)
        self.assertEqual(vs_bt_items[0].provider, "vswhere")
        self.assertEqual(vs_bt_items[0].action_kind, ActionKind.SELF_MANAGED)
        self.assertIn(r"ARP\Machine\X86\2a9e36ad", vs_bt_items[0].metadata.get("merged_ids", []))
        self.assertTrue(any(it.name == "Visual Studio 社区版 2026" for it in merged))
        self.assertTrue(any(it.id == "Microsoft.VisualStudioCode" for it in merged))

    def test_mismatch_blocked_never_swallowed_by_dedup(self) -> None:
        blocked = PackageItem(
            key=make_package_key("winget", "newdee.Magpie", "Unknown"),
            provider="winget",
            id="newdee.Magpie",
            name="Magpie",
            installed="Unknown",
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.READ_ONLY,
            status_detail="Publisher 冲突：yetone ≠ newdee",
        )
        normal = PackageItem(
            key=make_package_key("portable", "Magpie", "0.11.1"),
            provider="portable",
            id="Magpie",
            name="Magpie",
            installed="0.11.1",
            status=PackageStatus.UP_TO_DATE,
        )
        merged = deduplicate_items([blocked, normal])
        self.assertEqual(len(merged), 2)
        self.assertTrue(any(it.status == PackageStatus.MISMATCH_BLOCKED for it in merged))


class TestDevEnvParsers(unittest.TestCase):
    def test_uv_and_python_parsers(self) -> None:
        self.assertEqual(parse_uv_version("uv 0.6.10 (abc1234 2025-03-01)"), "0.6.10")
        sample = "\n".join(
            [
                r"cpython-3.13.16-windows-x86_64-none    C:\Users\me\.local\bin\python3.exe",
                r"cpython-3.13.16-windows-x86_64-none    C:\Users\me\.local\bin\python3.13.exe",
                r"cpython-3.13.16-windows-x86_64-none    C:\Users\me\AppData\Roaming\uv\python\cpython-3.13.16\python.exe",
                r"cpython-3.12.15-windows-x86_64-none    C:\Users\me\AppData\Roaming\uv\python\cpython-3.12.15\python.exe",
                r"cpython-3.13.16-windows-x86_64-none    C:\Users\me\.local\bin\python.exe -> C:\Users\me\AppData\Roaming\uv\python\cpython-3.13.16\python.exe",
                r"cpython-3.11.9-windows-x86_64-none     C:\Python311\python.exe",
            ]
        )
        parsed = parse_uv_python_list(sample)
        self.assertEqual(len(parsed), 3)
        self.assertEqual([r["version"] for r in parsed], ["3.13.16", "3.12.15", "3.11.9"])
        self.assertTrue(parsed[0]["is_uv_managed"])
        self.assertTrue(parsed[1]["is_uv_managed"])
        self.assertFalse(parsed[2]["is_uv_managed"])

    def test_node_owner_and_index_parser(self) -> None:
        self.assertEqual(detect_node_owner(r"C:\nvm4w\nodejs\node.exe")[0], "nvm")
        self.assertEqual(
            detect_node_owner(r"C:\Program Files\nodejs\node.exe", r"C:\Users\a\AppData\Local\nvm\v20.17.0\node.exe")[0],
            "nvm",
        )
        self.assertEqual(detect_node_owner(r"C:\Users\a\AppData\Local\fnm_multishells\123\node.exe")[0], "fnm")
        self.assertEqual(detect_node_owner(r"C:\Users\a\AppData\Local\Volta\bin\node.exe")[0], "volta")
        self.assertEqual(detect_node_owner(r"C:\Program Files\nodejs\node.exe")[0], "self")

        index = [
            {"version": "v23.5.0", "lts": False},
            {"version": "v22.14.0", "lts": "Jod"},
            {"version": "v20.19.0", "lts": "Iron"},
            {"version": "v20.17.0", "lts": "Iron"},
        ]
        # 20.17.0 prefers same-major patch 20.19.0 first (not major jump)
        res1 = parse_nodejs_index(index, "20.17.0")
        self.assertEqual(res1["recommended"], "20.19.0")
        self.assertFalse(res1["is_major_upgrade"])
        self.assertEqual(res1["latest_lts"], "22.14.0")

        # Already latest in v20 -> suggests v22.14.0 LTS flagged as major upgrade
        res2 = parse_nodejs_index(index, "20.19.0")
        self.assertEqual(res2["recommended"], "22.14.0")
        self.assertTrue(res2["is_major_upgrade"])

        # Already latest LTS -> no update
        res3 = parse_nodejs_index(index, "22.14.0")
        self.assertEqual(res3["recommended"], "")

    def test_npm_pnpm_pip_vcs_lang_vswhere_wsl_choco_chrome_parsers(self) -> None:
        npm_out = json.dumps(
            {
                "dependencies": {
                    "npm": {"version": "10.9.2"},
                    "@openai/codex": {"version": "0.1.2"},
                    "typescript": {"version": "5.7.3"},
                }
            }
        )
        self.assertEqual(
            parse_npm_global_ls(npm_out),
            {"@openai/codex": "0.1.2", "typescript": "5.7.3"},
        )
        pnpm_out = json.dumps([{"dependencies": {"turbo": {"version": "2.3.1"}}}])
        self.assertEqual(parse_pnpm_global_ls(pnpm_out), {"turbo": "2.3.1"})
        self.assertEqual(parse_pip_version("pip 25.0.1 from C:\\py\\lib\\pip (python 3.13)"), "25.0.1")
        self.assertEqual(parse_deno_version("deno 2.1.4 (stable, release, x86_64-pc-windows-msvc)"), "2.1.4")
        self.assertEqual(parse_git_lfs_version("git-lfs/3.6.1 (GitHub; windows amd64)"), "3.6.1")
        self.assertEqual(parse_gh_version("gh version 2.67.0 (2025-02-11)"), "2.67.0")
        self.assertEqual(parse_go_version("go version go1.24.1 windows/amd64"), "1.24.1")
        self.assertEqual(parse_nvcc_version("Cuda compilation tools, release 12.6, V12.6.85"), "12.6.85")
        self.assertEqual(parse_dotnet_sdks(r"8.0.404 [C:\Program Files\dotnet\sdk]"), [("8.0.404", r"C:\Program Files\dotnet\sdk")])
        self.assertEqual(
            parse_dotnet_runtimes(r"Microsoft.NETCore.App 8.0.11 [C:\Program Files\dotnet\shared]"),
            [("Microsoft.NETCore.App", "8.0.11", r"C:\Program Files\dotnet\shared")],
        )

        rust_out = (
            "stable-x86_64-pc-windows-msvc - Update available : 1.84.0 (abcdef 2025-01-01) -> 1.85.0 (fedcba 2025-02-20)\n"
            "rustup - Up to date : 1.27.1\n"
        )
        rust = parse_rustup_check(rust_out)
        self.assertEqual(len(rust), 2)
        self.assertEqual(rust[0]["available"], "1.85.0")
        self.assertEqual(rust[1]["available"], "")

        vs_json = json.dumps(
            [
                {
                    "displayName": "Visual Studio Build Tools 2022",
                    "installationVersion": "17.12.35707.178",
                    "productId": "Microsoft.VisualStudio.Product.BuildTools",
                    "installationPath": r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools",
                    "catalog": {"productDisplayVersion": "17.12.4"},
                }
            ]
        )
        vs_items = parse_vswhere_output(vs_json)
        self.assertEqual(len(vs_items), 1)
        self.assertEqual(vs_items[0].installed, "17.12.4")
        self.assertEqual(vs_items[0].action_kind, ActionKind.SELF_MANAGED)

        self.assertEqual(parse_wsl_list("Ubuntu-24.04\nDebian\n"), ["Ubuntu-24.04", "Debian"])
        self.assertEqual(parse_wsl_list("Windows Subsystem for Linux has no installed distributions."), [])

        choco_rows = parse_choco_outdated("git|2.47.0|2.48.1|false\n7zip|24.09|24.09|true\n")
        self.assertEqual(len(choco_rows), 2)
        self.assertFalse(choco_rows[0]["pinned"])
        self.assertTrue(choco_rows[1]["pinned"])

        chrome_ver = parse_chrome_versionhistory({"versions": [{"version": "134.0.6998.89"}]})
        self.assertEqual(chrome_ver, "134.0.6998.89")

    def test_scan_scoop_apps_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # App with update in main bucket
            jq_cur = root / "apps" / "jq" / "current"
            jq_cur.mkdir(parents=True)
            (jq_cur / "manifest.json").write_text(
                json.dumps({"version": "1.7.0", "homepage": "https://jqlang.github.io/jq/"}),
                encoding="utf-8",
            )
            (jq_cur / "install.json").write_text(json.dumps({"bucket": "main"}), encoding="utf-8")
            bucket_dir = root / "buckets" / "main" / "bucket"
            bucket_dir.mkdir(parents=True)
            (bucket_dir / "jq.json").write_text(json.dumps({"version": "1.7.1"}), encoding="utf-8")

            # Up-to-date app
            fd_cur = root / "apps" / "fd" / "current"
            fd_cur.mkdir(parents=True)
            (fd_cur / "manifest.json").write_text(json.dumps({"version": "10.2.0"}), encoding="utf-8")
            (fd_cur / "install.json").write_text(json.dumps({"bucket": "main"}), encoding="utf-8")
            (bucket_dir / "fd.json").write_text(json.dumps({"version": "10.2.0"}), encoding="utf-8")

            items = scan_scoop_apps(root)
            by_id = {it.id: it for it in items}
            self.assertEqual(set(by_id.keys()), {"jq", "fd"})
            self.assertEqual(by_id["jq"].status, PackageStatus.UPDATABLE)
            self.assertEqual(by_id["jq"].available, "1.7.1")
            self.assertEqual(by_id["jq"].upgrade_command, ["scoop", "update", "jq"])
            self.assertEqual(by_id["fd"].status, PackageStatus.UP_TO_DATE)

    def test_dev_provider_offline_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with AppStorage(base_dir=tmp_path, data_dir=tmp_path) as storage:
                def fake_cmd(cmd, **kwargs):
                    if cmd[:2] == ["bun", "--version"]:
                        return 0, "1.2.4\n", ""
                    return -1, "", "not found"

                provider = DevToolchainProvider(
                    cmd_runner=fake_cmd,
                    http_json=lambda *a, **kw: None,
                    github_302=lambda *a, **kw: ("", ""),
                    scoop_root=tmp_path / "no_scoop",
                )
                with mock.patch("sofc.providers.dev_env.shutil.which", side_effect=lambda x: r"C:\bun.exe" if x == "bun" else None):
                    with mock.patch("sofc.providers.dev_env._read_installed_chrome_version", return_value=""):
                        items, warnings = provider.scan(storage)

                self.assertEqual(warnings, [])
                bun_items = [it for it in items if it.id == "bun"]
                self.assertEqual(len(bun_items), 1)
                self.assertEqual(bun_items[0].installed, "1.2.4")
                self.assertIn("暂未联机", bun_items[0].status_detail)


class TestScanEngine(unittest.TestCase):
    def test_scan_discovers_unmapped_github_updates_when_winget_is_current(self) -> None:
        from unittest.mock import patch
        from sofc.providers.github import GitHubEnricher
        from sofc.providers.winget import WinGetProvider

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with AppStorage(base_dir=root, data_dir=root) as storage:
                item = PackageItem(key="", provider="winget", id="Demo.Native", name="Example App",
                    source="winget", installed="1.0.0", available="", publisher="Example Inc.",
                    action_kind=ActionKind.READ_ONLY, status=PackageStatus.UP_TO_DATE)
                winget = WinGetProvider()
                class EmptyDev:
                    def scan(self, *_args, **_kwargs):
                        return [], []

                engine = ScanEngine(storage, winget_provider=winget, dev_provider=EmptyDev(),
                    github_enricher=GitHubEnricher(auth_token=""))
                url = "https://github.com/example/native/releases/tag/v2.0.0"
                text = ("Publisher: Example Inc.\n"
                        "Installer Url: https://github.com/example/native/releases/download/v1.0.0/setup.exe\n")
                with (
                    patch.object(winget, "scan", return_value=([item], [])),
                    patch.object(winget, "_run_winget", return_value=(0, text, "")) as lookup,
                    patch("sofc.providers.github.probe_latest_tag_302", return_value=("v2.0.0", url)) as probe,
                ):
                    result = engine.scan()
                lookup.assert_called_once()
                probe.assert_called_once_with("example/native", timeout=12)
                self.assertFalse(result.warnings)
                self.assertEqual(result.items[0].github_repo, "example/native")
                self.assertEqual(result.items[0].available, "v2.0.0")
                self.assertEqual(result.items[0].preferred_method, "github_asset")

    def test_scan_engine_two_phase_ignore_and_notes_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Broken watch file to test watch_error propagation
            (root / "github_watch.json").write_text("{bad json", encoding="utf-8")

            with AppStorage(base_dir=root, data_dir=root) as storage:
                wg_item = PackageItem(
                    key=make_package_key("winget", "App.Alpha", "1.0.0"),
                    provider="winget",
                    id="App.Alpha",
                    name="Alpha",
                    installed="1.0.0",
                    available="1.1.0",
                    source="winget",
                    status=PackageStatus.UPDATABLE,
                    action_kind=ActionKind.WINGET_UPGRADE,
                    owner="winget",
                )
                gh_item = PackageItem(
                    key=make_package_key("winget", "App.Beta", "2.0.0"),
                    provider="winget",
                    id="App.Beta",
                    name="Beta",
                    installed="2.0.0",
                    source="winget",
                    status=PackageStatus.UP_TO_DATE,
                    action_kind=ActionKind.WINGET_UPGRADE,
                    owner="winget",
                    github_repo="owner/beta",
                )

                class MockWinGet:
                    def scan(self, st, token=None, on_progress=None):
                        return [wg_item, gh_item], []

                    def fetch_release_notes(self, item, st, token=None):
                        return ReleaseNotes(text="WinGet notes", source="winget", version=item.available)

                class MockDev:
                    def scan(self, st, token=None, on_progress=None):
                        return [], []

                partial_snapshots: list[int] = []

                class MockGitHub:
                    def scan_standalone_watches(self, watch, st, token=None):
                        return []

                    def enrich_items(self, items, watch, st, token=None, on_progress=None):
                        # Stage 2 discovers GitHub update for Beta
                        for it in items:
                            if it.id == "App.Beta":
                                it.available = "2.1.0"
                                it.via_github = True
                                it.status = PackageStatus.UPDATABLE
                                it.action_kind = ActionKind.OPEN_RELEASE
                        return []

                    def fetch_notes(self, repo, st, target_tag="", token=None):
                        return ReleaseNotes(text=f"GH notes for {repo}", source="github", version=target_tag)

                storage.ignore_version("App.Alpha", "1.1.0")
                engine = ScanEngine(
                    storage,
                    base_dir=root,
                    winget_provider=MockWinGet(),
                    dev_provider=MockDev(),
                    github_enricher=MockGitHub(),
                )
                result = engine.scan(on_partial_items=lambda lst: partial_snapshots.append(len(lst)))

                self.assertEqual(partial_snapshots, [2])
                self.assertIn("语法错误", result.watch_error)
                self.assertTrue(any("语法错误" in w for w in result.warnings))

                by_id = {it.id: it for it in result.items}
                self.assertEqual(by_id["App.Alpha"].status, PackageStatus.IGNORED)
                self.assertEqual(by_id["App.Beta"].status, PackageStatus.UPDATABLE)
                self.assertTrue(by_id["App.Beta"].via_github)

                # Snapshot persisted
                snap_items, snap_ts = storage.load_scan_snapshot()
                self.assertEqual(len(snap_items), 2)
                self.assertIsNotNone(snap_ts)

                # Unignore restores original status via _orig_status
                storage.unignore("App.Alpha")
                engine.apply_ignore_rules(result.items)
                self.assertEqual(by_id["App.Alpha"].status, PackageStatus.UPDATABLE)

                # Smart notes routing: GitHub -> cached -> WinGet
                rn_beta = engine.fetch_notes(by_id["App.Beta"])
                self.assertEqual(rn_beta.source, "github")
                self.assertIn("owner/beta", rn_beta.text)
                rn_beta_cached = engine.fetch_notes(by_id["App.Beta"])
                self.assertEqual(rn_beta_cached.source, "cache")

                rn_alpha = engine.fetch_notes(by_id["App.Alpha"])
                self.assertEqual(rn_alpha.source, "winget")
                self.assertEqual(rn_alpha.text, "WinGet notes")


class TestActions(unittest.TestCase):
    def test_downloads_dir_and_url_safety(self) -> None:
        dl = get_downloads_dir()
        self.assertIsInstance(dl, Path)
        self.assertTrue(str(dl))
        self.assertFalse(open_release_page("javascript:alert(1)"))
        self.assertFalse(open_release_page("file:///C:/Windows/notepad.exe"))

    def test_winget_exit_code_explanations(self) -> None:
        self.assertTrue(is_winget_success_code(0))
        self.assertTrue(is_winget_success_code(3010))
        self.assertTrue(is_winget_success_code(0x8A150109))
        self.assertFalse(is_winget_success_code(-1978335189))

        msg_no_upd, suggest = explain_winget_exit_code(-1978335189)  # 0x8A15002B signed
        self.assertIn("未找到", msg_no_upd)
        self.assertTrue(suggest)

        msg_hash, suggest_hash = explain_winget_exit_code(0x8A150010)
        self.assertIn("哈希", msg_hash)
        self.assertTrue(suggest_hash)

        msg_inuse, _ = explain_winget_exit_code(0x8A150024)
        self.assertIn("运行", msg_inuse)

        msg_uac, _ = explain_winget_exit_code(1223)
        self.assertIn("取消", msg_uac)

        msg_1618, _ = explain_winget_exit_code(1618)
        self.assertIn("MSI", msg_1618)

    def test_safe_owner_command_whitelist(self) -> None:
        allowed_cases = [
            ["uv", "self", "update"],
            ["uv", "python", "upgrade", "3.13"],
            ["bun", "upgrade"],
            ["deno", "upgrade"],
            ["rustup", "update"],
            ["npm", "install", "-g", "typescript@latest"],
            ["npm", "install", "-g", "@openai/codex@latest"],
            ["pnpm", "add", "-g", "turbo@latest"],
            ["pnpm", "self-update"],
            ["scoop", "update", "jq"],
            ["choco", "upgrade", "git", "-y"],
            ["python", "-m", "pip", "install", "--upgrade", "pip"],
        ]
        for cmd in allowed_cases:
            with self.subTest(cmd=cmd):
                ok, reason = is_safe_owner_command(cmd)
                self.assertTrue(ok, msg=reason)

        blocked_cases = [
            ["nvm", "install", "22.11.0"],
            ["fnm", "install", "22"],
            ["volta", "install", "node@22"],
            ["cmd", "/c", "whoami"],
            ["powershell", "-Command", "dir"],
            ["npm", "install", "-g", "foo;calc"],
            ["uv", "run", "evil.py"],
            ["scoop", "update", "*"],
        ]
        for cmd in blocked_cases:
            with self.subTest(cmd=cmd):
                ok, reason = is_safe_owner_command(cmd)
                self.assertFalse(ok)
                self.assertTrue(bool(reason))

    def test_upgrade_items_queue_safety_and_isolation(self) -> None:
        item_blocked = PackageItem(
            key="winget:newdee.Magpie:unknown",
            provider="winget",
            id="newdee.Magpie",
            name="Magpie",
            installed="Unknown",
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.WINGET_UPGRADE,
        )
        item_fail_wg = PackageItem(
            key="winget:Fail.App:1.0",
            provider="winget",
            id="Fail.App",
            name="FailApp",
            installed="1.0",
            available="1.1",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
        )
        item_nvm = PackageItem(
            key="nvm:Node.js:20.17.0",
            provider="nvm",
            id="Node.js",
            name="Node.js",
            installed="20.17.0",
            available="22.11.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["nvm", "install", "22.11.0"],
        )
        item_bun = PackageItem(
            key="bun:bun:1.2.4",
            provider="bun",
            id="bun",
            name="Bun",
            installed="1.2.4",
            available="1.2.10",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["bun", "upgrade"],
        )

        executed_cmds: list[list[str]] = []

        def fake_stream(cmd, *, timeout=600, token=None, on_line=None):
            executed_cmds.append(cmd)
            if on_line:
                on_line(f"running {' '.join(cmd)}")
            if "Fail.App" in cmd:
                return 0x8A150010, "Installer hash does not match"
            return 0, "Upgraded successfully"

        events: list[ActionEvent] = []
        results = upgrade_items(
            [item_blocked, item_fail_wg, item_nvm, item_bun],
            on_event=events.append,
            stream_runner=fake_stream,
        )

        self.assertEqual(len(results), 4)
        # Blocked item never executed
        self.assertFalse(results[0].ok)
        # Winget failure explained in Chinese, did NOT stop later items
        self.assertFalse(results[1].ok)
        self.assertIn("哈希", results[1].message)
        # NVM command refused automatic execution with copy hint
        self.assertFalse(results[2].ok)
        self.assertIn("版本切换", results[2].message)
        # Bun command ran after prior failures and succeeded
        self.assertTrue(results[3].ok)
        self.assertEqual(len(executed_cmds), 2)
        self.assertEqual(executed_cmds[1], ["bun", "upgrade"])

    def test_extract_download_filename_content_disposition_and_zip(self) -> None:
        # RFC 5987 UTF-8 encoded filename + path traversal stripping
        name1 = extract_download_filename(
            {"Content-Disposition": "attachment; filename*=UTF-8''..%2F..%2FPicList%202.9.0.exe"},
            "https://cdn.example.com/download?id=42",
            "Kuingsmile.PicList",
        )
        self.assertEqual(name1, "PicList 2.9.0.exe")

        # Quoted plain filename
        name2 = extract_download_filename(
            {"Content-Disposition": 'attachment; filename="uv-x86_64-pc-windows-msvc.zip"'},
            "https://github.com/astral-sh/uv/releases/download/0.6.10/asset",
            "astral-sh.uv",
        )
        self.assertEqual(name2, "uv-x86_64-pc-windows-msvc.zip")

        # Redirected URL fallback preserving .zip portable extension
        name3 = extract_download_filename(
            {"Content-Type": "application/zip"},
            "https://objects.githubusercontent.com/files/bun-windows-x64.zip?sig=xyz",
            "Oven-sh.Bun",
            installer_type="portable",
        )
        self.assertEqual(name3, "bun-windows-x64.zip")

    def test_download_items_atomic_part_honest_sha256_and_throttle(self) -> None:
        payload_ok = b"valid installer bytes" * 100
        sha_ok = hashlib.sha256(payload_ok).hexdigest()

        item_verified = PackageItem(
            key="winget:App.Good:1.0",
            provider="winget",
            id="App.Good",
            name="GoodApp",
            installed="1.0",
            available="2.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
        )
        item_bad_hash = PackageItem(
            key="winget:App.Tampered:1.0",
            provider="winget",
            id="App.Tampered",
            name="TamperedApp",
            installed="1.0",
            available="2.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
        )
        item_no_hash_chunked = PackageItem(
            key="winget:App.Portable:1.0",
            provider="winget",
            id="App.Portable",
            name="PortableZip",
            installed="1.0",
            available="2.0",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
        )

        def fake_resolver(item, _tok):
            if item.id == "App.Good":
                return {"url": "https://dl.example.com/good.exe", "sha256": sha_ok}
            if item.id == "App.Tampered":
                return {"url": "https://dl.example.com/bad.exe", "sha256": "0" * 64}
            return {"url": "https://dl.example.com/tool.zip", "sha256": "", "installer_type": "zip"}

        def fake_opener(req, timeout=60):
            url = req.full_url
            if "good.exe" in url:
                return _FakeHTTPResponse(
                    [payload_ok],
                    headers={
                        "Content-Length": str(len(payload_ok)),
                        "Content-Disposition": 'attachment; filename="GoodApp-2.0.exe"',
                    },
                    final_url=url,
                )
            if "bad.exe" in url:
                return _FakeHTTPResponse([b"corrupted"], headers={"Content-Length": "9"}, final_url=url)
            # 20 rapid chunks with Content-Length: 0 (tests total==0 throttle bug fix!)
            return _FakeHTTPResponse(
                [b"z" * 1024 for _ in range(20)],
                headers={"Content-Type": "application/zip"},
                final_url=url,
            )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            events: list[ActionEvent] = []
            results = download_items(
                [item_verified, item_bad_hash, item_no_hash_chunked],
                dest_dir=dest,
                on_event=events.append,
                installer_resolver=fake_resolver,
                url_opener=fake_opener,
                throttle_seconds=0.5,
            )

            self.assertEqual(len(results), 3)

            # 1. Verified SHA256 -> True, atomic replace complete, no .part residue
            self.assertTrue(results[0].ok)
            self.assertIs(results[0].sha256_verified, True)
            self.assertTrue((dest / "GoodApp-2.0.exe").is_file())
            self.assertFalse((dest / "GoodApp-2.0.exe.part").exists())

            # 2. Tampered SHA256 -> False, .part cleaned up, final file absent
            self.assertFalse(results[1].ok)
            self.assertIs(results[1].sha256_verified, False)
            self.assertFalse((dest / "bad.exe").exists())
            self.assertFalse((dest / "bad.exe.part").exists())

            # 3. Missing SHA256 -> honest None (NEVER True!), .zip preserved, throttled!
            self.assertTrue(results[2].ok)
            self.assertIsNone(results[2].sha256_verified)
            self.assertIn("未校验", results[2].message)
            self.assertTrue(results[2].output_path.endswith(".zip"))
            self.assertTrue((dest / "tool.zip").is_file())
            # 20 rapid chunks with total==0 & 0.5s throttle must emit << 20 progress events
            zip_progress = [
                ev for ev in events if ev.item_key == item_no_hash_chunked.key and ev.stage == "progress"
            ]
            self.assertLessEqual(len(zip_progress), 2)

    def test_install_zip_and_sequential_install_order_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a.msi"
            p2 = Path(tmp) / "b.exe"
            p3 = Path(tmp) / "portable.zip"
            for p in (p1, p2, p3):
                p.write_bytes(b"stub")

            # .zip opens in explorer with clear unzip message (never Store package)
            with mock.patch("sofc.actions.reveal_in_explorer", return_value=True) as rev:
                ok, msg = install_file(p3)
                self.assertTrue(ok)
                self.assertIn("压缩包", msg)
                self.assertNotIn("商店", msg)
                rev.assert_called_once_with(p3)

            # Sequential install waits on each item in order and respects cancellation
            order: list[str] = []
            token = CancellationToken()

            def fake_install(path: Path, *, wait: bool = False, token=None):
                self.assertTrue(wait)
                order.append(path.name)
                if path.name == "b.exe":
                    token.cancel()
                return True, "ok"

            results = install_files_sequential([p1, p2, p3], token=token, installer_fn=fake_install)
            self.assertEqual(order, ["a.msi", "b.exe"])
            self.assertTrue(results[0].ok)
            self.assertTrue(results[1].ok)
            self.assertTrue(results[2].cancelled)


class TestUpdateMethodsAndExecuteEngine(unittest.TestCase):
    def test_compute_supported_methods_safety_boundaries(self) -> None:
        # 1. MISMATCH_BLOCKED (Magpie) -> strictly ["read_only"] even if links exist
        magpie = PackageItem(
            key="winget:OtherVendor.Magpie:0.11.1",
            provider="winget",
            id="OtherVendor.Magpie",
            name="Magpie",
            installed="0.11.1",
            available="1.2.0",
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.WINGET_UPGRADE,
            github_repo="Blinue/Magpie",
            release_url="https://github.com/Blinue/Magpie/releases",
        )
        self.assertEqual(compute_supported_methods(magpie), ["read_only"])

        # 2. MSIX / Store -> strictly ["open_store"] ONLY
        store_app = PackageItem(
            key="winget:MSIX\\Blender:4.3",
            provider="winget",
            id="MSIX\\Blender",
            name="Blender",
            installed="4.3",
            available="4.4",
            source="msstore",
            owner="msstore",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_STORE,
            release_url="https://blender.org",
        )
        self.assertEqual(compute_supported_methods(store_app), ["open_store"])

        # 3. NVM-managed Node.js -> NEVER includes silent / interactive / download / github_asset
        nvm_node = PackageItem(
            key="nvm:Node.js:20.17.0",
            provider="nvm",
            id="Node.js",
            name="Node.js",
            installed="20.17.0",
            available="20.19.0",
            owner="nvm",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["nvm", "install", "20.19.0"],
            release_url="https://nodejs.org/en/download",
        )
        nvm_methods = compute_supported_methods(nvm_node)
        self.assertEqual(nvm_methods, ["owner_command", "open_release"])
        self.assertNotIn("silent", nvm_methods)
        self.assertNotIn("interactive", nvm_methods)
        self.assertNotIn("download", nvm_methods)

        # 4. Safe whitelist OWNER_COMMAND (uv with github_repo + release_url)
        uv_item = PackageItem(
            key="uv:uv:0.6.10",
            provider="uv",
            id="uv",
            name="uv",
            installed="0.6.10",
            available="0.6.14",
            owner="uv",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["uv", "self", "update"],
            github_repo="astral-sh/uv",
            release_url="https://github.com/astral-sh/uv/releases/tag/0.6.14",
        )
        self.assertEqual(
            compute_supported_methods(uv_item),
            ["silent", "owner_command", "github_asset", "open_release"],
        )

        # 5. WINGET_UPGRADE with and without github_repo
        wg_with_gh = PackageItem(
            key="winget:Git.Git:2.47.1",
            provider="winget",
            id="Git.Git",
            name="Git",
            installed="2.47.1",
            available="2.48.1",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            github_repo="git-for-windows/git",
            release_url="https://github.com/git-for-windows/git/releases",
        )
        self.assertEqual(
            compute_supported_methods(wg_with_gh),
            ["silent", "interactive", "download", "github_asset", "open_release"],
        )

        wg_plain = PackageItem(
            key="winget:7zip.7zip:24.08",
            provider="winget",
            id="7zip.7zip",
            name="7-Zip",
            installed="24.08",
            available="24.09",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
        )
        self.assertEqual(compute_supported_methods(wg_plain), ["silent", "interactive", "download"])

        # 6. GitHub-ahead OPEN_RELEASE (with and without underlying winget update)
        clash_with_wg = PackageItem(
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
            metadata={"winget_available": "2.2.0"},
        )
        self.assertEqual(
            compute_supported_methods(clash_with_wg),
            ["github_asset", "download", "silent", "interactive", "open_release"],
        )

        portable_gh = PackageItem(
            key="portable:standalone:magpie:0.11.1",
            provider="portable",
            id="standalone:magpie",
            name="Magpie Portable",
            installed="0.11.1",
            available="v0.11.2",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_RELEASE,
            github_repo="Blinue/Magpie",
        )
        self.assertEqual(
            compute_supported_methods(portable_gh),
            ["github_asset", "download", "open_release"],
        )

        # 7. SELF_MANAGED (Chrome) and READ_ONLY (CUDA)
        chrome = PackageItem(
            key="self:Google.Chrome:131.0",
            provider="self",
            id="Google.Chrome",
            name="Google Chrome",
            installed="131.0",
            action_kind=ActionKind.SELF_MANAGED,
            release_url="https://chromereleases.googleblog.com/",
        )
        self.assertEqual(compute_supported_methods(chrome), ["self_managed", "open_release"])

        cuda = PackageItem(
            key="cuda:Nvidia.CUDA:12.6",
            provider="cuda",
            id="Nvidia.CUDA",
            name="CUDA 12.6",
            installed="12.6",
            action_kind=ActionKind.READ_ONLY,
        )
        self.assertEqual(compute_supported_methods(cuda), ["read_only"])

        # 8. Up-to-date winget packages with GitHub bound (ClashVergeRev / PicList) & UI-bound ARP apps
        # MUST expose github_asset for pre-configuration while remaining non-updatable/non-selectable!
        clash_up_to_date = PackageItem(
            key="winget:ClashVergeRev.ClashVergeRev:2.5.10",
            provider="winget",
            id="ClashVergeRev.ClashVergeRev",
            name="Clash Verge",
            installed="2.5.10",
            source="winget",
            owner="winget",
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
            github_repo="clash-verge-rev/clash-verge-rev",
            release_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.5.10",
        )
        self.assertEqual(
            compute_supported_methods(clash_up_to_date),
            ["silent", "interactive", "download", "github_asset", "open_release"],
        )
        self.assertFalse(clash_up_to_date.updatable)
        self.assertFalse(clash_up_to_date.selectable)
        self.assertFalse(clash_up_to_date.auto_selectable)

        arp_bound_gh = PackageItem(
            key=r"winget:ARP\User\X64\CustomApp:1.0.0",
            provider="winget",
            id=r"ARP\User\X64\CustomApp",
            name="CustomApp",
            installed="1.0.0",
            status=PackageStatus.UNTRACKED,
            action_kind=ActionKind.READ_ONLY,
            github_repo="acme/custom-app",
            release_url="https://github.com/acme/custom-app/releases",
        )
        self.assertEqual(
            compute_supported_methods(arp_bound_gh),
            ["github_asset", "download", "open_release"],
        )
        self.assertFalse(arp_bound_gh.updatable)
        self.assertFalse(arp_bound_gh.selectable)
        self.assertFalse(arp_bound_gh.auto_selectable)

        # 9. Safety redlines MUST hold even when github_repo or winget source is present:
        # bundled git-lfs (owner="git"), noise, NEEDS_REVIEW, winget CUDA/JDK
        git_lfs_bundled = PackageItem(
            key="dev_env:git-lfs:3.6.1",
            provider="dev_env",
            id="git-lfs",
            name="Git LFS",
            installed="3.6.1",
            owner="git",
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
            github_repo="git-lfs/git-lfs",
            release_url="https://github.com/git-lfs/git-lfs/releases",
        )
        self.assertEqual(compute_supported_methods(git_lfs_bundled), ["read_only", "open_release"])

        noise_item = PackageItem(
            key="winget:Microsoft.WindowsAppRuntime.1.8:1.8.12",
            provider="winget",
            id="Microsoft.WindowsAppRuntime.1.8",
            name="Windows App Runtime 1.8",
            installed="1.8.12",
            source="winget",
            owner="winget",
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
            is_noise=True,
            github_repo="microsoft/WindowsAppSDK",
        )
        self.assertEqual(compute_supported_methods(noise_item), ["read_only"])

        winget_cuda = PackageItem(
            key="winget:Nvidia.CUDA:13.5",
            provider="winget",
            id="Nvidia.CUDA",
            name="NVIDIA CUDA Toolkit 13.5",
            installed="13.5",
            source="winget",
            owner="winget",
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
        )
        self.assertEqual(compute_supported_methods(winget_cuda), ["read_only"])

        winget_jdk = PackageItem(
            key="winget:Oracle.JDK.25:25.0.5",
            provider="winget",
            id="Oracle.JDK.25",
            name="Java(TM) SE Development Kit 25",
            installed="25.0.5",
            source="winget",
            owner="winget",
            status=PackageStatus.UP_TO_DATE,
            action_kind=ActionKind.READ_ONLY,
        )
        self.assertEqual(compute_supported_methods(winget_jdk), ["read_only"])

        needs_review_item = PackageItem(
            key="winget:Vendor.Inexact:< 1.8.12",
            provider="winget",
            id="Vendor.Inexact",
            name="Inexact App",
            installed="< 1.8.12",
            source="winget",
            owner="winget",
            status=PackageStatus.NEEDS_REVIEW,
            action_kind=ActionKind.READ_ONLY,
            github_repo="vendor/inexact",
            release_url="https://github.com/vendor/inexact/releases",
        )
        self.assertEqual(compute_supported_methods(needs_review_item), ["read_only", "open_release"])

    def test_resolve_preferred_method_priority_and_scan_engine_integration(self) -> None:
        wg_item = PackageItem(
            key="winget:Git.Git:2.47.1",
            provider="winget",
            id="Git.Git",
            name="Git",
            installed="2.47.1",
            available="2.48.1",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            github_repo="git-for-windows/git",
        )
        nvm_item = PackageItem(
            key="nvm:Node.js:20.17.0",
            provider="nvm",
            id="Node.js",
            name="Node.js",
            installed="20.17.0",
            available="20.19.0",
            owner="nvm",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["nvm", "install", "20.19.0"],
        )

        # Auto -> smart default (supported_methods[0])
        s_auto = AppSettings(default_update_method="auto")
        self.assertEqual(resolve_preferred_method(wg_item, s_auto), ("silent", False))
        self.assertEqual(resolve_preferred_method(nvm_item, s_auto), ("owner_command", False))

        # Global preference applies only when supported; unsafe global pref safely ignored on NVM
        s_global = AppSettings(default_update_method="interactive")
        self.assertEqual(resolve_preferred_method(wg_item, s_global), ("interactive", False))
        self.assertEqual(resolve_preferred_method(nvm_item, s_global), ("owner_command", False))

        # Per-package override takes precedence over global preference
        s_override = AppSettings(
            default_update_method="interactive",
            package_update_methods={"Git.Git": "download", "Node.js": "silent"},
        )
        self.assertEqual(resolve_preferred_method(wg_item, s_override), ("download", True))
        # Unsafe per-package override ("silent" on NVM) is rejected!
        self.assertEqual(resolve_preferred_method(nvm_item, s_override), ("owner_command", False))

        # ScanEngine.resolve_update_methods & resolve_github_asset
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with AppStorage(base_dir=root, data_dir=root) as storage:
                storage.set_default_update_method("interactive")
                storage.set_package_update_method("Git.Git", "github_asset")

                stub_asset = GitHubAsset(
                    name="Git-2.48.1-64-bit.exe",
                    download_url="https://github.com/git-for-windows/git/releases/download/v2.48.1/Git-2.48.1-64-bit.exe",
                    size=65_000_000,
                    sha256="a" * 64,
                    tag="v2.48.1",
                )

                class MockGH:
                    def resolve_windows_asset(self, item, st, token=None):
                        return stub_asset, ""

                engine = ScanEngine(storage, base_dir=root, github_enricher=MockGH())
                engine.resolve_update_methods([wg_item, nvm_item])
                self.assertEqual(wg_item.preferred_method, "github_asset")
                self.assertTrue(wg_item.method_overridden)
                self.assertEqual(nvm_item.preferred_method, "owner_command")
                self.assertFalse(nvm_item.method_overridden)

                resolved, err = engine.resolve_github_asset(wg_item)
                self.assertEqual(err, "")
                self.assertEqual(resolved, stub_asset)

    def test_execute_items_routes_all_update_methods_safely(self) -> None:
        exe_bytes = b"MZ-installer-payload" * 50
        exe_sha = hashlib.sha256(exe_bytes).hexdigest()
        zip_bytes = b"PK-portable-archive" * 40
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()

        item_silent = PackageItem(
            key="winget:App.Silent:1.0",
            provider="winget",
            id="App.Silent",
            name="SilentApp",
            installed="1.0",
            available="1.1",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            preferred_method=UpdateMethod.SILENT.value,
        )
        item_interactive = PackageItem(
            key="winget:App.Wizard:1.0",
            provider="winget",
            id="App.Wizard",
            name="WizardApp",
            installed="1.0",
            available="1.2",
            source="winget",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.WINGET_UPGRADE,
            preferred_method=UpdateMethod.INTERACTIVE.value,
        )
        item_gh_exe = PackageItem(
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
            preferred_method=UpdateMethod.GITHUB_ASSET.value,
        )
        item_gh_zip = PackageItem(
            key="portable:standalone:magpie:0.11.1",
            provider="portable",
            id="standalone:magpie",
            name="Magpie Portable",
            installed="0.11.1",
            available="v0.11.2",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_RELEASE,
            github_repo="Blinue/Magpie",
            via_github=True,
            preferred_method=UpdateMethod.GITHUB_ASSET.value,
        )
        item_dl_gh = PackageItem(
            key="portable:standalone:tool:1.0",
            provider="portable",
            id="standalone:tool",
            name="ToolDL",
            installed="1.0",
            available="v1.1",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OPEN_RELEASE,
            github_repo="acme/tool",
            via_github=True,
            preferred_method=UpdateMethod.DOWNLOAD.value,
        )
        item_nvm = PackageItem(
            key="nvm:Node.js:20.17.0",
            provider="nvm",
            id="Node.js",
            name="Node.js",
            installed="20.17.0",
            available="20.19.0",
            owner="nvm",
            status=PackageStatus.UPDATABLE,
            action_kind=ActionKind.OWNER_COMMAND,
            upgrade_command=["nvm", "install", "20.19.0"],
            preferred_method=UpdateMethod.OWNER_COMMAND.value,
        )
        item_blocked = PackageItem(
            key="winget:OtherVendor.Magpie:0.11.1",
            provider="winget",
            id="OtherVendor.Magpie",
            name="BlockedMagpie",
            installed="0.11.1",
            available="1.2.0",
            source="winget",
            status=PackageStatus.MISMATCH_BLOCKED,
            action_kind=ActionKind.WINGET_UPGRADE,
            preferred_method=UpdateMethod.SILENT.value,
        )

        executed_cmds: list[list[str]] = []
        installed_paths: list[str] = []

        def fake_stream(cmd, *, timeout=600, token=None, on_line=None):
            executed_cmds.append(cmd)
            return 0, "ok"

        def fake_gh_resolver(item, _tok):
            if item.id == "ClashVergeRev.ClashVergeRev":
                return (
                    GitHubAsset(
                        name="Clash.Verge_2.2.3_x64-setup.exe",
                        download_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.2.3/Clash.Verge_2.2.3_x64-setup.exe",
                        size=len(exe_bytes),
                        sha256=exe_sha,
                        tag="v2.2.3",
                    ),
                    "",
                )
            if item.id == "standalone:magpie":
                return (
                    GitHubAsset(
                        name="Magpie-v0.11.2-x64.zip",
                        download_url="https://github.com/Blinue/Magpie/releases/download/v0.11.2/Magpie-v0.11.2-x64.zip",
                        size=len(zip_bytes),
                        sha256=zip_sha,
                        tag="v0.11.2",
                    ),
                    "",
                )
            return (
                GitHubAsset(
                    name="Tool-1.1-x64.msi",
                    download_url="https://github.com/acme/tool/releases/download/v1.1/Tool-1.1-x64.msi",
                    size=len(exe_bytes),
                    sha256=exe_sha,
                    tag="v1.1",
                ),
                "",
            )

        def fake_opener(req, timeout=60):
            url = req.full_url
            if url.endswith(".zip"):
                return _FakeHTTPResponse([zip_bytes], headers={"Content-Length": str(len(zip_bytes))}, final_url=url)
            return _FakeHTTPResponse([exe_bytes], headers={"Content-Length": str(len(exe_bytes))}, final_url=url)

        def fake_install(path: Path, *, wait: bool = False, token=None):
            self.assertTrue(wait)
            installed_paths.append(path.name)
            return True, "安装完成"

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            events: list[ActionEvent] = []
            with mock.patch("sofc.actions.reveal_in_explorer", return_value=True) as rev_mock:
                results = execute_items(
                    [item_silent, item_interactive, item_gh_exe, item_gh_zip, item_dl_gh, item_nvm, item_blocked],
                    dest_dir=dest,
                    on_event=events.append,
                    stream_runner=fake_stream,
                    github_asset_resolver=fake_gh_resolver,
                    url_opener=fake_opener,
                    installer_fn=fake_install,
                )

            self.assertEqual(len(results), 7)
            r_silent, r_inter, r_gh_exe, r_gh_zip, r_dl, r_nvm, r_blocked = results

            # 1. silent -> winget --silent
            self.assertTrue(r_silent.ok)
            self.assertEqual(r_silent.method, "silent")
            self.assertIn("--silent", executed_cmds[0])
            self.assertIn("--disable-interactivity", executed_cmds[0])

            # 2. interactive -> winget --interactive (NO --silent / NO --disable-interactivity!)
            self.assertTrue(r_inter.ok)
            self.assertEqual(r_inter.method, "interactive")
            self.assertIn("--interactive", executed_cmds[1])
            self.assertNotIn("--silent", executed_cmds[1])
            self.assertNotIn("--disable-interactivity", executed_cmds[1])

            # 3. github_asset (.exe) -> downloaded + SHA256 verified + installed via installer_fn(wait=True)
            self.assertTrue(r_gh_exe.ok)
            self.assertEqual(r_gh_exe.method, "github_asset")
            self.assertEqual(r_gh_exe.installer_kind, "exe")
            self.assertIs(r_gh_exe.sha256_verified, True)
            self.assertEqual(installed_paths, ["Clash.Verge_2.2.3_x64-setup.exe"])
            self.assertTrue((dest / "Clash.Verge_2.2.3_x64-setup.exe").is_file())

            # 4. github_asset (.zip) -> downloaded + SHA256 verified + revealed in explorer (NOT run as exe!)
            self.assertTrue(r_gh_zip.ok)
            self.assertEqual(r_gh_zip.method, "github_asset")
            self.assertEqual(r_gh_zip.installer_kind, "zip")
            self.assertIs(r_gh_zip.sha256_verified, True)
            rev_mock.assert_called_once_with(dest / "Magpie-v0.11.2-x64.zip")

            # 5. download (GitHub asset) -> downloaded + SHA256 verified + NOT installed
            self.assertTrue(r_dl.ok)
            self.assertEqual(r_dl.method, "download")
            self.assertEqual(r_dl.installer_kind, "msi")
            self.assertIs(r_dl.sha256_verified, True)
            self.assertEqual(r_dl.downloaded_path, str(dest / "Tool-1.1-x64.msi"))

            # 6. NVM owner_command -> refuses automatic execution and includes exact command hint
            self.assertFalse(r_nvm.ok)
            self.assertEqual(r_nvm.method, "owner_command")
            self.assertIn("nvm install 20.19.0", r_nvm.message)

            # 7. MISMATCH_BLOCKED -> hard blocked, never executed
            self.assertFalse(r_blocked.ok)
            self.assertEqual(r_blocked.method, "read_only")
            self.assertEqual(len(executed_cmds), 2)

            # 8. Tampered SHA256 under github_asset MUST fail BEFORE invoking installer_fn!
            installed_paths.clear()

            def tampered_gh_resolver(item, _tok):
                return (
                    GitHubAsset(
                        name="Tampered-setup.exe",
                        download_url="https://github.com/acme/bad/releases/download/v1/Tampered-setup.exe",
                        size=len(exe_bytes),
                        sha256="0" * 64,
                    ),
                    "",
                )

            bad_res = execute_items(
                [item_gh_exe],
                dest_dir=dest,
                github_asset_resolver=tampered_gh_resolver,
                url_opener=fake_opener,
                installer_fn=fake_install,
            )
            self.assertFalse(bad_res[0].ok)
            self.assertIs(bad_res[0].sha256_verified, False)
            self.assertEqual(installed_paths, [])
            self.assertFalse((dest / "Tampered-setup.exe").exists())

            # 9. Batch method_override="download" overrides silent winget item while still blocking MISMATCH_BLOCKED
            batch_res = execute_items(
                [item_silent, item_blocked],
                method_override="download",
                dest_dir=dest,
                installer_resolver=lambda _it, _t: {
                    "url": "https://cdn.example.com/silent-1.1.exe",
                    "sha256": exe_sha,
                    "installer_type": "inno",
                },
                url_opener=fake_opener,
            )
            self.assertTrue(batch_res[0].ok)
            self.assertEqual(batch_res[0].method, "download")
            self.assertEqual(batch_res[0].installer_kind, "exe")
            self.assertFalse(batch_res[1].ok)
            self.assertEqual(batch_res[1].method, "read_only")


if __name__ == "__main__":
    unittest.main()
