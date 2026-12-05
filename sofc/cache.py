# -*- coding: utf-8 -*-
"""Local SQLite WAL cache, user settings, ignore rules, and watch config storage."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence

from sofc.models import GLOBAL_UPDATE_METHOD_OPTIONS, PackageItem, UpdateMethod
from sofc.versioning import compare_versions

APP_DATA_DIR_NAME = "UpdateChecker"
PORTABLE_FLAG_NAME = "portable.flag"
WATCH_FILENAME = "github_watch.json"
CACHE_DB_FILENAME = "cache.sqlite"
SETTINGS_FILENAME = "settings.json"

DEFAULT_GITHUB_PRESET: dict[str, str] = {
    "winget:ClashVergeRev.ClashVergeRev": "clash-verge-rev/clash-verge-rev",
    "winget:Kuingsmile.PicList": "Kuingsmile/PicList",
}

_VALID_THEMES = frozenset({"auto", "light", "dark"})
_VALID_GLOBAL_UPDATE_METHODS = frozenset(GLOBAL_UPDATE_METHOD_OPTIONS)
_VALID_UPDATE_METHODS = frozenset(m.value for m in UpdateMethod)


def get_default_base_dir() -> Path:
    """Return the application directory (exe dir when frozen, project root otherwise)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def is_portable_mode(base_dir: Path) -> bool:
    """Return True if portable.flag exists alongside the app/executable."""
    try:
        return (base_dir / PORTABLE_FLAG_NAME).exists()
    except OSError:
        return False


