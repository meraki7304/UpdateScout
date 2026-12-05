# -*- coding: utf-8 -*-
"""Owner-Aware lightweight read-only dev environment & package manager provider."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from sofc.cache import AppStorage
from sofc.models import (
    ActionKind,
    CancellationToken,
    CancelledError,
    Category,
    PackageItem,
    PackageStatus,
    ScanProgress,
    make_package_key,
)
from sofc.versioning import (
    clean_version,
    compare_versions,
    extract_major,
    extract_minor,
    is_major_upgrade,
    is_unknown_version,
)

USER_AGENT = "sofc-update-checker/2.0"
DEFAULT_CMD_TIMEOUT = 7
DEFAULT_HTTP_TIMEOUT = 10
DEFAULT_TTL_SECONDS = 1800  # 30 minutes
LONG_TTL_SECONDS = 3600     # 60 minutes

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------------
# Subprocess & cached HTTP helpers (cancellable, zero third-party deps)
# ---------------------------------------------------------------------------


def _decode_output(raw: bytes) -> str:
    if not raw:
        return ""
    if b"\x00" in raw:
        try:
            return raw.decode("utf-16-le", errors="replace").lstrip("\ufeff")
        except Exception:
            pass
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff")


def run_readonly_command(
    cmd: list[str],
    *,
    timeout: int = DEFAULT_CMD_TIMEOUT,
    token: CancellationToken | None = None,
) -> tuple[int, str, str]:
    """Run a quick read-only command with CREATE_NO_WINDOW and cancellation support."""
    if token is not None:
        token.raise_if_cancelled()

    resolved = list(cmd)
    if resolved and not Path(resolved[0]).is_file():
        found = shutil.which(resolved[0])
        if found:
            resolved[0] = found

    try:
        proc = subprocess.Popen(
            resolved,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (FileNotFoundError, OSError) as exc:
        return -1, "", str(exc)

    if token is not None:
        with token.track_process(proc):
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                if token.is_cancelled:
                    raise CancelledError("扫描已取消")
                return -2, "", f"命令超时 ({timeout}s): {' '.join(cmd)}"
            if token.is_cancelled:
                raise CancelledError("扫描已取消")
            return proc.returncode, _decode_output(out), _decode_output(err)

    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, _decode_output(out), _decode_output(err)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        return -2, "", f"命令超时 ({timeout}s): {' '.join(cmd)}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def probe_github_302_cached(
    repo: str,
    storage: AppStorage | None = None,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> tuple[str, str]:
    """Zero-quota GitHub latest release probe via HEAD /releases/latest 302 Location."""
    cache_key = f"gh302:{repo.lower()}"
    if storage is not None:
        cached = storage.get_http_cache(cache_key)
        if cached is not None and cached.is_fresh:
            return cached.tag, cached.url

    url = f"https://github.com/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": USER_AGENT},
    )
    location = ""
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            location = exc.headers.get("Location", "")
        else:
            return "", ""
    except Exception:
        return "", ""

    if "/releases/tag/" not in location:
        return "", ""
    tag_raw = location.split("/releases/tag/", 1)[1].split("?", 1)[0].split("#", 1)[0]
    tag = urllib.parse.unquote(tag_raw).strip()
    release_url = (
        location
        if location.startswith(("http://", "https://"))
        else f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}"
    )
    if tag and storage is not None:
        storage.set_http_cache(cache_key, "", tag, release_url, "", ttl_seconds)
    return tag, release_url


def fetch_json_cached(
    cache_key: str,
    url: str,
    storage: AppStorage | None = None,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> Any | None:
    """Fetch a JSON endpoint with SQLite TTL + ETag caching."""
    stale_entry = None
    if storage is not None:
        cached = storage.get_http_cache(cache_key)
        if cached is not None:
            if cached.is_fresh and cached.notes:
                try:
                    return json.loads(cached.notes)
                except ValueError:
                    pass
            stale_entry = cached

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if stale_entry is not None and stale_entry.etag:
        headers["If-None-Match"] = stale_entry.etag

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            etag = resp.headers.get("ETag", "") or ""
            data = json.loads(body)
            if storage is not None:
                storage.set_http_cache(cache_key, etag, "", url, body, ttl_seconds)
            return data
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and stale_entry is not None and stale_entry.notes:
            if storage is not None:
                storage.touch_http_cache(cache_key, ttl_seconds=ttl_seconds)
            try:
                return json.loads(stale_entry.notes)
            except ValueError:
                return None
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pure, deterministic parsers (easy to unit-test with mocked command output)
# ---------------------------------------------------------------------------


_UV_VER_RE = re.compile(r"\buv\s+(\d+\.\d+(?:\.\d+)*(?:-[0-9A-Za-z._-]+)?)")
_UV_PY_LINE_RE = re.compile(
    r"^(?P<impl>cpython|pypy|graalpy)-(?P<ver>\d+\.\d+(?:\.\d+)*(?:(?:a|b|rc|dev)\d+)?(?:\+[0-9A-Za-z._]+)?)"
    r"-[^\s]+\s+(?P<path>.+?)(?:\s+->\s+(?P<target>.+))?$"
)
_DENO_VER_RE = re.compile(r"\bdeno\s+(\d+\.\d+(?:\.\d+)*)")
_PIP_VER_RE = re.compile(r"\bpip\s+(\d+\.\d+(?:\.\d+)*)")
_GIT_LFS_VER_RE = re.compile(r"git-lfs/(\d+\.\d+(?:\.\d+)*)")
_GH_VER_RE = re.compile(r"\bgh\s+version\s+(\d+\.\d+(?:\.\d+)*)")
_GO_VER_RE = re.compile(r"\bgo(\d+\.\d+(?:\.\d+)*)")
_RUSTUP_UPDATE_RE = re.compile(
    r"^(?P<name>\S+)\s+-\s+Update available\s*:\s*(?P<cur>\d+\.\d+(?:\.\d+)*)[^\n]*?->\s*(?P<avail>\d+\.\d+(?:\.\d+)*)",
    re.IGNORECASE,
)
_RUSTUP_UPTODATE_RE = re.compile(
    r"^(?P<name>\S+)\s+-\s+Up to date\s*:\s*(?P<cur>\d+\.\d+(?:\.\d+)*)",
    re.IGNORECASE,
)
_JAVA_VER_RE = re.compile(r'version\s+"([^"]+)"')
_DOTNET_SDK_RE = re.compile(r"^(\d+\.\d+(?:\.\d+)*(?:-[0-9A-Za-z._-]+)?)\s+\[(.+)\]$")
_DOTNET_RUNTIME_RE = re.compile(
    r"^(\S+)\s+(\d+\.\d+(?:\.\d+)*(?:-[0-9A-Za-z._-]+)?)\s+\[(.+)\]$"
)
_NVCC_VER_RE = re.compile(r"release\s+(\d+\.\d+)(?:,\s*V(\d+\.\d+\.\d+))?", re.IGNORECASE)


def parse_uv_version(output: str) -> str:
    m = _UV_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_uv_python_list(output: str) -> list[dict[str, Any]]:
    """Parse `uv python list --only-installed` into structured interpreter records."""
    raw_records: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _UV_PY_LINE_RE.match(line)
        if not m:
            continue
        impl = m.group("impl").lower()
        ver = m.group("ver").strip()
        path_str = m.group("path").strip()
        target_str = (m.group("target") or "").strip()
        if target_str:
            # Symlink row pointing to another listed interpreter; skip duplicate alias
            continue
        norm_path = path_str.replace("/", "\\").lower()
        key = (impl, ver, norm_path)
        if key in seen:
            continue
        seen.add(key)
        is_uv_managed = "\\uv\\python\\" in norm_path
        is_uv_shim = "\\.local\\bin\\python" in norm_path
        raw_records.append(
            {
                "impl": impl,
                "version": ver,
                "path": path_str,
                "is_uv_managed": is_uv_managed,
                "_is_uv_shim": is_uv_shim,
            }
        )

    uv_versions = {(r["impl"], r["version"]) for r in raw_records if r["is_uv_managed"]}
    records: list[dict[str, Any]] = []
    for rec in raw_records:
        # Filter out uv's own ~/.local/bin/python*.exe trampoline shims when the real uv interpreter is listed
        if rec["_is_uv_shim"] and (rec["impl"], rec["version"]) in uv_versions:
            continue
        records.append(
            {
                "impl": rec["impl"],
                "version": rec["version"],
                "path": rec["path"],
                "is_uv_managed": rec["is_uv_managed"],
            }
        )
    return records


def detect_node_owner(node_path: str, resolved_path: str = "") -> tuple[str, str]:
    """Identify the real manager/owner of a Node.js binary from its path or symlink."""
    combined = f"{node_path}\n{resolved_path}".replace("/", "\\").lower()
    if any(tok in combined for tok in ("\\nvm4w\\", "\\nvm\\", "nvm-windows", "\\nvm\\v")):
        return "nvm", "NVM 托管"
    if any(tok in combined for tok in ("\\fnm\\", "fnm_multishells", "\\.fnm\\")):
        return "fnm", "fnm 托管"
    if any(tok in combined for tok in ("\\volta\\", "\\.volta\\")):
        return "volta", "Volta 托管"
    if "\\scoop\\" in combined:
        return "scoop", "Scoop"
    if "\\chocolatey\\" in combined:
        return "choco", "Chocolatey"
    return "self", "独立安装"


def parse_nodejs_index(entries: list[dict[str, Any]], installed: str) -> dict[str, Any]:
    """Evaluate same-major security patch vs latest LTS from nodejs.org index.json."""
    inst_major = extract_major(installed)
    same_major_latest = ""
    latest_lts = ""
    latest_current = ""

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ver_raw = str(entry.get("version") or "").strip()
        ver = clean_version(ver_raw)
        if not ver:
            continue
        if not latest_current or (compare_versions(ver, latest_current) or 0) > 0:
            latest_current = ver
        if entry.get("lts"):
            if not latest_lts or (compare_versions(ver, latest_lts) or 0) > 0:
                latest_lts = ver
        if inst_major is not None and extract_major(ver) == inst_major:
            if not same_major_latest or (compare_versions(ver, same_major_latest) or 0) > 0:
                same_major_latest = ver

    has_same_major = bool(
        same_major_latest and (compare_versions(installed, same_major_latest) or 0) < 0
    )
    has_lts_upgrade = bool(
        latest_lts and (compare_versions(installed, latest_lts) or 0) < 0
    )

    if has_same_major:
        recommended = same_major_latest
        major_jump = False
    elif has_lts_upgrade:
        recommended = latest_lts
        major_jump = is_major_upgrade(installed, latest_lts)
    else:
        recommended = ""
        major_jump = False

    return {
        "recommended": recommended,
        "same_major_latest": same_major_latest,
        "latest_lts": latest_lts,
        "latest_current": latest_current,
        "is_major_upgrade": major_jump,
    }


def parse_npm_global_ls(output: str) -> dict[str, str]:
    """Parse `npm ls -g --depth=0 --json` into {package_name: version}."""
    try:
        data = json.loads(output or "{}")
    except ValueError:
        return {}
    deps = data.get("dependencies") if isinstance(data, dict) else None
    if not isinstance(deps, dict):
        return {}
    result: dict[str, str] = {}
    for pkg, info in deps.items():
        if not isinstance(info, dict):
            continue
        ver = str(info.get("version") or "").strip()
        if ver and pkg not in ("npm", "corepack"):
            result[str(pkg)] = ver
    return result


def parse_pnpm_global_ls(output: str) -> dict[str, str]:
    """Parse `pnpm ls -g --depth=0 --json` into {package_name: version}."""
    try:
        data = json.loads(output or "[]")
    except ValueError:
        return {}
    items = data if isinstance(data, list) else [data]
    result: dict[str, str] = {}
    for block in items:
        if not isinstance(block, dict):
            continue
        deps = block.get("dependencies")
        if not isinstance(deps, dict):
            continue
        for pkg, info in deps.items():
            if not isinstance(info, dict):
                continue
            ver = str(info.get("version") or "").strip()
            if ver:
                result[str(pkg)] = ver
    return result


def parse_pip_version(output: str) -> str:
    m = _PIP_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_deno_version(output: str) -> str:
    m = _DENO_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_git_lfs_version(output: str) -> str:
    m = _GIT_LFS_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_gh_version(output: str) -> str:
    m = _GH_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_go_version(output: str) -> str:
    m = _GO_VER_RE.search(output or "")
    return m.group(1) if m else ""


def parse_rustup_check(output: str) -> list[dict[str, str]]:
    """Parse `rustup check` output into toolchain/rustup update status dicts."""
    results: list[dict[str, str]] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_upd = _RUSTUP_UPDATE_RE.match(line)
        if m_upd:
            results.append(
                {
                    "name": m_upd.group("name"),
                    "installed": m_upd.group("cur"),
                    "available": m_upd.group("avail"),
                }
            )
            continue
        m_ok = _RUSTUP_UPTODATE_RE.match(line)
        if m_ok:
            results.append(
                {
                    "name": m_ok.group("name"),
                    "installed": m_ok.group("cur"),
                    "available": "",
                }
            )
    return results


def parse_vswhere_output(output: str) -> list[PackageItem]:
    """Parse `vswhere.exe -products * -format json` into PackageItems."""
    try:
        data = json.loads(output or "[]")
    except ValueError:
        return []
    if not isinstance(data, list):
        return []

    items: list[PackageItem] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        display_name = str(entry.get("displayName") or "").strip()
        version = str(
            entry.get("catalog", {}).get("productDisplayVersion")
            or entry.get("installationVersion")
            or ""
        ).strip()
        product_id = str(entry.get("productId") or display_name).strip()
        install_path = str(entry.get("installationPath") or "").strip()
        if not display_name or not version:
            continue
        items.append(
            PackageItem(
                key=make_package_key("vswhere", product_id, version),
                provider="vswhere",
                id=product_id,
                name=display_name,
                installed=version,
                source="VS Installer",
                category=Category.DEV_ENV,
                status=PackageStatus.UNTRACKED,
                action_kind=ActionKind.SELF_MANAGED,
                owner="self",
                install_location=install_path,
                upgrade_hint="请通过 Visual Studio Installer 检查和安装更新",
                status_detail="由 Visual Studio Installer 维护（不走 winget 覆盖）",
                metadata={"channel_id": str(entry.get("channelId") or "")},
            )
        )
    return items


def parse_dotnet_sdks(output: str) -> list[tuple[str, str]]:
    """Parse `dotnet --list-sdks` lines into [(version, path)]."""
    results: list[tuple[str, str]] = []
    for line in (output or "").splitlines():
        m = _DOTNET_SDK_RE.match(line.strip())
        if m:
            results.append((m.group(1), m.group(2)))
    return results


def parse_dotnet_runtimes(output: str) -> list[tuple[str, str, str]]:
    """Parse `dotnet --list-runtimes` lines into [(runtime_name, version, path)]."""
    results: list[tuple[str, str, str]] = []
    for line in (output or "").splitlines():
        m = _DOTNET_RUNTIME_RE.match(line.strip())
        if m:
            results.append((m.group(1), m.group(2), m.group(3)))
    return results


def parse_nvcc_version(output: str) -> str:
    m = _NVCC_VER_RE.search(output or "")
    if not m:
        return ""
    return m.group(2) or m.group(1)


def parse_wsl_list(output: str) -> list[str]:
    """Parse `wsl -l -q` output into installed WSL distro names."""
    distros: list[str] = []
    for raw_line in (output or "").replace("\x00", "").splitlines():
        name = raw_line.strip().lstrip("*").strip()
        if not name:
            continue
        # Filter out localized help / no-distro messages
        low = name.lower()
        if any(
            skip in low
            for skip in (
                "windows subsystem for linux has no installed",
                "没有已安装的分发",
                "usage:",
                "用法:",
            )
        ):
            continue
        distros.append(name)
    return distros


def scan_scoop_apps(scoop_root: Path | None = None) -> list[PackageItem]:
    """Scan Scoop installed apps directly from filesystem manifests (millisecond-fast)."""
    root = scoop_root or Path(os.environ.get("SCOOP") or (Path.home() / "scoop"))
    apps_dir = root / "apps"
    if not apps_dir.is_dir():
        return []

    buckets_dir = root / "buckets"
    items: list[PackageItem] = []

    try:
        app_dirs = sorted(p for p in apps_dir.iterdir() if p.is_dir())
    except OSError:
        return []

    for app_dir in app_dirs:
        app_name = app_dir.name
        if app_name.lower() == "scoop":
            continue
        current_dir = app_dir / "current"
        manifest_path = current_dir / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue

        installed = str(manifest.get("version") or "").strip()
        if not installed:
            continue

        bucket = ""
        install_info_path = current_dir / "install.json"
        if install_info_path.is_file():
            try:
                install_info = json.loads(install_info_path.read_text(encoding="utf-8-sig"))
                if isinstance(install_info, dict):
                    bucket = str(install_info.get("bucket") or "").strip()
            except (OSError, ValueError):
                pass

        available = ""
        if bucket and buckets_dir.is_dir():
            bucket_manifest = buckets_dir / bucket / "bucket" / f"{app_name}.json"
            if not bucket_manifest.is_file():
                bucket_manifest = buckets_dir / bucket / f"{app_name}.json"
            if bucket_manifest.is_file():
                try:
                    bdata = json.loads(bucket_manifest.read_text(encoding="utf-8-sig"))
                    if isinstance(bdata, dict):
                        bver = str(bdata.get("version") or "").strip()
                        if bver and (compare_versions(installed, bver) or 0) < 0:
                            available = bver
                except (OSError, ValueError):
                    pass

        homepage = str(manifest.get("homepage") or "").strip()
        has_update = bool(available)
        major = is_major_upgrade(installed, available) if has_update else False
        items.append(
            PackageItem(
                key=make_package_key("scoop", app_name, installed),
                provider="scoop",
                id=app_name,
                name=app_name,
                installed=installed,
                available=available,
                source=f"Scoop ({bucket})" if bucket else "Scoop",
                category=Category.CLI_TOOL if not manifest.get("shortcuts") else Category.DESKTOP,
                status=PackageStatus.UPDATABLE if has_update else PackageStatus.UP_TO_DATE,
                action_kind=ActionKind.OWNER_COMMAND,
                owner="scoop",
                upgrade_command=["scoop", "update", app_name],
                upgrade_hint=f"scoop update {app_name}",
                is_major_upgrade=major,
                install_location=str(current_dir),
                release_url=homepage,
                status_detail="Scoop 本地 bucket 有新版本" if has_update else "Scoop 托管（已是本地最新）",
                metadata={"bucket": bucket, "homepage": homepage},
            )
        )
    return items


def parse_choco_outdated(output: str) -> list[dict[str, Any]]:
    """Parse `choco outdated -r` pipe-delimited output."""
    rows: list[dict[str, Any]] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|")
        if len(parts) < 3:
            continue
        name = parts[0].strip()
        installed = parts[1].strip()
        available = parts[2].strip()
        pinned = len(parts) >= 4 and parts[3].strip().lower() == "true"
        if not name or not installed:
            continue
        rows.append(
            {
                "name": name,
                "installed": installed,
                "available": available,
                "pinned": pinned,
            }
        )
    return rows


def parse_chrome_versionhistory(data: Any) -> str:
    """Extract latest stable Chrome version from versionhistory.googleapis.com JSON."""
    if not isinstance(data, dict):
        return ""
    versions = data.get("versions")
    if not isinstance(versions, list) or not versions:
        return ""
    first = versions[0]
    if isinstance(first, dict):
        return str(first.get("version") or "").strip()
    return ""


def _read_installed_chrome_version() -> str:
    """Read local Google Chrome version from Windows registry (instant, read-only)."""
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except ImportError:
        return ""

    # Fast BLBeacon key first
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for subkey in (
            r"Software\Google\Chrome\BLBeacon",
            r"Software\WOW6432Node\Google\Chrome\BLBeacon",
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "version")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            except OSError:
                continue

    # Fallback: Uninstall display version
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for subkey in (
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Google Chrome",
            r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Google Chrome",
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "DisplayVersion")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            except OSError:
                continue
    return ""


def _scan_jdk_installations(
    cmd_runner: Callable[..., tuple[int, str, str]],
    token: CancellationToken | None,
) -> list[tuple[str, str, str]]:
    """Discover side-by-side JDKs from standard directories + `java -version`."""
    found: list[tuple[str, str, str]] = []  # (vendor_label, version, path)
    seen: set[tuple[int, str]] = set()

    def add_jdk(vendor: str, raw_ver: str, path_str: str) -> None:
        cleaned = clean_version(raw_ver)
        if not cleaned:
            return
        major = extract_major(cleaned)
        if major is None:
            return
        sig = (major, cleaned)
        if sig in seen:
            return
        seen.add(sig)
        found.append((vendor, cleaned, path_str))

    # 1. Inspect standard Windows JDK roots via `release` file (no subprocess needed)
    roots: list[Path] = []
    for env_key in ("JAVA_HOME",):
        val = os.environ.get(env_key)
        if val:
            roots.append(Path(val))
    prog_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    for vendor_dir in ("Java", "Eclipse Adoptium", "AdoptOpenJDK", "Microsoft", "Zulu", "Amazon Corretto", "BellSoft"):
        base = prog_files / vendor_dir
        if base.is_dir():
            try:
                for child in base.iterdir():
                    if child.is_dir() and ("jdk" in child.name.lower() or "jre" in child.name.lower()):
                        roots.append(child)
            except OSError:
                pass

    for jdk_dir in roots:
        rel_file = jdk_dir / "release"
        if not rel_file.is_file():
            continue
        try:
            text = rel_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ver_m = re.search(r'^JAVA_VERSION="([^"]+)"', text, re.MULTILINE)
        impl_m = re.search(r'^IMPLEMENTOR="([^"]+)"', text, re.MULTILINE)
        if ver_m:
            vendor = impl_m.group(1) if impl_m else jdk_dir.parent.name
            add_jdk(vendor, ver_m.group(1), str(jdk_dir))

    # 2. Fallback to PATH `java -version`
    if shutil.which("java"):
        rc, out, err = cmd_runner(["java", "-version"], timeout=5, token=token)
        combined = f"{err}\n{out}"
        if rc == 0:
            m = _JAVA_VER_RE.search(combined)
            if m:
                add_jdk("JDK", m.group(1), shutil.which("java") or "")

    return found


def _scan_cuda_installations(
    cmd_runner: Callable[..., tuple[int, str, str]],
    token: CancellationToken | None,
) -> list[tuple[str, str]]:
    """Discover side-by-side CUDA Toolkits from env, standard dir, and nvcc."""
    found: dict[str, str] = {}  # major.minor -> full_or_short_ver, path

    # Env vars: CUDA_PATH, CUDA_PATH_V12_6, CUDA_PATH_V13_5, ...
    for k, v in os.environ.items():
        if k == "CUDA_PATH" or k.startswith("CUDA_PATH_V"):
            p = Path(v)
            m = re.search(r"v(\d+\.\d+)", str(p), re.IGNORECASE)
            if m and p.exists():
                found.setdefault(m.group(1), str(p))

    # Standard installation directory
    cuda_root = Path(
        os.environ.get("ProgramFiles") or r"C:\Program Files"
    ) / "NVIDIA GPU Computing Toolkit" / "CUDA"
    if cuda_root.is_dir():
        try:
            for child in cuda_root.iterdir():
                m = re.match(r"^v(\d+\.\d+)$", child.name, re.IGNORECASE)
                if m and child.is_dir():
                    found.setdefault(m.group(1), str(child))
        except OSError:
            pass

    if shutil.which("nvcc"):
        rc, out, err = cmd_runner(["nvcc", "--version"], timeout=5, token=token)
        if rc == 0:
            ver = parse_nvcc_version(out or err)
            if ver:
                mm = extract_minor(ver)
                short_key = f"{mm[0]}.{mm[1]}" if mm else ver
                if short_key in found:
                    path = found.pop(short_key)
                    found[ver] = path
                else:
                    found[ver] = shutil.which("nvcc") or ""

    return sorted(found.items(), key=lambda kv: kv[0])


# ---------------------------------------------------------------------------
# DevToolchainProvider
# ---------------------------------------------------------------------------


class DevToolchainProvider:
    """Owner-Aware lightweight detector for dev runtimes, CLIs, and package managers."""

    def __init__(
        self,
        *,
        cmd_runner: Callable[..., tuple[int, str, str]] = run_readonly_command,
        http_json: Callable[..., Any | None] = fetch_json_cached,
        github_302: Callable[..., tuple[str, str]] = probe_github_302_cached,
        scoop_root: Path | None = None,
    ) -> None:
        self._run = cmd_runner
        self._http_json = http_json
        self._gh_302 = github_302
        self._scoop_root = scoop_root

    def scan(
        self,
        storage: AppStorage,
        token: CancellationToken | None = None,
        on_progress: Callable[[ScanProgress], None] | None = None,
    ) -> tuple[list[PackageItem], list[str]]:
        """Probe local dev environments and enrich with cached upstream versions."""
        if token is not None:
            token.raise_if_cancelled()

        def emit(msg: str, completed: int = 0, total: int = 0) -> None:
            if on_progress is not None:
                on_progress(
                    ScanProgress(
                        stage="dev_env",
                        provider="dev_env",
                        message=msg,
                        completed=completed,
                        total=total,
                    )
                )

        emit("正在探测本机开发环境与工具链…")

        probes: list[tuple[str, Callable[[], list[PackageItem]]]] = [
            ("uv & Python", lambda: self._probe_uv_and_python(storage, token)),
            ("Node.js", lambda: self._probe_node(storage, token)),
            ("Bun / Deno", lambda: self._probe_bun_deno(storage, token)),
            ("npm / pnpm / pip", lambda: self._probe_global_clis(storage, token)),
            ("VCS / Go / Rust", lambda: self._probe_vcs_and_lang_tools(storage, token)),
            ("JDK / .NET / VS / CUDA / WSL", lambda: self._probe_sdk_and_platform(storage, token)),
            ("Scoop / Chocolatey", lambda: self._probe_pkg_managers(token)),
            ("Chrome 自维护检测", lambda: self._probe_chrome(storage, token)),
        ]

        items: list[PackageItem] = []
        warnings: list[str] = []
        total = len(probes)
        done_count = 0

        with ThreadPoolExecutor(max_workers=6) as pool:
            future_map = {pool.submit(fn): label for label, fn in probes}
            for fut in as_completed(future_map):
                if token is not None and token.is_cancelled:
                    raise CancelledError("扫描已取消")
                label = future_map[fut]
                done_count += 1
                try:
                    found = fut.result()
                    items.extend(found)
                except CancelledError:
                    raise
                except Exception as exc:
                    warnings.append(f"开发环境探测 [{label}] 失败：{exc}")
                emit(f"开发环境探测 ({done_count}/{total})：{label}", done_count, total)

        return items, warnings

    # ---- Individual probe groups ----

    def _probe_uv_and_python(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        results: list[PackageItem] = []
        if not shutil.which("uv"):
            return results

        rc, out, _ = self._run(["uv", "--version"], timeout=5, token=token)
        uv_ver = parse_uv_version(out) if rc == 0 else ""
        if uv_ver:
            tag, rel_url = self._gh_302("astral-sh/uv", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
            latest = clean_version(tag) if tag else ""
            if latest:
                cmp_res = compare_versions(uv_ver, latest)
                updatable = cmp_res is not None and cmp_res < 0
                status = PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE
                detail = "GitHub 最新正式版" if updatable else "已是最新"
            else:
                updatable = False
                status = PackageStatus.UP_TO_DATE
                detail = "本地已探测，暂未联机校验"
            results.append(
                PackageItem(
                    key=make_package_key("uv", "uv", uv_ver),
                    provider="uv",
                    id="uv",
                    name="uv",
                    installed=uv_ver,
                    available=latest if updatable else "",
                    source="uv 自管",
                    category=Category.DEV_ENV,
                    status=status,
                    action_kind=ActionKind.OWNER_COMMAND,
                    owner="uv",
                    upgrade_command=["uv", "self", "update"],
                    upgrade_hint="uv self update",
                    is_major_upgrade=is_major_upgrade(uv_ver, latest) if updatable else False,
                    github_repo="astral-sh/uv",
                    release_url=rel_url or "https://github.com/astral-sh/uv/releases",
                    status_detail=detail,
                )
            )

        rc_py, out_py, _ = self._run(
            ["uv", "python", "list", "--only-installed"], timeout=8, token=token
        )
        py_records = parse_uv_python_list(out_py) if rc_py == 0 else []
        if not py_records:
            return results

        # Single cached fetch for all Python minor branches
        eol_data = self._http_json(
            "dev:python_eol",
            "https://endoflife.date/api/python.json",
            storage,
            ttl_seconds=LONG_TTL_SECONDS,
        )
        latest_by_minor: dict[str, str] = {}
        if isinstance(eol_data, list):
            for entry in eol_data:
                if isinstance(entry, dict) and entry.get("cycle") and entry.get("latest"):
                    latest_by_minor[str(entry["cycle"])] = str(entry["latest"])

        for rec in py_records:
            ver = rec["version"]
            mm = extract_minor(ver)
            minor_branch = f"{mm[0]}.{mm[1]}" if mm else ver
            latest_patch = latest_by_minor.get(minor_branch, "")
            is_uv = bool(rec["is_uv_managed"])

            if latest_patch:
                cmp_res = compare_versions(ver, latest_patch)
                updatable = cmp_res is not None and cmp_res < 0
                status = PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE
                detail = (
                    f"Python {minor_branch} 分支有新微版本补丁（不跨 minor 替换）"
                    if updatable
                    else f"Python {minor_branch} 分支已是最新"
                )
            else:
                updatable = False
                status = PackageStatus.UP_TO_DATE
                detail = "本地已探测，暂未联机校验"

            if is_uv:
                results.append(
                    PackageItem(
                        key=make_package_key("uv", f"python-{minor_branch}", ver),
                        provider="uv",
                        id=f"python-{minor_branch}",
                        name=f"Python {minor_branch}",
                        installed=ver,
                        available=latest_patch if updatable else "",
                        source="uv 托管",
                        category=Category.DEV_ENV,
                        status=status,
                        action_kind=ActionKind.OWNER_COMMAND,
                        owner="uv",
                        upgrade_command=["uv", "python", "upgrade", minor_branch],
                        upgrade_hint=f"uv python upgrade {minor_branch}",
                        install_location=rec["path"],
                        release_url="https://www.python.org/downloads/",
                        status_detail=detail,
                        metadata={"minor_branch": minor_branch, "impl": rec["impl"]},
                    )
                )
            else:
                results.append(
                    PackageItem(
                        key=make_package_key("dev_env", f"python-{minor_branch}", ver),
                        provider="dev_env",
                        id=f"python-{minor_branch}",
                        name=f"Python {minor_branch}",
                        installed=ver,
                        available=latest_patch if updatable else "",
                        source="本地 Python",
                        category=Category.DEV_ENV,
                        status=status,
                        action_kind=ActionKind.READ_ONLY,
                        owner="self",
                        upgrade_hint=f"当前分支 Python {minor_branch}，请通过原安装方式升级同分支补丁",
                        install_location=rec["path"],
                        release_url="https://www.python.org/downloads/",
                        status_detail=detail,
                        metadata={"minor_branch": minor_branch, "impl": rec["impl"]},
                    )
                )

        return results

    def _probe_node(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        node_bin = shutil.which("node")
        if not node_bin:
            return []

        rc, out, _ = self._run(["node", "--version"], timeout=5, token=token)
        if rc != 0:
            return []
        installed = clean_version(out.strip())
        if not installed:
            return []

        # Resolve real path / symlink via where.exe + os.path.realpath
        where_path = node_bin
        if sys.platform == "win32":
            w_rc, w_out, _ = self._run(["where.exe", "node"], timeout=5, token=token)
            if w_rc == 0 and w_out.strip():
                where_path = w_out.splitlines()[0].strip()
        try:
            resolved_path = os.path.realpath(where_path)
        except OSError:
            resolved_path = where_path

        owner, source_label = detect_node_owner(where_path, resolved_path)

        index_data = self._http_json(
            "dev:nodejs_index",
            "https://nodejs.org/dist/index.json",
            storage,
            ttl_seconds=LONG_TTL_SECONDS,
        )
        available = ""
        major_jump = False
        detail = "本地已探测，暂未联机校验"
        status = PackageStatus.UP_TO_DATE

        if isinstance(index_data, list):
            info = parse_nodejs_index(index_data, installed)
            available = info["recommended"]
            major_jump = bool(info["is_major_upgrade"])
            if available:
                status = PackageStatus.UPDATABLE
                if major_jump:
                    detail = f"最新 LTS 为 v{available}（跨主版本，已排除自动全选）"
                else:
                    extra_lts = (
                        f"（另最新 LTS 为 v{info['latest_lts']}）"
                        if info["latest_lts"]
                        and extract_major(info["latest_lts"]) != extract_major(installed)
                        else ""
                    )
                    detail = f"同主版本安全补丁可用{extra_lts}"
            else:
                detail = "已是当前分支最新"

        if owner == "nvm":
            provider = "nvm"
            action_kind = ActionKind.OWNER_COMMAND
            target = available or "<version>"
            upgrade_cmd = ["nvm", "install", target] if available else []
            hint = (
                f"nvm install {target} && nvm use {target}（由 NVM 托管，严禁通过 winget 覆盖）"
            )
        elif owner == "fnm":
            provider = "fnm"
            action_kind = ActionKind.OWNER_COMMAND
            target = available or "<version>"
            upgrade_cmd = ["fnm", "install", target] if available else []
            hint = f"fnm install {target}（由 fnm 托管，严禁通过 winget 覆盖）"
        elif owner == "volta":
            provider = "volta"
            action_kind = ActionKind.OWNER_COMMAND
            target = available or "lts"
            upgrade_cmd = ["volta", "install", f"node@{target}"] if available else []
            hint = f"volta install node@{target}（由 Volta 托管，严禁通过 winget 覆盖）"
        elif owner == "scoop":
            provider = "scoop"
            action_kind = ActionKind.OWNER_COMMAND
            upgrade_cmd = ["scoop", "update", "nodejs"]
            hint = "scoop update nodejs"
        elif owner == "choco":
            provider = "choco"
            action_kind = ActionKind.OWNER_COMMAND
            upgrade_cmd = ["choco", "upgrade", "nodejs", "-y"]
            hint = "choco upgrade nodejs -y"
        else:
            provider = "dev_env"
            action_kind = ActionKind.OPEN_RELEASE
            upgrade_cmd = []
            hint = "请前往 nodejs.org 下载官方安装包或使用版本管理器更新"

        return [
            PackageItem(
                key=make_package_key(provider, "Node.js", installed),
                provider=provider,
                id="Node.js",
                name="Node.js",
                installed=installed,
                available=available,
                source=source_label,
                category=Category.DEV_ENV,
                status=status,
                action_kind=action_kind,
                owner=owner,
                upgrade_command=upgrade_cmd,
                upgrade_hint=hint,
                is_major_upgrade=major_jump,
                install_location=resolved_path,
                release_url="https://nodejs.org/en/download",
                status_detail=detail,
                metadata={"where_path": where_path, "resolved_path": resolved_path},
            )
        ]

    def _probe_bun_deno(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        results: list[PackageItem] = []

        if shutil.which("bun"):
            rc, out, _ = self._run(["bun", "--version"], timeout=5, token=token)
            ver = clean_version(out.strip()) if rc == 0 else ""
            if ver:
                tag, rel_url = self._gh_302("oven-sh/bun", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
                latest = clean_version(tag) if tag else ""
                updatable = bool(latest and (compare_versions(ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("bun", "bun", ver),
                        provider="bun",
                        id="bun",
                        name="Bun",
                        installed=ver,
                        available=latest if updatable else "",
                        source="Bun 自管",
                        category=Category.DEV_ENV,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.OWNER_COMMAND,
                        owner="bun",
                        upgrade_command=["bun", "upgrade"],
                        upgrade_hint="bun upgrade",
                        is_major_upgrade=is_major_upgrade(ver, latest) if updatable else False,
                        install_location=shutil.which("bun") or "",
                        github_repo="oven-sh/bun",
                        release_url=rel_url or "https://github.com/oven-sh/bun/releases",
                        status_detail=(
                            "GitHub 有新版本"
                            if updatable
                            else ("已是最新" if latest else "本地已探测，暂未联机校验")
                        ),
                    )
                )

        if shutil.which("deno"):
            rc, out, _ = self._run(["deno", "--version"], timeout=5, token=token)
            ver = parse_deno_version(out) if rc == 0 else ""
            if ver:
                tag, rel_url = self._gh_302("denoland/deno", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
                latest = clean_version(tag) if tag else ""
                updatable = bool(latest and (compare_versions(ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("deno", "deno", ver),
                        provider="deno",
                        id="deno",
                        name="Deno",
                        installed=ver,
                        available=latest if updatable else "",
                        source="Deno 自管",
                        category=Category.DEV_ENV,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.OWNER_COMMAND,
                        owner="deno",
                        upgrade_command=["deno", "upgrade"],
                        upgrade_hint="deno upgrade",
                        is_major_upgrade=is_major_upgrade(ver, latest) if updatable else False,
                        install_location=shutil.which("deno") or "",
                        github_repo="denoland/deno",
                        release_url=rel_url or "https://github.com/denoland/deno/releases",
                        status_detail=(
                            "GitHub 有新版本"
                            if updatable
                            else ("已是最新" if latest else "本地已探测，暂未联机校验")
                        ),
                    )
                )

        return results

    def _probe_global_clis(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        results: list[PackageItem] = []

        # 1. npm global packages
        npm_pkgs: dict[str, str] = {}
        if shutil.which("npm"):
            rc, out, _ = self._run(["npm", "ls", "-g", "--depth=0", "--json"], timeout=8, token=token)
            npm_pkgs = parse_npm_global_ls(out) if rc == 0 else {}
            if npm_pkgs:
                results.extend(self._check_npm_registry_packages(npm_pkgs, "npm", storage, token))

        # 2. pnpm + pnpm global packages
        if shutil.which("pnpm"):
            if "pnpm" not in npm_pkgs:
                rc_v, out_v, _ = self._run(["pnpm", "--version"], timeout=5, token=token)
                pnpm_ver = clean_version(out_v.strip()) if rc_v == 0 else ""
                if pnpm_ver:
                    tag, rel_url = self._gh_302("pnpm/pnpm", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
                    latest = clean_version(tag) if tag else ""
                    updatable = bool(latest and (compare_versions(pnpm_ver, latest) or 0) < 0)
                    results.append(
                        PackageItem(
                            key=make_package_key("pnpm", "pnpm", pnpm_ver),
                            provider="pnpm",
                            id="pnpm",
                            name="pnpm",
                            installed=pnpm_ver,
                            available=latest if updatable else "",
                            source="pnpm 自管",
                            category=Category.CLI_TOOL,
                            status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                            action_kind=ActionKind.OWNER_COMMAND,
                            owner="pnpm",
                            upgrade_command=["pnpm", "self-update"],
                            upgrade_hint="pnpm self-update",
                            is_major_upgrade=is_major_upgrade(pnpm_ver, latest) if updatable else False,
                            github_repo="pnpm/pnpm",
                            release_url=rel_url or "https://github.com/pnpm/pnpm/releases",
                            status_detail="GitHub 有新版本" if updatable else ("已是最新" if latest else "本地已探测，暂未联机校验"),
                        )
                    )
            rc_ls, out_ls, _ = self._run(
                ["pnpm", "ls", "-g", "--depth=0", "--json"], timeout=8, token=token
            )
            pnpm_pkgs = parse_pnpm_global_ls(out_ls) if rc_ls == 0 else {}
            if pnpm_pkgs:
                results.extend(self._check_npm_registry_packages(pnpm_pkgs, "pnpm", storage, token))

        # 3. pip (only when pip or python/uv is present)
        pip_cmd: list[str] | None = None
        if shutil.which("pip"):
            pip_cmd = ["pip", "--version"]
        elif shutil.which("python"):
            pip_cmd = ["python", "-m", "pip", "--version"]
        if pip_cmd is not None:
            rc_pip, out_pip, _ = self._run(pip_cmd, timeout=6, token=token)
            pip_ver = parse_pip_version(out_pip) if rc_pip == 0 else ""
            if pip_ver:
                pypi = self._http_json(
                    "dev:pypi:pip",
                    "https://pypi.org/pypi/pip/json",
                    storage,
                    ttl_seconds=LONG_TTL_SECONDS,
                )
                latest = ""
                if isinstance(pypi, dict) and isinstance(pypi.get("info"), dict):
                    latest = str(pypi["info"].get("version") or "").strip()
                updatable = bool(latest and (compare_versions(pip_ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("pip", "pip", pip_ver),
                        provider="pip",
                        id="pip",
                        name="pip",
                        installed=pip_ver,
                        available=latest if updatable else "",
                        source="Python / pip",
                        category=Category.CLI_TOOL,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.OWNER_COMMAND,
                        owner="pip",
                        upgrade_command=["python", "-m", "pip", "install", "--upgrade", "pip"],
                        upgrade_hint="python -m pip install --upgrade pip",
                        is_major_upgrade=is_major_upgrade(pip_ver, latest) if updatable else False,
                        release_url="https://pypi.org/project/pip/",
                        status_detail=(
                            "PyPI 有新版本"
                            if updatable
                            else ("已是最新" if latest else "本地已探测，暂未联机校验")
                        ),
                    )
                )

        return results

    def _check_npm_registry_packages(
        self,
        pkgs: dict[str, str],
        manager: str,
        storage: AppStorage,
        token: CancellationToken | None,
    ) -> list[PackageItem]:
        items: list[PackageItem] = []

        def query_one(pkg: str, installed: str) -> PackageItem:
            if token is not None:
                token.raise_if_cancelled()
            encoded = urllib.parse.quote(pkg, safe="@")
            data = self._http_json(
                f"dev:npm:{pkg}",
                f"https://registry.npmjs.org/{encoded}/latest",
                storage,
                ttl_seconds=DEFAULT_TTL_SECONDS,
            )
            latest = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
            updatable = bool(latest and (compare_versions(installed, latest) or 0) < 0)
            major = is_major_upgrade(installed, latest) if updatable else False
            if manager == "pnpm":
                cmd = ["pnpm", "add", "-g", f"{pkg}@latest"]
                hint = f"pnpm add -g {pkg}@latest"
                src = "pnpm 全局"
            else:
                cmd = ["npm", "install", "-g", f"{pkg}@latest"]
                hint = f"npm install -g {pkg}@latest"
                src = "npm 全局"
            return PackageItem(
                key=make_package_key(manager, f"{manager}:{pkg}", installed),
                provider=manager,
                id=f"{manager}:{pkg}",
                name=pkg,
                installed=installed,
                available=latest if updatable else "",
                source=src,
                category=Category.CLI_TOOL,
                status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                action_kind=ActionKind.OWNER_COMMAND,
                owner=manager,
                upgrade_command=cmd,
                upgrade_hint=hint,
                is_major_upgrade=major,
                release_url=f"https://www.npmjs.com/package/{pkg}",
                status_detail=(
                    "跨主版本更新（已排除自动全选）"
                    if (updatable and major)
                    else ("npm registry 有新版本" if updatable else ("已是最新" if latest else "本地已探测，暂未联机校验"))
                ),
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(query_one, p, v) for p, v in sorted(pkgs.items())]
            for fut in as_completed(futs):
                if token is not None and token.is_cancelled:
                    raise CancelledError("扫描已取消")
                items.append(fut.result())
        return items

    def _probe_vcs_and_lang_tools(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        results: list[PackageItem] = []

        # Git LFS
        if shutil.which("git"):
            rc, out, _ = self._run(["git", "lfs", "version"], timeout=5, token=token)
            lfs_ver = parse_git_lfs_version(out) if rc == 0 else ""
            if lfs_ver:
                lfs_bin = (shutil.which("git-lfs") or "").replace("/", "\\").lower()
                bundled_with_git = "\\git\\mingw64\\" in lfs_bin or "\\git\\cmd\\" in lfs_bin or "\\git\\usr\\" in lfs_bin
                tag, rel_url = self._gh_302("git-lfs/git-lfs", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
                latest = clean_version(tag) if tag else ""
                updatable = bool(latest and (compare_versions(lfs_ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("dev_env", "git-lfs", lfs_ver),
                        provider="dev_env",
                        id="git-lfs",
                        name="Git LFS",
                        installed=lfs_ver,
                        available=latest if updatable else "",
                        source="Git 附带" if bundled_with_git else "Git LFS",
                        category=Category.DEV_ENV,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.READ_ONLY if bundled_with_git else ActionKind.OPEN_RELEASE,
                        owner="git" if bundled_with_git else "self",
                        upgrade_hint=(
                            "随 Git for Windows 附带，请随 Git 一同升级（勿单独覆写 mingw64）"
                            if bundled_with_git
                            else "请前往 GitHub Git LFS 发布页下载更新"
                        ),
                        github_repo="git-lfs/git-lfs",
                        release_url=rel_url or "https://github.com/git-lfs/git-lfs/releases",
                        status_detail=(
                            "随 Git 附带，请随 Git 升级"
                            if bundled_with_git
                            else ("GitHub 有新版本" if updatable else ("已是最新" if latest else "本地已探测，暂未联机校验"))
                        ),
                    )
                )

        # GitHub CLI (gh)
        if shutil.which("gh"):
            rc, out, _ = self._run(["gh", "--version"], timeout=5, token=token)
            gh_ver = parse_gh_version(out) if rc == 0 else ""
            if gh_ver:
                tag, rel_url = self._gh_302("cli/cli", storage, ttl_seconds=DEFAULT_TTL_SECONDS)
                latest = clean_version(tag) if tag else ""
                updatable = bool(latest and (compare_versions(gh_ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("dev_env", "GitHub.cli", gh_ver),
                        provider="dev_env",
                        id="GitHub.cli",
                        name="GitHub CLI (gh)",
                        installed=gh_ver,
                        available=latest if updatable else "",
                        source="GitHub CLI",
                        category=Category.CLI_TOOL,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.OPEN_RELEASE,
                        owner="self",
                        github_repo="cli/cli",
                        release_url=rel_url or "https://github.com/cli/cli/releases",
                        status_detail="GitHub 有新版本" if updatable else ("已是最新" if latest else "本地已探测，暂未联机校验"),
                    )
                )

        # Go
        if shutil.which("go"):
            rc, out, _ = self._run(["go", "version"], timeout=5, token=token)
            go_ver = parse_go_version(out) if rc == 0 else ""
            if go_ver:
                go_dl = self._http_json(
                    "dev:golang_dl",
                    "https://go.dev/dl/?mode=json",
                    storage,
                    ttl_seconds=LONG_TTL_SECONDS,
                )
                latest = ""
                if isinstance(go_dl, list):
                    for entry in go_dl:
                        if isinstance(entry, dict) and entry.get("stable"):
                            latest = clean_version(str(entry.get("version") or ""))
                            if latest:
                                break
                updatable = bool(latest and (compare_versions(go_ver, latest) or 0) < 0)
                results.append(
                    PackageItem(
                        key=make_package_key("dev_env", "GoLang.Go", go_ver),
                        provider="dev_env",
                        id="GoLang.Go",
                        name="Go",
                        installed=go_ver,
                        available=latest if updatable else "",
                        source="Go 官方",
                        category=Category.DEV_ENV,
                        status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                        action_kind=ActionKind.OPEN_RELEASE,
                        owner="self",
                        upgrade_hint="请前往 go.dev/dl 下载官方安装包更新",
                        release_url="https://go.dev/dl/",
                        status_detail="官方稳定版有更新" if updatable else ("已是最新" if latest else "本地已探测，暂未联机校验"),
                    )
                )

        # Rust (rustup check — native read-only!)
        if shutil.which("rustup"):
            rc, out, _ = self._run(["rustup", "check"], timeout=8, token=token)
            if rc == 0:
                for entry in parse_rustup_check(out):
                    tname = entry["name"]
                    cur = entry["installed"]
                    avail = entry["available"]
                    updatable = bool(avail and (compare_versions(cur, avail) or 0) < 0)
                    results.append(
                        PackageItem(
                            key=make_package_key("rustup", tname, cur),
                            provider="rustup",
                            id=f"rustup:{tname}",
                            name=f"Rust ({tname})" if tname != "rustup" else "rustup",
                            installed=cur,
                            available=avail if updatable else "",
                            source="rustup 托管",
                            category=Category.DEV_ENV,
                            status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                            action_kind=ActionKind.OWNER_COMMAND,
                            owner="rustup",
                            upgrade_command=["rustup", "update"],
                            upgrade_hint="rustup update",
                            release_url="https://releases.rs/",
                            status_detail="rustup 检测到新版本" if updatable else "已是最新",
                        )
                    )

        return results

    def _probe_sdk_and_platform(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        results: list[PackageItem] = []

        # 1. Java / JDK (multi-version safe, same-major patch check)
        jdks = _scan_jdk_installations(self._run, token)
        for vendor, ver, path_str in jdks:
            major = extract_major(ver)
            avail = ""
            detail = "多版本 JDK 并存，仅提醒同主版本安全补丁"
            if major is not None and major >= 8:
                adopt = self._http_json(
                    f"dev:adoptium:{major}",
                    f"https://api.adoptium.net/v3/assets/feature_releases/{major}/ga?page_size=1&architecture=x64&os=windows&image_type=jdk",
                    storage,
                    ttl_seconds=LONG_TTL_SECONDS,
                )
                if isinstance(adopt, list) and adopt and isinstance(adopt[0], dict):
                    vdata = adopt[0].get("version_data")
                    if isinstance(vdata, dict):
                        candidate = str(vdata.get("semver") or "").split("+", 1)[0]
                        if candidate and (compare_versions(ver, candidate) or 0) < 0:
                            avail = candidate
                            detail = f"JDK {major} 同主版本有新安全补丁（请勿跨主版本盲目覆盖）"
            results.append(
                PackageItem(
                    key=make_package_key("java", f"jdk-{major or 'x'}", ver),
                    provider="java",
                    id=f"jdk-{major or ver}",
                    name=f"Java JDK {major or ver} ({vendor})" if vendor != "JDK" else f"Java JDK {major or ver}",
                    installed=ver,
                    available=avail,
                    source="JDK 多版本",
                    category=Category.DEV_ENV,
                    status=PackageStatus.UPDATABLE if avail else PackageStatus.UP_TO_DATE,
                    action_kind=ActionKind.READ_ONLY,
                    owner="self",
                    install_location=path_str,
                    upgrade_hint="多版本 JDK 建议按原发行商单独更新同主版本补丁",
                    release_url="https://adoptium.net/temurin/releases/",
                    status_detail=detail,
                )
            )

        # 2. .NET SDKs & Runtimes
        if shutil.which("dotnet"):
            rc_sdk, out_sdk, _ = self._run(["dotnet", "--list-sdks"], timeout=6, token=token)
            if rc_sdk == 0:
                for ver, path_str in parse_dotnet_sdks(out_sdk):
                    mm = extract_minor(ver)
                    branch = f"{mm[0]}.{mm[1]}" if mm else ver
                    results.append(
                        PackageItem(
                            key=make_package_key("dotnet", f"dotnet-sdk-{branch}", ver),
                            provider="dotnet",
                            id=f"dotnet-sdk-{branch}",
                            name=f".NET SDK {branch}",
                            installed=ver,
                            source=".NET SDK",
                            category=Category.DEV_ENV,
                            status=PackageStatus.UNTRACKED,
                            action_kind=ActionKind.READ_ONLY,
                            owner="self",
                            install_location=path_str,
                            upgrade_hint="多版本 .NET SDK 共存，请按主分支在 dotnet.microsoft.com 维护",
                            release_url="https://dotnet.microsoft.com/download",
                            status_detail="多版本 .NET SDK 并存（只读提醒）",
                        )
                    )

        # 3. Visual Studio / Build Tools (vswhere.exe with -utf8 for localized Windows)
        prog_x86 = Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        vswhere = prog_x86 / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
        if vswhere.is_file():
            rc_vs, out_vs, _ = self._run(
                [str(vswhere), "-products", "*", "-format", "json", "-utf8"],
                timeout=8,
                token=token,
            )
            if rc_vs == 0:
                results.extend(parse_vswhere_output(out_vs))

        # 4. CUDA Toolkits (driver-bound, READ_ONLY)
        for ver, path_str in _scan_cuda_installations(self._run, token):
            results.append(
                PackageItem(
                    key=make_package_key("cuda", "Nvidia.CUDA", ver),
                    provider="cuda",
                    id="Nvidia.CUDA",
                    name=f"NVIDIA CUDA Toolkit {ver}",
                    installed=ver,
                    source="CUDA 驱动绑定",
                    category=Category.DEV_ENV,
                    status=PackageStatus.UNTRACKED,
                    action_kind=ActionKind.READ_ONLY,
                    owner="self",
                    install_location=path_str,
                    upgrade_hint="CUDA 与显卡驱动版本强绑定，请确认驱动兼容性后手动安装",
                    release_url="https://developer.nvidia.com/cuda-downloads",
                    status_detail="多版本/驱动绑定，仅只读提醒",
                )
            )

        # 5. WSL distros (UTF-16LE read-only)
        if sys.platform == "win32" and shutil.which("wsl"):
            rc_wsl, out_wsl, _ = self._run(["wsl", "-l", "-q"], timeout=5, token=token)
            if rc_wsl == 0:
                for distro in parse_wsl_list(out_wsl):
                    results.append(
                        PackageItem(
                            key=make_package_key("wsl", f"wsl:{distro}", "installed"),
                            provider="wsl",
                            id=f"wsl:{distro}",
                            name=f"WSL: {distro}",
                            installed="已安装",
                            source="WSL 发行版",
                            category=Category.DEV_ENV,
                            status=PackageStatus.UNTRACKED,
                            action_kind=ActionKind.READ_ONLY,
                            owner="self",
                            upgrade_hint=f"请在 WSL ({distro}) 终端内使用发行版自带包管理器更新",
                            status_detail="WSL 子系统发行版（只读展示）",
                        )
                    )

        return results

    def _probe_pkg_managers(self, token: CancellationToken | None) -> list[PackageItem]:
        results: list[PackageItem] = []

        # Scoop (pure JSON read)
        results.extend(scan_scoop_apps(self._scoop_root))

        # Chocolatey (strictly verify real choco.exe binary exists)
        choco_bin = shutil.which("choco")
        if choco_bin and Path(choco_bin).is_file():
            rc, out, _ = self._run([choco_bin, "outdated", "-r"], timeout=10, token=token)
            if rc == 0:
                for row in parse_choco_outdated(out):
                    name = row["name"]
                    cur = row["installed"]
                    avail = row["available"]
                    pinned = bool(row["pinned"])
                    updatable = bool(avail and (compare_versions(cur, avail) or 0) < 0)
                    results.append(
                        PackageItem(
                            key=make_package_key("choco", name, cur),
                            provider="choco",
                            id=name,
                            name=name,
                            installed=cur,
                            available=avail if updatable else "",
                            source="Chocolatey",
                            category=Category.DESKTOP,
                            status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                            action_kind=ActionKind.OWNER_COMMAND,
                            owner="choco",
                            upgrade_command=["choco", "upgrade", name, "-y"],
                            upgrade_hint=f"choco upgrade {name} -y",
                            is_major_upgrade=is_major_upgrade(cur, avail) if updatable else False,
                            is_pinned=pinned,
                            status_detail="Chocolatey 检测到新版本" if updatable else "已是最新",
                        )
                    )

        return results

    def _probe_chrome(
        self, storage: AppStorage, token: CancellationToken | None
    ) -> list[PackageItem]:
        if token is not None:
            token.raise_if_cancelled()
        installed = _read_installed_chrome_version()
        if not installed or is_unknown_version(installed):
            return []

        data = self._http_json(
            "dev:chrome_stable_win64",
            "https://versionhistory.googleapis.com/v1/chrome/platforms/win64/channels/stable/versions?pageSize=1",
            storage,
            ttl_seconds=LONG_TTL_SECONDS,
        )
        latest = parse_chrome_versionhistory(data)
        updatable = bool(latest and (compare_versions(installed, latest) or 0) < 0)

        return [
            PackageItem(
                key=make_package_key("self", "Google.Chrome", installed),
                provider="self",
                id="Google.Chrome",
                name="Google Chrome",
                installed=installed,
                available=latest if updatable else "",
                source="Chrome 自更新",
                category=Category.DESKTOP,
                status=PackageStatus.UPDATABLE if updatable else PackageStatus.UP_TO_DATE,
                action_kind=ActionKind.SELF_MANAGED,
                owner="self",
                publisher="Google LLC",
                upgrade_hint="请打开 Chrome 菜单 → 帮助 → 关于 Google Chrome 完成内置自动更新",
                release_url="https://chromereleases.googleblog.com/",
                status_detail=(
                    "官方 Stable 有新版本（由浏览器内置更新器升级）"
                    if updatable
                    else ("已是最新 Stable 版本" if latest else "本地已探测，暂未联机校验")
                ),
            )
        ]
