@echo off
chcp 65001 >nul
taskkill /f /im AIContinuityBridge.exe >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'daemon\.server' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo [AI Continuity Bridge] Stopped.
pause
