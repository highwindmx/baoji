@echo off
REM Baoji launcher (Windows). ASCII only to avoid GBK/UTF-8 pitfalls.
REM Usage:
REM   start.bat                  default [::]:8000 (dual-stack IPv4+IPv6)
REM   start.bat --no-auth        disable password (trusted LAN only)
REM   start.bat --port 0          let OS pick a free port (printed on start)
REM   start.bat --host 127.0.0.1  localhost only
REM   start.bat --repair          delete .venv; uv rebuilds it from uv.lock
REM
REM Python AND dependencies are managed by uv (pyproject.toml + uv.lock).
REM uv auto-installs the managed CPython pinned in .python-version (3.13),
REM so no system Python is required on this machine.

cd /d "%~dp0"

where uv >nul 2>&1
if errorlevel 1 (
  echo [Baoji] ERROR: uv not found in PATH. Install it first: https://docs.astral.sh/uv/
  pause
  exit /b 1
)

REM Parse args: eat --repair, pass the rest through to main.py
set "ARGS="
:parse
if "%~1"=="" goto run
if /i "%~1"=="--repair" (
  echo [Baoji] --repair: removing .venv for a clean rebuild from uv.lock...
  rmdir /s /q .venv
) else (
  set "ARGS=%ARGS% %~1"
)
shift
goto parse

:run
echo [Baoji] syncing environment with uv ...
uv sync
if errorlevel 1 (
  echo [Baoji] ERROR: uv sync failed. Check network / proxy settings.
  pause
  exit /b 1
)

echo.
uv run --no-sync python main.py %ARGS%
echo.
pause
