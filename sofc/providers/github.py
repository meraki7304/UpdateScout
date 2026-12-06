# -*- coding: utf-8 -*-
"""Zero-quota GitHub release probing, Atom/REST notes fetching, and enrichment.

All upstream version checks default to `HEAD /releases/latest` (302 redirect
inspection — zero GitHub REST API quota consumed) backed by SQLite TTL cache.
Release notes use conditional REST (`If-None-Match` / `304 Not Modified`) with
automatic fallback to zero-quota `releases.atom` when rate-limited (403/429).
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from sofc.cache import AppStorage, StandaloneWatchEntry, WatchConfig
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    Category,
    GitHubAsset,
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    make_package_key,
)
from sofc.versioning import (
    clean_version,
    compare_versions,
    is_major_upgrade,
    is_unknown_version,
    matches_concrete_version,
)

USER_AGENT = "SOFC-UpdateChecker/2.0"
DEFAULT_PROBE_TTL_SECONDS = 20 * 60   # 20 minutes
DEFAULT_REST_TTL_SECONDS = 30 * 60    # 30 minutes
DEFAULT_ASSETS_TTL_SECONDS = 20 * 60  # 20 minutes
MAX_ATOM_BYTES = 2 * 1024 * 1024      # 2 MB cap for Atom XML responses
MAX_EXPANDED_ASSETS_BYTES = 2 * 1024 * 1024  # 2 MB cap for expanded_assets HTML
MAX_CHECKSUM_BYTES = 256 * 1024       # 256 KB cap for checksum text files

# Explicitly excluded repositories that are package registries rather than upstream apps.
_EXCLUDED_REPOS: frozenset[str] = frozenset(
    {
        "microsoft/winget-pkgs",
    }
)

# First-level paths on github.com that are NOT repository owners.
_NON_REPO_FIRST_SEGMENTS: frozenset[str] = frozenset(
    {
        "about",
        "account",
        "advisories",
        "apps",
        "blog",
        "collections",
        "contact",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "gist",
        "gists",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "pricing",
        "pulls",
        "readme",
        "resources",
        "search",
        "security",
        "sessions",
        "settings",
        "signup",
        "site",
        "solutions",
        "sponsors",
        "stars",
        "team",
        "topics",
        "trending",
        "users",
        "watching",
    }
)

_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SCP_GIT_URL_RE = re.compile(
    r"^(?:git@)?github\.com:([^/\s]+)/([^/\s#?]+)",
    re.IGNORECASE,
)
_GENERIC_VERSION_RE = re.compile(
    r"(?:v|V)?(\d+(?:\.\d+)+(?:[-._+][0-9A-Za-z._-]+)?)"
)

_TOKEN_LOCK = threading.Lock()
_GH_CLI_TOKEN_CACHE: str | None = None

_RATE_LIMIT_LOCK = threading.Lock()
_LAST_RATE_LIMIT_REMAINING: int | None = None
_LAST_RATE_LIMIT_RESET: float = 0.0


def _validate_owner_repo(owner: str, repo: str) -> str:
    """Validate and normalize an `owner/repo` pair, excluding blocked repos."""
    own = owner.strip()
    rep = repo.strip()
    if rep.lower().endswith(".git") and len(rep) > 4:
        rep = rep[:-4]
    rep = rep.rstrip(".,;:!?)>]}")

    if not own or not rep:
        return ""
    if own in (".", "..") or rep in (".", ".."):
        return ""
    if own.lower() in _NON_REPO_FIRST_SEGMENTS:
        return ""
    if not _OWNER_RE.fullmatch(own) or not _REPO_RE.fullmatch(rep):
        return ""
    full = f"{own}/{rep}"
    if full.lower() in _EXCLUDED_REPOS:
        return ""
    return full


def _normalize_repo_spec(value: str) -> str:
    """Accept either a GitHub URL or a bare `owner/repo` string."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    extracted = extract_github_repo(raw)
    if extracted:
        return extracted
    if "/" in raw and "://" not in raw and not raw.startswith("git@"):
        parts = raw.strip("/").split("/")
        if len(parts) == 2:
            return _validate_owner_repo(parts[0], parts[1])
    return ""


