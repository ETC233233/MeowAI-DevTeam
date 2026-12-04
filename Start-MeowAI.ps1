[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8765,
    [string]$Config,
    [string]$DataDir,
    [switch]$InstallDependencies
)

$ErrorActionPreference = 'Stop'
if ($Config) { $Config = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Config) }
if ($DataDir) { $DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir) }
Push-Location -LiteralPath $PSScriptRoot
try {
    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if ($InstallDependencies) {
        if (-not (Test-Path -LiteralPath $venvPython)) {
            & python -m venv .venv
            if ($LASTEXITCODE -ne 0) { throw 'Could not create the local Python environment.' }
        }
        & $venvPython -m pip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) { throw 'Could not install the Python dependencies.' }
    }
    $python = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { 'python' }
    & $python -c 'import sys; assert sys.version_info >= (3, 11); import starlette, pydantic, uvicorn'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ and project dependencies are required. See README.md.' }
    $settings = @('--port', $Port)
    if ($Config) { $settings += @('--config', $Config) }
    if ($DataDir) { $settings += @('--data-dir', $DataDir) }
    & $python -B -m meowteam @settings
    if ($LASTEXITCODE -ne 0) { throw "MeowAI DevTeam stopped with exit code $LASTEXITCODE." }
}
finally {
    Pop-Location
}
