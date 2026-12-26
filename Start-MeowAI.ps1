[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)][int]$Port = 8770,
    [string]$StateDir = (Join-Path $env:LOCALAPPDATA 'MeowAI\live-1.0'),
    [ValidateSet('auto', 'local', 'connected')][string]$Mode = 'auto',
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { $Python = 'python' }
$LaunchArgs = @('-B', '-m', 'meowteam.launcher', '--state-dir', $StateDir, '--port', $Port, '--mode', $Mode.ToLowerInvariant())
if ($NoBrowser) { $LaunchArgs += '--no-browser' }

Push-Location -LiteralPath $PSScriptRoot
try {
    & $Python @LaunchArgs
    $Result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $Result
