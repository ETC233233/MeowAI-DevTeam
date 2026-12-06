[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8765,
    [ValidateSet('Antigravity', 'DeepSeek')]
    [string]$Team = 'Antigravity',
    [switch]$NoBrowser,
    [switch]$DevServer,
    [switch]$AllowMockForTest,
    [string]$Config,
    [string]$DataDir,
    [switch]$InstallDependencies
)

$ErrorActionPreference = 'Stop'
if (-not $DevServer) {
    if ($Config -or $DataDir -or $InstallDependencies -or $AllowMockForTest -or $PSBoundParameters.ContainsKey('Port')) {
        throw 'Server arguments require -DevServer. Use -Team DeepSeek to open that real queue.'
    }
    $bridgePort = if ($Team -eq 'DeepSeek') {18765} else {8766}
    $url = "http://127.0.0.1:$bridgePort/"
    try {
        $health = Invoke-RestMethod "${url}health" -TimeoutSec 3 -MaximumRedirection 0
    } catch {
        throw "The $Team real bridge is offline at $url. No simulated server was started."
    }
    if ($health.mode -ne 'bridge' -or $health.read_only -eq $true) {
        throw "The endpoint at $url is not a writable real bridge."
    }
    Write-Output "MeowAI real queue ($Team): $url"
    if (-not $NoBrowser) { Start-Process $url }
    return
}
if (-not $Config -and -not $AllowMockForTest) { throw 'Specify a bridge config with -Config, or opt in with -AllowMockForTest.' }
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
    if ($AllowMockForTest) {
        if (-not $DataDir -or (Split-Path -Leaf $DataDir) -notlike '.meowteam-test-*') { throw 'Mock testing requires a separate .meowteam-test-* directory.' }
        $settings += '--allow-mock-for-test'
    }
    & $python -B -m meowteam @settings
    if ($LASTEXITCODE -ne 0) { throw "MeowAI DevTeam stopped with exit code $LASTEXITCODE." }
}
finally {
    Pop-Location
}
