@echo off
chcp 65001 >nul
set "STARTUP_CMD=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI-Continuity-Bridge.cmd"
if exist "%STARTUP_CMD%" (
  del "%STARTUP_CMD%"
  echo [완료] Windows 자동 시작 등록이 해제되었습니다.
) else (
  echo 등록된 자동 시작 항목이 없습니다.
)
pause