def extract_github_repo(url: str) -> str:
    """Extract `owner/repo` from a GitHub URL, or return `""`.

    Strictly excludes `microsoft/winget-pkgs` and non-repository paths such as
    `github.com/sponsors/...`, `github.com/topics/...`, `github.com/orgs/...`.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip().strip("<>\"'()")
    if not raw:
        return ""

    if raw.lower().startswith("git+"):
        raw = raw[4:]

    # SCP-style SSH URL: git@github.com:owner/repo.git
    scp_match = _SCP_GIT_URL_RE.match(raw)
    if scp_match:
        return _validate_owner_repo(scp_match.group(1), scp_match.group(2))

    if "://" not in raw:
        # Handle scheme-less github.com/owner/repo URLs only if host is explicit.
        low = raw.lower()
        if low.startswith(("github.com/", "www.github.com/", "api.github.com/", "raw.githubusercontent.com/")):
            raw = "https://" + raw
        else:
            return ""

    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""

    if parsed.scheme.lower() not in ("http", "https", "ssh", "git"):
        return ""

    host = (parsed.hostname or "").lower()
    segments = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]

    if host in ("github.com", "www.github.com"):
        if len(segments) < 2:
            return ""
        return _validate_owner_repo(segments[0], segments[1])

    if host == "api.github.com":
        if len(segments) >= 3 and segments[0].lower() == "repos":
            return _validate_owner_repo(segments[1], segments[2])
        return ""

    if host == "raw.githubusercontent.com":
        if len(segments) < 2:
            return ""
        return _validate_owner_repo(segments[0], segments[1])

    return ""


def clear_github_token_cache() -> None:
    """Reset the in-memory `gh auth token` cache (useful for tests)."""
    global _GH_CLI_TOKEN_CACHE
    with _TOKEN_LOCK:
        _GH_CLI_TOKEN_CACHE = None


def detect_github_token(*, force_refresh: bool = False) -> str:
    """Detect a GitHub personal/CLI token from env vars or `gh auth token`.

    Lookup order:
      1. `GITHUB_TOKEN`
      2. `GH_TOKEN`
      3. `gh auth token` (3s timeout, cached in memory)
    """
    global _GH_CLI_TOKEN_CACHE

    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val

    with _TOKEN_LOCK:
        if not force_refresh and _GH_CLI_TOKEN_CACHE is not None:
            return _GH_CLI_TOKEN_CACHE

    token_val = ""
    try:
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        )
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            timeout=3,
            creationflags=creationflags,
        )
        if proc.returncode == 0:
            candidate = proc.stdout.decode("utf-8", errors="replace").strip()
            if candidate and "\n" not in candidate:
                token_val = candidate
    except (OSError, subprocess.SubprocessError):
        token_val = ""

    with _TOKEN_LOCK:
        _GH_CLI_TOKEN_CACHE = token_val
    return token_val


# ---------------------------------------------------------------- 302 Zero-Quota Probe

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that refuses to follow 3xx responses so we can read Location."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _extract_tag_from_release_url(url: str) -> tuple[str, str]:
    """Return `(unquoted_tag, clean_release_url)` if `url` points to `/releases/tag/...`."""
    if not url:
        return "", ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "", ""
    marker = "/releases/tag/"
    idx = parsed.path.find(marker)
    if idx < 0:
        return "", ""
    raw_tag = parsed.path[idx + len(marker) :].rstrip("/")
    if not raw_tag:
        return "", ""
    tag = urllib.parse.unquote(raw_tag).strip()
    if not tag:
        return "", ""
    clean_url = urllib.parse.urlunsplit(
        (parsed.scheme or "https", parsed.netloc or "github.com", parsed.path.rstrip("/"), "", "")
    )
    return tag, clean_url


def probe_latest_tag_302(repo: str, timeout: int = 12) -> tuple[str, str]:
    """Probe the latest formal GitHub release tag via HEAD 302 redirect (0 REST quota).

    Sends `HEAD https://github.com/{repo}/releases/latest` without following
    redirects. Validates a `301`/`302` response whose `Location` contains
    `/releases/tag/` and URL-decodes the tag name.

    Returns `(tag, release_url)`, or `("", "")` if no formal release exists or
    the probe fails.
    """
    norm_repo = _normalize_repo_spec(repo)
    if not norm_repo:
        return "", ""

    opener = urllib.request.build_opener(_NoRedirectHandler())
    current_url = f"https://github.com/{norm_repo}/releases/latest"

    # Allow at most one rename redirect (`.../releases/latest` -> `.../releases/latest`).
    for attempt in range(2):
        req = urllib.request.Request(
            current_url,
            method="HEAD",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,*/*;q=0.8",
            },
        )
        status = 0
        location = ""
        try:
            resp = opener.open(req, timeout=timeout)
            try:
                status = getattr(resp, "status", None) or getattr(resp, "code", 200) or 200
                location = resp.headers.get("Location", "") if resp.headers else ""
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        except urllib.error.HTTPError as exc:
            try:
                status = exc.code
                location = exc.headers.get("Location", "") if exc.headers else ""
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return "", ""

        if status not in (301, 302) or not location:
            return "", ""

        resolved = urllib.parse.urljoin(current_url, location.strip())
        tag, release_url = _extract_tag_from_release_url(resolved)
        if tag:
            return tag, release_url

        # Handle repo-rename 301/302 pointing to the new repo's `/releases/latest`.
        if attempt == 0:
            try:
                parsed = urllib.parse.urlsplit(resolved)
            except ValueError:
                return "", ""
            if (
                parsed.scheme.lower() in ("http", "https")
                and (parsed.hostname or "").lower() in ("github.com", "www.github.com")
                and parsed.path.rstrip("/").endswith("/releases/latest")
                and resolved != current_url
            ):
                current_url = resolved
                continue
        return "", ""

    return "", ""


# ---------------------------------------------------------------- Atom Feed (Zero-Quota Notes)

class _AtomHtmlToMarkdown(HTMLParser):
    """Minimal stdlib HTML -> readable Markdown converter for GitHub releases.atom."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._in_pre = False
        self._in_code = False
        self._link_href = ""
        self._link_text: list[str] = []
        self._in_link = False

    def _emit(self, text: str) -> None:
        if self._in_link:
            self._link_text.append(text)
        else:
            self._parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = min(3, int(t[1]))
            self._emit(f"\n\n{'#' * level} ")
        elif t == "li":
            self._emit("\n- ")
        elif t == "br":
            self._emit("\n")
        elif t in ("p", "div", "blockquote"):
            self._emit("\n\n")
        elif t == "pre":
            self._in_pre = True
            self._emit("\n```\n")
        elif t == "code":
            self._in_code = True
            if not self._in_pre:
                self._emit("`")
        elif t in ("strong", "b"):
            self._emit("**")
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href.startswith(("http://", "https://")):
                self._in_link = True
                self._link_href = href
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n")
        elif t in ("p", "div", "ul", "ol", "blockquote"):
            self._emit("\n")
        elif t == "pre":
            self._in_pre = False
            self._emit("\n```\n")
        elif t == "code":
            if not self._in_pre:
                self._emit("`")
            self._in_code = False
        elif t in ("strong", "b"):
            self._emit("**")
        elif t == "a" and self._in_link:
            label = "".join(self._link_text).strip()
            href = self._link_href
            self._in_link = False
            self._link_href = ""
            self._link_text = []
            if label and label != href:
                self._parts.append(f"[{label}]({href})")
            elif href:
                self._parts.append(href)

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_pre:
            self._emit(data)
        else:
            # Collapse internal formatting newlines in HTML source without eating spaces.
            cleaned = data.replace("\r\n", "\n").replace("\r", "\n")
            self._emit(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        out: list[str] = []
        blank_run = 0
        for line in lines:
            if not line.strip():
                blank_run += 1
                if blank_run <= 1 and out:
                    out.append("")
            else:
                blank_run = 0
                out.append(line)
        while out and not out[-1].strip():
            out.pop()
        return "\n".join(out).strip()


def _atom_html_to_text(content_html: str) -> str:
    if not content_html:
        return ""
    parser = _AtomHtmlToMarkdown()
    try:
        parser.feed(content_html)
        parser.close()
        return parser.get_text()
    except Exception:
        return re.sub(r"<[^>]+>", "", content_html).strip()


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _tags_match(candidate: str, target: str) -> bool:
    cand = candidate.strip()
    tgt = target.strip()
    if not cand or not tgt:
        return False
    if cand.lower() == tgt.lower():
        return True
    c_clean = clean_version(cand)
    t_clean = clean_version(tgt)
    if c_clean and t_clean and c_clean.lower() == t_clean.lower():
        return True
    return False


def fetch_release_notes_atom(
    repo: str,
    target_tag: str = "",
    timeout: int = 12,
) -> tuple[str, str]:
    """Fetch release notes from `https://github.com/{repo}/releases.atom` (0 REST quota).

    Returns `(notes_text, release_url)`, or `("", "")` on failure or no match.
    """
    norm_repo = _normalize_repo_spec(repo)
    if not norm_repo:
        return "", ""

    feed_url = f"https://github.com/{norm_repo}/releases.atom"
    req = urllib.request.Request(
        feed_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read(MAX_ATOM_BYTES)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return "", ""

    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError:
        return "", ""

    entries: list[tuple[str, str, str, str]] = []
    for child in root:
        if _local_name(child.tag) != "entry":
            continue
        title = ""
        entry_id = ""
        link_href = ""
        content_raw = ""
        content_type = "text"
        for elem in child:
            name = _local_name(elem.tag)
            if name == "title":
                title = (elem.text or "").strip()
            elif name == "id":
                entry_id = (elem.text or "").strip()
            elif name == "link":
                href = (elem.attrib.get("href") or "").strip()
                rel = (elem.attrib.get("rel") or "alternate").strip().lower()
                if href and (rel == "alternate" or not link_href):
                    link_href = href
            elif name == "content":
                content_raw = elem.text or ""
                content_type = (elem.attrib.get("type") or "text").strip().lower()

        href_tag, clean_href = _extract_tag_from_release_url(link_href)
        id_tag = entry_id.rsplit("/", 1)[-1] if "/" in entry_id else ""
        entry_tag = href_tag or id_tag or title
        notes_text = (
            _atom_html_to_text(content_raw)
            if content_type in ("html", "xhtml")
            else content_raw.strip()
        )
        entries.append((entry_tag, title, clean_href or link_href, notes_text))

    if not entries:
        return "", ""

    if target_tag.strip():
        tgt = target_tag.strip()
        for entry_tag, title, url, notes in entries:
            if _tags_match(entry_tag, tgt) or _tags_match(title, tgt):
                return notes, url
        return "", ""

    _, _, first_url, first_notes = entries[0]
    return first_notes, first_url


# ---------------------------------------------------------------- Conditional REST + 304 + 403 Fallback

def _record_rate_limit(headers: Any) -> int | None:
    """Inspect `X-RateLimit-Remaining` / `X-RateLimit-Reset` response headers."""
    global _LAST_RATE_LIMIT_REMAINING, _LAST_RATE_LIMIT_RESET
    if not headers:
        return None
    rem_raw = headers.get("X-RateLimit-Remaining")
    reset_raw = headers.get("X-RateLimit-Reset")
    remaining: int | None = None
    if rem_raw is not None:
        try:
            remaining = int(str(rem_raw).strip())
        except ValueError:
            remaining = None
    reset_ts = 0.0
    if reset_raw is not None:
        try:
            reset_ts = float(str(reset_raw).strip())
        except ValueError:
            reset_ts = 0.0
    if remaining is not None:
        with _RATE_LIMIT_LOCK:
            _LAST_RATE_LIMIT_REMAINING = remaining
            if reset_ts > 0:
                _LAST_RATE_LIMIT_RESET = reset_ts
    return remaining


def get_last_rate_limit_status() -> tuple[int | None, float]:
    """Return `(remaining, reset_epoch)` observed from the last GitHub REST call."""
    with _RATE_LIMIT_LOCK:
        return _LAST_RATE_LIMIT_REMAINING, _LAST_RATE_LIMIT_RESET


def fetch_release_notes_rest(
    repo: str,
    storage: AppStorage,
    auth_token: str = "",
    timeout: int = 12,
    *,
    target_tag: str = "",
) -> tuple[str, str, str]:
    """Fetch release notes via GitHub REST API with ETag / 304 caching and 403 Atom fallback.

    Returns `(notes_text, release_url, tag_name)`.
    """
    norm_repo = _normalize_repo_spec(repo)
    if not norm_repo:
        return "", "", ""

    clean_tag = target_tag.strip()
    if clean_tag:
        cache_key = f"gh_rest:{norm_repo.lower()}:tag:{clean_tag}"
        quoted_tag = urllib.parse.quote(clean_tag, safe="")
        api_url = f"https://api.github.com/repos/{norm_repo}/releases/tags/{quoted_tag}"
    else:
        cache_key = f"gh_rest:{norm_repo.lower()}:latest"
        api_url = f"https://api.github.com/repos/{norm_repo}/releases/latest"

    cached = storage.get_http_cache(cache_key, allow_expired=True)
    if cached is not None and cached.is_fresh and (cached.notes or cached.url or cached.tag):
        return cached.notes, cached.url, cached.tag

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    if cached is not None and cached.etag:
        headers["If-None-Match"] = cached.etag

    req = urllib.request.Request(api_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _record_rate_limit(resp.headers)
            etag = (resp.headers.get("ETag") or "").strip() if resp.headers else ""
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        tag = str(payload.get("tag_name") or clean_tag or "").strip()
        html_url = str(payload.get("html_url") or "").strip()
        body = str(payload.get("body") or "").strip()
        storage.set_http_cache(
            cache_key,
            etag,
            tag,
            html_url,
            body,
            DEFAULT_REST_TTL_SECONDS,
        )
        return body, html_url, tag
    except urllib.error.HTTPError as exc:
        try:
            code = exc.code
            resp_headers = exc.headers
            _record_rate_limit(resp_headers)
            new_etag = (resp_headers.get("ETag") or "").strip() if resp_headers else ""
        finally:
            exc.close()

        if code == 304:
            storage.touch_http_cache(
                cache_key,
                ttl_seconds=DEFAULT_REST_TTL_SECONDS,
                etag=new_etag or None,
            )
            if cached is not None:
                return cached.notes, cached.url, cached.tag
            return "", "", ""

        if code in (403, 429):
            atom_notes, atom_url = fetch_release_notes_atom(
                norm_repo,
                target_tag=clean_tag,
                timeout=timeout,
            )
            atom_tag, _ = _extract_tag_from_release_url(atom_url)
            resolved_tag = atom_tag or clean_tag
            if atom_notes or atom_url:
                return atom_notes, atom_url, resolved_tag
            if cached is not None:
                return cached.notes, cached.url, cached.tag
            return "", "", ""

        if code == 404:
            # Tag might differ by leading "v" or repo may only have atom entries.
            atom_notes, atom_url = fetch_release_notes_atom(
                norm_repo,
                target_tag=clean_tag,
                timeout=timeout,
            )
            atom_tag, _ = _extract_tag_from_release_url(atom_url)
            if atom_notes or atom_url:
                return atom_notes, atom_url, atom_tag or clean_tag
            return "", "", ""

        if cached is not None:
            return cached.notes, cached.url, cached.tag
        return "", "", ""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        if cached is not None:
            return cached.notes, cached.url, cached.tag
        return "", "", ""


# ---------------------------------------------------------------- GitHub Releases Assets & SHA256

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_DIGEST_RE = re.compile(r"(?:sha256\s*:\s*)?([0-9a-fA-F]{64})$", re.IGNORECASE)
_SHA256_INLINE_RE = re.compile(r"sha256:([0-9a-fA-F]{64})(?![0-9a-fA-F])", re.IGNORECASE)
_BSD_SHA256_LINE_RE = re.compile(
    r"^\s*SHA256\s*\(([^)]+)\)\s*=\s*([0-9a-fA-F]{64})\s*$",
    re.IGNORECASE,
)
_GNU_SHA256_LINE_RE = re.compile(
    r"^\s*([0-9a-fA-F]{64})\s+[*]?(.+?)\s*$"
)
_REV_SHA256_LINE_RE = re.compile(
    r"^\s*([^\s:]+)\s*[:=\s]+\s*([0-9a-fA-F]{64})\s*$"
)
_DOWNLOAD_HREF_RE = re.compile(
    r"^(?:https?://github\.com)?/[^/\s]+/[^/\s]+/releases/download/([^/\s]+)/([^?#\s]+)",
    re.IGNORECASE,
)
_HUMAN_SIZE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(GiB|GB|MiB|MB|KiB|KB|Bytes|Byte|B)\b",
    re.IGNORECASE,
)

_EXCLUDED_ASSET_SUFFIXES: tuple[str, ...] = (
    ".dmg",
    ".pkg",
    ".appimage",
    ".deb",
    ".rpm",
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".apk",
    ".ipa",
    ".snap",
    ".flatpak",
    ".sig",
    ".asc",
    ".minisig",
    ".blockmap",
    ".yml",
    ".yaml",
    ".json",
    ".txt",
    ".md",
    ".sha256",
    ".sha256sum",
    ".sha256sums",
    ".sha512",
    ".sha1",
    ".md5",
    ".sum",
    ".sums",
    ".sbom",
    ".spdx",
    ".pdb",
    ".dsym",
    ".nupkg",
    ".manifest",
    ".xml",
    ".nsis.zip",
    ".msi.zip",
    ".app.zip",
)

_ALLOWED_WINDOWS_EXTS: frozenset[str] = frozenset(
    {".exe", ".msi", ".msix", ".msixbundle", ".zip"}
)

_NON_WINDOWS_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])("
    r"linux|darwin|macos|osx|mac|freebsd|openbsd|netbsd|sunos|solaris|"
    r"android|ios|musl|apple|ubuntu|debian|fedora|centos|alpine|"
    r"raspbian|armv[567]|armhf|ppc64(?:le)?|s390x|riscv64|loongarch64|mips(?:64)?"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)
