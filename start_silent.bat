@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0AIContinuityBridge.exe" (
  start "" "%~dp0AIContinuityBridge.exe" --daemon
) else (
  start "" pythonw -m daemon.server --host ::1 --port 8765 --log-file "%~dp0data\daemon.log"
)
echo [AI Continuity Bridge] Background daemon started on http://[::1]:8765
