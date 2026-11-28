@echo off
setlocal
title AI File Sorter
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Could not find .venv\Scripts\python.exe
    echo Set it up once with:
    echo     py -3 -m venv .venv
    echo     .venv\Scripts\python -m pip install -e .
    echo.
    pause
    exit /b 1
)

echo Starting AI File Sorter. The dashboard address is printed below and your
echo browser opens it by itself. The port may differ from 8766 if that one is busy.
echo Keep this window open while you use it. Close it, or press Ctrl+C, to stop.
echo.

".venv\Scripts\python.exe" -m filesorter serve
set "code=%errorlevel%"

echo.
if "%code%"=="3" (
    echo Another File Sorter is already running. Use its window, or close it first.
) else if "%code%"=="4" (
    echo That port is busy. Close the other program, or run with a different --port.
) else if not "%code%"=="0" (
    echo File Sorter stopped with exit code %code%.
) else (
    echo File Sorter stopped.
)
pause
exit /b %code%