_NON_INSTALLER_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])("
    r"source|sources|src|debug|dbg|pdb|symbols|sym|checksum|checksums|"
    r"sha256|sha512|shasums|updater|delta|patch"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)
_ARCH_X64_RE = re.compile(
    r"(?<![a-z0-9])(x86[_-]?64|x64|amd64|win64|64bit|64-bit)(?![a-z0-9])",
    re.IGNORECASE,
)
_ARCH_ARM64_RE = re.compile(
    r"(?<![a-z0-9])(arm64|aarch64)(?![a-z0-9])",
    re.IGNORECASE,
)
_ARCH_X86_STRICT_RE = re.compile(
    r"(?:(?<![a-z0-9])(x86(?![_-]?64)|ia32|i386|i686|32bit|32-bit)(?![a-z0-9]))"
    r"|(?:(?<![a-z0-9.])386(?![a-z0-9]))",
    re.IGNORECASE,
)
_WIN32_TOKEN_RE = re.compile(r"(?<![a-z0-9])win32(?![a-z0-9])", re.IGNORECASE)
_WIN_OS_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(win|windows|win64|win32|msvc)(?![a-z0-9])",
    re.IGNORECASE,
)
_SETUP_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(setup|installer|install)(?![a-z0-9])",
    re.IGNORECASE,
)
_PORTABLE_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(portable|noinstall|standalone)(?![a-z0-9])",
    re.IGNORECASE,
)
_STUB_PENALTY_RE = re.compile(
    r"(?<![a-z0-9])(baseline|bootstrapper|stub|websetup|online|fixed)(?![a-z0-9])",
    re.IGNORECASE,
)


def _extract_sha256_from_digest(digest: str) -> str:
    if not isinstance(digest, str):
        return ""
    raw = digest.strip()
    if not raw:
        return ""
    m = _SHA256_DIGEST_RE.match(raw)
    if m:
        return m.group(1).lower()
    return ""


def _parse_human_size(text: str) -> int:
    m = _HUMAN_SIZE_RE.search(text or "")
    if not m:
        return 0
    try:
        val = float(m.group(1))
    except ValueError:
        return 0
    unit = m.group(2).lower()
    mult = {
        "b": 1,
        "byte": 1,
        "bytes": 1,
        "kb": 1024,
        "kib": 1024,
        "mb": 1024 * 1024,
        "mib": 1024 * 1024,
        "gb": 1024 * 1024 * 1024,
        "gib": 1024 * 1024 * 1024,
    }.get(unit, 1)
    return max(0, int(round(val * mult)))


def _normalize_filename_for_match(raw_name: str) -> str:
    cleaned = (raw_name or "").strip().strip('"').strip("'").lstrip("*").strip()
    cleaned = cleaned.replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return PurePosixPath(cleaned).name.lower()


def parse_checksum_text(text: str, target_filename: str) -> str:
    """Extract a 64-hex SHA256 digest for `target_filename` from common checksum formats.

    Supports:
      - GNU `SHA256SUMS` / `checksums.txt` (`<hex>  <file>` or `<hex> *<file>`)
      - BSD format (`SHA256 (<file>) = <hex>`)
      - Reverse format (`<file>: <hex>`)
      - Single-file `*.sha256` containing only one bare 64-hex digest
      - `latest.yml` (skips base64/hex `sha512:` values, extracts 64-hex `sha256:` if present)
    """
    if not text or not target_filename:
        return ""
    target = _normalize_filename_for_match(target_filename)
    if not target:
        return ""

    lines = [ln.rstrip("\r\n") for ln in text.splitlines()]

    # 1. YAML (`latest.yml`) structured scan: skip sha512, match url/path + sha256
    current_yaml_file = ""
    top_yaml_path = ""
    top_yaml_sha256 = ""
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m_url = re.match(r"^(?:-\s*)?(?:url|path)\s*:\s*(.+)$", stripped, re.IGNORECASE)
        if m_url:
            val = _normalize_filename_for_match(m_url.group(1))
            if raw_line.startswith((" ", "\t", "-")):
                current_yaml_file = val
            else:
                top_yaml_path = val
                current_yaml_file = val
            continue
        m_sha512 = re.match(r"^sha512\s*:", stripped, re.IGNORECASE)
        if m_sha512:
            continue
        m_sha256 = re.match(r"^sha256\s*:\s*['\"]?([0-9a-fA-F]{64})['\"]?\s*$", stripped, re.IGNORECASE)
        if m_sha256:
            digest = m_sha256.group(1).lower()
            if current_yaml_file == target:
                return digest
            if not raw_line.startswith((" ", "\t", "-")):
                top_yaml_sha256 = digest
    if top_yaml_path == target and top_yaml_sha256:
        return top_yaml_sha256

    # 2. Standard line-based checksum formats (GNU / BSD / reverse)
    bare_hashes: list[str] = []
    non_empty_lines = 0
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        non_empty_lines += 1

        if re.match(r"^(?:sha512|sha1|md5)\b", stripped, re.IGNORECASE):
            continue

        m_bsd = _BSD_SHA256_LINE_RE.match(stripped)
        if m_bsd:
            if _normalize_filename_for_match(m_bsd.group(1)) == target:
                return m_bsd.group(2).lower()
            continue

        m_gnu = _GNU_SHA256_LINE_RE.match(stripped)
        if m_gnu:
            if _normalize_filename_for_match(m_gnu.group(2)) == target:
                return m_gnu.group(1).lower()
            continue

        m_rev = _REV_SHA256_LINE_RE.match(stripped)
        if m_rev:
            lhs = m_rev.group(1).strip()
            if lhs.lower() != "sha256" and _normalize_filename_for_match(lhs) == target:
                return m_rev.group(2).lower()
            continue

        m_bare = _SHA256_DIGEST_RE.match(stripped)
        if m_bare:
            bare_hashes.append(m_bare.group(1).lower())

    # 3. Single-file `*.sha256` with a single bare digest and no conflicting lines
    if non_empty_lines == 1 and len(bare_hashes) == 1:
        return bare_hashes[0]

    return ""


