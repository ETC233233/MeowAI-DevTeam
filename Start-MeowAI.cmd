@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "MEOWTEAM_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "MEOWTEAM_PYTHON=%CD%\.venv\Scripts\python.exe"
"%MEOWTEAM_PYTHON%" -B -m meowteam %*
set "MEOWTEAM_EXIT=%ERRORLEVEL%"
popd
exit /b %MEOWTEAM_EXIT%
