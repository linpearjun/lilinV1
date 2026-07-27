@echo off
title Douyin ToolBox
cd /d "%~dp0"

:: Kill python processes running douyin_tool or uvicorn on port 8765
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8765" ^| findstr "LISTENING" 2^>nul') do (
    echo Stopping server on port 8765 (PID %%a) ...
    taskkill /F /PID %%a >nul 2>&1
)
echo Done.
timeout /t 2 >nul
exit
