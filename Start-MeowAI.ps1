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
        $code = python -B -c "import hashlib,json,os,secrets,sys,time; from pathlib import Path; d=Path(sys.argv[1]); d.mkdir(parents=True,exist_ok=True); c=secrets.token_urlsafe(32); h=hashlib.sha256(c.encode()).hexdigest(); (d/f'{h}.json').write_text(json.dumps({'expires_at':time.time()+60,'role':'leader'}),encoding='utf-8'); print(c)" $BootDir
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
$health = $null
try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -ErrorAction Stop
} catch {
}
if ($health.ok -eq $true) {
    Write-Host "[MeowAI 1.0] Hub is already running on port $Port."
    Open-UnlockedWorkbench -TargetPort $Port -BootDir $BootstrapDir -Repo $RepoRoot
    exit 0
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
