# -*- coding: utf-8 -*-
"""SOFC — Modular Windows software update checker (stdlib only)."""
from __future__ import annotations

from sofc.cache import (
    AppSettings,
    AppStorage,
    DEFAULT_GITHUB_PRESET,
    HttpCacheEntry,
    IgnoreRule,
    StandaloneWatchEntry,
    WatchConfig,
    get_default_base_dir,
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
    PackageItem,
    PackageStatus,
    ReleaseNotes,
    ScanProgress,
    make_package_key,
)
from sofc.versioning import (
    ParsedVersion,
    clean_version,
    compare_versions,
    extract_major,
    extract_minor,
    is_calver,
    is_major_upgrade,
    is_unknown_version,
    parse_version,
)

__version__ = "2.0.0"

__all__ = [
    "__version__",
    # models
    "ActionEvent",
    "ActionKind",
    "ActionResult",
    "CancellationToken",
    "CancelledError",
    "Category",
    "PackageItem",
    "PackageStatus",
    "ReleaseNotes",
    "ScanProgress",
    "make_package_key",
    # versioning
    "ParsedVersion",
    "clean_version",
    "compare_versions",
    "extract_major",
    "extract_minor",
    "is_calver",
    "is_major_upgrade",
    "is_unknown_version",
    "parse_version",
    # cache
    "AppSettings",
    "AppStorage",
    "DEFAULT_GITHUB_PRESET",
    "HttpCacheEntry",
    "IgnoreRule",
    "StandaloneWatchEntry",
    "WatchConfig",
    "get_default_base_dir",
    "is_portable_mode",
    "load_watch_config",
    "resolve_data_dir",
    "save_standalone_watch",
    "save_watch_mapping",
]
