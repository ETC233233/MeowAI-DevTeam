@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-MeowAI-1.0.ps1" %*
exit /b %ERRORLEVEL%
