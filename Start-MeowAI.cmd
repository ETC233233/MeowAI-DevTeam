@echo off
setlocal
set "MEOW_HUB_NEON_DATA_DIR=%LOCALAPPDATA%\MeowAI-Workbench-Bridge\neon"
set "MEOW_HUB_DEEPSEEK_DATA_DIR=%LOCALAPPDATA%\MeowAI-Workbench-Bridge\deepseek"
pushd "%~dp0" || exit /b 1
set "MEOWTEAM_PYTHON=python"
if exist "C:\Python315\python.exe" set "MEOWTEAM_PYTHON=C:\Python315\python.exe"
if exist ".venv\Scripts\python.exe" set "MEOWTEAM_PYTHON=%CD%\.venv\Scripts\python.exe"
"%MEOWTEAM_PYTHON%" -B -m meowteam.open_console %*
set "MEOWTEAM_EXIT=%ERRORLEVEL%"
popd
exit /b %MEOWTEAM_EXIT%

