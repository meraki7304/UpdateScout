# -*- coding: utf-8 -*-
"""Robust version normalization, parsing, comparison, and major-upgrade detection."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

# Tokens that explicitly indicate an unknown or non-numeric version.
_UNKNOWN_TOKENS = frozenset(
    {
        "",
        "unknown",
        "未知",
        "n/a",
        "na",
        "none",
        "null",
        "nil",
        "-",
        "—",
        "--",
        "?",
        "latest",
        "stable",
        "nightly",
        "canary",
        "main",
        "master",
    }
)

# Inequality / range markers emitted by winget (e.g. "< 1.8.12", "> 2.0.0")
# or package specs; these cannot be compared precisely.
_INEQUALITY_RE = re.compile(r"^(?:<=|>=|<|>|~|\^)\s*")

# Trailing architecture / bitness tags occasionally appended by Windows ARP entries.
_TRAILING_ARCH_RE = re.compile(
    r"\s*\((?:x64|x86|amd64|arm64|ia32|32-?bit|64-?bit)\)\s*$",
    re.IGNORECASE,
)

# Leading tag prefixes (e.g. "release-1.0", "release_2.3", "ver1.2", "v2.0", "r24").
_WORD_PREFIX_RE = re.compile(
    r"^(?:release|rel|version|ver)(?:[\s._/-]+|(?=\d))",
    re.IGNORECASE,
)
_V_PREFIX_RE = re.compile(r"^[vV](?:[\s._/-]+(?=\d)|(?=\d))")
_R_PREFIX_RE = re.compile(r"^[rR](?:[-_](?=\d)|(?=\d))")
# Package-prefixed GitHub tags: "bun-v1.2.3", "cli/v2.65.0", "jq-1.7.1", "go1.24.1".
_PKG_V_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*[-_/][vV](?=\d+(?:\.\d+)*)")
_PKG_DOTTED_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*[-_/](?=\d+\.\d+)")
_GO_PREFIX_RE = re.compile(r"^go(?=\d+\.\d+)", re.IGNORECASE)

_CORE_RE = re.compile(r"^(?P<core>\d+(?:\.\d+)*(?:_\d+)?)")
_BUILD_RE = re.compile(r"^[0-9A-Za-z._-]+$")
_PRERELEASE_HYPHEN_RE = re.compile(r"^-(?P<pre>[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)*)$")
_PRERELEASE_INLINE_RE = re.compile(
    r"^\.?(?P<pre>(?:(?:dev|snapshot|nightly|canary|alpha|beta|preview|pre|rc)"
    r"(?:[._-]?\d+(?:[._-][0-9A-Za-z]+)*)?)|"
    r"(?:(?:a|b|c)[._-]?\d+(?:[._-][0-9A-Za-z]+)*))$",
    re.IGNORECASE,
)
_POST_RE = re.compile(r"^[._-]?post[._-]?(?P<num>\d+)$", re.IGNORECASE)
_GIT_WINDOWS_POST_RE = re.compile(
    r"^\.windows\.(?P<num>\d+)(?:\.(?P<extra>\d+))?$",
    re.IGNORECASE,
)
_PRE_SPLIT_RE = re.compile(r"[._-]+")
_PRE_SUBTOKEN_RE = re.compile(r"[A-Za-z]+|\d+")

_PRE_STAGE_MAP: dict[str, tuple[int, str]] = {
    "dev": (0, "dev"),
    "snapshot": (2, "snapshot"),
    "nightly": (4, "nightly"),
    "canary": (6, "canary"),
    "a": (10, "alpha"),
    "alpha": (10, "alpha"),
    "b": (20, "beta"),
    "beta": (20, "beta"),
    "pre": (30, "pre"),
    "preview": (30, "pre"),
    "c": (40, "rc"),
    "rc": (40, "rc"),
}

PreToken = tuple[int, int, int | str]
PostToken = tuple[int, int | str]


def _trimmed_release(release: tuple[int, ...]) -> tuple[int, ...]:
    end = len(release)
    while end > 1 and release[end - 1] == 0:
        end -= 1
    return release[:end]


def _parse_prerelease(pre_str: str) -> tuple[PreToken, ...]:
    tokens: list[PreToken] = []
    for part in _PRE_SPLIT_RE.split(pre_str):
        if not part:
            continue
        for sub in _PRE_SUBTOKEN_RE.findall(part):
            if sub.isdigit():
                tokens.append((60, 1, int(sub)))
            else:
                low = sub.lower()
                stage_info = _PRE_STAGE_MAP.get(low)
                if stage_info is not None:
                    stage, canonical = stage_info
                    tokens.append((stage, 0, canonical))
                else:
                    tokens.append((50, 0, low))
    return tuple(tokens)


@dataclass(frozen=True)
class ParsedVersion:
    """Structured, totally-ordered representation of a comparable version string."""

    raw: str
    cleaned: str
    release: tuple[int, ...]
    prerelease: tuple[PreToken, ...] = ()
    post: tuple[PostToken, ...] = ()
    build: str = ""

    @property
    def major(self) -> int:
        return self.release[0]

    @property
    def minor(self) -> int:
        return self.release[1] if len(self.release) > 1 else 0

    @property
    def patch(self) -> int:
        return self.release[2] if len(self.release) > 2 else 0

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    @property
    def is_postrelease(self) -> bool:
        return bool(self.post)

    @property
    def is_calver(self) -> bool:
        return is_calver(self)

    def _cmp_key(self) -> tuple[Any, ...]:
        # Build metadata (+build.45) is intentionally excluded per SemVer 2.0.0.
        return (
            _trimmed_release(self.release),
            0 if self.prerelease else 1,
            self.prerelease,
            self.post,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ParsedVersion):
            return NotImplemented
        return self._cmp_key() == other._cmp_key()

    def __hash__(self) -> int:
        return hash(self._cmp_key())

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ParsedVersion):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, ParsedVersion):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, ParsedVersion):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, ParsedVersion):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()


def clean_version(v: str) -> str:
    """Strip common tag prefixes (v/V/ver/release-/release_/r/pkg-v).

    Returns an empty string (uncomparable marker) when the version is empty,
    unknown, or carries an inexact inequality marker such as '< 1.8.12'.
    """
    if not isinstance(v, str):
        return ""
    s = v.strip()
    if not s or s.lower() in _UNKNOWN_TOKENS:
        return ""
    if _INEQUALITY_RE.match(s):
        return ""

    s = _TRAILING_ARCH_RE.sub("", s).strip()
    if not s:
        return ""

    # Strip known prefixes (e.g., "release-v1.0" -> "v1.0" -> "1.0").
    for _ in range(3):
        prev = s
        if _WORD_PREFIX_RE.match(s):
            s = _WORD_PREFIX_RE.sub("", s, count=1).strip()
        elif _V_PREFIX_RE.match(s):
            s = _V_PREFIX_RE.sub("", s, count=1).strip()
        elif _R_PREFIX_RE.match(s):
            s = _R_PREFIX_RE.sub("", s, count=1).strip()
        elif _PKG_V_PREFIX_RE.match(s):
            s = _PKG_V_PREFIX_RE.sub("", s, count=1).strip()
        elif _PKG_DOTTED_PREFIX_RE.match(s):
            s = _PKG_DOTTED_PREFIX_RE.sub("", s, count=1).strip()
        elif _GO_PREFIX_RE.match(s):
            s = _GO_PREFIX_RE.sub("", s, count=1).strip()
        if s == prev:
            break

    if not s or not s[0].isdigit():
        return ""
    return s


def parse_version(v: str) -> ParsedVersion | None:
    """Parse a version string into ParsedVersion, or return None if uncomparable.

    Never coerces unparseable or unknown versions to [0].
    """
    cleaned = clean_version(v)
    if not cleaned:
        return None

    if "+" in cleaned:
        main_part, build = cleaned.split("+", 1)
        if not build or not _BUILD_RE.fullmatch(build):
            return None
    else:
        main_part, build = cleaned, ""

    core_match = _CORE_RE.match(main_part)
    if not core_match:
        return None

    core_str = core_match.group("core")
    release = tuple(int(seg) for seg in re.split(r"[._]", core_str))
    rest = main_part[core_match.end() :]

    prerelease: tuple[PreToken, ...] = ()
    post: tuple[PostToken, ...] = ()

    if rest:
        post_match = _POST_RE.fullmatch(rest)
        if post_match:
            post = ((1, "post"), (0, int(post_match.group("num"))))
        else:
            git_win_match = _GIT_WINDOWS_POST_RE.fullmatch(rest)
            if git_win_match:
                post_items: list[PostToken] = [
                    (1, "windows"),
                    (0, int(git_win_match.group("num"))),
                ]
                if git_win_match.group("extra") is not None:
                    post_items.append((0, int(git_win_match.group("extra"))))
                post = tuple(post_items)
            else:
                pre_match = _PRERELEASE_HYPHEN_RE.fullmatch(rest) or _PRERELEASE_INLINE_RE.fullmatch(rest)
                if not pre_match:
                    return None
                prerelease = _parse_prerelease(pre_match.group("pre"))
                if not prerelease:
                    return None

    return ParsedVersion(
        raw=v,
        cleaned=cleaned,
        release=release,
        prerelease=prerelease,
        post=post,
        build=build,
    )


def is_unknown_version(v: str) -> bool:
    """Return True if v is empty, unknown, inexact ('< x.y.z'), or unparseable."""
    return parse_version(v) is None


def matches_concrete_version(candidate: str, target: str) -> bool:
    """Match version labels across catalogues without dropping variant suffixes."""
    a = clean_version(candidate)
    b = clean_version(target)
    return bool(a and b and a.casefold() == b.casefold())


def compare_versions(a: str, b: str) -> int | None:
    """Compare two version strings.

    Returns:
        -1 if a < b, 0 if a == b, 1 if a > b, or None if either cannot be parsed.
    """
    pa = parse_version(a)
    pb = parse_version(b)
    if pa is None or pb is None:
        return None
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def is_calver(v: str | ParsedVersion) -> bool:
    """Heuristic check for calendar-based versions (YYYY.x, YYYYMM, YYYYMMDD)."""
    parsed = v if isinstance(v, ParsedVersion) else parse_version(v)
    if parsed is None:
        return False
    first = parsed.release[0]
    if 2000 <= first <= 2099:
        return True
    if 200001 <= first <= 209912:
        month = first % 100
        return 1 <= month <= 12
    if 20000101 <= first <= 20991231:
        month = (first // 100) % 100
        day = first % 100
        return 1 <= month <= 12 and 1 <= day <= 31
    return False


def is_major_upgrade(installed: str, available: str) -> bool:
    """Return True when upgrading crosses an established major version boundary.

    Conditions:
      - Both versions parse cleanly and available > installed
      - installed major >= 1 and available major > installed major
      - Neither version uses calendar versioning (e.g. 2025.12 -> 2026.1)
    """
    pa = parse_version(installed)
    pb = parse_version(available)
    if pa is None or pb is None:
        return False
    if pb <= pa:
        return False
    if is_calver(pa) or is_calver(pb):
        return False
    return pa.major >= 1 and pb.major > pa.major


def extract_major(v: str) -> int | None:
    """Return the major version integer, or None if unparseable."""
    parsed = parse_version(v)
    return parsed.major if parsed is not None else None


def extract_minor(v: str) -> tuple[int, int] | None:
    """Return (major, minor) tuple (minor defaults to 0 for single-part versions), or None."""
    parsed = parse_version(v)
    return (parsed.major, parsed.minor) if parsed is not None else None
