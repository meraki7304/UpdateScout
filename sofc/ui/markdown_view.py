# -*- coding: utf-8 -*-
"""Pure-Python Markdown noise cleaner and styled Tkinter rich-text viewer.

Zero third-party dependencies — built on `re`, `html`, `urllib.parse`,
`webbrowser`, and `tkinter` / `tkinter.ttk`.

Provides:
- `clean_markdown_noise(raw: str, *, github_repo: str = "") -> list[Block]`
- `parse_inline_spans(text: str, *, github_repo: str = "") -> tuple[InlineSpan, ...]`
- `is_safe_http_url(url: str) -> bool`
- `MarkdownText(ttk.Frame)`: read-only, selectable, Ctrl+C copyable rich-text
  widget with dynamic Light/Dark theming, safe clickable links, and hover
  status callbacks.
"""
from __future__ import annotations

from dataclasses import dataclass
import html
import re
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable
from urllib.parse import urlsplit
import webbrowser

from .theme import DpiScaler, LIGHT_PALETTE, resolve_fonts

# ---------------------------------------------------------------- Data Models

@dataclass(frozen=True)
class InlineSpan:
    """Single styled inline run inside a Markdown block."""

    kind: str       # "text" | "bold" | "italic" | "code" | "link"
    text: str
    href: str = ""  # populated only when kind == "link" (always http/https)


@dataclass(frozen=True)
class Block:
    """Parsed structural Markdown block."""

    kind: str                             # "h1"|"h2"|"h3"|"paragraph"|"bullet"|"ordered"|"quote"|"code_block"|"hr"
    spans: tuple[InlineSpan, ...] = ()
    text: str = ""
    level: int = 0                        # heading level (1..3) or list indent depth (0..4)
    marker: str = ""                      # bullet/ordered marker or code block language


# ---------------------------------------------------------------- URL Safety

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def is_safe_http_url(url: str) -> bool:
    """Allow only well-formed `http://` or `https://` URLs with a host."""
    if not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return False
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if not parsed.netloc or parsed.netloc.startswith("."):
        return False
    return True


def _normalize_github_repo(github_repo: str) -> str:
    repo = github_repo.strip().strip("/")
    if not repo or ".." in repo:
        return ""
    return repo if _GITHUB_REPO_RE.match(repo) else ""


def _trim_url_trailing(url: str) -> tuple[str, str]:
    """Strip trailing sentence punctuation / unbalanced brackets from bare URLs."""
    trailing = ""
    while url:
        last = url[-1]
        if last in ".,;:!?'\"":
            trailing = last + trailing
            url = url[:-1]
            continue
        if last == ")" and url.count(")") > url.count("("):
            trailing = last + trailing
            url = url[:-1]
            continue
        if last == "]" and url.count("]") > url.count("["):
            trailing = last + trailing
            url = url[:-1]
            continue
        break
    return url, trailing


# ---------------------------------------------------------------- Inline Parser

