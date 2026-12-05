# -*- coding: utf-8 -*-
"""Unit tests for sofc.providers.github zero-quota probing, Atom/REST caching, and enrichment."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from sofc.cache import AppStorage, StandaloneWatchEntry, WatchConfig
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    Category,
    GitHubAsset,
    PackageItem,
    PackageStatus,
)
from sofc.providers.github import (
    GitHubEnricher,
    clear_github_token_cache,
    detect_github_token,
    extract_github_repo,
    fetch_release_assets,
    fetch_release_notes_atom,
    fetch_release_notes_rest,
    parse_checksum_text,
    probe_latest_tag_302,
    select_best_windows_asset,
)


class _FakeHttpResponse:
    """Minimal context-manager HTTP response stub for mocking urllib."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self.status = status
        self.code = status
        self.headers = _CaseInsensitiveHeaders(headers or {})

    def read(self, n: int = -1) -> bytes:
        if n < 0:
            return self._body
        return self._body[:n]

    def close(self) -> None:
        pass

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class _CaseInsensitiveHeaders(dict):
    def get(self, key: str, default=None):
        low = key.lower()
        for k, v in self.items():
            if k.lower() == low:
                return v
        return default


def _make_http_error(
    url: str,
    code: int,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=_CaseInsensitiveHeaders(headers or {}),
        fp=io.BytesIO(body),
    )