def _ensure_writable_dir(path: Path) -> bool:
    """Create directory if needed and verify we can write inside it."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".sofc_probe_{os.getpid()}_{threading.get_ident()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _is_file_target_writable(path: Path) -> bool:
    """Check whether writing/replacing `path` is likely permitted."""
    try:
        if path.exists():
            if not os.access(path, os.W_OK):
                return False
            return _ensure_writable_dir(path.parent)
        return _ensure_writable_dir(path.parent)
    except OSError:
        return False


def resolve_data_dir(
    base_dir: Path | None = None,
    *,
    app_name: str = APP_DATA_DIR_NAME,
) -> tuple[Path, bool, str]:
    """Resolve the runtime data directory for cache.sqlite and settings.json.

    Returns:
        (resolved_dir, degraded, reason)
    """
    base = base_dir if base_dir is not None else get_default_base_dir()
    if is_portable_mode(base):
        primary = base
    else:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            primary = Path(local_app_data) / app_name
        else:
            primary = Path.home() / "AppData" / "Local" / app_name

    if _ensure_writable_dir(primary):
        return primary, False, ""

    fallback = Path(tempfile.gettempdir()) / app_name
    if _ensure_writable_dir(fallback):
        return (
            fallback,
            True,
            f"数据目录不可写 ({primary})，已降级到临时目录 ({fallback})",
        )

    return primary, True, f"数据目录与临时目录均不可写 ({primary})"


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON to `path` with UTF-8 encoding."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class HttpCacheEntry:
    """Cached upstream GitHub / HTTP release probe with ETag and TTL."""

    key: str
    etag: str
    tag: str
    url: str
    notes: str
    updated_at: float
    ttl_seconds: int
    expired: bool = False

    @property
    def is_fresh(self) -> bool:
        return not self.expired

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "etag": self.etag,
            "tag": self.tag,
            "url": self.url,
            "notes": self.notes,
            "updated_at": self.updated_at,
            "ttl_seconds": self.ttl_seconds,
            "expired": self.expired,
        }


@dataclass
class IgnoreRule:
    """User ignore rule for a package (skip a specific version or ignore forever)."""

    pkg_id: str
    mode: str  # "version" | "forever"
    version: str = ""
    reason: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pkg_id": self.pkg_id,
            "mode": self.mode,
            "version": self.version,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass
class AppSettings:
    """Persisted UI layout and preference settings."""

    window_geometry: str = "1120x740"
    column_widths: dict[str, int] = field(default_factory=dict)
    pane_ratio: float = 0.65
    theme: str = "auto"  # "auto" | "light" | "dark"
    show_noise: bool = False
    auto_refresh_on_start: bool = True
    default_update_method: str = "auto"
    package_update_methods: dict[str, str] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.theme not in _VALID_THEMES:
            self.theme = "auto"
        try:
            ratio = float(self.pane_ratio)
        except (TypeError, ValueError):
            ratio = 0.65
        self.pane_ratio = max(0.15, min(0.85, ratio))

        norm_default = str(self.default_update_method or "auto").strip().lower()
        if norm_default not in _VALID_GLOBAL_UPDATE_METHODS:
            norm_default = "auto"
        self.default_update_method = norm_default

        clean_pkg_methods: dict[str, str] = {}
        if isinstance(self.package_update_methods, Mapping):
            for raw_k, raw_v in self.package_update_methods.items():
                k = str(raw_k).strip()
                v = str(raw_v or "").strip().lower()
                if k and v in _VALID_UPDATE_METHODS:
                    clean_pkg_methods[k] = v
        self.package_update_methods = clean_pkg_methods

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_geometry": self.window_geometry,
            "column_widths": {str(k): int(v) for k, v in self.column_widths.items()},
            "pane_ratio": self.pane_ratio,
            "theme": self.theme,
            "show_noise": bool(self.show_noise),
            "auto_refresh_on_start": bool(self.auto_refresh_on_start),
            "default_update_method": self.default_update_method,
            "package_update_methods": dict(self.package_update_methods),
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AppSettings:
        raw_widths = data.get("column_widths")
        widths: dict[str, int] = {}
        if isinstance(raw_widths, Mapping):
            for k, v in raw_widths.items():
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv > 0:
                    widths[str(k)] = iv

        raw_pkg_methods = data.get("package_update_methods")
        pkg_methods: dict[str, str] = {}
        if isinstance(raw_pkg_methods, Mapping):
            for k, v in raw_pkg_methods.items():
                sk = str(k).strip()
                sv = str(v or "").strip().lower()
                if sk and sv in _VALID_UPDATE_METHODS:
                    pkg_methods[sk] = sv

        raw_extra = data.get("extra")
        extra = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}

        return cls(
            window_geometry=str(data.get("window_geometry") or "1120x740"),
            column_widths=widths,
            pane_ratio=data.get("pane_ratio", 0.65),  # validated in __post_init__
            theme=str(data.get("theme") or "auto"),
            show_noise=bool(data.get("show_noise", False)),
            auto_refresh_on_start=bool(data.get("auto_refresh_on_start", True)),
            default_update_method=str(data.get("default_update_method") or "auto"),
            package_update_methods=pkg_methods,
            extra=extra,
        )


@dataclass
class StandaloneWatchEntry:
    """Extended standalone/portable software watch definition in github_watch.json."""

    key: str
    name: str
    repo: str = ""
    exe: str = ""
    version_cmd: list[str] = field(default_factory=list)
    version_regex: str = ""
    category: str = "desktop"
    extra: dict[str, Any] = field(default_factory=dict)

    def to_config_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"name": self.name}
        if self.exe:
            data["exe"] = self.exe
        if self.version_cmd:
            data["version_cmd"] = list(self.version_cmd)
        if self.version_regex:
            data["version_regex"] = self.version_regex
        if self.repo:
            data["repo"] = self.repo
        if self.category and self.category != "desktop":
            data["category"] = self.category
        data.update(self.extra)
        return data


@dataclass
class WatchConfig:
    """Parsed github_watch.json configuration with explicit error reporting."""

    repo_map: dict[str, str] = field(default_factory=dict)
    standalone: list[StandaloneWatchEntry] = field(default_factory=list)
    source_path: Path | None = None
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error


def _parse_watch_dict(
    raw: Mapping[str, Any],
    repo_map: dict[str, str],
    standalone_by_key: dict[str, StandaloneWatchEntry],
    warnings: list[str],
) -> None:
    """Merge a parsed JSON object from github_watch.json into target containers."""
    for raw_key, value in raw.items():
        key = str(raw_key).strip()
        if not key or key.startswith(("$", "_comment")):
            continue
        if isinstance(value, str):
            repo = value.strip()
            if repo:
                repo_map[key] = repo
            else:
                repo_map.pop(key, None)
        elif isinstance(value, Mapping):
            name = str(value.get("name") or key.removeprefix("standalone:")).strip()
            repo = str(value.get("repo") or "").strip()
            exe = str(value.get("exe") or "").strip()
            raw_cmd = value.get("version_cmd")
            if isinstance(raw_cmd, list):
                version_cmd = [str(part) for part in raw_cmd]
            elif isinstance(raw_cmd, str) and raw_cmd.strip():
                version_cmd = [raw_cmd.strip()]
            else:
                version_cmd = []
            version_regex = str(value.get("version_regex") or "").strip()
            category = str(value.get("category") or "desktop").strip() or "desktop"
            known_fields = {
                "name",
                "repo",
                "exe",
                "version_cmd",
                "version_regex",
                "category",
            }
            extra = {str(k): v for k, v in value.items() if k not in known_fields}
            if not repo:
                warnings.append(f"独立条目 {key!r} 缺少 repo 字段")
            standalone_by_key[key] = StandaloneWatchEntry(
                key=key,
                name=name or key,
                repo=repo,
                exe=exe,
                version_cmd=version_cmd,
                version_regex=version_regex,
                category=category,
                extra=extra,
            )
        else:
            warnings.append(f"忽略无效条目 {key!r}：值必须是字符串或配置对象")


def load_watch_config(
    base_dir: Path,
    *,
    fallback_dir: Path | None = None,
) -> WatchConfig:
    """Load github_watch.json merged on top of built-in presets.

    Supports both flat mappings (`{"winget:Id": "owner/repo"}`) and extended
    standalone entries (`{"standalone:xxx": {"name": ..., "exe": ..., "version_cmd": ..., "repo": ...}}`).
    JSON syntax errors are surfaced explicitly in `WatchConfig.error` instead of being swallowed.
    """
    base = Path(base_dir)
    base_watch = base / WATCH_FILENAME
    portable = is_portable_mode(base)
    fallback_watch = (
        (Path(fallback_dir) / WATCH_FILENAME)
        if (fallback_dir is not None and not portable and Path(fallback_dir) != base)
        else None
    )

    candidate_paths: list[Path] = []
    if base_watch.exists():
        candidate_paths.append(base_watch)
    if fallback_watch is not None and fallback_watch.exists():
        candidate_paths.append(fallback_watch)

    repo_map = dict(DEFAULT_GITHUB_PRESET)
    standalone_by_key: dict[str, StandaloneWatchEntry] = {}
    warnings: list[str] = []

    if not candidate_paths:
        default_target = base_watch if (portable or fallback_watch is None) else base_watch
        return WatchConfig(
            repo_map=repo_map,
            standalone=[],
            source_path=default_target,
            error="",
            warnings=[],
        )

    errors: list[str] = []
    primary_source = candidate_paths[-1]
    for path in candidate_paths:
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"无法读取配置文件 {path}：{exc}")
            continue

        if not content.strip():
            errors.append(f"配置文件为空（{path}）：应为有效的 JSON 对象")
            continue

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            errors.append(
                f"配置文件 JSON 语法错误（{path} 第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}"
            )
            continue

        if not isinstance(parsed, dict):
            errors.append(f"配置文件格式错误（{path}）：顶层必须是 JSON 对象")
            continue

        _parse_watch_dict(parsed, repo_map, standalone_by_key, warnings)

    return WatchConfig(
        repo_map=repo_map,
        standalone=list(standalone_by_key.values()),
        source_path=primary_source,
        error="；".join(errors),
        warnings=warnings,
    )


def _select_watch_write_target(
    base_dir: Path,
    fallback_dir: Path | None = None,
) -> Path:
    base = Path(base_dir)
    base_watch = base / WATCH_FILENAME
    if is_portable_mode(base) or fallback_dir is None:
        return base_watch
    if _is_file_target_writable(base_watch):
        return base_watch
    return Path(fallback_dir) / WATCH_FILENAME


def _read_existing_watch_raw(path: Path) -> dict[str, Any]:
    if not path.exists():
        return dict(DEFAULT_GITHUB_PRESET)
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"无法写入配置，现有文件 JSON 语法错误（{path} 第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"无法写入配置，现有文件顶层不是 JSON 对象：{path}")
    return data


def save_watch_mapping(
    base_dir: Path,
    key: str,
    repo: str,
    *,
    fallback_dir: Path | None = None,
) -> Path:
    """Save or update a flat `key -> owner/repo` mapping in github_watch.json.

    Preserves existing flat and standalone entries. Raises ValueError if the
    target file contains corrupt JSON so user data is never silently overwritten.
    """
    clean_key = key.strip()
    if not clean_key:
        raise ValueError("映射 key 不能为空")
    clean_repo = repo.strip()

    target = _select_watch_write_target(base_dir, fallback_dir=fallback_dir)
    try:
        data = _read_existing_watch_raw(target)
        data[clean_key] = clean_repo
        _atomic_write_json(target, data)
        return target
    except OSError:
        if fallback_dir is not None and not is_portable_mode(Path(base_dir)):
            alt = Path(fallback_dir) / WATCH_FILENAME
            if alt != target:
                data = _read_existing_watch_raw(alt)
                data[clean_key] = clean_repo
                _atomic_write_json(alt, data)
                return alt
        raise


def save_standalone_watch(
    base_dir: Path,
    entry: StandaloneWatchEntry,
    *,
    fallback_dir: Path | None = None,
) -> Path:
    """Save or update a standalone/portable watch entry in github_watch.json."""
    clean_key = entry.key.strip()
    if not clean_key:
        raise ValueError("独立监控条目 key 不能为空")

    target = _select_watch_write_target(base_dir, fallback_dir=fallback_dir)
    try:
        data = _read_existing_watch_raw(target)
        data[clean_key] = entry.to_config_dict()
        _atomic_write_json(target, data)
        return target
    except OSError:
        if fallback_dir is not None and not is_portable_mode(Path(base_dir)):
            alt = Path(fallback_dir) / WATCH_FILENAME
            if alt != target:
                data = _read_existing_watch_raw(alt)
                data[clean_key] = entry.to_config_dict()
                _atomic_write_json(alt, data)
                return alt
        raise


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scan_snapshots (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    scanned_at REAL NOT NULL,
    items_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS http_cache (
    cache_key TEXT PRIMARY KEY,
    etag TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    ttl_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS discovered_repos (
    pkg_key TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS release_notes (
    pkg_key TEXT NOT NULL,
    version TEXT NOT NULL,
    notes TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (pkg_key, version)
);

CREATE TABLE IF NOT EXISTS ignored_packages (
    pkg_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
"""


