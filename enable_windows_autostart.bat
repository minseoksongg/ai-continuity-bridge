@echo off
chcp 65001 >nul
set "STARTUP_CMD=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI-Continuity-Bridge.cmd"
(
  echo @echo off
  echo cd /d "%~dp0"
  echo start "" "%~dp0AIContinuityBridge.exe" --daemon
) > "%STARTUP_CMD%"
echo [OK] Registered Windows Autostart: %STARTUP_CMD%
pause
