@echo off
title Douyin ToolBox
cd /d "%~dp0"

:: Try to find Python - prefer pythonw (no console), then python, then managed path
set PY=""
where pythonw >nul 2>&1 && set PY=pythonw
if %PY%=="" where python >nul 2>&1 && set PY=python
if %PY%=="" if exist "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" set PY="C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if %PY%=="" if exist "venv\Scripts\pythonw.exe" set PY="venv\Scripts\pythonw.exe"
if %PY%=="" if exist "venv\Scripts\python.exe" set PY="venv\Scripts\python.exe"

if %PY%=="" (
    echo Python not found. Please install Python or check PATH.
    pause
    exit /b 1
)

:: Launch GUI silently
start /b "" %PY% douyin_tool.py
exit
