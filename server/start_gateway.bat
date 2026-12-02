@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 Antigravity Gemini MCP 网关 v2.0.0 (默认监听 127.0.0.1:18900)...
if exist "..\.venv\Scripts\python.exe" (
    "..\.venv\Scripts\python.exe" gateway.py
) else (
    python gateway.py
)
pause
