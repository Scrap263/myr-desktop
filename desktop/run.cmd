@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\tyr-desktop.exe" goto run

where uv >nul 2>nul
if not errorlevel 1 (
    uv sync --frozen
    if not errorlevel 1 goto run
)

if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>nul
if errorlevel 1 goto python
py -3 -c "import sys; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if not errorlevel 1 (
    py -3 -m venv .venv
    if not errorlevel 1 goto install
)
py -3.12 -m venv .venv
if not errorlevel 1 goto install

:python
python -c "import sys; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if errorlevel 1 goto missing
python -m venv .venv
if errorlevel 1 goto failed

:install
".venv\Scripts\python.exe" -m pip install -e .
if errorlevel 1 goto failed

:run
popd
"%~dp0.venv\Scripts\tyr-desktop.exe" %*
if errorlevel 1 goto launch_failed
exit /b 0

:missing
echo Install 64-bit Python 3.12+ (or uv) with the Python launcher or add Python to PATH.
:failed
popd
:launch_failed
pause
exit /b 1
