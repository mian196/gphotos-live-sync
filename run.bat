@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "VENV=.venv"
set "VPY=%VENV%\Scripts\python.exe"

if not exist "%VPY%" (
    echo Creating the Python environment in this folder...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv "%VENV%"
    ) else (
        python -m venv "%VENV%"
    )
    if errorlevel 1 goto :setup_failed
)

if not exist "%VENV%\.gphotos_ready" (
    echo Installing Python packages...
    "%VPY%" -m pip install --disable-pip-version-check --requirement requirements.txt
    if errorlevel 1 goto :setup_failed
    echo Installing the backup browser ^(Chromium^)...
    "%VPY%" -m playwright install chromium
    if errorlevel 1 goto :setup_failed
    type nul > "%VENV%\.gphotos_ready"
)

"%VPY%" -m gphotos_backup %*
set "RC=%ERRORLEVEL%"
exit /b %RC%

:setup_failed
echo.
echo Setup failed. Install Python 3.11 or newer and check the internet connection, then run this file again.
exit /b 1
