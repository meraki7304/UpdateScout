# -*- coding: utf-8 -*-
"""Unit & Tk integration tests for `sofc.ui.markdown_view` and `sofc.ui.theme`."""
from __future__ import annotations

import re
import struct
import tkinter as tk
from tkinter import ttk
import unittest

from sofc.ui.markdown_view import (
    Block,
    InlineSpan,
    MarkdownText,
    blocks_to_plain_text,
    clean_markdown_noise,
    is_safe_http_url,
    parse_inline_spans,
)
from sofc.ui.theme import (
    DARK_PALETTE,
    DpiScaler,
    HIGH_CONTRAST_DARK_PALETTE,
    HIGH_CONTRAST_LIGHT_PALETTE,
    LIGHT_PALETTE,
    REQUIRED_PALETTE_KEYS,
    apply_app_icon,
    apply_theme,
    apply_titlebar_theme,
    configure_tree_tags,
    create_app_icon_png,
    detect_system_dark_mode,
    enable_dpi_awareness,
    get_palette,
)

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _relative_luminance(hex_color: str) -> float:
    c = hex_color.lstrip("#")
    rgb = [int(c[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


class TestUrlSafety(unittest.TestCase):
    def test_allows_http_and_https(self) -> None:
        self.assertTrue(is_safe_http_url("https://github.com/astral-sh/uv"))
        self.assertTrue(is_safe_http_url("http://example.com/path?a=1#frag"))
        self.assertTrue(is_safe_http_url("HTTPS://EXAMPLE.ORG/release"))

    def test_rejects_unsafe_or_malformed_urls(self) -> None:
        unsafe = [
            "",
            "   ",
            "javascript:alert(1)",
            "JAVASCRIPT:alert(1)",
            "javascript: alert(1)",
            "file:///C:/Windows/win.ini",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "ftp://files.example.com/pkg.zip",
            "ms-msdt:/id PCWDiagnostic",
            "/relative/path",
            "https://example.com/with space",
            "https:///missing-host",
        ]
        for bad in unsafe:
            with self.subTest(url=bad):
                self.assertFalse(is_safe_http_url(bad))


class TestCleanMarkdownNoise(unittest.TestCase):
    def test_real_github_release_notes_cleaning(self) -> None:
        raw = """
<!-- Release notes generated using configuration in .github/release.yml at v0.13.10 -->
[![CI](https://img.shields.io/github/actions/workflow/status/astral-sh/uv/ci.yml)](https://github.com/astral-sh/uv/actions)
<a href="https://pypi.org/project/uv/"><img src="https://img.shields.io/pypi/v/uv.svg" alt="PyPI" /></a>
![Banner](https://example.com/banner.png)



# Release v0.13.10

## Security &amp; Highlights

- **Security fix**: Patched archive traversal in `uv pip install` (#1234)
  - Nested fix for `<details>` &lt;tag&gt; parsing and version < 1.8.12
* [x] Verified Windows SHA256 checksums via [release page](https://github.com/astral-sh/uv/releases/tag/0.13.10)
+ [ ] Follow-up tracked in [#1200](https://github.com/astral-sh/uv/pull/1200)

### Upgrade Steps

1. Run `uv self update`
   2. Verify via `uv --version`

> Note: See https://docs.astral.sh/uv/ (official docs).
> Second quote line with #567.

---

```python
# <!-- must NOT be stripped inside fenced code -->
url = "<a href='https://example.com'>keep literal</a>"
issue = "#999"
```

<details>
<summary>Full Changelog &amp; Links</summary>
<p>Compare changes on <a href="https://github.com/astral-sh/uv/compare/0.13.8...0.13.10">GitHub Compare</a>.<br/>
Unsafe links: <a href="javascript:alert(1)">Bad JS</a> and [Bad File](file:///C:/Windows/win.ini).</p>
</details>
"""
        blocks = clean_markdown_noise(raw, github_repo="astral-sh/uv")
        kinds = [b.kind for b in blocks]

        # Badges, comments, and images are completely removed
        plain_all = blocks_to_plain_text(blocks)
        self.assertNotIn("Release notes generated", plain_all)
        self.assertNotIn("img.shields.io", plain_all)
        self.assertNotIn("Banner", plain_all)
        self.assertNotIn("javascript:alert", plain_all)
        self.assertNotIn("file:///C:/Windows", plain_all)
        # Max 1 consecutive blank line
        self.assertNotIn("\n\n\n", plain_all)

        # Structural block types present in expected order
        self.assertIn("h1", kinds)
        self.assertIn("h2", kinds)
        self.assertIn("h3", kinds)
        self.assertIn("bullet", kinds)
        self.assertIn("ordered", kinds)
        self.assertIn("quote", kinds)
        self.assertIn("hr", kinds)
        self.assertIn("code_block", kinds)

        # Heading HTML entity unescaping
        h2 = next(b for b in blocks if b.kind == "h2")
        self.assertEqual(h2.text, "Security & Highlights")

        # First bullet: bold + inline code + auto-linked #1234
        bullets = [b for b in blocks if b.kind == "bullet"]
        self.assertEqual(len(bullets), 4)
        self.assertEqual(bullets[0].level, 0)
        self.assertIn(InlineSpan("bold", "Security fix"), bullets[0].spans)
        self.assertIn(InlineSpan("code", "uv pip install"), bullets[0].spans)
        self.assertIn(
            InlineSpan(
                "link",
                "#1234",
                href="https://github.com/astral-sh/uv/issues/1234",
            ),
            bullets[0].spans,
        )

        # Nested bullet preserves indent level, inline `<details>`, HTML entity, and `< 1.8.12`
        self.assertEqual(bullets[1].level, 1)
        self.assertIn(InlineSpan("code", "<details>"), bullets[1].spans)
        self.assertIn("<tag>", bullets[1].text)
        self.assertIn("< 1.8.12", bullets[1].text)

        # Task markers and explicit PR link kept intact
        self.assertEqual(bullets[2].marker, "☑")
        self.assertEqual(bullets[3].marker, "☐")
        self.assertIn(
            InlineSpan(
                "link",
                "#1200",
                href="https://github.com/astral-sh/uv/pull/1200",
            ),
            bullets[3].spans,
        )

        # Ordered list nesting
        ordered = [b for b in blocks if b.kind == "ordered"]
        self.assertEqual(len(ordered), 2)
        self.assertEqual((ordered[0].level, ordered[0].marker), (0, "1."))
        self.assertEqual((ordered[1].level, ordered[1].marker), (1, "2."))

        # Quote merges lines, extracts bare URL without trailing `)`, auto-links #567
        quote = next(b for b in blocks if b.kind == "quote")
        self.assertIn(
            InlineSpan(
                "link",
                "https://docs.astral.sh/uv/",
                href="https://docs.astral.sh/uv/",
            ),
            quote.spans,
        )
        self.assertIn(
            InlineSpan(
                "link",
                "#567",
                href="https://github.com/astral-sh/uv/issues/567",
            ),
            quote.spans,
        )

        # Fenced code block preserves HTML comments, tags, and #999 verbatim
        code_block = next(b for b in blocks if b.kind == "code_block")
        self.assertEqual(code_block.marker, "python")
        self.assertIn("<!-- must NOT be stripped", code_block.text)
        self.assertIn("<a href='https://example.com'>keep literal</a>", code_block.text)
        self.assertIn("#999", code_block.text)

        # HTML <details>/<summary>/<a> converted cleanly; unsafe links demoted to plain text
        all_links = [s for b in blocks for s in b.spans if s.kind == "link"]
        self.assertTrue(all(is_safe_http_url(s.href) for s in all_links))
        self.assertTrue(
            any(
                s.text == "GitHub Compare"
                and s.href == "https://github.com/astral-sh/uv/compare/0.13.8...0.13.10"
                for s in all_links
            )
        )
        self.assertIn("Bad JS", plain_all)
        self.assertIn("Bad File", plain_all)
        self.assertFalse(any(s.text in ("Bad JS", "Bad File") for s in all_links))

    def test_pr_autolink_disabled_without_valid_repo(self) -> None:
        spans_no_repo = parse_inline_spans("Fixed #42 and #100")
        self.assertFalse(any(s.kind == "link" for s in spans_no_repo))

        spans_bad_repo = parse_inline_spans("Fixed #42", github_repo="../evil/repo")
        self.assertFalse(any(s.kind == "link" for s in spans_bad_repo))

    def test_inline_code_and_url_fragments_not_split_by_pr_matcher(self) -> None:
        spans = parse_inline_spans(
            "See `#123` and https://example.com/guide#456 plus #789",
            github_repo="owner/repo",
        )
        self.assertIn(InlineSpan("code", "#123"), spans)
        self.assertIn(
            InlineSpan(
                "link",
                "https://example.com/guide#456",
                href="https://example.com/guide#456",
            ),
            spans,
        )
        self.assertIn(
            InlineSpan(
                "link",
                "#789",
                href="https://github.com/owner/repo/issues/789",
            ),
            spans,
        )

    def test_balanced_parens_in_urls_and_reference_links(self) -> None:
        raw = (
            "Read [Python](https://en.wikipedia.org/wiki/Python_(programming_language)) "
            "and [Changelog][cl].\n\n"
            "[cl]: https://github.com/org/app/releases\n"
        )
        blocks = clean_markdown_noise(raw)
        self.assertEqual(len(blocks), 1)
        links = [s for s in blocks[0].spans if s.kind == "link"]
        self.assertEqual(
            links,
            [
                InlineSpan(
                    "link",
                    "Python",
                    href="https://en.wikipedia.org/wiki/Python_(programming_language)",
                ),
                InlineSpan(
                    "link",
                    "Changelog",
                    href="https://github.com/org/app/releases",
                ),
            ],
        )

    def test_empty_or_badge_only_returns_empty(self) -> None:
        self.assertEqual(clean_markdown_noise(""), [])
        self.assertEqual(clean_markdown_noise("   \n\n  "), [])
        self.assertEqual(
            clean_markdown_noise("<!-- comment -->\n[![b](https://a/b.svg)](https://a)\n---"),
            [],
        )

    def test_bold_wrapping_link_code_and_html_lists_pre(self) -> None:
        raw = (
            "**[Full Changelog](https://github.com/org/repo/compare/v1...v2)**\n\n"
            "**Fixed `uv sync` crash (#88)**\n\n"
            "<ul>\n"
            "  <li>\n    First HTML item\n  </li>\n"
            "  <li>Second item with <a href=\"javascript: alert(1)\">blocked</a></li>\n"
            "</ul>\n\n"
            "<pre><code>echo &quot;hello&quot; &amp;&amp; exit 0</code></pre>\n"
        )
        blocks = clean_markdown_noise(raw, github_repo="org/repo")
        self.assertEqual(blocks[0].kind, "paragraph")
        self.assertEqual(
            blocks[0].spans,
            (
                InlineSpan(
                    "link",
                    "Full Changelog",
                    href="https://github.com/org/repo/compare/v1...v2",
                ),
            ),
        )
        self.assertEqual(blocks[1].kind, "paragraph")
        self.assertIn(InlineSpan("code", "uv sync"), blocks[1].spans)
        self.assertIn(
            InlineSpan("link", "#88", href="https://github.com/org/repo/issues/88"),
            blocks[1].spans,
        )
        bullets = [b for b in blocks if b.kind == "bullet"]
        self.assertEqual([b.text for b in bullets], ["First HTML item", "Second item with blocked"])
        self.assertFalse(any(s.kind == "link" for b in bullets for s in b.spans))

        code_blocks = [b for b in blocks if b.kind == "code_block"]
        self.assertEqual(len(code_blocks), 1)
        self.assertEqual(code_blocks[0].text, 'echo "hello" && exit 0')


class TestThemePalettesAndScaler(unittest.TestCase):
    def test_palettes_have_required_keys_and_valid_hex(self) -> None:
        for name, pal in (
            ("LIGHT", LIGHT_PALETTE),
            ("DARK", DARK_PALETTE),
            ("HC_LIGHT", HIGH_CONTRAST_LIGHT_PALETTE),
            ("HC_DARK", HIGH_CONTRAST_DARK_PALETTE),
        ):
            with self.subTest(palette=name):
                for key in REQUIRED_PALETTE_KEYS:
                    self.assertIn(key, pal)
                    self.assertRegex(pal[key], _HEX_COLOR_RE)

    def test_wcag_aa_contrast_for_light_and_dark_palettes(self) -> None:
        for name, p in (("LIGHT", LIGHT_PALETTE), ("DARK", DARK_PALETTE)):
            pairs = [
                ("fg/bg", p["fg"], p["bg"]),
                ("fg/surface", p["fg"], p["surface"]),
                ("fg_muted/bg", p["fg_muted"], p["bg"]),
                ("fg_muted/surface", p["fg_muted"], p["surface"]),
                ("accent_fg/accent", p["accent_fg"], p["accent"]),
                ("accent_fg/accent_hover", p["accent_fg"], p["accent_hover"]),
                ("accent/surface", p["accent"], p["surface"]),
                ("success/surface", p["success"], p["surface"]),
                ("warning/surface", p["warning"], p["surface"]),
                ("danger/surface", p["danger"], p["surface"]),
                ("info/surface", p["info"], p["surface"]),
                ("selection_fg/selection_bg", p["selection_fg"], p["selection_bg"]),
                ("code_fg/code_bg", p["code_fg"], p["code_bg"]),
                ("link_fg/surface", p["link_fg"], p["surface"]),
            ]
            for label, fg, bg in pairs:
                with self.subTest(palette=name, pair=label):
                    ratio = _contrast_ratio(fg, bg)
                    self.assertGreaterEqual(
                        ratio,
                        4.5,
                        f"{name} {label} contrast {ratio:.2f} < 4.5 (WCAG AA)",
                    )

    def test_get_palette_returns_fresh_copy(self) -> None:
        p1 = get_palette(False)
        p1["bg"] = "#000000"
        self.assertEqual(LIGHT_PALETTE["bg"], "#F3F3F3")
        self.assertEqual(get_palette(True)["accent"], DARK_PALETTE["accent"])
        self.assertEqual(
            get_palette(True, high_contrast=True)["bg"],
            HIGH_CONTRAST_DARK_PALETTE["bg"],
        )

    def test_dpi_scaler_clamping_and_conversions(self) -> None:
        self.assertEqual(DpiScaler(0.5).scale, 1.0)
        self.assertEqual(DpiScaler(4.5).scale, 3.0)
        self.assertAlmostEqual(DpiScaler.from_dpi(96).scale, 1.0)
        self.assertAlmostEqual(DpiScaler.from_dpi(144).scale, 1.5)
        self.assertAlmostEqual(DpiScaler.from_dpi(192).scale, 2.0)
        self.assertAlmostEqual(DpiScaler.from_dpi(480).scale, 3.0)
        self.assertAlmostEqual(DpiScaler.from_dpi(48).scale, 1.0)

        s150 = DpiScaler.from_dpi(144)
        self.assertEqual(s150.dp(0), 0)
        self.assertEqual(s150.dp(30), 45)
        self.assertEqual(s150.dp(10), 15)
        self.assertEqual(s150.dp(0.2), 1)
        self.assertEqual(s150.pad(8, 4), (12, 6))
        self.assertEqual(s150.pad(8), 12)

        # Positive point sizes must NOT double-scale; pixel sizes scale linearly
        self.assertEqual(s150.font_size(10), 10)
        self.assertEqual(s150.font_size(10, as_pixels=True), -20)
        self.assertEqual(DpiScaler(1.0).font_size(10, as_pixels=True), -13)
        self.assertEqual(s150.font_px(14), -21)

    def test_centered_geometry_and_work_area_clamping(self) -> None:
        s150 = DpiScaler(1.5)
        work_area = (0, 0, 2560, 1528)  # Win11 2560x1600 @ 150% minus 72px taskbar

        # Standard window fits comfortably centered
        w, h, x, y = s150.compute_centered_geometry(1000, 680, work_area=work_area)
        self.assertEqual((w, h), (1500, 1020))
        self.assertEqual(x, (2560 - 1500) // 2)
        self.assertEqual(y, (1528 - 1020) // 2)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + w, 2560)
        self.assertLessEqual(y + h, 1528)

        # Oversized window must be clamped inside work area (never overflows taskbar)
        w2, h2, x2, y2 = s150.compute_centered_geometry(2400, 1600, work_area=work_area)
        self.assertLessEqual(w2, 2560)
        self.assertLessEqual(h2, 1528)
        self.assertGreaterEqual(x2, 0)
        self.assertGreaterEqual(y2, 0)
        self.assertLessEqual(x2 + w2, 2560)
        self.assertLessEqual(y2 + h2, 1528)

        # Restored off-screen geometry gets clamped onto secondary/offset work area
        cw, ch, cx, cy = s150.clamp_geometry(
            900, 700, 5000, -100, work_area=(1920, 0, 3840, 1040)
        )
        self.assertEqual((cw, ch), (900, 700))
        self.assertEqual(cx, 3840 - 900)
        self.assertEqual(cy, 0)

    def test_create_app_icon_png_valid_format(self) -> None:
        for size in (16, 32, 48):
            data = create_app_icon_png(LIGHT_PALETTE, size=size)
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            ihdr_w, ihdr_h, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
            self.assertEqual((ihdr_w, ihdr_h), (size, size))
            self.assertEqual((bit_depth, color_type), (8, 6))  # 8-bit RGBA


class TestTkIntegration(unittest.TestCase):
    def setUp(self) -> None:
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self) -> None:
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def test_apply_theme_light_dark_tree_tags_and_icon(self) -> None:
        # System dark mode detection returns bool without raising
        self.assertIsInstance(detect_system_dark_mode(), bool)

        ctx_light = apply_theme(self.root, mode="light")
        self.assertEqual(ctx_light.resolved_mode, "light")
        self.assertFalse(ctx_light.is_dark)
        self.assertEqual(ctx_light.style.theme_use(), "clam")
        self.assertEqual(
            int(ctx_light.style.lookup("Treeview", "rowheight")),
            ctx_light.scaler.dp(30),
        )
        self.assertEqual(
            ctx_light.style.lookup("Primary.TButton", "background"),
            ctx_light.palette["accent"],
        )
        self.assertTrue(hasattr(self.root, "_sofc_app_icons"))
        self.assertGreaterEqual(len(getattr(self.root, "_sofc_app_icons")), 1)

        # Configure treeview semantic tags (zebra tags must NOT override foreground)
        tree = ttk.Treeview(self.root, columns=("name",), show="headings")
        configure_tree_tags(tree, ctx_light.palette, fonts=ctx_light.fonts)
        for tag in ("odd", "even", "updatable", "major_warn", "blocked", "muted", "needs_review"):
            cfg = tree.tag_configure(tag)
            self.assertIsInstance(cfg, dict)
        self.assertEqual(str(tree.tag_configure("even", "foreground")), "")
        self.assertEqual(str(tree.tag_configure("odd", "foreground")), "")
        self.assertEqual(
            str(tree.tag_configure("updatable", "foreground")),
            ctx_light.palette["accent"],
        )
        self.assertEqual(
            str(tree.tag_configure("blocked", "foreground")),
            ctx_light.palette["danger"],
        )
        self.assertEqual(
            str(tree.tag_configure("needs_review", "background")),
            ctx_light.palette["warning_bg"],
        )

        # Switch dynamically to dark mode
        ctx_dark = apply_theme(self.root, mode="dark", scaler=ctx_light.scaler)
        self.assertEqual(ctx_dark.resolved_mode, "dark")
        self.assertTrue(ctx_dark.is_dark)
        self.assertEqual(
            ctx_dark.style.lookup("TFrame", "background"),
            ctx_dark.palette["bg"],
        )
        # Re-applying titlebar theme & app icon is exception-safe
        apply_titlebar_theme(self.root, True)
        icons = apply_app_icon(self.root, ctx_dark.palette)
        self.assertGreaterEqual(len(icons), 1)

    def test_markdown_text_widget_render_copy_and_safe_links(self) -> None:
        ctx = apply_theme(self.root, mode="light")
        opened: list[str] = []
        hovered: list[str] = []

        view = MarkdownText(
            self.root,
            palette=ctx.palette,
            scaler=ctx.scaler,
            on_link_hover=hovered.append,
            on_link_open=opened.append,
            fonts=ctx.fonts,
        )
        view.set_markdown(
            "## What's New\n\n- Fixed #42 and [Evil](javascript:alert(1))\n",
            github_repo="astral-sh/uv",
            header_title="uv 0.13.10",
            header_subtitle="发布于 2026-11-29",
        )
        self.assertEqual(str(view.text.cget("state")), "disabled")
        rendered = view.get_plain_text()
        self.assertIn("uv 0.13.10", rendered)
        self.assertIn("What's New", rendered)
        self.assertIn("#42", rendered)
        self.assertIn("Evil", rendered)
        self.assertNotIn("javascript:alert", rendered)

        # Select & copy works while read-only
        view.select_all()
        self.assertTrue(view.copy_selection())
        self.assertIn("uv 0.13.10", self.root.clipboard_get())

        # Safe link gate on open_url
        self.assertFalse(view.open_url("javascript:alert(1)"))
        self.assertFalse(view.open_url("file:///C:/Windows/win.ini"))
        self.assertTrue(view.open_url("https://github.com/astral-sh/uv/issues/42"))
        self.assertEqual(opened, ["https://github.com/astral-sh/uv/issues/42"])

        # Dynamic palette switching & plain mode
        dark_ctx = apply_theme(self.root, mode="dark", scaler=ctx.scaler)
        view.apply_palette(dark_ctx.palette, dark_ctx.scaler, fonts=dark_ctx.fonts)
        self.assertEqual(view.text.cget("background"), dark_ctx.palette["surface"])

        view.set_plain("暂无更新日志", muted=True)
        self.assertEqual(view.get_plain_text(), "暂无更新日志")
        self.assertEqual(str(view.text.cget("state")), "disabled")


if __name__ == "__main__":
    unittest.main()
