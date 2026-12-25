@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0AIContinuityBridge.exe" (
  start "" "%~dp0AIContinuityBridge.exe"
) else (
  python app.py
)
