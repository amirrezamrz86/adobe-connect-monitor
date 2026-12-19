@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\python.exe" (
    echo [AC-Monitor] Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Python is not installed or not in PATH.
        pause
        exit /b 1
    )
    echo [AC-Monitor] Installing dependencies from requirements.txt ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [WARN] Direct pip install failed. Retrying via local SOCKS5 proxy 127.0.0.1:10808 ...
        ".venv\Scripts\python.exe" -m pip install --proxy socks5://127.0.0.1:10808 -r requirements.txt
    )
)

echo [AC-Monitor] Launching Control Panel at http://127.0.0.1:8766 ...
".venv\Scripts\python.exe" -m src.control_panel --open-browser

if errorlevel 1 (
    echo.
    echo [AC-Monitor] Panel exited with an error. Press any key to close.
    pause
)
endlocal
