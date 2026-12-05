@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem The caller sets the working directory to the project root.
set "VENV_PY=.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
    echo [SOFC] Creating .venv...
    where /q py.exe
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 (
        echo [SOFC] Install Python 3.10 or newer and make it available as py or python.
        exit /b 1
    )
)

"%VENV_PY%" -c "import sys; sys.exit(sys.version_info < (3, 10))"
if errorlevel 1 (
    echo [SOFC] A working Python 3.10 or newer is required in .venv.
    exit /b 1
)

set "DEPS=."
set "IMPORTS=import webview"
if /i "%~1"=="build" (
    set "DEPS=.[build]"
    set "IMPORTS=import webview, PyInstaller"
)
"%VENV_PY%" -c "%IMPORTS%" >nul 2>&1
if not errorlevel 1 exit /b 0

echo [SOFC] Installing dependencies in .venv...
"%VENV_PY%" -m pip --version >nul 2>&1
if errorlevel 1 (
    "%VENV_PY%" -m ensurepip
    if errorlevel 1 exit /b 1
)
"%VENV_PY%" -m pip install "%DEPS%"
exit /b %errorlevel%
