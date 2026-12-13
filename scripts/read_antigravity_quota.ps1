# Project only quota data or an allowlisted subscription label.
param([switch]$SchemaOnly, [switch]$DisplayOnly)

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

function Assert-HubAcl([Security.AccessControl.FileSystemSecurity]$Acl, [string]$UserSid, [switch]$SystemRootDirectory) {
    $trusted = @($UserSid, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4')
    $owner = $Acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    $windowsRoot = $SystemRootDirectory -and $Acl -is [Security.AccessControl.DirectorySecurity] -and
        $owner -eq 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
    if (!$windowsRoot -and $trusted -notcontains $owner) { throw 'untrusted_hub_owner' }
    $descriptor = [Security.AccessControl.RawSecurityDescriptor]::new($Acl.GetSecurityDescriptorBinaryForm(), 0)
    if ($null -eq $descriptor.DiscretionaryAcl) { throw 'untrusted_hub_access' }

    # CreateFiles/CreateDirectories are also WriteData/AppendData on a file.
    $mutating = [Security.AccessControl.FileSystemRights]::CreateFiles -bor
        [Security.AccessControl.FileSystemRights]::CreateDirectories -bor
        [Security.AccessControl.FileSystemRights]::WriteExtendedAttributes -bor
        [Security.AccessControl.FileSystemRights]::WriteAttributes -bor
        [Security.AccessControl.FileSystemRights]::Delete -bor
        [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
        [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
        [Security.AccessControl.FileSystemRights]::TakeOwnership
    # An ACE can carry unmapped Win32 generic bits, which FileSystemRights does not name.
    $genericWrite = 0x40000000
    $genericAll = 0x10000000
    $blocked = [int]$mutating -bor $genericWrite -bor $genericAll
    if ($Acl -is [Security.AccessControl.FileSecurity]) {
        # ReadData on a Hub file discloses its contents. On a directory the same bit is ListDirectory.
        $genericRead = [int]::MinValue # Win32 GENERIC_READ, 0x80000000
        $blocked = $blocked -bor [Security.AccessControl.FileSystemRights]::ReadData -bor $genericRead
    }
    foreach ($rule in $Acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -eq 'Allow' -and
            !($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -and
            $trusted -notcontains $rule.IdentityReference.Value -and
            ([int]$rule.FileSystemRights -band $blocked)) {
            # Windows permits authenticated users to create sibling directories at the
            # volume root. This grants no rights over the existing, checked Users tree.
            if ($windowsRoot -and $rule.IdentityReference.Value -eq 'S-1-5-11' -and
                $rule.FileSystemRights -eq [Security.AccessControl.FileSystemRights]::CreateDirectories) { continue }
            throw 'untrusted_hub_access'
        }
    }
}

function Assert-HubAccess([string]$Path, [string]$UserSid) {
    Assert-LocalPath $Path
    $item = Get-Item -LiteralPath $Path -Force
    if ($item -isnot [IO.FileInfo] -or $item.Length -gt 4096) { throw 'unsafe_hub' }
    Assert-HubAcl (Get-Acl -LiteralPath $item.FullName) $UserSid
    for ($dir = $item.Directory; $null -ne $dir; $dir = $dir.Parent) {
        $systemRootDirectory = $DisplayOnly -and !$dir.Parent -and $dir.FullName -eq "$env:SystemDrive\"
        Assert-HubAcl (Get-Acl -LiteralPath $dir.FullName) $UserSid -SystemRootDirectory:$systemRootDirectory
    }
}

function Assert-LoopbackListener([int]$Port, [int]$OwnerId) {
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or
        $listeners[0].OwningProcess -ne $OwnerId) { throw 'untrusted_listener' }
}

function Get-QuotaFieldTypes($Object, [string[]]$Fields) {
    $shape = [ordered]@{}
    foreach ($field in $Fields) {
        $property = if ($null -ne $Object) { $Object.PSObject.Properties[$field] }
        $shape[$field] = if ($null -eq $property) { 'absent' }
            elseif ($null -eq $property.Value) { 'null' }
            else { $property.Value.GetType().Name }
    }
    return $shape
}

# Dot-sourcing exposes the validation functions to the offline Windows tests.
if ($MyInvocation.InvocationName -eq '.') { return }

$stage = 'desktop_identity'
try {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $desktop = @(Get-CimInstance Win32_Process -Filter "Name='Antigravity.exe' AND SessionId=$session" |
        Where-Object ExecutablePath |
        Where-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $sid })
    $paths = @($desktop | Select-Object -ExpandProperty ExecutablePath -Unique)
    if ($paths.Count -ne 1) { throw 'desktop_missing_or_ambiguous' }
    Assert-GoogleBinary $paths[0]
    $stage = 'server_identity'
    $binary = Join-Path (Split-Path $paths[0]) 'resources/bin/language_server.exe'
    $servers = @(Get-CimInstance Win32_Process -Filter "Name='language_server.exe' AND SessionId=$session" |
        Where-Object { $_.ExecutablePath -eq $binary -and $_.ParentProcessId -in $desktop.ProcessId } |
        Where-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $sid })
    if ($servers.Count -ne 1) { throw 'server_missing_or_ambiguous' }
    Assert-GoogleBinary $binary
    $serverId = $servers[0].ProcessId
    $started = (Get-Process -Id $serverId).StartTime.ToUniversalTime()
    $stage = 'hub_validation'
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
    $stage = 'listener_validation'
    Assert-LoopbackListener $port $serverId
    if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }

    $stage = 'quota_request'
    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.MaxResponseContentBufferSize = if ($DisplayOnly) { 1048576 } else { 65536 }
    $client.Timeout = [TimeSpan]::FromSeconds(5)
    $body = [Net.Http.StringContent]::new('{}', [Text.Encoding]::UTF8, 'application/json')
    try {
        $client.DefaultRequestHeaders.Add('X-Codeium-Csrf-Token', $hub.csrfToken)
        $client.DefaultRequestHeaders.Add('Connect-Protocol-Version', '1')
        $method = 'RetrieveUserQuotaSummary'
        $uri = "http://127.0.0.1:$port/exa.language_server_pb.LanguageServerService/$method"
        if ($DisplayOnly) {
            $before = $client.PostAsync($uri.Replace($method, 'GetUserStatus'), $body).GetAwaiter().GetResult()
            try {
                if (!$before.IsSuccessStatusCode) { throw 'quota_request_failed' }
                $first = ($before.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json).userStatus
            } finally { $before.Dispose() }
            Assert-LoopbackListener $port $serverId
            if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }
        }
        $result = $client.PostAsync($uri, $body).GetAwaiter().GetResult()
        if ($result.StatusCode -ne [Net.HttpStatusCode]::OK) { throw 'quota_request_failed' }
        Assert-LoopbackListener $port $serverId
        if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }
        $stage = 'response_projection'
        $document = $result.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        if ($DisplayOnly) {
            $tier = $null
            try {
                $status = $client.PostAsync($uri.Replace($method, 'GetUserStatus'), $body).GetAwaiter().GetResult()
                if ($status.IsSuccessStatusCode) {
                    $info = $status.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
                    $name = $info.userStatus.userTier.name
                    if ($name -is [string] -and $name -in @('Google AI Plus','Google AI Pro','Google AI Ultra','Free')) {
                        $tier = $name
                    }
                }
            } catch { $tier = $null } finally { if ($status) { $status.Dispose() } }
            Assert-LoopbackListener $port $serverId
            if ((Get-Process -Id $serverId).StartTime.ToUniversalTime() -ne $started) { throw 'server_replaced' }
            if ($SchemaOnly) {
                @{statusFields=@($info.userStatus.PSObject.Properties.Name)
                  quotaFields=@($document.response.PSObject.Properties.Name)
                  groupFields=@($document.response.groups | ForEach-Object { $_.PSObject.Properties.Name })
                } | ConvertTo-Json -Compress
                return
            }
            $identity = $null
            if ($first.email -is [string] -and $first.email.Trim() -and
                $info.userStatus.email -is [string] -and $first.email -ceq $info.userStatus.email -and
                $first.userTier.name -ceq $tier) {
                $sha = [Security.Cryptography.SHA256]::Create()
                try {
                    $identity = [Convert]::ToBase64String($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($first.email.Trim().ToLowerInvariant())))
                } finally { $sha.Dispose() }
            }
            $seen = @{}
            $windows = @(foreach ($group in $document.response.groups) {
                $pool = switch ($group.displayName) {
                    'Gemini Models' { 'gemini' }
                    'Claude and GPT Models' { 'antigravity_claude_gpt' }
                }
                if (!$pool) { continue }
                if ($pool -isnot [string] -or $seen.ContainsKey($pool)) { throw 'quota_request_failed' }
                $seen[$pool] = $true
                foreach ($bucket in $group.buckets) {
                    if ($null -eq $bucket.remainingFraction -or $bucket.applicable -eq $false) { continue }
                    @{pool=$pool; window=$bucket.window; fraction=$bucket.remainingFraction; reset=$bucket.resetTime}
                }
            }
            )
            $details = @(foreach ($statusView in @($first, $info.userStatus)) {
                $models = @(foreach ($model in $statusView.cascadeModelConfigData.clientModelConfigs) {
                    if ($model.label -match '^(Claude|GPT)') {
                        @{label=$model.label; fraction=$model.quotaInfo.remainingFraction; reset=$model.quotaInfo.resetTime}
                    }
                })
                @{models=$models}
            })
            @{plan=$tier; windows=$windows; identity=$identity; details=$details} | ConvertTo-Json -Depth 6 -Compress
            return
        }
        $quota = $document.response
        if ($SchemaOnly) {
            [ordered]@{
                envelope = Get-QuotaFieldTypes $document @('response')
                response = Get-QuotaFieldTypes $quota @('accountId', 'groups')
                groups = @($quota.groups | Where-Object { $null -ne $_ } | ForEach-Object {
                    [ordered]@{
                        fields = Get-QuotaFieldTypes $_ @('id', 'displayName', 'buckets')
                        buckets = @($_.buckets | Where-Object { $null -ne $_ } | ForEach-Object {
                            Get-QuotaFieldTypes $_ @('window', 'remainingFraction', 'resetTime', 'applicable')
                        })
                    }
                })
            } | ConvertTo-Json -Depth 8 -Compress
            return
        }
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
    $diagnostic = @{ error = $reason }
    if ($SchemaOnly) { $diagnostic.stage = $stage }
    $diagnostic | ConvertTo-Json -Compress
    exit 1
}
