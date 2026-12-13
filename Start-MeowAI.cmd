@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-MeowAI.ps1" %*
exit /b %ERRORLEVEL%