_INLINE_TOKEN_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<mdlink>\[(?P<label>[^\]\n]+)\]\((?P<href>(?:[^()\s]+|\([^()\s]*\))+)(?:\s+\"[^\"]*\")?\))"
    r"|(?P<bold>\*\*(?P<bold_text>[^*\n]+?)\*\*)"
    r"|(?P<url>https?://[^\s<>]+)"
    r"|(?P<issue>(?<![A-Za-z0-9_/&#])#(?P<issue_num>\d{1,7})\b)"
)


def _strip_inner_emphasis(label: str) -> str:
    """Strip redundant surrounding `**...**` inside a Markdown link label."""
    stripped = label.strip()
    if len(stripped) > 4 and stripped.startswith("**") and stripped.endswith("**"):
        return stripped[2:-2]
    return label


def _append_span(spans: list[InlineSpan], span: InlineSpan) -> None:
    if not span.text:
        return
    if span.kind == "text" and spans and spans[-1].kind == "text":
        spans[-1] = InlineSpan("text", spans[-1].text + span.text)
    else:
        spans.append(span)


def parse_inline_spans(
    text: str,
    *,
    github_repo: str = "",
) -> tuple[InlineSpan, ...]:
    """Parse inline code, bold, safe links, bare URLs, and optional `#PR` links."""
    if not text:
        return ()

    repo = _normalize_github_repo(github_repo)
    spans: list[InlineSpan] = []
    pos = 0

    for match in _INLINE_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            _append_span(spans, InlineSpan("text", text[pos:start]))

        if match.group("code") is not None:
            raw_code = match.group("code")[1:-1]
            _append_span(spans, InlineSpan("code", raw_code))
        elif match.group("mdlink") is not None:
            label = _strip_inner_emphasis(match.group("label"))
            href = match.group("href").strip()
            if is_safe_http_url(href):
                _append_span(spans, InlineSpan("link", label, href=href))
            else:
                # Unsafe protocol (javascript:, file:, data:, etc.) -> plain text
                _append_span(spans, InlineSpan("text", label))
        elif match.group("bold") is not None:
            bold_text = match.group("bold_text")
            if any(ch in bold_text for ch in ("`", "[", "#")) or "http" in bold_text:
                for inner in parse_inline_spans(bold_text, github_repo=github_repo):
                    if inner.kind == "text":
                        _append_span(spans, InlineSpan("bold", inner.text))
                    else:
                        _append_span(spans, inner)
            else:
                _append_span(spans, InlineSpan("bold", bold_text))
        elif match.group("url") is not None:
            raw_url = match.group("url")
            clean_url, trailing = _trim_url_trailing(raw_url)
            if is_safe_http_url(clean_url):
                _append_span(spans, InlineSpan("link", clean_url, href=clean_url))
            else:
                _append_span(spans, InlineSpan("text", clean_url))
            if trailing:
                _append_span(spans, InlineSpan("text", trailing))
        elif match.group("issue") is not None:
            issue_num = match.group("issue_num")
            if repo:
                href = f"https://github.com/{repo}/issues/{issue_num}"
                _append_span(spans, InlineSpan("link", f"#{issue_num}", href=href))
            else:
                _append_span(spans, InlineSpan("text", f"#{issue_num}"))

        pos = end

    if pos < len(text):
        _append_span(spans, InlineSpan("text", text[pos:]))

    return tuple(spans)


# ---------------------------------------------------------------- Noise Cleaner

_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})\s*([A-Za-z0-9_+.#-]*)\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_PRE_CODE_RE = re.compile(
    r"<pre\b[^>]*>\s*<code\b[^>]*>(.*?)</code>\s*</pre>",
    re.IGNORECASE | re.DOTALL,
)
_MD_BADGE_LINK_RE = re.compile(
    r"\[\s*!\[[^\]]*\]\((?:[^()\s]+|\([^()\s]*\))*\)\s*\]\((?:[^()\s]+|\([^()\s]*\))*\)"
)
_MD_BADGE_REF_RE = re.compile(
    r"\[\s*!\[[^\]]*\]\[[^\]]*\]\s*\]\[[^\]]*\]"
)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?:[^()\s]+|\([^()\s]*\))*\)")
_MD_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\[[^\]]*\]")

_HTML_ANCHOR_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_HTML_HEADING_RE = re.compile(
    r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL
)
_HTML_SUMMARY_RE = re.compile(
    r"<summary\b[^>]*>(.*?)</summary>", re.IGNORECASE | re.DOTALL
)
_HTML_CODE_RE = re.compile(r"<code\b[^>]*>([^<\n]*?)</code>", re.IGNORECASE)
_HTML_STRONG_RE = re.compile(
    r"<(?:strong|b)\b[^>]*>([^<\n]+?)</(?:strong|b)>", re.IGNORECASE
)
_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_HR_RE = re.compile(r"<hr\b[^>]*/?>", re.IGNORECASE)
_HTML_LI_OPEN_RE = re.compile(r"<li\b[^>]*>\s*", re.IGNORECASE)
_HTML_CELL_CLOSE_RE = re.compile(r"</t[dh]\s*>", re.IGNORECASE)
_HTML_BLOCK_BREAK_RE = re.compile(
    r"</?(?:p|div|section|article|header|footer|details|ul|ol|table|thead|tbody|tr|blockquote|summary|li|h[1-6])\b[^>]*>",
    re.IGNORECASE,
)
_HTML_ANY_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*?)?/?>")
_INLINE_CODE_MASK_RE = re.compile(r"`[^`\n]+`")
_REF_DEF_RE = re.compile(r"^[ \t]*\[([^\]]+)\]:[ \t]*(\S+)(?:[ \t]+\"[^\"]*\")?[ \t]*$")
_REF_LINK_RE = re.compile(r"\[([^\]\n]+)\]\[([^\]\n]*)\]")

_HEADING_RE = re.compile(r"^[ \t]*(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^[ \t]*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")
_QUOTE_RE = re.compile(r"^[ \t]*>\s?(.*)$")
_BULLET_RE = re.compile(r"^([ \t]*)[-*+]\s+(.*)$")
_ORDERED_RE = re.compile(r"^([ \t]*)(\d+)[.)]\s+(.*)$")
_TASK_PREFIX_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")


def _split_fenced_segments(raw: str) -> list[tuple[str, Any]]:
    """Split input into `('text', str)` and `('code', (lang, body))` segments."""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[tuple[str, Any]] = []
    text_buf: list[str] = []

    in_code = False
    fence_char = ""
    fence_len = 0
    code_lang = ""
    code_buf: list[str] = []

    for line in lines:
        if not in_code:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                if text_buf:
                    segments.append(("text", "\n".join(text_buf)))
                    text_buf = []
                fence = m.group(1)
                fence_char = fence[0]
                fence_len = len(fence)
                code_lang = m.group(2).strip()
                code_buf = []
                in_code = True
            else:
                text_buf.append(line)
        else:
            stripped = line.strip()
            if (
                stripped
                and len(stripped) >= fence_len
                and set(stripped) == {fence_char}
            ):
                segments.append(("code", (code_lang, "\n".join(code_buf))))
                in_code = False
                code_buf = []
            else:
                code_buf.append(line)

    if in_code:
        segments.append(("code", (code_lang, "\n".join(code_buf))))
    if text_buf:
        segments.append(("text", "\n".join(text_buf)))
    return segments


