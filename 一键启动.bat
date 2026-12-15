@echo off
rem ---------------------------------------------------------------
rem  QuantCrypto launcher
rem
rem  This file is intentionally ASCII-only and uses CRLF line endings.
rem  Chinese text lives in tools\launch.py instead, because a .bat with
rem  UTF-8 Chinese breaks on a GBK console (and LF endings break goto).
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"

set "PY="
where python >nul 2>nul
if not errorlevel 1 set "PY=python"

if not defined PY (
    where py >nul 2>nul
    if not errorlevel 1 set "PY=py"
)

if not defined PY (
    echo.
    echo   Python not found.
    echo.
    echo   Please install Python 3.9 or newer:
    echo     https://www.python.org/downloads/
    echo   During setup, tick "Add Python to PATH", then run this file again.
    echo.
    pause
    exit /b 1
)

"%PY%" "%~dp0tools\launch.py"
if errorlevel 1 pause