class TestExtractGitHubRepo(unittest.TestCase):
    def test_valid_github_urls(self) -> None:
        cases = [
            ("https://github.com/clash-verge-rev/clash-verge-rev", "clash-verge-rev/clash-verge-rev"),
            ("https://github.com/Kuingsmile/PicList/releases/tag/v2.9.2", "Kuingsmile/PicList"),
            ("https://www.github.com/astral-sh/uv.git", "astral-sh/uv"),
            ("git+https://github.com/oven-sh/bun.git", "oven-sh/bun"),
            ("git@github.com:Blinue/Magpie.git", "Blinue/Magpie"),
            ("https://api.github.com/repos/cli/cli/releases/latest", "cli/cli"),
            ("https://raw.githubusercontent.com/jqlang/jq/master/README.md", "jqlang/jq"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(extract_github_repo(url), expected)

    def test_excluded_and_non_repo_urls(self) -> None:
        rejected = [
            "",
            "owner/repo",
            "https://example.com/owner/repo",
            "https://github.com/microsoft/winget-pkgs",
            "https://github.com/Microsoft/winget-pkgs/blob/master/manifests/a.yaml",
            "https://github.com/sponsors/someone",
            "https://github.com/topics/windows",
            "https://github.com/orgs/microsoft",
            "https://github.com/users/octocat",
            "https://github.com/settings/tokens",
            "https://github.com/marketplace/actions",
            "https://github.com/only-owner",
        ]
        for url in rejected:
            with self.subTest(url=url):
                self.assertEqual(extract_github_repo(url), "")


class TestDetectGitHubToken(unittest.TestCase):
    def setUp(self) -> None:
        clear_github_token_cache()

    def tearDown(self) -> None:
        clear_github_token_cache()

    def test_env_precedence_and_gh_cli_cache(self) -> None:
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok_primary", "GH_TOKEN": "tok_secondary"}, clear=False):
            self.assertEqual(detect_github_token(), "tok_primary")

        env_no_primary = dict(os.environ)
        env_no_primary.pop("GITHUB_TOKEN", None)
        env_no_primary["GH_TOKEN"] = "tok_gh"
        with mock.patch.dict(os.environ, env_no_primary, clear=True):
            self.assertEqual(detect_github_token(), "tok_gh")

        env_clean = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        fake_proc = mock.Mock(returncode=0, stdout=b"gho_cached_token\n")
        with (
            mock.patch.dict(os.environ, env_clean, clear=True),
            mock.patch("sofc.providers.github.subprocess.run", return_value=fake_proc) as run_mock,
        ):
            self.assertEqual(detect_github_token(), "gho_cached_token")
            self.assertEqual(detect_github_token(), "gho_cached_token")
            # Second call hits in-memory cache; gh CLI invoked only once.
            self.assertEqual(run_mock.call_count, 1)


class TestProbeLatestTag302(unittest.TestCase):
    def test_standard_302_and_url_encoded_tags(self) -> None:
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = _make_http_error(
            "https://github.com/acme/tool/releases/latest",
            302,
            headers={"Location": "https://github.com/acme/tool/releases/tag/cli%2Fv2.65.0%2Bbuild.1"},
        )
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            tag, url = probe_latest_tag_302("acme/tool")

        self.assertEqual(tag, "cli/v2.65.0+build.1")
        self.assertEqual(url, "https://github.com/acme/tool/releases/tag/cli%2Fv2.65.0%2Bbuild.1")
        # Confirm HEAD method was used
        sent_req = fake_opener.open.call_args[0][0]
        self.assertEqual(sent_req.get_method(), "HEAD")

    def test_no_formal_release_redirect_and_404_return_empty(self) -> None:
        # Repo without formal release redirects /releases/latest -> /releases (no /releases/tag/)
        opener_no_rel = mock.Mock()
        opener_no_rel.open.side_effect = _make_http_error(
            "https://github.com/acme/norel/releases/latest",
            302,
            headers={"Location": "https://github.com/acme/norel/releases"},
        )
        with mock.patch("urllib.request.build_opener", return_value=opener_no_rel):
            self.assertEqual(probe_latest_tag_302("acme/norel"), ("", ""))

        # 404 Not Found -> ("", "")
        opener_404 = mock.Mock()
        opener_404.open.side_effect = _make_http_error(
            "https://github.com/acme/missing/releases/latest",
            404,
        )
        with mock.patch("urllib.request.build_opener", return_value=opener_404):
            self.assertEqual(probe_latest_tag_302("acme/missing"), ("", ""))

    def test_repo_rename_301_followed_by_302_tag(self) -> None:
        opener = mock.Mock()
        opener.open.side_effect = [
            _make_http_error(
                "https://github.com/old/repo/releases/latest",
                301,
                headers={"Location": "https://github.com/new/repo/releases/latest"},
            ),
            _make_http_error(
                "https://github.com/new/repo/releases/latest",
                302,
                headers={"Location": "https://github.com/new/repo/releases/tag/v3.0.0"},
            ),
        ]
        with mock.patch("urllib.request.build_opener", return_value=opener):
            tag, url = probe_latest_tag_302("old/repo")
        self.assertEqual(tag, "v3.0.0")
        self.assertEqual(url, "https://github.com/new/repo/releases/tag/v3.0.0")


class TestAtomAndRestReleaseNotes(unittest.TestCase):
    SAMPLE_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Release notes from demo</title>
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.2.3</id>
    <link rel="alternate" type="text/html" href="https://github.com/acme/demo/releases/tag/v2.2.3"/>
    <title>v2.2.3</title>
    <content type="html">&lt;h2&gt;What's Changed&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Fixed &lt;code&gt;crash&lt;/code&gt; bug&lt;/li&gt;&lt;/ul&gt;</content>
  </entry>
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.2.2</id>
    <link rel="alternate" type="text/html" href="https://github.com/acme/demo/releases/tag/v2.2.2"/>
    <title>v2.2.2</title>
    <content type="html">&lt;p&gt;Older release notes&lt;/p&gt;</content>
  </entry>
</feed>
"""

    def test_fetch_release_notes_atom(self) -> None:
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(self.SAMPLE_ATOM),
        ):
            notes, url = fetch_release_notes_atom("acme/demo", target_tag="2.2.3")
        self.assertIn("What's Changed", notes)
        self.assertIn("Fixed `crash` bug", notes)
        self.assertEqual(url, "https://github.com/acme/demo/releases/tag/v2.2.3")

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(self.SAMPLE_ATOM),
        ):
            old_notes, old_url = fetch_release_notes_atom("acme/demo", target_tag="v2.2.2")
        self.assertEqual(old_notes, "Older release notes")
        self.assertEqual(old_url, "https://github.com/acme/demo/releases/tag/v2.2.2")

    def test_fetch_release_notes_rest_304_etag_renewal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                # Seed an EXPIRED cache entry with ETag so REST must send If-None-Match.
                storage.set_http_cache(
                    "gh_rest:acme/demo:latest",
                    'W/"etag-123"',
                    "v2.2.3",
                    "https://github.com/acme/demo/releases/tag/v2.2.3",
                    "Cached release body",
                    ttl_seconds=60,
                    updated_at=1000.0,
                )
                expired = storage.get_http_cache("gh_rest:acme/demo:latest", allow_expired=True)
                self.assertIsNotNone(expired)
                assert expired is not None
                self.assertFalse(expired.is_fresh)

                seen_headers: dict[str, str] = {}

                def fake_urlopen(req, timeout=12):
                    seen_headers.update(dict(req.header_items()))
                    raise _make_http_error(
                        req.full_url,
                        304,
                        headers={"ETag": 'W/"etag-123"', "X-RateLimit-Remaining": "58"},
                    )

                with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    notes, url, tag = fetch_release_notes_rest("acme/demo", storage)

                self.assertEqual(seen_headers.get("If-none-match"), 'W/"etag-123"')
                self.assertEqual(notes, "Cached release body")
                self.assertEqual(url, "https://github.com/acme/demo/releases/tag/v2.2.3")
                self.assertEqual(tag, "v2.2.3")

                # Cache TTL was refreshed via touch_http_cache -> now fresh!
                refreshed = storage.get_http_cache("gh_rest:acme/demo:latest", allow_expired=False)
                self.assertIsNotNone(refreshed)
                assert refreshed is not None
                self.assertTrue(refreshed.is_fresh)
            finally:
                storage.close()

    def test_fetch_release_notes_rest_403_degrades_to_atom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                def fake_urlopen(req, timeout=12):
                    if "api.github.com" in req.full_url:
                        raise _make_http_error(
                            req.full_url,
                            403,
                            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"},
                        )
                    if req.full_url.endswith("/releases.atom"):
                        return _FakeHttpResponse(self.SAMPLE_ATOM)
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    notes, url, tag = fetch_release_notes_rest("acme/demo", storage)

                self.assertIn("What's Changed", notes)
                self.assertEqual(url, "https://github.com/acme/demo/releases/tag/v2.2.3")
                self.assertEqual(tag, "v2.2.3")
            finally:
                storage.close()


class TestGitHubEnricher(unittest.TestCase):
    def test_explicit_mapping_prefers_github_at_equal_or_later_winget_version(self) -> None:
        from sofc.cache import AppSettings
        from sofc.providers import ScanEngine

        with tempfile.TemporaryDirectory() as tmp:
            with AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage:
                # Like ARP/WinGet, some inputs normalize identifier casing differently.
                watch = WatchConfig(repo_map={"winget:ClashVergeRev.ClashVergeRev": "clash-verge-rev/clash-verge-rev"})
                enricher = GitHubEnricher()
                tag = "v2.5.10"
                url = f"https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/{tag}"
                for winget_version in ("2.5.10", "2.5.11"):
                    with self.subTest(winget_version=winget_version):
                        item = PackageItem(key="", provider="winget", id="clashvergerev.clashvergerev",
                            name="Clash Verge", installed="2.5.0", available=winget_version,
                            source="winget", action_kind=ActionKind.WINGET_UPGRADE, status=PackageStatus.UPDATABLE)
                        with mock.patch("sofc.providers.github.probe_latest_tag_302", return_value=(tag, url)):
                            enricher.enrich_items([item], watch, storage)
                        ScanEngine(storage).resolve_update_methods([item], settings=AppSettings())
                        self.assertEqual(item.available, tag)
                        self.assertEqual(item.release_url, url)
                        self.assertTrue(item.metadata["github_preferred"])
                        self.assertEqual(item.metadata["winget_available"], winget_version)
                        self.assertEqual(item.preferred_method, "github_asset")
                        self.assertIn("silent", item.supported_methods)

    def test_bound_github_download_does_not_fall_back_to_winget(self) -> None:
        from sofc.actions import _resolve_download_source

        item = PackageItem(key="", provider="winget", id="ClashVergeRev.ClashVergeRev",
            name="Clash Verge", installed="2.5.0", available="v2.5.10",
            source="winget", action_kind=ActionKind.OPEN_RELEASE,
            github_repo="clash-verge-rev/clash-verge-rev", via_github=True,
            metadata={"github_preferred": True})
        gh_asset = GitHubAsset(name="Clash.Verge_x64-setup.exe",
            download_url="https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.5.10/setup.exe")
        with mock.patch("sofc.actions._default_installer_resolver") as winget:
            result = _resolve_download_source(item, github_asset_resolver=lambda item, token: (gh_asset, ""))
            self.assertEqual(result["source"], "github")
            self.assertEqual(result["url"], gh_asset.download_url)
            no_asset = _resolve_download_source(item, github_asset_resolver=lambda item, token: (None, "no asset"))
            self.assertEqual(no_asset["url"], "")
            self.assertEqual(no_asset["error"], "no asset")
            winget.assert_not_called()

    def test_similar_name_alone_does_not_guess_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with AppStorage(base_dir=Path(tmp), data_dir=Path(tmp)) as storage:
                item = PackageItem(key="", provider="winget", id="Unrelated.Clash", name="Clash Verge",
                    installed="1.0", available="2.0", source="winget")
                self.assertEqual(GitHubEnricher().discover_repo(item, storage), "")

    def test_discover_repo_priority_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                enricher = GitHubEnricher()
                watch = WatchConfig(repo_map={"winget:Acme.One": "watch-owner/watch-repo"})
                item1 = PackageItem(
                    key="winget:Acme.One:1.0",
                    provider="winget",
                    id="Acme.One",
                    name="One",
                    installed="1.0",
                    github_repo="field-owner/field-repo",
                )
                self.assertEqual(enricher.discover_repo(item1, storage, watch=watch), "watch-owner/watch-repo")

                # Cache takes priority over item metadata
                item2 = PackageItem(
                    key="winget:Acme.Two:1.0",
                    provider="winget",
                    id="Acme.Two",
                    name="Two",
                    installed="1.0",
                    metadata={"homepage": "https://github.com/meta-owner/meta-repo"},
                )
                storage.set_discovered_repo(item2.key, "cached-owner/cached-repo")
                self.assertEqual(enricher.discover_repo(item2, storage, watch=WatchConfig()), "cached-owner/cached-repo")

                # Falls back to metadata url_info_about and persists to discovered_repos
                item3 = PackageItem(
                    key="winget:Acme.Three:1.0",
                    provider="winget",
                    id="Acme.Three",
                    name="Three",
                    installed="1.0",
                    metadata={"url_info_about": "https://github.com/arp-owner/arp-repo"},
                )
                self.assertEqual(enricher.discover_repo(item3, storage, watch=WatchConfig()), "arp-owner/arp-repo")
                self.assertEqual(storage.get_discovered_repo(item3.key), "arp-owner/arp-repo")
            finally:
                storage.close()

    def test_enrich_items_preserves_mismatch_blocked_and_unknown_and_dedups_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                watch = WatchConfig(
                    repo_map={
                        "winget:ClashVergeRev.ClashVergeRev": "clash-verge-rev/clash-verge-rev",
                        "winget:OtherVendor.Magpie": "Blinue/Magpie",
                        "winget:Vendor.UnknownApp": "acme/unknown-app",
                    }
                )
                blocked = PackageItem(
                    key="winget:OtherVendor.Magpie:0.11.1",
                    provider="winget",
                    id="OtherVendor.Magpie",
                    name="Magpie",
                    installed="0.11.1",
                    available="1.2.0",
                    source="winget",
                    status=PackageStatus.MISMATCH_BLOCKED,
                    action_kind=ActionKind.READ_ONLY,
                    status_detail="Publisher 冲突：已拦截",
                )
                unknown = PackageItem(
                    key="winget:Vendor.UnknownApp:unknown",
                    provider="winget",
                    id="Vendor.UnknownApp",
                    name="UnknownApp",
                    installed="Unknown",
                    source="winget",
                    status=PackageStatus.NEEDS_REVIEW,
                    action_kind=ActionKind.READ_ONLY,
                )
                clash_a = PackageItem(
                    key="winget:ClashVergeRev.ClashVergeRev:2.1.1",
                    provider="winget",
                    id="ClashVergeRev.ClashVergeRev",
                    name="Clash Verge",
                    installed="2.1.1",
                    available="2.2.0",
                    source="winget",
                    status=PackageStatus.UPDATABLE,
                    action_kind=ActionKind.WINGET_UPGRADE,
                )
                clash_b = PackageItem(
                    key="winget:ClashVergeRev.ClashVergeRev:2.1.0",
                    provider="winget",
                    id="ClashVergeRev.ClashVergeRev",
                    name="Clash Verge (Old)",
                    installed="2.1.0",
                    source="winget",
                    status=PackageStatus.UP_TO_DATE,
                    action_kind=ActionKind.READ_ONLY,
                )
                covered = PackageItem(
                    key="winget:Acme.Covered:1.0.0",
                    provider="winget",
                    id="Acme.Covered",
                    name="Covered",
                    installed="1.0.0",
                    metadata={"homepage": "https://github.com/acme/covered"},
                    available="1.2.0",
                    source="winget",
                    status=PackageStatus.UPDATABLE,
                    action_kind=ActionKind.WINGET_UPGRADE,
                )

                probed_repos: list[str] = []

                def fake_probe(repo: str, timeout: int = 12):
                    probed_repos.append(repo)
                    if repo == "clash-verge-rev/clash-verge-rev":
                        return "v2.2.3", "https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.2.3"
                    if repo == "acme/covered":
                        return "v1.2.0", "https://github.com/acme/covered/releases/tag/v1.2.0"
                    raise AssertionError(f"Should not probe blocked/unknown repo: {repo}")

                enricher = GitHubEnricher(ttl_seconds=1200, max_workers=4)
                items = [blocked, unknown, clash_a, clash_b, covered]
                with mock.patch("sofc.providers.github.probe_latest_tag_302", side_effect=fake_probe):
                    warnings = enricher.enrich_items(items, watch, storage)

                self.assertEqual(warnings, [])
                # Blocked and Unknown items untouched and NEVER probed
                self.assertEqual(blocked.status, PackageStatus.MISMATCH_BLOCKED)
                self.assertEqual(blocked.action_kind, ActionKind.READ_ONLY)
                self.assertEqual(blocked.available, "1.2.0")
                self.assertEqual(unknown.status, PackageStatus.NEEDS_REVIEW)
                self.assertEqual(unknown.available, "")

                # Duplicate repo probed only ONCE
                self.assertEqual(probed_repos.count("clash-verge-rev/clash-verge-rev"), 1)
                self.assertEqual(len(probed_repos), 2)

                # Clash Verge updated via GitHub since v2.2.3 > winget's 2.2.0
                self.assertEqual(clash_a.available, "v2.2.3")
                self.assertTrue(clash_a.via_github)
                self.assertEqual(clash_a.action_kind, ActionKind.OPEN_RELEASE)
                self.assertEqual(clash_b.available, "v2.2.3")
                self.assertEqual(clash_b.status, PackageStatus.UPDATABLE)

                # Covered item stays WINGET_UPGRADE because winget already has 1.2.0 >= v1.2.0
                self.assertEqual(covered.available, "1.2.0")
                self.assertFalse(covered.via_github)
                self.assertEqual(covered.action_kind, ActionKind.WINGET_UPGRADE)

                # Second enrich within TTL uses SQLite cache -> ZERO probes!
                probed_repos.clear()
                with mock.patch("sofc.providers.github.probe_latest_tag_302", side_effect=fake_probe):
                    enricher.enrich_items(items, watch, storage)
                self.assertEqual(probed_repos, [])
            finally:
                storage.close()

    def test_scan_standalone_watches_pe_and_version_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = AppStorage(base_dir=tmp_path, data_dir=tmp_path)
            fake_exe = tmp_path / "Magpie.exe"
            fake_exe.write_bytes(b"MZ")
            try:
                watch = WatchConfig(
                    standalone=[
                        StandaloneWatchEntry(
                            key="standalone:magpie",
                            name="Magpie Portable",
                            repo="Blinue/Magpie",
                            exe=str(fake_exe),
                            category="desktop",
                        ),
                        StandaloneWatchEntry(
                            key="standalone:cli",
                            name="MyCLI",
                            repo="acme/mycli",
                            version_cmd=["mycli", "--version"],
                            version_regex=r"mycli\s+v?(\d+\.\d+\.\d+)",
                            category="cli_tool",
                        ),
                        StandaloneWatchEntry(
                            key="standalone:missing",
                            name="MissingApp",
                            repo="acme/missing",
                            exe=str(tmp_path / "does_not_exist.exe"),
                        ),
                    ]
                )

                def fake_probe(repo: str, timeout: int = 12):
                    if repo == "Blinue/Magpie":
                        return "v0.11.2", "https://github.com/Blinue/Magpie/releases/tag/v0.11.2"
                    if repo == "acme/mycli":
                        return "v1.4.0", "https://github.com/acme/mycli/releases/tag/v1.4.0"
                    return "v2.0.0", "https://github.com/acme/missing/releases/tag/v2.0.0"

                enricher = GitHubEnricher()
                with (
                    mock.patch("sofc.providers.winget.read_pe_version_info", return_value=("0.11.1", "Blinue")),
                    mock.patch(
                        "sofc.providers.winget.run_command_cancellable",
                        return_value=(0, "mycli v1.4.0\n", ""),
                    ),
                    mock.patch("sofc.providers.github.probe_latest_tag_302", side_effect=fake_probe),
                ):
                    results = enricher.scan_standalone_watches(watch, storage)

                self.assertEqual(len(results), 3)
                magpie, mycli, missing = results

                self.assertEqual(magpie.provider, "portable")
                self.assertEqual(magpie.installed, "0.11.1")
                self.assertEqual(magpie.available, "v0.11.2")
                self.assertEqual(magpie.status, PackageStatus.UPDATABLE)
                self.assertEqual(magpie.action_kind, ActionKind.OPEN_RELEASE)
                self.assertEqual(magpie.publisher, "Blinue")

                self.assertEqual(mycli.provider, "portable")
                self.assertEqual(mycli.category, Category.CLI_TOOL)
                self.assertEqual(mycli.installed, "1.4.0")
                self.assertEqual(mycli.status, PackageStatus.UP_TO_DATE)

                self.assertEqual(missing.status, PackageStatus.NEEDS_REVIEW)
                self.assertFalse(missing.updatable)
            finally:
                storage.close()

    def test_fetch_notes_caches_in_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                enricher = GitHubEnricher(auth_token="")
                payload = json.dumps(
                    {
                        "tag_name": "v1.5.0",
                        "html_url": "https://github.com/acme/demo/releases/tag/v1.5.0",
                        "body": "## Release 1.5.0\n- Great feature",
                    }
                ).encode("utf-8")

                with mock.patch(
                    "urllib.request.urlopen",
                    return_value=_FakeHttpResponse(payload, headers={"ETag": '"e1"'}),
                ) as open_mock:
                    first = enricher.fetch_notes("acme/demo", storage, target_tag="v1.5.0")
                    second = enricher.fetch_notes("acme/demo", storage, target_tag="v1.5.0")

                self.assertEqual(open_mock.call_count, 1)
                self.assertIn("Great feature", first.text)
                self.assertEqual(second.text, first.text)
                self.assertEqual(second.source, "cache")
            finally:
                storage.close()

    def test_enrich_items_respects_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                token = CancellationToken()
                token.cancel()
                enricher = GitHubEnricher()
                with self.assertRaises(CancelledError):
                    enricher.enrich_items([], WatchConfig(), storage, token=token)
            finally:
                storage.close()


class TestGitHubReleaseAssetsAndChecksums(unittest.TestCase):
    @staticmethod
    def _asset(name: str, *, size: int = 10_000_000, sha256: str = "", tag: str = "v1.0.0") -> GitHubAsset:
        return GitHubAsset(
            name=name,
            download_url=f"https://github.com/acme/app/releases/download/{tag}/{name}",
            size=size,
            sha256=sha256,
            tag=tag,
        )

    def test_parse_checksum_text_all_formats(self) -> None:
        h1 = "a" * 64
        h2 = "b" * 64
        h3 = "c" * 64
        sha512_hex = "d" * 128

        # GNU SHA256SUMS / checksums.txt with binary '*' prefix and './' path
        gnu_text = (
            f"{h1}  Clash.Verge_2.2.3_x64-setup.exe\n"
            f"{h2} *./nvm-setup.exe\n"
            f"{sha512_hex}  Clash.Verge_2.2.3_x64-setup.exe\n"
        )
        self.assertEqual(parse_checksum_text(gnu_text, "Clash.Verge_2.2.3_x64-setup.exe"), h1)
        self.assertEqual(parse_checksum_text(gnu_text, "nvm-setup.exe"), h2)
        self.assertEqual(parse_checksum_text(gnu_text, "other.exe"), "")

        # BSD format
        bsd_text = f"SHA256 (uv-x86_64-pc-windows-msvc.zip) = {h3.upper()}\n"
        self.assertEqual(parse_checksum_text(bsd_text, "uv-x86_64-pc-windows-msvc.zip"), h3)

        # Single-file bare *.sha256
        self.assertEqual(parse_checksum_text(f"  {h1}\n", "anything.exe"), h1)

        # latest.yml with base64 sha512 MUST be skipped; 64-hex sha256 extracted when present
        yml_sha512_only = (
            "version: 2.9.2\n"
            "files:\n"
            "  - url: PicList-Setup-2.9.2-x64.exe\n"
            "    sha512: 47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=+\n"
            "path: PicList-Setup-2.9.2-x64.exe\n"
            "sha512: 47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=+\n"
        )
        self.assertEqual(parse_checksum_text(yml_sha512_only, "PicList-Setup-2.9.2-x64.exe"), "")

        yml_with_sha256 = (
            "version: 2.9.2\n"
            "files:\n"
            "  - url: PicList-Setup-2.9.2-x64.exe\n"
            f"    sha256: {h2}\n"
        )
        self.assertEqual(parse_checksum_text(yml_with_sha256, "PicList-Setup-2.9.2-x64.exe"), h2)

    def test_select_best_windows_asset_real_world_repos(self) -> None:
        # 1. Clash Verge Rev (x64 setup.exe > msi > portable.zip; arm64; prefer_portable; excludes dmg/AppImage/deb/sig/nsis.zip)
        clash_assets = [
            self._asset("Clash.Verge_2.2.3_aarch64.dmg"),
            self._asset("Clash.Verge_2.2.3_amd64.AppImage"),
            self._asset("Clash.Verge_2.2.3_amd64.deb"),
            self._asset("Clash.Verge_2.2.3_x64-setup.exe.sig", size=256),
            self._asset("Clash.Verge_2.2.3_x64-setup.nsis.zip"),
            self._asset("Clash.Verge_2.2.3_x64_portable.zip"),
            self._asset("Clash.Verge_2.2.3_x64_en-US.msi"),
            self._asset("Clash.Verge_2.2.3_x64-setup.exe"),
            self._asset("Clash.Verge_2.2.3_arm64-setup.exe"),
            self._asset("SHA256SUMS.txt", size=1024),
        ]
        best, chk = select_best_windows_asset(clash_assets, arch="x64", prefer_portable=False)
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.name, "Clash.Verge_2.2.3_x64-setup.exe")
        self.assertIsNotNone(chk)
        assert chk is not None
        self.assertEqual(chk.name, "SHA256SUMS.txt")

        best_port, _ = select_best_windows_asset(clash_assets, arch="x64", prefer_portable=True)
        self.assertIsNotNone(best_port)
        assert best_port is not None
        self.assertEqual(best_port.name, "Clash.Verge_2.2.3_x64_portable.zip")

        best_arm, _ = select_best_windows_asset(clash_assets, arch="arm64", prefer_portable=False)
        self.assertIsNotNone(best_arm)
        assert best_arm is not None
        self.assertEqual(best_arm.name, "Clash.Verge_2.2.3_arm64-setup.exe")

        # 2. PicList (excludes .blockmap, ia32, arm64, dmg, AppImage)
        piclist_assets = [
            self._asset("PicList-Setup-2.9.2-x64.exe.blockmap", size=65536),
            self._asset("PicList-Setup-2.9.2-ia32.exe"),
            self._asset("PicList-Setup-2.9.2-arm64.exe"),
            self._asset("PicList-2.9.2-x64.dmg"),
            self._asset("PicList-2.9.2.AppImage"),
            self._asset("PicList-Setup-2.9.2-x64.exe"),
            self._asset("latest.yml", size=512),
        ]
        pic_best, pic_chk = select_best_windows_asset(piclist_assets, arch="x64")
        self.assertIsNotNone(pic_best)
        assert pic_best is not None
        self.assertEqual(pic_best.name, "PicList-Setup-2.9.2-x64.exe")
        self.assertIsNotNone(pic_chk)
        assert pic_chk is not None
        self.assertEqual(pic_chk.name, "latest.yml")

        # 3. NVM-Windows (arch-neutral nvm-setup.exe + checksums.txt)
        nvm_assets = [
            self._asset("nvm-update.zip"),
            self._asset("nvm-noinstall.zip"),
            self._asset("nvm-setup.zip"),
            self._asset("nvm-setup.exe"),
            self._asset("checksums.txt", size=512),
        ]
        nvm_best, nvm_chk = select_best_windows_asset(nvm_assets, arch="x64")
        self.assertIsNotNone(nvm_best)
        assert nvm_best is not None
        self.assertEqual(nvm_best.name, "nvm-setup.exe")
        self.assertIsNotNone(nvm_chk)
        assert nvm_chk is not None
        self.assertEqual(nvm_chk.name, "checksums.txt")

        # 4. uv (Windows zip only + sidecar .sha256, excludes Linux/macOS/arm64/i686)
        uv_assets = [
            self._asset("uv-x86_64-unknown-linux-gnu.tar.gz"),
            self._asset("uv-aarch64-apple-darwin.tar.gz"),
            self._asset("uv-i686-pc-windows-msvc.zip"),
            self._asset("uv-aarch64-pc-windows-msvc.zip"),
            self._asset("uv-aarch64-pc-windows-msvc.zip.sha256", size=128),
            self._asset("uv-x86_64-pc-windows-msvc.zip"),
            self._asset("uv-x86_64-pc-windows-msvc.zip.sha256", size=128),
            self._asset("source.tar.gz"),
        ]
        uv_best, uv_chk = select_best_windows_asset(uv_assets, arch="x64")
        self.assertIsNotNone(uv_best)
        assert uv_best is not None
        self.assertEqual(uv_best.name, "uv-x86_64-pc-windows-msvc.zip")
        self.assertIsNotNone(uv_chk)
        assert uv_chk is not None
        self.assertEqual(uv_chk.name, "uv-x86_64-pc-windows-msvc.zip.sha256")

        uv_arm, uv_arm_chk = select_best_windows_asset(uv_assets, arch="arm64")
        self.assertIsNotNone(uv_arm)
        assert uv_arm is not None
        self.assertEqual(uv_arm.name, "uv-aarch64-pc-windows-msvc.zip")
        self.assertIsNotNone(uv_arm_chk)
        assert uv_arm_chk is not None
        self.assertEqual(uv_arm_chk.name, "uv-aarch64-pc-windows-msvc.zip.sha256")

        # 5. Version ".386." is NOT misclassified as 32-bit 386; non-Windows-only returns (None, None)
        ver386_best, _ = select_best_windows_asset(
            [self._asset("MyApp-1.2.386-setup.exe"), self._asset("MyApp-linux-amd64.tar.gz")],
            arch="x64",
        )
        self.assertIsNotNone(ver386_best)
        assert ver386_best is not None
        self.assertEqual(ver386_best.name, "MyApp-1.2.386-setup.exe")

        none_best, none_chk = select_best_windows_asset(
            [self._asset("tool-linux-amd64.tar.gz"), self._asset("tool-darwin-arm64.dmg")],
            arch="x64",
        )
        self.assertIsNone(none_best)
        self.assertIsNone(none_chk)

    def test_fetch_release_assets_rest_digest_cache_etag_and_expanded_html_fallback(self) -> None:
        digest_hex = "e" * 64
        rest_payload = json.dumps(
            {
                "tag_name": "v2.2.3",
                "html_url": "https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.2.3",
                "assets": [
                    {
                        "name": "Clash.Verge_2.2.3_x64-setup.exe",
                        "browser_download_url": "https://github.com/clash-verge-rev/clash-verge-rev/releases/download/v2.2.3/Clash.Verge_2.2.3_x64-setup.exe",
                        "size": 19_200_000,
                        "content_type": "application/octet-stream",
                        "digest": f"sha256:{digest_hex}",
                    }
                ],
            }
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                # 1. REST 200 reads 2025+ `digest` field and caches for 20 min
                with mock.patch(
                    "urllib.request.urlopen",
                    return_value=_FakeHttpResponse(rest_payload, headers={"ETag": '"assets-v1"'}),
                ) as open_mock:
                    assets1, tag1 = fetch_release_assets("clash-verge-rev/clash-verge-rev", storage, target_tag="v2.2.3")
                    assets2, tag2 = fetch_release_assets("clash-verge-rev/clash-verge-rev", storage, target_tag="v2.2.3")

                self.assertEqual(open_mock.call_count, 1)
                self.assertEqual(tag1, "v2.2.3")
                self.assertEqual(tag2, "v2.2.3")
                self.assertEqual(len(assets1), 1)
                self.assertEqual(assets1[0].sha256, digest_hex)
                self.assertEqual(assets2[0].name, "Clash.Verge_2.2.3_x64-setup.exe")

                # 2. HTTP 403 rate limit degrades to zero-quota `expanded_assets` HTML fragment!
                expanded_html = (
                    '<ul>'
                    '<li class="Box-row">'
                    '<a href="/Kuingsmile/PicList/releases/download/v2.9.2/PicList-Setup-2.9.2-x64.exe">'
                    '<span>PicList-Setup-2.9.2-x64.exe</span></a>'
                    '<span class="color-fg-muted">82.5 MB</span>'
                    '</li>'
                    '<li class="Box-row">'
                    '<a href="/Kuingsmile/PicList/releases/download/v2.9.2/SHA256SUMS.txt">'
                    '<span>SHA256SUMS.txt</span></a>'
                    '<span>1.2 KB</span>'
                    '</li>'
                    '</ul>'
                ).encode("utf-8")

                def fake_403_then_html(req, timeout=12):
                    if "api.github.com" in req.full_url:
                        raise _make_http_error(
                            req.full_url,
                            403,
                            headers={"X-RateLimit-Remaining": "0"},
                        )
                    if "/releases/expanded_assets/v2.9.2" in req.full_url:
                        return _FakeHttpResponse(expanded_html)
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with (
                    mock.patch("urllib.request.urlopen", side_effect=fake_403_then_html),
                    mock.patch(
                        "sofc.providers.github.probe_latest_tag_302",
                        return_value=("v2.9.2", "https://github.com/Kuingsmile/PicList/releases/tag/v2.9.2"),
                    ),
                ):
                    fb_assets, fb_tag = fetch_release_assets("Kuingsmile/PicList", storage)

                self.assertEqual(fb_tag, "v2.9.2")
                self.assertEqual(len(fb_assets), 2)
                self.assertEqual(fb_assets[0].name, "PicList-Setup-2.9.2-x64.exe")
                self.assertEqual(
                    fb_assets[0].download_url,
                    "https://github.com/Kuingsmile/PicList/releases/download/v2.9.2/PicList-Setup-2.9.2-x64.exe",
                )
                self.assertGreater(fb_assets[0].size, 80 * 1024 * 1024)
                self.assertEqual(fb_assets[1].name, "SHA256SUMS.txt")
            finally:
                storage.close()

    def test_enricher_resolve_windows_asset_fetches_sidecar_checksum_and_blocks_mismatch(self) -> None:
        expected_sha = "f" * 64
        rest_payload = json.dumps(
            {
                "tag_name": "v2.9.2",
                "html_url": "https://github.com/Kuingsmile/PicList/releases/tag/v2.9.2",
                "assets": [
                    {
                        "name": "PicList-Setup-2.9.2-x64.exe",
                        "browser_download_url": "https://github.com/Kuingsmile/PicList/releases/download/v2.9.2/PicList-Setup-2.9.2-x64.exe",
                        "size": 86_000_000,
                        "content_type": "application/octet-stream",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/Kuingsmile/PicList/releases/download/v2.9.2/SHA256SUMS.txt",
                        "size": 128,
                        "content_type": "text/plain",
                    },
                ],
            }
        ).encode("utf-8")
        checksum_bytes = f"{expected_sha}  PicList-Setup-2.9.2-x64.exe\n".encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            storage = AppStorage(base_dir=Path(tmp), data_dir=Path(tmp))
            try:
                enricher = GitHubEnricher(auth_token="")
                item = PackageItem(
                    key="winget:Kuingsmile.PicList:2.8.0",
                    provider="winget",
                    id="Kuingsmile.PicList",
                    name="PicList",
                    installed="2.8.0",
                    available="v2.9.2",
                    status=PackageStatus.UPDATABLE,
                    action_kind=ActionKind.OPEN_RELEASE,
                    github_repo="Kuingsmile/PicList",
                    via_github=True,
                )

                def fake_urlopen(req, timeout=12):
                    if "api.github.com" in req.full_url:
                        return _FakeHttpResponse(rest_payload)
                    if req.full_url.endswith("SHA256SUMS.txt"):
                        return _FakeHttpResponse(checksum_bytes)
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    asset, err = enricher.resolve_windows_asset(item, storage, arch="x64")

                self.assertEqual(err, "")
                self.assertIsNotNone(asset)
                assert asset is not None
                self.assertEqual(asset.name, "PicList-Setup-2.9.2-x64.exe")
                self.assertEqual(asset.sha256, expected_sha)
                self.assertEqual(item.github_asset_name, "PicList-Setup-2.9.2-x64.exe")

                # Hard block for MISMATCH_BLOCKED
                blocked = PackageItem(
                    key="winget:OtherVendor.Magpie:0.11.1",
                    provider="winget",
                    id="OtherVendor.Magpie",
                    name="Magpie",
                    installed="0.11.1",
                    status=PackageStatus.MISMATCH_BLOCKED,
                    action_kind=ActionKind.READ_ONLY,
                    github_repo="Blinue/Magpie",
                )
                b_asset, b_err = enricher.resolve_windows_asset(blocked, storage)
                self.assertIsNone(b_asset)
                self.assertTrue(bool(b_err))
            finally:
                storage.close()


if __name__ == "__main__":
    unittest.main()
