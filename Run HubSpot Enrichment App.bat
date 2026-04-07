@echo off
setlocal EnableExtensions
title HubSpot Contact Enrichment

REM Always run from this folder (where the batch file lives), even when double-clicked from elsewhere.
cd /d "%~dp0"

REM Prefer the Windows Python launcher; fall back to "python" on PATH.
set "PYEXE="
where py >nul 2>&1 && set "PYEXE=py"
if not defined PYEXE (
    where python >nul 2>&1 && set "PYEXE=python"
)

if not defined PYEXE (
    echo.
    echo Python was not found. Ask IT to install Python 3 from https://www.python.org/downloads/
    echo During setup, enable "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

echo.
echo Installing / checking Python packages (first run may take a minute^)...
"%PYEXE%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo.
    echo pip install failed. Check your network or ask IT for help.
    pause
    exit /b 1
)

echo.
echo Starting the app — your browser should open shortly.
echo Close this window when you are finished (or press Ctrl+C in this window first^).
echo.

"%PYEXE%" -m streamlit run "%~dp0app.py"

echo.
pause
