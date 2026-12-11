# Only the native language-server quota RPC. Never return hub metadata or credentials.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Assert-LocalPath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    while ($null -ne $item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'unsafe_path' }
        $item = if ($item -is [IO.DirectoryInfo]) { $item.Parent } else { $item.Directory }
    }
}

function Assert-GoogleBinary([string]$Path) {
    Assert-LocalPath $Path
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '(^|,\s*)CN=Google LLC(,|$)') {
        throw 'untrusted_binary'
    }
}

function Assert-HubAccess([string]$Path, [string]$UserSid) {
    Assert-LocalPath $Path
    $trusted = @($UserSid, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4')
    $item = Get-Item -LiteralPath $Path -Force
    if ($item -isnot [IO.FileInfo] -or $item.Length -gt 4096) { throw 'unsafe_hub' }
    $file = $true
    while ($null -ne $item) {
        $acl = $item.GetAccessControl()
        if ($trusted -notcontains $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value) { throw 'untrusted_hub_owner' }
        $mask = if ($file) { 0x1F01FF } else { 0xD0150 }
        foreach ($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
            if ($rule.AccessControlType -eq 'Allow' -and
                !($rule.PropagationFlags -band 'InheritOnly') -and
                $trusted -notcontains $rule.IdentityReference.Value -and
                ([int]$rule.FileSystemRights -band $mask)) { throw 'untrusted_hub_access' }
        }
        $item = if ($file) { $item.Directory } else { $item.Parent }
        $file = $false
    }
}

function Assert-LoopbackListener([int]$Port, [int]$OwnerId) {
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or
        $listeners[0].OwningProcess -ne $OwnerId) { throw 'untrusted_listener' }
}

try {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $desktop = @(Get-CimInstance Win32_Process -Filter "Name='Antigravity.exe' AND SessionId=$session" |
        Where-Object ExecutablePath |
        Where-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $sid })
    $paths = @($desktop | Select-Object -ExpandProperty ExecutablePath -Unique)
    if ($paths.Count -ne 1) { throw 'desktop_missing_or_ambiguous' }
    Assert-GoogleBinary $paths[0]
    $binary = Join-Path (Split-Path $paths[0]) 'resources/bin/language_server.exe'
    $servers = @(Get-CimInstance Win32_Process -Filter "Name='language_server.exe' AND SessionId=$session" |
        Where-Object { $_.ExecutablePath -eq $binary -and $_.ParentProcessId -in $desktop.ProcessId } |
        Where-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $sid })
    if ($servers.Count -ne 1) { throw 'server_missing_or_ambiguous' }
    Assert-GoogleBinary $binary
    $serverId = $servers[0].ProcessId
    $started = (Get-Process -Id $serverId).StartTime.ToUniversalTime()
    $dir = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.gemini/antigravity/daemon'
    Assert-LocalPath $dir
    $hubs = @()
    foreach ($f in Get-ChildItem -LiteralPath $dir -Filter 'hub_*.json' -File |
        Where-Object { $_.LastWriteTimeUtc -ge $started.AddSeconds(-2) }) {
        Assert-HubAccess $f.FullName $sid
        $hub = [IO.File]::ReadAllText($f.FullName) | ConvertFrom-Json
        if ($hub.pid -eq $serverId) { $hubs += $hub }
    }
    if ($hubs.Count -ne 1) { throw 'hub_missing_or_ambiguous' }
    $hub = $hubs[0]
    $port = 0
    if (![int]::TryParse([string]$hub.httpPort, [ref]$port) -or ($port -lt 1 -or $port -gt 65535) -or
        $hub.csrfToken -isnot [string] -or !$hub.csrfToken -or $hub.csrfToken.Length -gt 512) { throw 'invalid_hub' }
    Assert-LoopbackListener $port $serverId
    if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }

    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.MaxResponseContentBufferSize = 65536
    $client.Timeout = [TimeSpan]::FromSeconds(5)
    $body = [Net.Http.StringContent]::new('{}', [Text.Encoding]::UTF8, 'application/json')
    try {
        $client.DefaultRequestHeaders.Add('X-Codeium-Csrf-Token', $hub.csrfToken)
        $client.DefaultRequestHeaders.Add('Connect-Protocol-Version', '1')
        $uri = "http://127.0.0.1:$port/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
        $result = $client.PostAsync($uri, $body).GetAwaiter().GetResult()
        if ($result.StatusCode -ne [Net.HttpStatusCode]::OK) { throw 'quota_request_failed' }
        Assert-LoopbackListener $port $serverId
        if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }
        $quota = ($result.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json).response
        # Project only quota and a candidate provider account identifier, never raw RPC output.
        $groups = @($quota.groups | ForEach-Object {
            $g = $_
            [pscustomobject]@{
                id = $g.id
                buckets = @($g.buckets | ForEach-Object {
                    [pscustomobject]@{ window = $_.window; remainingFraction = $_.remainingFraction
                        resetTime = $_.resetTime; applicable = $_.applicable }
                })
            }
        })
        @{accountId = $quota.accountId; groups = $groups} | ConvertTo-Json -Depth 6 -Compress
    } finally {
        if ($result) { $result.Dispose() }
        $body.Dispose()
        $client.Dispose()
    }
} catch {
    # Do not print error traces: some APIs embed request details in exceptions.
    $reason = [string]$_.Exception.Message
    if ($_.Exception -is [Microsoft.Management.Infrastructure.CimException]) { $reason = 'process_identity_unavailable' }
    if ($reason -notmatch '^(desktop_missing_or_ambiguous|server_missing_or_ambiguous|hub_missing_or_ambiguous|invalid_hub|unsafe_path|unsafe_hub|untrusted_hub_owner|untrusted_hub_access|untrusted_binary|untrusted_listener|server_replaced|quota_request_failed|process_identity_unavailable)$') {
        $reason = 'local_quota_unavailable'
    }
    @{error=$reason} | ConvertTo-Json -Compress
    exit 1
}