def _collect_and_strip_ref_defs(text: str) -> tuple[str, dict[str, str]]:
    """Extract Markdown reference link definitions `[id]: url`."""
    defs: dict[str, str] = {}
    kept_lines: list[str] = []
    for line in text.split("\n"):
        m = _REF_DEF_RE.match(line)
        if m:
            key = m.group(1).strip().lower()
            url = m.group(2).strip().strip("<>")
            defs[key] = url
        else:
            kept_lines.append(line)
    return "\n".join(kept_lines), defs


def _clean_text_segment(segment: str, ref_defs: dict[str, str]) -> list[tuple[str, Any]]:
    """Clean HTML/badge noise from a non-fenced text chunk.

    May return embedded `('code', (lang, body))` segments if `<pre><code>`
    blocks were present in the HTML.
    """
    # Strip comments and script/style first
    cleaned = _HTML_COMMENT_RE.sub("", segment)
    cleaned = _SCRIPT_STYLE_RE.sub("", cleaned)

    # Extract HTML <pre><code> blocks as real code blocks before tag stripping
    pre_placeholders: list[tuple[str, str]] = []

    def _mask_pre(match: re.Match[str]) -> str:
        idx = len(pre_placeholders)
        code_body = html.unescape(match.group(1)).strip("\n")
        pre_placeholders.append(("", code_body))
        return f"\n\x00SOFC_PRE_{idx}\x00\n"

    cleaned = _PRE_CODE_RE.sub(_mask_pre, cleaned)

    # Protect inline backtick code spans so e.g. `<details>` stays literal
    code_masks: list[str] = []

    def _mask_inline_code(match: re.Match[str]) -> str:
        idx = len(code_masks)
        code_masks.append(match.group(0))
        return f"\x00SOFC_CODE_{idx}\x00"

    cleaned = _INLINE_CODE_MASK_RE.sub(_mask_inline_code, cleaned)

    # Strip GitHub badges and Markdown images
    cleaned = _MD_BADGE_LINK_RE.sub("", cleaned)
    cleaned = _MD_BADGE_REF_RE.sub("", cleaned)
    cleaned = _MD_IMAGE_RE.sub("", cleaned)
    cleaned = _MD_IMAGE_REF_RE.sub("", cleaned)

    # Convert HTML <a href="...">text</a> before stripping other tags
    def _replace_anchor(match: re.Match[str]) -> str:
        href = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        inner = match.group(4)
        # Drop image-only anchor tags (HTML badges)
        inner_no_img = _HTML_IMG_RE.sub("", inner)
        inner_plain = _HTML_ANY_TAG_RE.sub("", inner_no_img)
        inner_plain = re.sub(r"\s+", " ", inner_plain).strip()
        if not inner_plain:
            return ""
        href_unescaped = html.unescape(href).strip()
        if is_safe_http_url(href_unescaped):
            return f"[{inner_plain}]({href_unescaped})"
        return inner_plain

    cleaned = _HTML_ANCHOR_RE.sub(_replace_anchor, cleaned)
    cleaned = _HTML_IMG_RE.sub("", cleaned)

    # Convert semantic HTML tags to Markdown equivalents
    def _replace_heading(match: re.Match[str]) -> str:
        level = min(3, int(match.group(1)))
        inner = _HTML_ANY_TAG_RE.sub("", match.group(2))
        inner = re.sub(r"\s+", " ", inner).strip()
        if not inner:
            return "\n"
        return f"\n{'#' * level} {inner}\n"

    def _replace_summary(match: re.Match[str]) -> str:
        inner = _HTML_ANY_TAG_RE.sub("", match.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        if not inner:
            return "\n"
        return f"\n**{inner}**\n"

    cleaned = _HTML_HEADING_RE.sub(_replace_heading, cleaned)
    cleaned = _HTML_SUMMARY_RE.sub(_replace_summary, cleaned)
    cleaned = _HTML_CODE_RE.sub(lambda m: f"`{m.group(1)}`", cleaned)
    cleaned = _HTML_STRONG_RE.sub(lambda m: f"**{m.group(1)}**", cleaned)
    cleaned = _HTML_HR_RE.sub("\n---\n", cleaned)
    cleaned = _HTML_BR_RE.sub("\n", cleaned)
    cleaned = _HTML_LI_OPEN_RE.sub("\n- ", cleaned)
    cleaned = _HTML_CELL_CLOSE_RE.sub("  ", cleaned)
    cleaned = _HTML_BLOCK_BREAK_RE.sub("\n", cleaned)
    cleaned = _HTML_ANY_TAG_RE.sub("", cleaned)

    # Unescape HTML entities (&amp;, &lt;, &quot;, &nbsp;, etc.)
    cleaned = html.unescape(cleaned).replace("\u00a0", " ")

    # Resolve reference-style Markdown links `[label][ref]`
    if ref_defs:
        def _resolve_ref_link(match: re.Match[str]) -> str:
            label = match.group(1)
            ref_key = (match.group(2) or label).strip().lower()
            url = ref_defs.get(ref_key)
            if url:
                return f"[{label}]({url})"
            return match.group(0)

        cleaned = _REF_LINK_RE.sub(_resolve_ref_link, cleaned)

    # Restore protected inline code spans
    for idx, original_code in enumerate(code_masks):
        cleaned = cleaned.replace(f"\x00SOFC_CODE_{idx}\x00", original_code)

    # Split back around extracted <pre><code> blocks if any
    if not pre_placeholders:
        return [("text", cleaned)]

    out: list[tuple[str, Any]] = []
    parts = re.split(r"\x00SOFC_PRE_(\d+)\x00", cleaned)
    for i, part in enumerate(parts):
        if i % 2 == 0:
            if part:
                out.append(("text", part))
        else:
            out.append(("code", pre_placeholders[int(part)]))
    return out


def _normalize_blank_lines(text: str) -> str:
    """Trim trailing spaces per line and cap consecutive blank lines at 1."""
    lines = [line.rstrip() for line in text.split("\n")]
    normalized: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and normalized:
                normalized.append("")
        else:
            blank_run = 0
            normalized.append(line)
    while normalized and not normalized[-1].strip():
        normalized.pop()
    return "\n".join(normalized)


def _spans_plain_text(spans: tuple[InlineSpan, ...]) -> str:
    return "".join(s.text for s in spans)


def _parse_text_blocks(text: str, *, github_repo: str = "") -> list[Block]:
    """Parse normalized Markdown text into `Block` objects."""
    normalized = _normalize_blank_lines(text)
    if not normalized:
        return []

    blocks: list[Block] = []
    lines = normalized.split("\n")
    para_buf: list[str] = []
    quote_buf: list[str] = []

    def _flush_para() -> None:
        if not para_buf:
            return
        body = "\n".join(para_buf).strip()
        para_buf.clear()
        if not body:
            return
        spans = parse_inline_spans(body, github_repo=github_repo)
        blocks.append(Block(kind="paragraph", spans=spans, text=_spans_plain_text(spans)))

    def _flush_quote() -> None:
        if not quote_buf:
            return
        body = "\n".join(quote_buf).strip()
        quote_buf.clear()
        if not body:
            return
        spans = parse_inline_spans(body, github_repo=github_repo)
        blocks.append(Block(kind="quote", spans=spans, text=_spans_plain_text(spans)))

    for line in lines:
        if not line.strip():
            _flush_para()
            _flush_quote()
            continue

        # Blockquote
        m_quote = _QUOTE_RE.match(line)
        if m_quote:
            _flush_para()
            quote_buf.append(m_quote.group(1).strip())
            continue
        _flush_quote()

        # Heading (# / ## / ###..)
        m_heading = _HEADING_RE.match(line)
        if m_heading:
            _flush_para()
            lvl = min(3, len(m_heading.group(1)))
            content = m_heading.group(2).strip()
            if content:
                spans = parse_inline_spans(content, github_repo=github_repo)
                blocks.append(
                    Block(
                        kind=f"h{lvl}",
                        spans=spans,
                        text=_spans_plain_text(spans),
                        level=lvl,
                    )
                )
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            _flush_para()
            if not blocks or blocks[-1].kind != "hr":
                blocks.append(Block(kind="hr"))
            continue

        # Unordered list
        m_bullet = _BULLET_RE.match(line)
        if m_bullet:
            _flush_para()
            indent = len(m_bullet.group(1).expandtabs(2)) // 2
            content = m_bullet.group(2).strip()
            m_task = _TASK_PREFIX_RE.match(content)
            marker = "•"
            if m_task:
                marker = "☑" if m_task.group(1).lower() == "x" else "☐"
                content = m_task.group(2).strip()
            if content:
                spans = parse_inline_spans(content, github_repo=github_repo)
                blocks.append(
                    Block(
                        kind="bullet",
                        spans=spans,
                        text=_spans_plain_text(spans),
                        level=min(4, indent),
                        marker=marker,
                    )
                )
            continue

        # Ordered list
        m_ordered = _ORDERED_RE.match(line)
        if m_ordered:
            _flush_para()
            indent = len(m_ordered.group(1).expandtabs(2)) // 2
            num = m_ordered.group(2)
            content = m_ordered.group(3).strip()
            if content:
                spans = parse_inline_spans(content, github_repo=github_repo)
                blocks.append(
                    Block(
                        kind="ordered",
                        spans=spans,
                        text=_spans_plain_text(spans),
                        level=min(4, indent),
                        marker=f"{num}.",
                    )
                )
            continue

        # Normal paragraph line
        para_buf.append(line.strip())

    _flush_para()
    _flush_quote()
    return blocks


def clean_markdown_noise(raw: str, *, github_repo: str = "") -> list[Block]:
    """Clean GitHub Release Notes / Markdown noise and parse into `Block`s.

    - Strips HTML comments (`<!-- ... -->`), Markdown/HTML badges, images, and
      extraneous HTML tags while preserving `<a href>` links, `<summary>`,
      `<br>`, headings, lists, and HTML entities.
    - Preserves fenced code blocks (```` ``` ```` / `~~~`) verbatim.
    - Normalizes blank lines (never more than 1 consecutive blank break).
    - Parses inline bold, code, safe HTTP(S) links, bare URLs, and (when
      `github_repo="owner/repo"` is given) `#1234` issue/PR auto-links.
    """
    if not raw or not raw.strip():
        return []

    raw_segments = _split_fenced_segments(raw)

    # First pass: collect reference-link definitions across all non-code segments
    ref_defs: dict[str, str] = {}
    stripped_segments: list[tuple[str, Any]] = []
    for seg_type, payload in raw_segments:
        if seg_type == "text":
            stripped_text, defs = _collect_and_strip_ref_defs(payload)
            ref_defs.update(defs)
            stripped_segments.append(("text", stripped_text))
        else:
            stripped_segments.append((seg_type, payload))

    # Second pass: clean text segments & build structured blocks
    blocks: list[Block] = []
    for seg_type, payload in stripped_segments:
        if seg_type == "code":
            lang, body = payload
            blocks.append(Block(kind="code_block", text=body.strip("\n"), marker=lang))
            continue

        for sub_type, sub_payload in _clean_text_segment(payload, ref_defs):
            if sub_type == "code":
                lang, body = sub_payload
                blocks.append(Block(kind="code_block", text=body.strip("\n"), marker=lang))
            else:
                blocks.extend(_parse_text_blocks(sub_payload, github_repo=github_repo))

    # Trim leading/trailing horizontal rules that were only adjacent to stripped badges
    while blocks and blocks[0].kind == "hr":
        blocks.pop(0)
    while blocks and blocks[-1].kind == "hr":
        blocks.pop()

    return blocks


def blocks_to_plain_text(blocks: list[Block]) -> str:
    """Render parsed blocks to normalized plain text (max 1 consecutive blank)."""
    parts: list[str] = []
    for block in blocks:
        if block.kind == "hr":
            parts.append("---")
        elif block.kind == "code_block":
            parts.append(block.text)
        elif block.kind in ("bullet", "ordered"):
            indent = "  " * block.level
            parts.append(f"{indent}{block.marker} {block.text}")
        elif block.kind == "quote":
            parts.append("\n".join(f"> {ln}" for ln in block.text.split("\n")))
        else:
            parts.append(block.text)
    return "\n\n".join(p for p in parts if p)


# ---------------------------------------------------------------- Widget

class MarkdownText(ttk.Frame):
    """Styled read-only Markdown viewer with selectable text and safe links."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette: dict[str, str] | None = None,
        scaler: DpiScaler | None = None,
        on_link_hover: Callable[[str], None] | None = None,
        on_link_open: Callable[[str], None] | None = None,
        fonts: dict[str, tuple[Any, ...]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(master, **kwargs)
        self._palette: dict[str, str] = dict(palette) if palette else dict(LIGHT_PALETTE)
        self._scaler: DpiScaler = scaler if scaler is not None else DpiScaler.from_root(master)
        self._on_link_hover: Callable[[str], None] | None = on_link_hover
        self._on_link_open: Callable[[str], None] | None = on_link_open
        self._fonts: dict[str, tuple[Any, ...]] | None = fonts

        self._link_urls: dict[str, str] = {}
        self._hovered_tag: str = ""
        self._hovered_url: str = ""
        self._press_pos: tuple[int, int] | None = None
        self._context_url: str = ""

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.text = tk.Text(
            self,
            wrap="word",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            undo=False,
            takefocus=True,
            cursor="xterm",
        )
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=self.scrollbar.set)

        self.text.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")

        # Keep selectable & copyable even in disabled (read-only) mode
        self.text.bind("<Button-1>", self._on_text_click, add=True)
        self.text.bind("<Control-c>", self._on_copy_shortcut)
        self.text.bind("<Control-C>", self._on_copy_shortcut)
        self.text.bind("<Control-a>", self._on_select_all_shortcut)
        self.text.bind("<Control-A>", self._on_select_all_shortcut)
        self.text.bind("<Button-3>", self._on_context_menu)

        # Shared link tag bindings (zero per-render Tcl binding leaks)
        self.text.tag_bind("link", "<Enter>", self._on_link_enter)
        self.text.tag_bind("link", "<Motion>", self._on_link_motion)
        self.text.tag_bind("link", "<Leave>", self._on_link_leave)
        self.text.tag_bind("link", "<Button-1>", self._on_link_press)
        self.text.tag_bind("link", "<ButtonRelease-1>", self._on_link_release)

        self._menu = tk.Menu(self.text, tearoff=False)
        self.apply_palette(self._palette, self._scaler, fonts=self._fonts)
        self.text.configure(state="disabled")

    # -- Public configuration API ---------------------------------------------

    def set_link_hover_callback(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear optional callback invoked with hovered link URL."""
        self._on_link_hover = callback

    def set_link_open_callback(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear optional custom link-open handler."""
        self._on_link_open = callback

    def apply_palette(
        self,
        palette: dict[str, str],
        scaler: DpiScaler | None = None,
        *,
        fonts: dict[str, tuple[Any, ...]] | None = None,
    ) -> None:
        """Apply Light/Dark semantic palette & DPI-scaled typography to tags."""
        self._palette = dict(palette)
        if scaler is not None:
            self._scaler = scaler
        if fonts is not None:
            self._fonts = fonts

        p = self._palette
        dp = self._scaler.dp
        fs = self._scaler.font_size

        ui_font, mono_font = resolve_fonts(self)
        if self._fonts and "body" in self._fonts:
            ui_font = str(self._fonts["body"][0])
        if self._fonts and "mono" in self._fonts:
            mono_font = str(self._fonts["mono"][0])

        body_font = (ui_font, fs(10))
        bold_font = (ui_font, fs(10), "bold")
        italic_font = (ui_font, fs(10), "italic")
        h1_font = (ui_font, fs(13), "bold")
        h2_font = (ui_font, fs(11), "bold")
        h3_font = (ui_font, fs(10), "bold")
        sub_font = (ui_font, fs(9))
        code_font = (mono_font, fs(9))

        self.text.configure(
            background=p["surface"],
            foreground=p["fg"],
            selectbackground=p["selection_bg"],
            selectforeground=p["selection_fg"],
            inactiveselectbackground=p["selection_bg"],
            insertbackground=p["fg"],
            font=body_font,
            padx=dp(14),
            pady=dp(10),
            spacing1=dp(1),
            spacing2=dp(3),
            spacing3=dp(2),
        )

        # Header tags
        self.text.tag_configure(
            "header_title",
            font=h1_font,
            foreground=p["fg"],
            spacing1=dp(2),
            spacing3=dp(2),
        )
        self.text.tag_configure(
            "header_subtitle",
            font=sub_font,
            foreground=p["fg_muted"],
            spacing1=0,
            spacing3=dp(8),
        )

        # Structural Markdown tags
        self.text.tag_configure(
            "h1",
            font=h1_font,
            foreground=p["fg"],
            spacing1=dp(10),
            spacing3=dp(4),
        )
        self.text.tag_configure(
            "h2",
            font=h2_font,
            foreground=p["fg"],
            spacing1=dp(9),
            spacing3=dp(3),
        )
        self.text.tag_configure(
            "h3",
            font=h3_font,
            foreground=p["fg"],
            spacing1=dp(7),
            spacing3=dp(2),
        )
        self.text.tag_configure(
            "body",
            font=body_font,
            foreground=p["fg"],
            spacing1=dp(2),
            spacing2=dp(3),
            spacing3=dp(4),
        )
        self.text.tag_configure("bold", font=bold_font)
        self.text.tag_configure("italic", font=italic_font)

        # Bullet / list indent levels (0..4)
        self.text.tag_configure(
            "bullet",
            lmargin1=dp(10),
            lmargin2=dp(24),
            spacing1=dp(2),
            spacing2=dp(2),
            spacing3=dp(3),
        )
        for lvl in range(5):
            base_indent = dp(10 + lvl * 16)
            hang_indent = dp(24 + lvl * 16)
            self.text.tag_configure(
                f"bullet_{lvl}",
                lmargin1=base_indent,
                lmargin2=hang_indent,
                spacing1=dp(2),
                spacing2=dp(2),
                spacing3=dp(3),
            )
        self.text.tag_configure("bullet_marker", foreground=p["accent"], font=bold_font)

        self.text.tag_configure(
            "quote",
            foreground=p["fg_muted"],
            background=p["surface_alt"],
            lmargin1=dp(14),
            lmargin2=dp(14),
            rmargin=dp(10),
            spacing1=dp(4),
            spacing2=dp(2),
            spacing3=dp(5),
        )

        code_fg = p.get("code_fg", p["fg"])
        self.text.tag_configure(
            "code",
            font=code_font,
            background=p["code_bg"],
            foreground=code_fg,
        )
        self.text.tag_configure(
            "code_block",
            font=code_font,
            background=p["code_bg"],
            foreground=code_fg,
            lmargin1=dp(12),
            lmargin2=dp(12),
            rmargin=dp(12),
            spacing1=dp(3),
            spacing2=dp(1),
            spacing3=dp(3),
        )

        self.text.tag_configure(
            "link",
            foreground=p["link_fg"],
            underline=True,
        )
        self.text.tag_configure(
            "link_hover",
            foreground=p.get("link_hover", p["accent_hover"]),
            underline=True,
        )
        self.text.tag_configure(
            "muted",
            foreground=p["fg_muted"],
            font=body_font,
            spacing1=dp(4),
            spacing3=dp(4),
        )
        self.text.tag_configure(
            "hr",
            foreground=p["border"],
            font=(ui_font, fs(8)),
            spacing1=dp(4),
            spacing3=dp(6),
        )

        # Ensure interactive / inline tags stay visually on top of block tags
        self.text.tag_raise("bold")
        self.text.tag_raise("code")
        self.text.tag_raise("link")
        self.text.tag_raise("link_hover")
        self.text.tag_raise("sel")

        try:
            self._menu.configure(
                background=p["surface"],
                foreground=p["fg"],
                activebackground=p["selection_bg"],
                activeforeground=p["selection_fg"],
                disabledforeground=p.get("disabled_fg", p["fg_muted"]),
                font=body_font,
            )
        except Exception:
            pass

    # -- Content rendering API ------------------------------------------------

    def clear(self) -> None:
        """Clear all text and link bindings."""
        self._clear_hover()
        for tag in list(self._link_urls):
            self.text.tag_delete(tag)
        self._link_urls.clear()
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def set_plain(self, text: str, muted: bool = False) -> None:
        """Display plain status or fallback text (e.g. loading / no notes)."""
        self.clear()
        self.text.configure(state="normal")
        tag = "muted" if muted else "body"
        if text:
            self.text.insert("end", text, (tag,))
        self.text.configure(state="disabled")
        self.text.yview_moveto(0.0)

    def set_markdown(
        self,
        text: str,
        *,
        github_repo: str = "",
        header_title: str = "",
        header_subtitle: str = "",
    ) -> None:
        """Clean and render structured Markdown with clickable safe links."""
        self.clear()
        blocks = clean_markdown_noise(text, github_repo=github_repo)

        self.text.configure(state="normal")
        link_counter = 0

        if header_title:
            self.text.insert("end", f"{header_title}\n", ("header_title",))
        if header_subtitle:
            self.text.insert("end", f"{header_subtitle}\n", ("header_subtitle",))
        if (header_title or header_subtitle) and blocks:
            self.text.insert("end", f"{'─' * 52}\n", ("hr",))

        def _insert_spans(
            spans: tuple[InlineSpan, ...], base_tags: tuple[str, ...]
        ) -> None:
            nonlocal link_counter
            for span in spans:
                if span.kind == "link" and is_safe_http_url(span.href):
                    link_tag = f"link_{link_counter}"
                    link_counter += 1
                    self._link_urls[link_tag] = span.href
                    self.text.insert(
                        "end", span.text, (*base_tags, "link", link_tag)
                    )
                elif span.kind == "bold":
                    # Avoid overriding heading font size with body bold
                    if any(t in ("h1", "h2", "h3") for t in base_tags):
                        self.text.insert("end", span.text, base_tags)
                    else:
                        self.text.insert("end", span.text, (*base_tags, "bold"))
                elif span.kind == "italic":
                    self.text.insert("end", span.text, (*base_tags, "italic"))
                elif span.kind == "code":
                    self.text.insert("end", f" {span.text} ", (*base_tags, "code"))
                else:
                    self.text.insert("end", span.text, base_tags)

        for idx, block in enumerate(blocks):
            is_last = idx == len(blocks) - 1
            newline = "" if is_last else "\n"

            if block.kind in ("h1", "h2", "h3"):
                _insert_spans(block.spans, (block.kind,))
                self.text.insert("end", newline, (block.kind,))
            elif block.kind == "paragraph":
                _insert_spans(block.spans, ("body",))
                self.text.insert("end", newline, ("body",))
            elif block.kind in ("bullet", "ordered"):
                lvl = max(0, min(4, block.level))
                list_tags = ("bullet", f"bullet_{lvl}")
                self.text.insert("end", f"{block.marker} ", (*list_tags, "bullet_marker"))
                _insert_spans(block.spans, list_tags)
                self.text.insert("end", newline, list_tags)
            elif block.kind == "quote":
                self.text.insert("end", "▍ ", ("quote", "bullet_marker"))
                for span in block.spans:
                    if "\n" in span.text and span.kind == "text":
                        sub_lines = span.text.split("\n")
                        for s_idx, s_part in enumerate(sub_lines):
                            if s_idx > 0:
                                self.text.insert("end", "\n", ("quote",))
                                self.text.insert("end", "▍ ", ("quote", "bullet_marker"))
                            if s_part:
                                self.text.insert("end", s_part, ("quote",))
                    else:
                        _insert_spans((span,), ("quote",))
                self.text.insert("end", newline, ("quote",))
            elif block.kind == "code_block":
                code_lines = block.text.split("\n") if block.text else [""]
                for c_idx, c_line in enumerate(code_lines):
                    end_nl = "\n" if (c_idx < len(code_lines) - 1 or not is_last) else ""
                    self.text.insert("end", f" {c_line}{end_nl}", ("code_block",))
            elif block.kind == "hr":
                self.text.insert("end", f"{'─' * 52}{newline}", ("hr",))

        self.text.configure(state="disabled")
        self.text.yview_moveto(0.0)

    def get_plain_text(self) -> str:
        """Return currently rendered plain text content."""
        return self.text.get("1.0", "end-1c")

    # -- Clipboard & selection helpers ----------------------------------------

    def copy_selection(self) -> bool:
        """Copy selected text to clipboard (works even when widget is read-only)."""
        try:
            selected = self.text.get("sel.first", "sel.last")
        except tk.TclError:
            return False
        if not selected:
            return False
        self._copy_to_clipboard(selected)
        return True

    def select_all(self) -> None:
        """Select all text inside the viewer."""
        self.text.tag_add("sel", "1.0", "end-1c")
        self.text.focus_set()

    def _copy_to_clipboard(self, value: str) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(value)
            self.update_idletasks()
        except Exception:
            pass

    def open_url(self, url: str) -> bool:
        """Open a validated HTTP(S) URL via callback or default browser."""
        if not is_safe_http_url(url):
            return False
        if self._on_link_open is not None:
            self._on_link_open(url)
            return True
        try:
            webbrowser.open(url)
            return True
        except Exception:
            return False

    # -- Event handlers -------------------------------------------------------

    def _on_text_click(self, _event: tk.Event[Any]) -> None:
        self.text.focus_set()

    def _on_copy_shortcut(self, _event: tk.Event[Any]) -> str:
        self.copy_selection()
        return "break"

    def _on_select_all_shortcut(self, _event: tk.Event[Any]) -> str:
        self.select_all()
        return "break"

    def _link_at_index(self, index: str) -> tuple[str, str]:
        for tag in self.text.tag_names(index):
            if tag in self._link_urls:
                return tag, self._link_urls[tag]
        return "", ""

    def _clear_hover(self) -> None:
        if self._hovered_tag or self._hovered_url:
            self.text.tag_remove("link_hover", "1.0", "end")
            self._hovered_tag = ""
            self._hovered_url = ""
            try:
                self.text.configure(cursor="xterm")
            except Exception:
                pass
            if self._on_link_hover is not None:
                self._on_link_hover("")

    def _update_hover(self, index: str) -> None:
        tag, url = self._link_at_index(index)
        if not tag:
            self._clear_hover()
            return
        if tag == self._hovered_tag:
            return
        self.text.tag_remove("link_hover", "1.0", "end")
        ranges = self.text.tag_ranges(tag)
        for i in range(0, len(ranges), 2):
            self.text.tag_add("link_hover", ranges[i], ranges[i + 1])
        self._hovered_tag = tag
        self._hovered_url = url
        self.text.configure(cursor="hand2")
        if self._on_link_hover is not None:
            self._on_link_hover(url)

    def _on_link_enter(self, event: tk.Event[Any]) -> None:
        self._update_hover(f"@{event.x},{event.y}")

    def _on_link_motion(self, event: tk.Event[Any]) -> None:
        self._update_hover(f"@{event.x},{event.y}")

    def _on_link_leave(self, _event: tk.Event[Any]) -> None:
        self._clear_hover()

    def _on_link_press(self, event: tk.Event[Any]) -> None:
        self._press_pos = (event.x, event.y)

    def _on_link_release(self, event: tk.Event[Any]) -> None:
        press = self._press_pos
        self._press_pos = None
        if press is not None:
            dx = abs(event.x - press[0])
            dy = abs(event.y - press[1])
            if dx > 4 or dy > 4:
                # User dragged to select text; do not launch browser
                return
        _, url = self._link_at_index(f"@{event.x},{event.y}")
        if url:
            self.open_url(url)

    def _on_context_menu(self, event: tk.Event[Any]) -> None:
        self.text.focus_set()
        self._menu.delete(0, "end")

        has_sel = False
        try:
            has_sel = bool(self.text.get("sel.first", "sel.last"))
        except tk.TclError:
            has_sel = False

        _, url = self._link_at_index(f"@{event.x},{event.y}")
        self._context_url = url

        if url and is_safe_http_url(url):
            self._menu.add_command(
                label="在浏览器中打开链接",
                command=lambda u=url: self.open_url(u),
            )
            self._menu.add_command(
                label="复制链接地址",
                command=lambda u=url: self._copy_to_clipboard(u),
            )
            self._menu.add_separator()

        self._menu.add_command(
            label="复制",
            state="normal" if has_sel else "disabled",
            command=self.copy_selection,
        )
        self._menu.add_command(label="全选", command=self.select_all)

        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()
