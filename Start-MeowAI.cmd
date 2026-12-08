@echo off
setlocal
if not defined MEOW_HUB_NEON_DATA_DIR set "MEOW_HUB_NEON_DATA_DIR=%LOCALAPPDATA%\MeowAI-Workbench-Bridge\neon"
if not defined MEOW_HUB_DEEPSEEK_DATA_DIR set "MEOW_HUB_DEEPSEEK_DATA_DIR=%LOCALAPPDATA%\MeowAI-Workbench-Bridge\deepseek"
pushd "%~dp0" || exit /b 1
set "MEOWTEAM_PYTHON="
set "MEOWTEAM_PY_ARGS="
if exist "%~dp0.venv\Scripts\python.exe" (
    call :probe_python "%~dp0.venv\Scripts\python.exe" ""
)
if not defined MEOWTEAM_PYTHON (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined MEOWTEAM_PYTHON call :probe_python "%%~I" ""
    )
)
if not defined MEOWTEAM_PYTHON (
    for /f "delims=" %%I in ('where py 2^>nul') do (
        if not defined MEOWTEAM_PYTHON call :probe_python "%%~I" "-3"
    )
)
if not defined MEOWTEAM_PYTHON (
    echo [MeowAI] Error: No working Python 3.11+ found in .venv, PATH ^(python^), or py launcher. >&2
    popd
    exit /b 1
)
call "%MEOWTEAM_PYTHON%" %MEOWTEAM_PY_ARGS% -B -m meowteam.open_console %*
set "MEOWTEAM_EXIT=%ERRORLEVEL%"
if not "%MEOWTEAM_EXIT%"=="0" (
    echo [MeowAI] Startup failed ^(exit %MEOWTEAM_EXIT%^). Check startup logs in "%LOCALAPPDATA%\MeowAI-Workbench-Bridge\logs\". >&2
)
popd
exit /b %MEOWTEAM_EXIT%

:probe_python
if defined MEOWTEAM_PYTHON goto :eof
if not exist "%~1" goto :eof
ver >nul
call "%~1" %~2 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if "%ERRORLEVEL%"=="0" (
    set "MEOWTEAM_PYTHON=%~1"
    set "MEOWTEAM_PY_ARGS=%~2"
)
goto :eof

