@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PYW="
for /f "delims=" %%i in ('pyenv which pythonw 2^>nul') do set "PYW=%%i"
if not defined PYW set "PYW=pythonw"

if not exist "%~dp0trans传送工具.py" (
    echo 未找到 trans传送工具.py
    pause
    exit /b 1
)

start "" "%PYW%" "%~dp0trans传送工具.py"
