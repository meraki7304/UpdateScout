@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

call "scripts\prepare_env.bat" && ".venv\Scripts\python.exe" update_checker.py %*
set "RC=%errorlevel%"
popd
if not "%RC%"=="0" (
    echo [SOFC] Startup failed. See the error above.
    pause
)
exit /b %RC%