class _ExpandedAssetsParser(HTMLParser):
    """Parse GitHub `/releases/expanded_assets/{tag}` HTML fragments without REST quota."""

    def __init__(self, default_tag: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._default_tag = default_tag
        self._current: dict[str, Any] | None = None
        self._entries: list[dict[str, Any]] = []
        self._seen_urls: set[str] = set()

    def _flush(self) -> None:
        if self._current is not None:
            self._entries.append(self._current)
            self._current = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "a":
            href = attr_map.get("href", "").strip()
            m = _DOWNLOAD_HREF_RE.match(href)
            if m:
                self._flush()
                raw_tag = urllib.parse.unquote(m.group(1)).strip()
                raw_name = urllib.parse.unquote(m.group(2)).strip()
                full_url = (
                    href
                    if href.lower().startswith(("http://", "https://"))
                    else f"https://github.com{href}"
                )
                if raw_name and full_url not in self._seen_urls:
                    self._seen_urls.add(full_url)
                    self._current = {
                        "name": raw_name,
                        "download_url": full_url,
                        "tag": raw_tag or self._default_tag,
                        "text_parts": [],
                        "sha256": "",
                    }
        elif self._current is not None:
            for val in attr_map.values():
                if "sha256:" in val.lower():
                    m_sha = _SHA256_INLINE_RE.search(val)
                    if m_sha and not self._current["sha256"]:
                        self._current["sha256"] = m_sha.group(1).lower()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "li" and self._current is not None:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._current is not None and data:
            self._current["text_parts"].append(data)
            if not self._current["sha256"] and "sha256:" in data.lower():
                m_sha = _SHA256_INLINE_RE.search(data)
                if m_sha:
                    self._current["sha256"] = m_sha.group(1).lower()

    def get_assets(self) -> list[GitHubAsset]:
        self._flush()
        assets: list[GitHubAsset] = []
        for entry in self._entries:
            joined = " ".join(entry["text_parts"])
            size = _parse_human_size(joined)
            assets.append(
                GitHubAsset(
                    name=entry["name"],
                    download_url=entry["download_url"],
                    size=size,
                    content_type="",
                    sha256=entry["sha256"],
                    tag=entry["tag"],
                )
            )
        return assets


def _parse_expanded_assets_html(
    html_text: str,
    default_tag: str = "",
) -> list[GitHubAsset]:
    if not html_text:
        return []
    parser = _ExpandedAssetsParser(default_tag=default_tag)
    try:
        parser.feed(html_text)
        parser.close()
        return parser.get_assets()
    except Exception:
        # Regex fallback if HTML is severely malformed
        seen: set[str] = set()
        out: list[GitHubAsset] = []
        for m in re.finditer(
            r'href=["\']((?:https?://github\.com)?/[^"\']+/releases/download/([^/"\']+)/([^?"\']+))["\']',
            html_text,
            re.IGNORECASE,
        ):
            href = m.group(1)
            full_url = (
                href
                if href.lower().startswith(("http://", "https://"))
                else f"https://github.com{href}"
            )
            if full_url in seen:
                continue
            seen.add(full_url)
            tag = urllib.parse.unquote(m.group(2)).strip() or default_tag
            name = urllib.parse.unquote(m.group(3)).strip()
            if name:
                out.append(GitHubAsset(name=name, download_url=full_url, tag=tag))
        return out


def _fetch_expanded_assets_html(
    norm_repo: str,
    resolved_tag: str,
    *,
    timeout: int = 12,
) -> tuple[list[GitHubAsset], str]:
    """Zero-quota fallback: fetch `releases/expanded_assets/{tag}` HTML fragment."""
    tag = (resolved_tag or "").strip()
    if not tag:
        probed_tag, _ = probe_latest_tag_302(norm_repo, timeout=timeout)
        tag = probed_tag.strip()
    if not tag:
        return [], ""

    candidate_tags = [tag]
    if tag.lower().startswith("v") and len(tag) > 1:
        candidate_tags.append(tag[1:])
    elif tag[0].isdigit():
        candidate_tags.append(f"v{tag}")

    for cand_tag in candidate_tags:
        quoted = urllib.parse.quote(cand_tag, safe="")
        url = f"https://github.com/{norm_repo}/releases/expanded_assets/{quoted}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html_text = resp.read(MAX_EXPANDED_ASSETS_BYTES).decode(
                    "utf-8", errors="replace"
                )
            assets = _parse_expanded_assets_html(html_text, default_tag=cand_tag)
            if assets:
                return assets, assets[0].tag or cand_tag
        except urllib.error.HTTPError as exc:
            try:
                code = exc.code
            finally:
                exc.close()
            if code == 404:
                continue
            return [], tag
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return [], tag

    return [], tag


def _deserialize_cached_assets(raw_json: str) -> list[GitHubAsset]:
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out: list[GitHubAsset] = []
    for item in data:
        if isinstance(item, dict):
            asset = GitHubAsset.from_dict(item)
            if asset.name and asset.download_url:
                out.append(asset)
    return out