class AppStorage:
    """Thread-safe local persistence backed by SQLite WAL + settings.json."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        data_dir: Path | None = None,
        db_path: Path | None = None,
        app_name: str = APP_DATA_DIR_NAME,
    ) -> None:
        self._lock = threading.RLock()
        self.base_dir = Path(base_dir) if base_dir is not None else get_default_base_dir()
        self.portable = is_portable_mode(self.base_dir)
        self.degraded = False
        self.degraded_reason = ""

        if data_dir is not None:
            resolved_dir = Path(data_dir)
            if not _ensure_writable_dir(resolved_dir):
                self.degraded = True
                self.degraded_reason = f"指定数据目录不可写 ({resolved_dir})"
            self.data_dir = resolved_dir
        else:
            self.data_dir, self.degraded, self.degraded_reason = resolve_data_dir(
                self.base_dir, app_name=app_name
            )

        self.db_path = Path(db_path) if db_path is not None else (self.data_dir / CACHE_DB_FILENAME)
        self.settings_path = self.data_dir / SETTINGS_FILENAME
        self._conn = self._open_db(self.db_path)

    def _open_db(self, target_path: Path) -> sqlite3.Connection:
        """Open SQLite in WAL mode, degrading gracefully to :memory: on errors."""
        if str(target_path) != ":memory:":
            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                conn = self._connect_and_init(str(target_path), use_wal=True)
                return conn
            except (sqlite3.OperationalError, OSError) as exc:
                self.degraded = True
                self.degraded_reason = f"SQLite 数据库不可写或无法打开，已降级为内存缓存：{exc}"
            except sqlite3.DatabaseError as exc:
                # Only quarantine an actual corrupted file (never a directory).
                try:
                    if target_path.is_file():
                        corrupt_path = target_path.with_suffix(target_path.suffix + ".corrupt")
                        os.replace(target_path, corrupt_path)
                        for suffix in ("-wal", "-shm"):
                            sidecar = Path(f"{target_path}{suffix}")
                            sidecar.unlink(missing_ok=True)
                        conn = self._connect_and_init(str(target_path), use_wal=True)
                        return conn
                except (sqlite3.Error, OSError):
                    pass
                self.degraded = True
                self.degraded_reason = f"SQLite 数据库初始化失败，已降级为内存缓存：{exc}"
            except sqlite3.Error as exc:
                self.degraded = True
                self.degraded_reason = f"SQLite 数据库错误，已降级为内存缓存：{exc}"

        return self._connect_and_init(":memory:", use_wal=False)

    @staticmethod
    def _connect_and_init(db_uri: str, *, use_wal: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(db_uri, timeout=15.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            if use_wal:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> AppStorage:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------ Scan snapshot

    def save_scan_snapshot(
        self,
        items: Sequence[PackageItem],
        scanned_at: float | None = None,
    ) -> float:
        """Persist the latest full scan result for instant startup display."""
        ts = time.time() if scanned_at is None else float(scanned_at)
        payload = json.dumps([item.to_dict() for item in items], ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO scan_snapshots (id, scanned_at, items_json)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    scanned_at = excluded.scanned_at,
                    items_json = excluded.items_json
                """,
                (ts, payload),
            )
            self._conn.commit()
        return ts

    def load_scan_snapshot(self) -> tuple[list[PackageItem], float | None]:
        """Load the most recent scan snapshot, or ([], None) if absent/corrupt."""
        with self._lock:
            row = self._conn.execute(
                "SELECT scanned_at, items_json FROM scan_snapshots WHERE id = 1"
            ).fetchone()
        if row is None:
            return [], None
        try:
            raw_items = json.loads(row["items_json"])
            if not isinstance(raw_items, list):
                return [], None
            items = [
                PackageItem.from_dict(entry)
                for entry in raw_items
                if isinstance(entry, Mapping)
            ]
            return items, float(row["scanned_at"])
        except (ValueError, TypeError):
            return [], None

    def clear_scan_snapshot(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM scan_snapshots WHERE id = 1")
            self._conn.commit()

    # ------------------------------------------------------------ HTTP / GitHub ETag cache

    def get_http_cache(
        self,
        key: str,
        *,
        allow_expired: bool = True,
        now: float | None = None,
    ) -> HttpCacheEntry | None:
        """Fetch an upstream release cache entry.

        By default returns stale entries with `expired=True` (`is_fresh=False`) so
        callers can reuse `etag` for conditional `If-None-Match` requests. Pass
        `allow_expired=False` to receive `None` when TTL has elapsed.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT cache_key, etag, tag, url, notes, updated_at, ttl_seconds
                FROM http_cache
                WHERE cache_key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None

        cur_time = time.time() if now is None else float(now)
        updated_at = float(row["updated_at"])
        ttl_seconds = int(row["ttl_seconds"])
        expired = ttl_seconds <= 0 or (cur_time - updated_at) >= ttl_seconds
        if expired and not allow_expired:
            return None
        return HttpCacheEntry(
            key=row["cache_key"],
            etag=row["etag"],
            tag=row["tag"],
            url=row["url"],
            notes=row["notes"],
            updated_at=updated_at,
            ttl_seconds=ttl_seconds,
            expired=expired,
        )

    def set_http_cache(
        self,
        key: str,
        etag: str,
        tag: str,
        url: str,
        notes: str,
        ttl_seconds: int,
        *,
        updated_at: float | None = None,
    ) -> None:
        """Insert or update an HTTP/GitHub release cache entry."""
        ts = time.time() if updated_at is None else float(updated_at)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO http_cache (cache_key, etag, tag, url, notes, updated_at, ttl_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    etag = excluded.etag,
                    tag = excluded.tag,
                    url = excluded.url,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (key, etag or "", tag or "", url or "", notes or "", ts, int(ttl_seconds)),
            )
            self._conn.commit()

    def touch_http_cache(
        self,
        key: str,
        *,
        ttl_seconds: int | None = None,
        etag: str | None = None,
        updated_at: float | None = None,
    ) -> bool:
        """Refresh TTL/ETag on HTTP 304 Not Modified without losing cached body."""
        ts = time.time() if updated_at is None else float(updated_at)
        with self._lock:
            row = self._conn.execute(
                "SELECT etag, ttl_seconds FROM http_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return False
            new_etag = row["etag"] if etag is None else etag
            new_ttl = int(row["ttl_seconds"]) if ttl_seconds is None else int(ttl_seconds)
            self._conn.execute(
                """
                UPDATE http_cache
                SET etag = ?, ttl_seconds = ?, updated_at = ?
                WHERE cache_key = ?
                """,
                (new_etag, new_ttl, ts, key),
            )
            self._conn.commit()
            return True

    def delete_http_cache(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM http_cache WHERE cache_key = ?", (key,))
            self._conn.commit()

    # ------------------------------------------------------------ Discovered repos

    def get_discovered_repo(self, pkg_key: str) -> str | None:
        """Return cached auto-discovered `owner/repo` (or '' for negative cache), None if unknown."""
        with self._lock:
            row = self._conn.execute(
                "SELECT repo FROM discovered_repos WHERE pkg_key = ?",
                (pkg_key,),
            ).fetchone()
        return row["repo"] if row is not None else None

    def set_discovered_repo(self, pkg_key: str, repo: str) -> None:
        ts = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO discovered_repos (pkg_key, repo, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(pkg_key) DO UPDATE SET
                    repo = excluded.repo,
                    updated_at = excluded.updated_at
                """,
                (pkg_key, (repo or "").strip(), ts),
            )
            self._conn.commit()

    # ------------------------------------------------------------ Release notes cache

    def get_notes(self, pkg_key: str, version: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT notes FROM release_notes WHERE pkg_key = ? AND version = ?",
                (pkg_key, version),
            ).fetchone()
        return row["notes"] if row is not None else None

    def set_notes(self, pkg_key: str, version: str, notes: str) -> None:
        ts = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO release_notes (pkg_key, version, notes, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(pkg_key, version) DO UPDATE SET
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (pkg_key, version, notes or "", ts),
            )
            self._conn.commit()

    # ------------------------------------------------------------ Ignore / skip rules

    def ignore_version(self, pkg_id: str, version: str, *, reason: str = "") -> None:
        """Skip a specific available version for `pkg_id`."""
        ts = time.time()
        clean_ver = (version or "").strip()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ignored_packages (pkg_id, mode, version, reason, created_at)
                VALUES (?, 'version', ?, ?, ?)
                ON CONFLICT(pkg_id) DO UPDATE SET
                    mode = 'version',
                    version = excluded.version,
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (pkg_id, clean_ver, reason or "", ts),
            )
            self._conn.commit()

    def ignore_forever(self, pkg_id: str, *, reason: str = "") -> None:
        """Permanently ignore all updates for `pkg_id`."""
        ts = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ignored_packages (pkg_id, mode, version, reason, created_at)
                VALUES (?, 'forever', '', ?, ?)
                ON CONFLICT(pkg_id) DO UPDATE SET
                    mode = 'forever',
                    version = '',
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (pkg_id, reason or "", ts),
            )
            self._conn.commit()

    def unignore(self, pkg_id: str) -> bool:
        """Remove any ignore rule for `pkg_id`; returns True if a rule existed."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM ignored_packages WHERE pkg_id = ?",
                (pkg_id,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def is_ignored(self, pkg_id: str, available: str = "") -> tuple[bool, str]:
        """Check whether `pkg_id` at `available` version is ignored.

        Returns:
            (ignored: bool, reason_text: str)
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT mode, version, reason FROM ignored_packages WHERE pkg_id = ?",
                (pkg_id,),
            ).fetchone()
        if row is None:
            return False, ""

        mode = row["mode"]
        stored_ver = row["version"]
        reason = row["reason"]

        if mode == "forever":
            return True, reason or "已永久忽略"

        if mode == "version":
            avail = (available or "").strip()
            if not avail or not stored_ver:
                return False, ""
            if avail.lower() == stored_ver.lower():
                return True, reason or f"已跳过版本 {stored_ver}"
            cmp_res = compare_versions(avail, stored_ver)
            if cmp_res is not None and cmp_res <= 0:
                return True, reason or f"已跳过版本 {stored_ver}"
            return False, ""

        return False, ""

    def list_ignores(self) -> list[IgnoreRule]:
        """List all active ignore rules ordered by creation time descending."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT pkg_id, mode, version, reason, created_at
                FROM ignored_packages
                ORDER BY created_at DESC, pkg_id ASC
                """
            ).fetchall()
        return [
            IgnoreRule(
                pkg_id=row["pkg_id"],
                mode=row["mode"],
                version=row["version"],
                reason=row["reason"],
                created_at=float(row["created_at"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------ User settings

    def load_settings(self) -> AppSettings:
        """Load UI preferences from settings.json, returning defaults if absent/invalid."""
        with self._lock:
            if not self.settings_path.exists():
                return AppSettings()
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(raw, Mapping):
                    return AppSettings.from_dict(raw)
            except (OSError, ValueError):
                pass
            return AppSettings()

    def save_settings(self, settings: AppSettings) -> bool:
        """Persist UI preferences to settings.json; returns False if unwritable."""
        with self._lock:
            try:
                _atomic_write_json(self.settings_path, settings.to_dict())
                return True
            except OSError:
                return False

    def update_settings(self, **kwargs: Any) -> AppSettings:
        """Merge provided fields into settings.json and return the updated AppSettings."""
        with self._lock:
            current = self.load_settings().to_dict()
            for key, value in kwargs.items():
                if key in current and key != "extra":
                    current[key] = value
                else:
                    current.setdefault("extra", {})[key] = value
            updated = AppSettings.from_dict(current)
            self.save_settings(updated)
            return updated

    def set_default_update_method(self, method: str) -> AppSettings:
        """Persist the global default update method preference."""
        norm = (method or "auto").strip().lower()
        if norm not in _VALID_GLOBAL_UPDATE_METHODS:
            norm = "auto"
        return self.update_settings(default_update_method=norm)

    def set_package_update_method(self, pkg_id: str, method: str) -> AppSettings:
        """Persist or clear (`""` / `"auto"`) a per-package update method override."""
        pid = (pkg_id or "").strip()
        norm = (method or "").strip().lower()
        with self._lock:
            settings = self.load_settings()
            overrides = dict(settings.package_update_methods)
            if pid:
                if norm in ("", "auto"):
                    overrides.pop(pid, None)
                elif norm in _VALID_UPDATE_METHODS:
                    overrides[pid] = norm
            settings.package_update_methods = overrides
            self.save_settings(settings)
            return settings

    def get_package_update_method(self, pkg_id: str, pkg_key: str = "") -> str:
        """Return persisted per-package update method override for `pkg_id` or `pkg_key`."""
        with self._lock:
            overrides = self.load_settings().package_update_methods
        pid = (pkg_id or "").strip()
        pkey = (pkg_key or "").strip()
        if pid and pid in overrides:
            return overrides[pid]
        if pkey and pkey in overrides:
            return overrides[pkey]
        return ""

    # ------------------------------------------------------------ Watch config helpers

    def load_watch_config(self, base_dir: Path | None = None) -> WatchConfig:
        """Load github_watch.json from `base_dir` (defaulting to app base_dir)."""
        target_base = Path(base_dir) if base_dir is not None else self.base_dir
        if self.portable:
            fallback = None
        elif base_dir is not None and _is_file_target_writable(target_base / WATCH_FILENAME):
            fallback = None
        else:
            fallback = self.data_dir
        return load_watch_config(target_base, fallback_dir=fallback)

    def save_watch_mapping(self, base_dir: Path, key: str, repo: str) -> Path:
        """Save a `key -> owner/repo` mapping into github_watch.json."""
        fallback = None if self.portable else self.data_dir
        return save_watch_mapping(Path(base_dir), key, repo, fallback_dir=fallback)

    def save_standalone_watch(self, base_dir: Path, entry: StandaloneWatchEntry) -> Path:
        """Save a standalone watch entry into github_watch.json."""
        fallback = None if self.portable else self.data_dir
        return save_standalone_watch(Path(base_dir), entry, fallback_dir=fallback)
