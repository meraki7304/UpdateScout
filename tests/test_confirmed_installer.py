"""Regression tests for version- and variant-bound update actions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from sofc import actions
from sofc.cache import AppStorage
from sofc.models import ActionKind, GitHubAsset, PackageItem, PackageStatus
from sofc.providers import ScanEngine
from sofc.providers.github import GitHubEnricher
from sofc.providers.winget import WinGetProvider


def package(**overrides):
    data = dict(key="winget:Example.App:4.0", provider="winget", source="winget",
                id="Example.App", name="Example", installed="4.0", available="5.0",
                status=PackageStatus.UPDATABLE, action_kind=ActionKind.WINGET_UPGRADE,
                github_repo="example/app")
    return PackageItem(**(data | overrides))


def asset(name, tag="v5.0"):
    return GitHubAsset(name, f"https://github.com/example/app/releases/download/{tag}/{name}", tag=tag)


class ConfirmedInstallerTests(TestCase):
    def test_winget_show_is_bound_to_version_scope_arch_and_type(self):
        item = package(metadata={"installed_scope": "user", "installed_architecture": "x86",
                                 "installed_installer_type": "msi"})
        provider = WinGetProvider()
        response = ("Version: 5.0\nScope: user\nArchitecture: x86\n"
                    "Installer Type: msi\nInstaller URL: https://example.com/app5.msi\n"
                    f"Installer SHA256: {'a' * 64}\n")
        with mock.patch.object(provider, "_run_winget", return_value=(0, response, "")) as run:
            info = provider.fetch_installer_info(item)
        args = run.call_args.args[0]
        for k, v in (("--source", "winget"), ("--version", "5.0"), ("--scope", "user"),
                     ("--architecture", "x86"), ("--installer-type", "msi")):
            self.assertEqual(args[args.index(k) + 1], v)
        self.assertEqual(info["sha256"], "a" * 64)
        with mock.patch.object(provider, "_run_winget",
                               return_value=(0, response.replace("Version: 5.0", "Version: 6.0"), "")):
            self.assertFalse(provider.fetch_installer_info(item)["url"])

    def test_winget_action_pins_preview_and_rejects_other_source_version(self):
        def run(*_args, **_kwargs):
            return 0, "done"
        runner = mock.create_autospec(run, side_effect=run)
        item = package(metadata={"installed_scope": "user"})
        self.assertTrue(actions.execute_items([item], method_override="silent", stream_runner=runner)[0].ok)
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--version") + 1], "5.0")
        self.assertEqual(cmd[cmd.index("--source") + 1], "winget")
        self.assertEqual(cmd[cmd.index("--scope") + 1], "user")
        runner.reset_mock()
        item = package(via_github=True, action_kind=ActionKind.OPEN_RELEASE,
                       available="v6.0", metadata={"winget_available": "5.0"})
        with mock.patch("sofc.actions._resolve_github_asset_default") as fallback:
            result = actions.execute_items([item], method_override="silent", stream_runner=runner)[0]
        self.assertFalse(result.ok)
        runner.assert_not_called()
        fallback.assert_not_called()

    def test_failed_winget_lookup_does_not_switch_to_github(self):
        with mock.patch("sofc.actions._default_installer_resolver", return_value={}), \
             mock.patch("sofc.actions._resolve_github_asset_default") as fallback:
            info = actions._resolve_download_source(package())
        self.assertFalse(info.get("url"))
        fallback.assert_not_called()

    def test_old_github_release_cannot_replace_displayed_target(self):
        item = package(metadata={"github_tag": "v3.0"})
        old = asset("App-x64.exe", "v3.0")
        with TemporaryDirectory() as tmp, AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage, \
             mock.patch("sofc.providers.github.fetch_release_assets",
                        side_effect=[([], "5.0"), ([old], "v3.0")]) as fetch:
            resolved, _ = GitHubEnricher(auth_token="").resolve_windows_asset(item, storage, arch="x64")
        self.assertIsNone(resolved)
        self.assertEqual(fetch.call_args_list[0].kwargs["target_tag"], "5.0")

    def test_exact_manifest_beats_shorter_asset_but_ambiguous_variants_stop(self):
        item = package(via_github=True, metadata={"github_tag": "v5.0", "installed_scope": "user"})
        user = asset("App-current-user-x64.exe")
        machine = asset("App-x64.exe")
        official = {"url": user.download_url, "sha256": "a" * 64}
        with TemporaryDirectory() as tmp, AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage, \
             mock.patch("sofc.providers.github.fetch_release_assets", return_value=([user, machine], "v5.0")), \
             mock.patch.object(WinGetProvider, "fetch_installer_info", return_value=official) as manifest:
            gh = GitHubEnricher(auth_token="")
            chosen, _ = gh.resolve_windows_asset(item, storage, arch="x64")
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen.download_url, user.download_url)
            self.assertEqual(chosen.sha256, official["sha256"])
            self.assertEqual(manifest.call_args.kwargs["target_version"], "5.0")
            manifest.return_value = {}
            self.assertIsNone(gh.resolve_windows_asset(item, storage, arch="x64")[0])
            item.metadata.pop("installed_scope")
            self.assertIsNone(gh.resolve_windows_asset(item, storage, arch="x64")[0])

    def test_second_scan_keeps_direct_manifest_provenance_without_local_publisher(self):
        class EmptyDev:
            def scan(self, *_args, **_kwargs):
                return [], []

        show = ("Publisher: Example Inc.\n"
                "Installer URL: https://github.com/example/app/releases/download/v5.0/setup.exe\n")
        with TemporaryDirectory() as tmp, AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage:
            provider = WinGetProvider()
            engine = ScanEngine(storage, base_dir=Path(tmp), winget_provider=provider, dev_provider=EmptyDev(),
                                github_enricher=GitHubEnricher(auth_token=""))
            items = [package(github_repo=""), package(github_repo="")]
            with mock.patch.object(provider, "scan", side_effect=[([item], []) for item in items]), \
                 mock.patch.object(provider, "_run_winget", return_value=(0, show, "")) as show_call, \
                 mock.patch("sofc.providers.github.probe_latest_tag_302",
                            return_value=("v5.0", "https://github.com/example/app/releases/tag/v5.0")):
                first = engine.scan().items[0]
                second = engine.scan().items[0]
            self.assertEqual(first.preferred_method, "github_asset")
            self.assertEqual(second.preferred_method, "github_asset")
            self.assertEqual(second.metadata.get("github_manifest_installer_repo"), "example/app")
            show_call.assert_called_once()