def fetch_release_assets(
    repo: str,
    storage: AppStorage,
    target_tag: str = "",
    auth_token: str = "",
    timeout: int = 12,
) -> tuple[list[GitHubAsset], str]:
    """Fetch GitHub Release assets with SQLite TTL/ETag cache and zero-quota HTML fallback.

    Returns `(assets, resolved_tag)`.
    """
    norm_repo = _normalize_repo_spec(repo)
    if not norm_repo:
        return [], ""

    clean_tag = (target_tag or "").strip()
    cache_key = f"gh_assets:{norm_repo.lower()}:{clean_tag or 'latest'}"

    cached = storage.get_http_cache(cache_key, allow_expired=True)
    if cached is not None and cached.is_fresh and cached.notes:
        cached_assets = _deserialize_cached_assets(cached.notes)
        if cached_assets:
            return cached_assets, cached.tag or clean_tag

    base_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if auth_token:
        base_headers["Authorization"] = f"Bearer {auth_token}"
    if cached is not None and cached.etag:
        base_headers["If-None-Match"] = cached.etag

    candidate_urls: list[tuple[str, str]] = []
    if clean_tag:
        candidate_urls.append(
            (
                f"https://api.github.com/repos/{norm_repo}/releases/tags/{urllib.parse.quote(clean_tag, safe='')}",
                clean_tag,
            )
        )
        if clean_tag.lower().startswith("v") and len(clean_tag) > 1:
            alt = clean_tag[1:]
            candidate_urls.append(
                (
                    f"https://api.github.com/repos/{norm_repo}/releases/tags/{urllib.parse.quote(alt, safe='')}",
                    alt,
                )
            )
        elif clean_tag[0].isdigit():
            alt = f"v{clean_tag}"
            candidate_urls.append(
                (
                    f"https://api.github.com/repos/{norm_repo}/releases/tags/{urllib.parse.quote(alt, safe='')}",
                    alt,
                )
            )
    else:
        candidate_urls.append(
            (f"https://api.github.com/repos/{norm_repo}/releases/latest", "")
        )

    rate_limited = False
    for idx, (api_url, expected_tag) in enumerate(candidate_urls):
        headers = dict(base_headers)
        if idx > 0:
            headers.pop("If-None-Match", None)
        req = urllib.request.Request(api_url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _record_rate_limit(resp.headers)
                etag = (resp.headers.get("ETag") or "").strip() if resp.headers else ""
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            resolved_tag = str(payload.get("tag_name") or expected_tag or clean_tag or "").strip()
            html_url = str(payload.get("html_url") or "").strip()
            raw_assets = payload.get("assets") if isinstance(payload, dict) else []
            assets: list[GitHubAsset] = []
            if isinstance(raw_assets, list):
                for raw in raw_assets:
                    if not isinstance(raw, dict):
                        continue
                    name = str(raw.get("name") or "").strip()
                    dl_url = str(raw.get("browser_download_url") or "").strip()
                    if not name or not dl_url:
                        continue
                    try:
                        size_val = int(raw.get("size") or 0)
                    except (TypeError, ValueError):
                        size_val = 0
                    sha256 = _extract_sha256_from_digest(str(raw.get("digest") or ""))
                    assets.append(
                        GitHubAsset(
                            name=name,
                            download_url=dl_url,
                            size=max(0, size_val),
                            content_type=str(raw.get("content_type") or "").strip(),
                            sha256=sha256,
                            tag=resolved_tag,
                        )
                    )
            storage.set_http_cache(
                cache_key,
                etag,
                resolved_tag,
                html_url,
                json.dumps([a.to_dict() for a in assets], ensure_ascii=False),
                DEFAULT_ASSETS_TTL_SECONDS,
            )
            return assets, resolved_tag
        except urllib.error.HTTPError as exc:
            try:
                code = exc.code
                resp_headers = exc.headers
                _record_rate_limit(resp_headers)
                new_etag = (resp_headers.get("ETag") or "").strip() if resp_headers else ""
            finally:
                exc.close()

            if code == 304:
                storage.touch_http_cache(
                    cache_key,
                    ttl_seconds=DEFAULT_ASSETS_TTL_SECONDS,
                    etag=new_etag or None,
                )
                if cached is not None:
                    return _deserialize_cached_assets(cached.notes), cached.tag or clean_tag
                return [], clean_tag

            if code in (403, 429):
                rate_limited = True
                break

            if code == 404:
                continue

            if cached is not None and cached.notes:
                return _deserialize_cached_assets(cached.notes), cached.tag or clean_tag
            return [], clean_tag
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            if cached is not None and cached.notes:
                return _deserialize_cached_assets(cached.notes), cached.tag or clean_tag
            return [], clean_tag

    if rate_limited:
        fb_assets, fb_tag = _fetch_expanded_assets_html(
            norm_repo,
            clean_tag,
            timeout=timeout,
        )
        if fb_assets:
            storage.set_http_cache(
                cache_key,
                "",
                fb_tag,
                f"https://github.com/{norm_repo}/releases/tag/{urllib.parse.quote(fb_tag, safe='')}"
                if fb_tag
                else "",
                json.dumps([a.to_dict() for a in fb_assets], ensure_ascii=False),
                DEFAULT_ASSETS_TTL_SECONDS,
            )
            return fb_assets, fb_tag
        if cached is not None and cached.notes:
            return _deserialize_cached_assets(cached.notes), cached.tag or clean_tag
        return [], fb_tag or clean_tag

    return [], clean_tag


def _detect_host_arch() -> str:
    """Detect local Windows CPU architecture (`x64`, `arm64`, or `x86`)."""
    raw = (
        os.environ.get("PROCESSOR_ARCHITEW6432")
        or os.environ.get("PROCESSOR_ARCHITECTURE")
        or platform.machine()
        or ""
    ).strip().lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x86", "i386", "i686", "386", "ia32"):
        return "x86"
    return "x64"


def _normalize_arch(arch: str) -> str:
    raw = (arch or "").strip().lower()
    if not raw:
        return _detect_host_arch()
    if raw in ("x64", "amd64", "x86_64", "x86-64", "win64"):
        return "x64"
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x86", "386", "i386", "i686", "ia32", "win32"):
        return "x86"
    return "x64"


def _is_checksum_asset_name(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    if low.endswith((".sig", ".asc", ".minisig", ".blockmap")):
        return False
    if low.endswith((".sha256", ".sha256sum", ".sha256sums")):
        return True
    if low in ("sha256sums", "sha256sums.txt", "checksums.txt", "checksums", "shasums256.txt", "sha256.txt", "latest.yml"):
        return True
    if ("sha256" in low or "checksum" in low or "shasum" in low) and (
        low.endswith((".txt", ".sum", ".sums", ".sha")) or "." not in low
    ):
        return True
    return False


def _pick_checksum_asset(
    best_asset: GitHubAsset,
    checksum_candidates: list[GitHubAsset],
) -> GitHubAsset | None:
    if not checksum_candidates:
        return None
    target_low = best_asset.name.lower()
    target_stem = Path(best_asset.name).stem.lower()

    scored: list[tuple[int, int, GitHubAsset]] = []
    for idx, asset in enumerate(checksum_candidates):
        low = asset.name.lower()
        score = 0
        if low in (
            f"{target_low}.sha256",
            f"{target_low}.sha256sum",
            f"{target_low}.sha256.txt",
        ):
            score = 120
        elif low in (f"{target_stem}.sha256", f"{target_stem}.sha256sum"):
            score = 95
        elif low in ("sha256sums", "sha256sums.txt", "shasums256.txt", "sha256.txt"):
            score = 80
        elif "sha256" in low and not low.endswith(".sha256"):
            score = 75
        elif "checksum" in low or "shasum" in low:
            score = 65
        elif low == "latest.yml":
            score = 10
        else:
            # Sidecar `.sha256` belonging to a DIFFERENT asset must NOT be selected!
            continue
        scored.append((score, -idx, asset))

    if not scored:
        return None
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return scored[0][2]


def select_best_windows_asset(
    assets: list[GitHubAsset],
    *,
    arch: str = "",
    prefer_portable: bool = False,
    require_unique: bool = False,
) -> tuple[GitHubAsset | None, GitHubAsset | None]:
    """Select the best Windows installer/archive asset and its matching checksum asset.

    Returns `(best_asset, checksum_asset)`.
    """
    if not assets:
        return None, None

    target_arch = _normalize_arch(arch)
    checksum_candidates: list[GitHubAsset] = []
    scored_candidates: list[tuple[int, int, GitHubAsset]] = []

    for idx, asset in enumerate(assets):
        name = (asset.name or "").strip()
        if not name or not asset.download_url:
            continue
        low = name.lower()

        if _is_checksum_asset_name(name):
            checksum_candidates.append(asset)
            continue

        # Exclude non-Windows / metadata / signature / compound non-installer suffixes
        if any(low.endswith(suf) for suf in _EXCLUDED_ASSET_SUFFIXES):
            continue

        ext = Path(low).suffix
        if ext not in _ALLOWED_WINDOWS_EXTS:
            continue

        # Exclude non-Windows OS tokens and non-installer artifacts
        if _NON_WINDOWS_TOKEN_RE.search(low):
            continue
        if _NON_INSTALLER_TOKEN_RE.search(low):
            continue

        has_x64 = bool(_ARCH_X64_RE.search(low))
        has_arm64 = bool(_ARCH_ARM64_RE.search(low))
        has_x86 = bool(_ARCH_X86_STRICT_RE.search(low)) or (
            bool(_WIN32_TOKEN_RE.search(low)) and not has_x64 and not has_arm64
        )

        # Strict architecture mismatch rejection
        if target_arch == "x64":
            if (has_arm64 or has_x86) and not has_x64:
                continue
        elif target_arch == "arm64":
            if (has_x64 or has_x86) and not has_arm64:
                continue
        elif target_arch == "x86":
            if (has_x64 or has_arm64) and not has_x86:
                continue

        # Compute weighted suitability score
        is_portable_name = bool(_PORTABLE_TOKEN_RE.search(low))
        is_setup_name = bool(_SETUP_TOKEN_RE.search(low))
        has_win_token = bool(_WIN_OS_TOKEN_RE.search(low))

        if prefer_portable:
            if ext == ".zip":
                score = 100
            elif ext == ".exe":
                score = 95 if is_portable_name else 70
            elif ext == ".msi":
                score = 55
            else:  # .msix / .msixbundle
                score = 45
        else:
            if ext == ".exe":
                score = 100
            elif ext == ".msi":
                score = 85
            elif ext in (".msix", ".msixbundle"):
                score = 70
            else:  # .zip
                score = 40

        if (
            (target_arch == "x64" and has_x64)
            or (target_arch == "arm64" and has_arm64)
            or (target_arch == "x86" and has_x86)
        ):
            score += 50
        elif not has_x64 and not has_arm64 and not has_x86:
            score += 10

        if has_win_token:
            score += 20

        if prefer_portable:
            if is_portable_name:
                score += 30
            if is_setup_name:
                score -= 10
        else:
            if is_setup_name:
                score += 25
            if is_portable_name:
                score -= 10

        if _STUB_PENALTY_RE.search(low):
            score -= 8
        if ext == ".zip" and "update" in low and not is_portable_name:
            score -= 15

        scored_candidates.append((score, -len(name), asset))

    if not scored_candidates or (require_unique and len(scored_candidates) != 1):
        return None, None

    scored_candidates.sort(key=lambda t: (t[0], t[1]), reverse=True)
    best_asset = scored_candidates[0][2]
    checksum_asset = _pick_checksum_asset(best_asset, checksum_candidates)
    return best_asset, checksum_asset


# ---------------------------------------------------------------- GitHubEnricher

def _coerce_category(raw: str) -> Category:
    try:
        return Category((raw or "desktop").strip().lower())
    except ValueError:
        return Category.DESKTOP


def _extract_version_from_output(output: str, version_regex: str = "") -> str:
    if not output:
        return ""
    if version_regex:
        try:
            m = re.search(version_regex, output)
            if m:
                return (m.group(1) if m.lastindex else m.group(0)).strip()
        except re.error:
            pass
    m = _GENERIC_VERSION_RE.search(output)
    return m.group(1).strip() if m else ""


class GitHubEnricher:
    """Enrich scanned packages & standalone watches using zero-quota GitHub 302 probes."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_PROBE_TTL_SECONDS,
        max_workers: int = 4,
        timeout: int = 12,
        auth_token: str | None = None,
    ) -> None:
        self.ttl_seconds = max(60, int(ttl_seconds))
        self.max_workers = max(1, int(max_workers))
        self.timeout = max(3, int(timeout))
        self._explicit_token = auth_token

    def _get_auth_token(self) -> str:
        if self._explicit_token is not None:
            return self._explicit_token
        return detect_github_token()

    @staticmethod
    def _match_watch_repo(item: PackageItem, watch: WatchConfig) -> str:
        repo_map = {key.casefold(): value for key, value in watch.repo_map.items()}
        for key in (f"{item.provider}:{item.id}", f"winget:{item.id}", item.key, item.id):
            if key:
                repo = _normalize_repo_spec(repo_map.get(key.casefold(), ""))
                if repo:
                    return repo
        name = (item.name or "").casefold()
        for key, value in repo_map.items():
            if key.startswith("name:") and (needle := key[5:].strip()) and needle in name:
                repo = _normalize_repo_spec(value)
                if repo:
                    return repo
        return ""

    def discover_repo(
        self,
        item: PackageItem,
        storage: AppStorage,
        *,
        watch: WatchConfig | None = None,
    ) -> str:
        """Resolve an `owner/repo` for `item` across watch rules, cache, and item URLs.

        Lookup order:
          1. Watch rules (`winget:<id>`, `<provider>:<id>`, `<id>`, `<key>`, `name:<substr>`)
          2. Current `item.github_repo`
          3. SQLite discovered_repos cache (`item.key` / `<provider>:<id>`)
          4. `item.release_url`
          5. `item.metadata` (`homepage`, `package_url`, `release_notes_url`,
             `installer_url`, `url_info_about`)
        """
        cfg = watch if watch is not None else storage.load_watch_config()
        # 1. Explicit watch rules, with package identifiers matched case-insensitively.
        if cfg is not None and (repo := self._match_watch_repo(item, cfg)):
            return repo

        # Fresh catalogue metadata takes precedence over a bare cached repo.
        if item.github_repo:
            norm = _normalize_repo_spec(item.github_repo)
            if norm:
                storage.set_discovered_repo(item.key, norm)
                return norm

        for cache_key in (item.key, f"{item.provider}:{item.id}"):
            if cache_key and (norm := _normalize_repo_spec(storage.get_discovered_repo(cache_key) or "")):
                return norm

        # 4. item.release_url
        if item.release_url:
            norm = extract_github_repo(item.release_url)
            if norm:
                storage.set_discovered_repo(item.key, norm)
                return norm

        # 5. item.metadata URLs (homepage, url_info_about, etc.)
        meta = item.metadata if isinstance(item.metadata, dict) else {}
        for meta_key in (
            "release_notes_url",
            "package_url",
            "homepage",
            "url_info_about",
            "installer_url",
            "publisher_url",
        ):
            raw_url = meta.get(meta_key)
            if isinstance(raw_url, str) and raw_url:
                norm = extract_github_repo(raw_url)
                if norm:
                    storage.set_discovered_repo(item.key, norm)
                    return norm

        return ""

    def enrich_items(
        self,
        items: list[PackageItem],
        watch: WatchConfig,
        storage: AppStorage,
        token: CancellationToken | None = None,
        on_item_updated: Callable[[PackageItem], None] | None = None,
        on_progress: Callable[[ScanProgress], None] | None = None,
    ) -> list[str]:
        """Concurrently enrich items with latest GitHub tags using zero-quota 302 probes.

        - Never modifies `MISMATCH_BLOCKED` items or items with unknown installed versions.
        - Deduplicates repositories across items so each repo is probed at most once.
        - Respects `storage` HTTP TTL cache (default 20min).
        """
        warnings: list[str] = []
        if token is not None:
            token.raise_if_cancelled("GitHub 校验已取消")

        repo_groups: dict[str, tuple[str, list[PackageItem]]] = {}
        for item in items:
            item.metadata.pop("github_preferred", None)
            if item.is_mismatch_blocked:
                continue
            if is_unknown_version(item.installed):
                continue
            repo = self.discover_repo(item, storage, watch=watch)
            if not repo:
                continue
            low = repo.lower()
            if low not in repo_groups:
                repo_groups[low] = (repo, [])
            repo_groups[low][1].append(item)

        total = len(repo_groups)
        if total == 0:
            if on_progress is not None:
                on_progress(
                    ScanProgress(
                        stage="github",
                        message="无需进行 GitHub 上游校验",
                        completed=0,
                        total=0,
                        provider="github",
                        done=True,
                    )
                )
            return warnings

        if on_progress is not None:
            on_progress(
                ScanProgress(
                    stage="github",
                    message=f"正在校验 {total} 个 GitHub 仓库最新版本…",
                    completed=0,
                    total=total,
                    provider="github",
                )
            )

        results: dict[str, tuple[str, str]] = {}
        to_probe: list[tuple[str, str]] = []

        for low_repo, (canonical_repo, _group_items) in repo_groups.items():
            cache_key = f"gh_302:{low_repo}"
            cached = storage.get_http_cache(cache_key, allow_expired=False)
            if cached is not None and cached.tag:
                results[low_repo] = (cached.tag, cached.url)
            else:
                to_probe.append((low_repo, canonical_repo))

        completed = len(results)
        if completed and on_progress is not None:
            on_progress(
                ScanProgress(
                    stage="github",
                    message=f"已命中 {completed}/{total} 个 GitHub 缓存…",
                    completed=completed,
                    total=total,
                    provider="github",
                )
            )

        if to_probe:
            def _probe_one(pair: tuple[str, str]) -> tuple[str, str, str]:
                low_repo, canonical_repo = pair
                if token is not None and token.is_cancelled:
                    raise CancelledError("GitHub 校验已取消")
                tag, release_url = probe_latest_tag_302(
                    canonical_repo,
                    timeout=self.timeout,
                )
                if tag:
                    storage.set_http_cache(
                        f"gh_302:{low_repo}",
                        "",
                        tag,
                        release_url,
                        "",
                        self.ttl_seconds,
                    )
                return low_repo, tag, release_url

            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                future_map: dict[Future[tuple[str, str, str]], str] = {}
                for pair in to_probe:
                    if token is not None and token.is_cancelled:
                        break
                    future_map[pool.submit(_probe_one, pair)] = pair[1]

                try:
                    for fut in as_completed(future_map):
                        if token is not None and token.is_cancelled:
                            for pending in future_map:
                                pending.cancel()
                            raise CancelledError("GitHub 校验已取消")
                        repo_label = future_map[fut]
                        try:
                            low_repo, tag, release_url = fut.result()
                            results[low_repo] = (tag, release_url)
                        except CancelledError:
                            raise
                        except Exception as exc:
                            warnings.append(f"GitHub 校验 {repo_label} 失败：{exc}")
                            results[repo_label.lower()] = ("", "")
                        completed += 1
                        if on_progress is not None:
                            on_progress(
                                ScanProgress(
                                    stage="github",
                                    message=f"正在校验 GitHub ({completed}/{total})：{repo_label}",
                                    completed=completed,
                                    total=total,
                                    provider="github",
                                )
                            )
                except CancelledError:
                    for pending in future_map:
                        pending.cancel()
                    raise

        if token is not None:
            token.raise_if_cancelled("GitHub 校验已取消")

        updated_count = 0
        for low_repo, (canonical_repo, group_items) in repo_groups.items():
            tag, release_url = results.get(low_repo, ("", ""))
            for item in group_items:
                # Re-assert safety guards before any mutation.
                if item.is_mismatch_blocked:
                    continue
                if is_unknown_version(item.installed):
                    continue

                changed = False
                if item.github_repo != canonical_repo:
                    item.github_repo = canonical_repo
                    changed = True

                if not tag:
                    if changed and on_item_updated is not None:
                        on_item_updated(item)
                    continue

                item.metadata["github_tag"] = tag
                if release_url:
                    item.metadata["github_url"] = release_url

                cmp_res = compare_versions(item.installed, tag)
                if cmp_res is not None and cmp_res < 0:
                    existing_avail = item.available
                    winget_cmp = (
                        compare_versions(existing_avail, tag)
                        if existing_avail
                        else None
                    )
                    source_covers = (
                        bool(existing_avail)
                        and winget_cmp is not None
                        and winget_cmp >= 0
                        and item.action_kind in (ActionKind.WINGET_UPGRADE, ActionKind.OWNER_COMMAND)
                    )

                    # A user binding, or the catalogue's direct GitHub installer,
                    # is stronger evidence than a link found in general metadata.
                    direct_manifest_repo = str(item.metadata.get("github_manifest_installer_repo") or "")
                    prefer_bound_github = (
                        item.provider.casefold() == "winget"
                        and not (item.is_pinned or item.is_noise)
                        and item.action_kind in (ActionKind.WINGET_UPGRADE, ActionKind.OPEN_RELEASE, ActionKind.READ_ONLY)
                        and (
                            self._match_watch_repo(item, watch).casefold() == low_repo
                            or direct_manifest_repo.casefold() == low_repo
                        )
                    )
                    if source_covers and not prefer_bound_github:
                        item.via_github = False
                        if release_url and not item.release_url:
                            item.release_url = release_url
                        item.is_major_upgrade = is_major_upgrade(item.installed, item.available)
                        if item.status != PackageStatus.IGNORED:
                            item.status = PackageStatus.UPDATABLE
                    else:
                        item.available = tag
                        if release_url:
                            item.release_url = release_url
                        item.via_github = True
                        item.is_major_upgrade = is_major_upgrade(item.installed, tag)
                        if item.status != PackageStatus.IGNORED:
                            item.status = PackageStatus.UPDATABLE
                        # Preserve specialized owners (OWNER_COMMAND / SELF_MANAGED / OPEN_STORE);
                        # Switch normal desktop apps to the GitHub download/release actions.
                        if item.action_kind == ActionKind.WINGET_UPGRADE and existing_avail:
                            item.metadata["winget_available"] = existing_avail
                        if prefer_bound_github:
                            item.metadata["github_preferred"] = True
                        if item.action_kind in (
                            ActionKind.WINGET_UPGRADE,
                            ActionKind.READ_ONLY,
                            ActionKind.OPEN_RELEASE,
                        ):
                            item.action_kind = ActionKind.OPEN_RELEASE
                            if prefer_bound_github:
                                item.status_detail = f"GitHub 已发布新版 {tag}（优先使用 GitHub 发布源）"
                            elif item.source.lower() == "winget":
                                item.status_detail = f"GitHub 上游已发布 {tag}（WinGet 源暂未同步）"
                            else:
                                item.status_detail = f"GitHub 已发布新版 {tag}"
                    changed = True
                    updated_count += 1
                elif cmp_res is not None and cmp_res >= 0:
                    if release_url and not item.release_url:
                        item.release_url = release_url
                        changed = True
                    if item.status == PackageStatus.UNTRACKED:
                        item.status = PackageStatus.UP_TO_DATE
                        item.status_detail = "已通过 GitHub 校验，当前已是最新"
                        changed = True

                if changed and on_item_updated is not None:
                    on_item_updated(item)

        if on_progress is not None:
            on_progress(
                ScanProgress(
                    stage="github",
                    message=f"GitHub 校验完成（{total} 个仓库）",
                    completed=total,
                    total=total,
                    provider="github",
                    items_found=updated_count,
                    done=True,
                )
            )
        return warnings

    def scan_standalone_watches(
        self,
        watch: WatchConfig,
        storage: AppStorage,
        token: CancellationToken | None = None,
    ) -> list[PackageItem]:
        """Scan portable/standalone software entries defined in `watch.standalone`.

        Resolves local version via PE metadata (`read_pe_version_info`) or
        `entry.version_cmd`, then compares against GitHub 302 latest release.
        """
        if not watch.standalone:
            return []

        from sofc.providers.winget import (
            read_pe_version_info,
            run_command_cancellable,
        )

        items: list[PackageItem] = []
        for entry in watch.standalone:
            if token is not None:
                token.raise_if_cancelled("便携软件检测已取消")
            items.append(
                self._scan_single_standalone(
                    entry,
                    storage=storage,
                    token=token,
                    read_pe_fn=read_pe_version_info,
                    run_cmd_fn=run_command_cancellable,
                )
            )
        return items

    def _scan_single_standalone(
        self,
        entry: StandaloneWatchEntry,
        *,
        storage: AppStorage,
        token: CancellationToken | None,
        read_pe_fn: Callable[[str | Path], tuple[str, str]],
        run_cmd_fn: Callable[..., tuple[int, str, str]],
    ) -> PackageItem:
        installed = ""
        publisher = ""
        install_location = ""
        local_note = ""

        if entry.exe:
            expanded = os.path.expandvars(os.path.expanduser(entry.exe))
            exe_path = Path(expanded)
            install_location = str(exe_path.parent)
            if exe_path.is_file():
                pe_ver, pe_company = read_pe_fn(exe_path)
                if pe_ver:
                    installed = pe_ver
                if pe_company:
                    publisher = pe_company
            else:
                local_note = f"未找到本地文件：{expanded}"

        if (not installed or is_unknown_version(installed)) and entry.version_cmd:
            cmd = [
                os.path.expandvars(os.path.expanduser(part))
                for part in entry.version_cmd
            ]
            try:
                rc, stdout_text, stderr_text = run_cmd_fn(
                    cmd,
                    timeout=8,
                    token=token,
                )
                combined = "\n".join(p for p in (stdout_text, stderr_text) if p)
                ver = _extract_version_from_output(combined, entry.version_regex)
                if ver:
                    installed = ver
                    local_note = ""
                elif rc != 0 and not local_note:
                    local_note = f"版本命令执行失败（返回码 {rc}）"
            except CancelledError:
                raise
            except Exception as exc:
                if not local_note:
                    local_note = f"执行版本命令失败：{exc}"

        repo = _normalize_repo_spec(entry.repo)
        tag = ""
        release_url = f"https://github.com/{repo}/releases" if repo else ""
        if repo:
            cache_key = f"gh_302:{repo.lower()}"
            cached = storage.get_http_cache(cache_key, allow_expired=False)
            if cached is not None and cached.tag:
                tag = cached.tag
                release_url = cached.url or release_url
            else:
                probed_tag, probed_url = probe_latest_tag_302(
                    repo,
                    timeout=self.timeout,
                )
                if probed_tag:
                    tag = probed_tag
                    release_url = probed_url or release_url
                    storage.set_http_cache(
                        cache_key,
                        "",
                        tag,
                        release_url,
                        "",
                        self.ttl_seconds,
                    )

        display_installed = installed or "Unknown"
        available = ""
        major = False
        action_kind = ActionKind.OPEN_RELEASE if (release_url or repo) else ActionKind.READ_ONLY

        if is_unknown_version(display_installed):
            status = PackageStatus.NEEDS_REVIEW
            available = tag
            status_detail = local_note or "无法确定便携版当前版本号，请检查配置"
        elif tag:
            cmp_res = compare_versions(display_installed, tag)
            if cmp_res is not None and cmp_res < 0:
                status = PackageStatus.UPDATABLE
                available = tag
                major = is_major_upgrade(display_installed, tag)
                status_detail = f"便携版可在 GitHub 更新至 {tag}"
            elif cmp_res is not None and cmp_res >= 0:
                status = PackageStatus.UP_TO_DATE
                status_detail = "便携版已是最新"
            else:
                status = PackageStatus.NEEDS_REVIEW
                available = tag
                status_detail = f"版本号格式无法精确比对（GitHub 最新：{tag}）"
        else:
            status = PackageStatus.UNTRACKED if repo else PackageStatus.NEEDS_REVIEW
            status_detail = (
                "未能从 GitHub 获取最新 Release"
                if repo
                else "独立监控条目未配置 GitHub 仓库"
            )

        pkg_id = entry.key
        return PackageItem(
            key=make_package_key("portable", pkg_id, display_installed),
            provider="portable",
            id=pkg_id,
            name=entry.name,
            installed=display_installed,
            available=available,
            source="github" if repo else "portable",
            category=_coerce_category(entry.category),
            status=status,
            action_kind=action_kind,
            owner="portable",
            upgrade_hint="从 GitHub 发布页下载便携版覆盖更新" if repo else "",
            is_major_upgrade=major,
            publisher=publisher,
            install_location=install_location,
            release_url=release_url,
            github_repo=repo,
            via_github=bool(repo),
            status_detail=status_detail,
            metadata={
                "exe": entry.exe,
                "version_cmd": list(entry.version_cmd),
                "github_tag": tag,
                "github_url": release_url,
            },
        )

    def fetch_notes(
        self,
        repo: str,
        storage: AppStorage,
        target_tag: str = "",
        token: CancellationToken | None = None,
    ) -> ReleaseNotes:
        """Fetch GitHub release notes with SQLite cache, ETag REST, and Atom fallback."""
        if token is not None:
            token.raise_if_cancelled("获取更新日志已取消")

        norm_repo = _normalize_repo_spec(repo)
        if not norm_repo:
            return ReleaseNotes(text="", release_url="", homepage="", source="github", version=target_tag)

        homepage = f"https://github.com/{norm_repo}"
        clean_tag = target_tag.strip()
        notes_key = f"github:{norm_repo.lower()}"
        ver_key = clean_tag or "latest"

        cached_notes = storage.get_notes(notes_key, ver_key)
        if cached_notes:
            default_url = (
                f"{homepage}/releases/tag/{urllib.parse.quote(clean_tag, safe='')}"
                if clean_tag
                else f"{homepage}/releases"
            )
            http_key = (
                f"gh_rest:{norm_repo.lower()}:tag:{clean_tag}"
                if clean_tag
                else f"gh_rest:{norm_repo.lower()}:latest"
            )
            http_hit = storage.get_http_cache(http_key, allow_expired=True)
            resolved_url = (http_hit.url if http_hit and http_hit.url else default_url)
            resolved_ver = (http_hit.tag if http_hit and http_hit.tag else clean_tag)
            return ReleaseNotes(
                text=cached_notes,
                release_url=resolved_url,
                homepage=homepage,
                source="cache",
                version=resolved_ver,
            )

        if token is not None:
            token.raise_if_cancelled("获取更新日志已取消")

        notes, release_url, resolved_tag = fetch_release_notes_rest(
            norm_repo,
            storage,
            auth_token=self._get_auth_token(),
            timeout=self.timeout,
            target_tag=clean_tag,
        )
        source = "github_rest"

        if not notes:
            if token is not None:
                token.raise_if_cancelled("获取更新日志已取消")
            atom_notes, atom_url = fetch_release_notes_atom(
                norm_repo,
                target_tag=clean_tag,
                timeout=self.timeout,
            )
            if atom_notes:
                notes = atom_notes
                source = "github_atom"
            if atom_url and not release_url:
                release_url = atom_url
            if not resolved_tag and atom_url:
                atom_tag, _ = _extract_tag_from_release_url(atom_url)
                resolved_tag = atom_tag

        if notes:
            storage.set_notes(notes_key, ver_key, notes)
            if resolved_tag and resolved_tag != ver_key:
                storage.set_notes(notes_key, resolved_tag, notes)

        if not release_url:
            release_url = (
                f"{homepage}/releases/tag/{urllib.parse.quote(resolved_tag or clean_tag, safe='')}"
                if (resolved_tag or clean_tag)
                else f"{homepage}/releases"
            )

        return ReleaseNotes(
            text=notes,
            release_url=release_url,
            homepage=homepage,
            source=source,
            version=resolved_tag or clean_tag,
        )

    def resolve_windows_asset(
        self,
        item: PackageItem,
        storage: AppStorage,
        token: CancellationToken | None = None,
        *,
        arch: str = "",
        prefer_portable: bool = False,
    ) -> tuple[GitHubAsset | None, str]:
        """Resolve the best Windows release asset and optional SHA256 checksum for `item`."""
        if token is not None:
            token.raise_if_cancelled("解析 GitHub 安装包已取消")

        if item.is_mismatch_blocked:
            orig_detail = str(item.metadata.get("_orig_status_detail") or "").strip()
            return None, orig_detail or item.status_detail or "检测到发布者冲突，已禁止解析 GitHub 安装包"

        repo = _normalize_repo_spec(item.github_repo) or self.discover_repo(item, storage)
        if not repo:
            return None, "该软件尚未关联 GitHub 仓库"

        shown = (item.available or "").strip()
        if compare_versions(item.installed, shown) != -1:
            return None, "无法确认所选版本比已安装版本更新，请重新扫描或手动查看发布页"

        meta_tag = str(item.metadata.get("github_tag") or "").strip()
        url_tag, _ = _extract_tag_from_release_url(item.release_url)
        target_tag = next(
            (tag for tag in (meta_tag, url_tag) if matches_concrete_version(tag, shown)),
            shown,
        )
        assets, resolved_tag = fetch_release_assets(
            repo, storage, target_tag=target_tag,
            auth_token=self._get_auth_token(), timeout=self.timeout,
        )
        if not assets and target_tag:
            latest_assets, latest_tag = fetch_release_assets(
                repo, storage, target_tag="",
                auth_token=self._get_auth_token(), timeout=self.timeout,
            )
            if latest_assets and matches_concrete_version(latest_tag, shown):
                assets, resolved_tag = latest_assets, latest_tag
        if token is not None:
            token.raise_if_cancelled("解析 GitHub 安装包已取消")
        if not assets or not matches_concrete_version(resolved_tag, shown):
            return None, f"GitHub {repo} 未提供与所选版本 {shown} 一致的下载项；未自动切换版本"

        def asset_key(url: str) -> tuple[str, str] | None:
            try:
                parts = urllib.parse.urlsplit(url)
            except ValueError:
                return None
            path = parts.path.strip("/").split("/")
            if (
                parts.scheme != "https" or parts.netloc.lower() != "github.com"
                or parts.query or parts.fragment or len(path) != 6
                or "/".join(path[:2]).casefold() != repo.casefold()
                or path[2:4] != ["releases", "download"]
                or not matches_concrete_version(urllib.parse.unquote(path[4]), shown)
            ):
                return None
            return (urllib.parse.unquote(path[4]), urllib.parse.unquote(path[5]))

        assets = [
            asset for asset in assets
            if asset_key(asset.download_url) and
            (not asset.tag or matches_concrete_version(asset.tag, shown))
        ]
        use_portable = bool(prefer_portable or item.provider == "portable" or item.owner == "portable")
        chosen_arch = _normalize_arch(arch or str(item.metadata.get("installed_architecture") or ""))
        is_winget = item.provider.casefold() == item.source.casefold() == "winget"
        manifest_hash = ""
        candidate_assets = assets
        if is_winget:
            from sofc.providers.winget import WinGetProvider

            winget_label = str(item.metadata.get("winget_available") or shown)
            version = winget_label if matches_concrete_version(winget_label, shown) else shown
            manifest = WinGetProvider().fetch_installer_info(
                item, token=token, target_version=clean_version(version), architecture=chosen_arch,
            )
            key = asset_key(str(manifest.get("url") or ""))
            matched = [asset for asset in assets if key and asset_key(asset.download_url) == key]
            manifest_hash = str(manifest.get("sha256") or "").lower()
            if len(matched) == 1 and re.fullmatch(r"[0-9a-f]{64}", manifest_hash):
                exact = matched[0]
                if exact.sha256 and exact.sha256.casefold() != manifest_hash:
                    return None, "WinGet 与 GitHub 公布的安装包哈希不一致，未下载"
                candidate_assets = [exact, *(a for a in assets if _is_checksum_asset_name(a.name))]
            else:
                manifest_hash = ""
                if item.metadata.get("installed_scope") or item.metadata.get("installed_installer_type"):
                    return None, "无法确认 GitHub 安装包与当前安装范围或类型一致，请在发布页手动选择"
        best_asset, checksum_asset = select_best_windows_asset(
            candidate_assets, arch=chosen_arch, prefer_portable=use_portable,
            require_unique=is_winget and not bool(manifest_hash),
        )
        if best_asset is None:
            return None, f"GitHub {repo} ({resolved_tag}) 的 Windows 安装变体无法唯一确认，请在发布页选择"

        # Clone so we never mutate cached objects unexpectedly
        resolved = GitHubAsset(
            name=best_asset.name,
            download_url=best_asset.download_url,
            size=best_asset.size,
            content_type=best_asset.content_type,
            sha256=manifest_hash or best_asset.sha256,
            tag=best_asset.tag or resolved_tag,
        )

        if (
            not resolved.sha256
            and checksum_asset is not None
            and checksum_asset.download_url
            and (checksum_asset.size == 0 or checksum_asset.size <= MAX_CHECKSUM_BYTES)
        ):
            if token is not None:
                token.raise_if_cancelled("校验哈希读取已取消")
            chk_key = f"gh_chk:{repo.lower()}:{resolved.tag or 'latest'}:{checksum_asset.name.lower()}"
            cached_chk = storage.get_http_cache(chk_key, allow_expired=False)
            chk_text = ""
            if cached_chk is not None and cached_chk.notes:
                chk_text = cached_chk.notes
            else:
                req = urllib.request.Request(
                    checksum_asset.download_url,
                    headers={"User-Agent": USER_AGENT},
                )
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        raw_bytes = resp.read(MAX_CHECKSUM_BYTES + 1)
                    if len(raw_bytes) <= MAX_CHECKSUM_BYTES:
                        chk_text = raw_bytes.decode("utf-8", errors="replace")
                        storage.set_http_cache(
                            chk_key,
                            "",
                            resolved.tag,
                            checksum_asset.download_url,
                            chk_text,
                            DEFAULT_ASSETS_TTL_SECONDS,
                        )
                except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                    chk_text = ""

            if chk_text:
                parsed_sha = parse_checksum_text(chk_text, resolved.name)
                if parsed_sha:
                    resolved.sha256 = parsed_sha

        item.github_asset_name = resolved.name
        return resolved, ""
