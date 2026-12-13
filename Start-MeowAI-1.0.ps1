<#
.SYNOPSIS
One-click launcher for MeowAI 1.0 Unified Workbench (8770) on live-1.0 state directory.
#>
[CmdletBinding()]
param(
    [int]$Port = 8770,
    [string]$StateDir = (Join-Path $env:LOCALAPPDATA 'MeowAI\live-1.0'),
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$RepoRoot = $PSScriptRoot
$BootstrapDir = Join-Path $StateDir 'bootstrap'

function Open-UnlockedWorkbench {
    param([int]$TargetPort, [string]$BootDir, [string]$Repo)
    $baseUrl = "http://127.0.0.1:$TargetPort/"
    Write-Host "[MeowAI 1.0] 常驻访问地址: $baseUrl"
    if ($NoBrowser) { return }
    Push-Location -LiteralPath $Repo
    try {
        $code = python -B -c "from pathlib import Path; import sys; from meowteam.open_console import issue_bootstrap; print(issue_bootstrap(Path(sys.argv[1])))" $BootDir
        if ($LASTEXITCODE -eq 0 -and $code) {
            Start-Process "${baseUrl}#bootstrap=$($code.Trim())"
            return
        }
    } finally {
        Pop-Location
    }
    Start-Process $baseUrl
}

# 1. If 8770 is already healthy, open unlocked workbench directly without duplicate launch
try {
    $null = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
    Write-Host "[MeowAI 1.0] 8770 hub 已在运行中。"
    Open-UnlockedWorkbench -TargetPort $Port -BootDir $BootstrapDir -Repo $RepoRoot
    exit 0
} catch {
}

# 2. Prepare state directory and ACL-protected owner token if absent
$NeonBridgeDir = Join-Path $StateDir 'bridge-neon'
$DshBridgeDir = Join-Path $StateDir 'bridge-deepseek'
New-Item -ItemType Directory -Force -Path $StateDir, $NeonBridgeDir, $DshBridgeDir | Out-Null

$OwnerTokenFile = Join-Path $StateDir 'owner_token.local.txt'
if (-not (Test-Path -LiteralPath $OwnerTokenFile)) {
    python -c "import secrets, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(secrets.token_urlsafe(36) + '\n', encoding='utf-8')" $OwnerTokenFile
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    icacls $StateDir /inheritance:r /grant:r "${me}:(OI)(CI)F" | Out-Null
    icacls $OwnerTokenFile /inheritance:r /grant:r "${me}:F" | Out-Null
    Write-Host "[MeowAI 1.0] Generated new ACL-protected owner_token.local.txt"
}

$RolesFile = Join-Path $NeonBridgeDir 'roles.local.json'
if (-not (Test-Path -LiteralPath $RolesFile)) {
    Push-Location -LiteralPath $RepoRoot
    python -B -c "from pathlib import Path; import sys; from starlette.testclient import TestClient; from meowteam.protocol import Config; from meowteam.server import build_app; app = build_app(Path(sys.argv[1]), Config(mode='bridge'), port=8766); c = TestClient(app); c.__enter__(); c.__exit__(None, None, None)" $NeonBridgeDir
    Pop-Location
}

# 3. Load optional non-secret launcher.env.json from live-1.0
$EnvJson = Join-Path $StateDir 'launcher.env.json'
if (Test-Path -LiteralPath $EnvJson) {
    $cfg = Get-Content -LiteralPath $EnvJson -Raw | ConvertFrom-Json
    foreach ($prop in $cfg.PSObject.Properties) {
        Set-Item -Path "Env:$($prop.Name)" -Value ([string]$prop.Value)
    }
}

$env:MEOW_HUB_NEON_DATA_DIR = $NeonBridgeDir
$env:MEOW_HUB_DEEPSEEK_DATA_DIR = $DshBridgeDir

Write-Host "[MeowAI 1.0] Starting 8770 hub (StateDir: $StateDir)..."
Push-Location -LiteralPath $RepoRoot
try {
    python -B -m meowteam.unified --state-dir $StateDir --bootstrap-dir (Join-Path $StateDir 'bootstrap') --owner-token-file $OwnerTokenFile --port $Port
} finally {
    Pop-Location
}
