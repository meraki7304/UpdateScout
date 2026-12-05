# -*- coding: utf-8 -*-
"""本机软件更新检测器 — 智能启动入口。

默认启动基于 Win11 Edge WebView2 (`pywebview`) 的现代桌面界面：
- 若当前全局 Python 未安装 `pywebview`，而项目目录下存在 `.venv\\Scripts\\python.exe`，
  则自动无缝切换至 `.venv` 解释器重新执行（透传全部命令行参数）。
- 传入 `--tk` 可强制启动经典 tkinter 备选界面；传入 `--debug` 可开启 WebView2 开发者工具。
- 若环境中既无 `.venv` 又未安装 `pywebview`，则优雅回退至经典 tkinter 界面。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from typing import Sequence

# Ensure project root is importable when executed from any working directory.
_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

APP_TITLE = "本机软件更新检测器"
_REEXEC_GUARD_ENV = "SOFC_VENV_REEXEC"


def _has_pywebview() -> bool:
    """Return True if `webview` (pywebview) is importable in the current interpreter."""
    try:
        return importlib.util.find_spec("webview") is not None
    except Exception:
        return False


def _find_local_venv_python(project_root: Path | None = None) -> Path | None:
    """Locate `.venv\\Scripts\\python.exe` (or POSIX `.venv/bin/python`) beside the launcher."""
    root = project_root if project_root is not None else _PROJECT_ROOT
    candidates = [
        root / ".venv" / "Scripts" / "python.exe",
        root / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_same_executable(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _maybe_reexec_into_venv(
    argv: Sequence[str],
    *,
    project_root: Path | None = None,
) -> int | None:
    """Re-launch under local `.venv` when pywebview is missing from the current Python.

    Returns the subprocess exit code if re-executed, or `None` if no re-exec occurred.
    """
    if os.environ.get(_REEXEC_GUARD_ENV) == "1":
        return None
    if getattr(sys, "frozen", False):
        return None
    if _has_pywebview():
        return None

    venv_py = _find_local_venv_python(project_root)
    if venv_py is None:
        return None
    if _is_same_executable(Path(sys.executable), venv_py):
        return None

    env = os.environ.copy()
    env[_REEXEC_GUARD_ENV] = "1"
    script_path = Path(__file__).resolve()
    return subprocess.call([str(venv_py), str(script_path), *argv], env=env)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="update_checker.py",
        description=f"{APP_TITLE} — WinGet / GitHub Releases / 本机开发工具链统一更新工具",
    )
    parser.add_argument(
        "--tk",
        action="store_true",
        help="强制使用经典 tkinter 界面（跳过 WebView2 现代界面）",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="开启 WebView2 开发者工具与调试日志",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def _launch_tk_ui() -> None:
    from sofc.ui.main_window import main as run_tk_main
    from sofc.ui.theme import enable_dpi_awareness

    enable_dpi_awareness()
    run_tk_main()


def main(argv: Sequence[str] | None = None) -> None:
    """Launch the WebView2 UI by default, auto-switching to `.venv` or falling back to Tk."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(raw_argv)

    if args.tk:
        _launch_tk_ui()
        return

    reexec_rc = _maybe_reexec_into_venv(raw_argv)
    if reexec_rc is not None:
        raise SystemExit(reexec_rc)

    if _has_pywebview():
        from sofc.ui.web_app import main as run_web_main

        run_web_main(debug=bool(args.debug))
        return

    print(
        "[提示] 当前 Python 环境未安装 pywebview，且未检测到本地 .venv 虚拟环境，"
        "已自动回退至经典 tkinter 界面（可运行 `pip install pywebview` 启用现代 WebView2 界面）。",
        file=sys.stderr,
    )
    _launch_tk_ui()


__all__ = ["APP_TITLE", "main"]


if __name__ == "__main__":
    main()
