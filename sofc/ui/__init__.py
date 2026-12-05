# -*- coding: utf-8 -*-
"""UI foundation package: Win11 Fluent theme, high-DPI scaling, and Markdown view."""
from __future__ import annotations

from .markdown_view import (
    Block,
    InlineSpan,
    MarkdownText,
    blocks_to_plain_text,
    clean_markdown_noise,
    is_safe_http_url,
    parse_inline_spans,
)
from .theme import (
    DARK_PALETTE,
    DpiScaler,
    HIGH_CONTRAST_DARK_PALETTE,
    HIGH_CONTRAST_LIGHT_PALETTE,
    LIGHT_PALETTE,
    REQUIRED_PALETTE_KEYS,
    ThemeContext,
    apply_app_icon,
    apply_theme,
    apply_titlebar_theme,
    build_font_map,
    configure_tree_tags,
    create_app_icon_png,
    detect_system_dark_mode,
    enable_dpi_awareness,
    get_palette,
    get_work_area,
    is_high_contrast_mode,
    resolve_fonts,
)

__all__ = [
    # theme.py
    "DARK_PALETTE",
    "DpiScaler",
    "HIGH_CONTRAST_DARK_PALETTE",
    "HIGH_CONTRAST_LIGHT_PALETTE",
    "LIGHT_PALETTE",
    "REQUIRED_PALETTE_KEYS",
    "ThemeContext",
    "apply_app_icon",
    "apply_theme",
    "apply_titlebar_theme",
    "build_font_map",
    "configure_tree_tags",
    "create_app_icon_png",
    "detect_system_dark_mode",
    "enable_dpi_awareness",
    "get_palette",
    "get_work_area",
    "is_high_contrast_mode",
    "resolve_fonts",
    # markdown_view.py
    "Block",
    "InlineSpan",
    "MarkdownText",
    "blocks_to_plain_text",
    "clean_markdown_noise",
    "is_safe_http_url",
    "parse_inline_spans",
]
