$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../scripts/read_antigravity_quota.ps1')

$owner = 'S-1-5-21-1-2-3-1001'
$other = 'S-1-5-21-1-2-3-1002'
$cases = 0

function Test-HubAcl([string]$Name, [string]$Ace, [string]$Expected, [string]$AclOwner = $owner) {
    foreach ($security in @([Security.AccessControl.DirectorySecurity]::new(), [Security.AccessControl.FileSecurity]::new())) {
        $security.SetSecurityDescriptorSddlForm("O:${AclOwner}D:$Ace")
        $actual = 'allowed'
        try { Assert-HubAcl $security $owner } catch { $actual = $_.Exception.Message }
        if ($actual -ne $Expected) { throw "$Name ($($security.GetType().Name)): expected $Expected, got $actual" }
        Write-Output "PASS $Name ($($security.GetType().Name))"
        $script:cases++
    }
}

$rejected = 'untrusted_hub_access'
$rights = [ordered]@{
    CreateFiles = [Security.AccessControl.FileSystemRights]::CreateFiles
    CreateDirectories = [Security.AccessControl.FileSystemRights]::CreateDirectories
    GenericWrite = 'GW'
    GenericAll = 'GA'
    Modify = [Security.AccessControl.FileSystemRights]::Modify
    FullControl = [Security.AccessControl.FileSystemRights]::FullControl
    ChangePermissions = [Security.AccessControl.FileSystemRights]::ChangePermissions
    TakeOwnership = [Security.AccessControl.FileSystemRights]::TakeOwnership
}
foreach ($entry in $rights.GetEnumerator()) {
    $mask = if ($entry.Value -is [string]) { $entry.Value } else { '0x{0:X}' -f [int]$entry.Value }
    Test-HubAcl "$($entry.Key) explicit" "(A;;$mask;;;$other)" $rejected
    Test-HubAcl "$($entry.Key) inherited" "(A;ID;$mask;;;$other)" $rejected
}
Test-HubAcl 'read only' "(A;;FR;;;$other)" 'allowed'
Test-HubAcl 'inherit-only ACE on current object' "(A;OICIIO;FA;;;$other)" 'allowed'
Test-HubAcl 'effective inherited descendant ACE' "(A;OICIID;FA;;;$other)" $rejected
Test-HubAcl 'deny ACE' "(D;;FA;;;$other)" 'allowed'
Test-HubAcl 'trusted owner' "(A;;FA;;;$owner)" 'allowed'
Test-HubAcl 'trusted Owner Rights' '(A;;FA;;;OW)' 'allowed'
Test-HubAcl 'trusted SYSTEM and Administrators' '(A;;FA;;;SY)(A;ID;FA;;;BA)' 'allowed'
Test-HubAcl 'untrusted owner' "(A;;FR;;;$other)" 'untrusted_hub_owner' $other
Write-Output "$cases Windows ACL checks passed"

$fixture = [pscustomobject]@{ accountId = 'private-value'; groups = @(); nullable = $null }
$types = Get-QuotaFieldTypes $fixture @('accountId', 'groups', 'nullable', 'missing')
if ($types.accountId -ne 'String' -or $types.groups -ne 'Object[]' -or
    $types.nullable -ne 'null' -or $types.missing -ne 'absent' -or
    ($types | ConvertTo-Json).Contains('private-value')) { throw 'Incorrect schema-only redaction' }
Write-Output 'PASS schema-only field types and presence (synthetic)'
