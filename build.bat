@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

call "scripts\prepare_env.bat" build
if errorlevel 1 goto :failed

".venv\Scripts\python.exe" -m PyInstaller ^
    --onefile --windowed --noconfirm --name UpdateChecker ^
    --distpath dist --workpath "build\pyinstaller" --specpath build ^
    --add-data "%CD%\sofc\ui\web:sofc\ui\web" ^
    update_checker.py
if errorlevel 1 goto :failed

echo [SOFC] Built "%CD%\dist\UpdateChecker.exe"
popd
exit /b 0

:failed
set "RC=%errorlevel%"
echo [SOFC] Build failed. See the error above.
popd
pause
exit /b %RC%
