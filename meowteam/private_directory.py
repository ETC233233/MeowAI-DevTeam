"""Create or verify a private hub directory without rewriting existing ACLs."""
import os
from pathlib import Path
import stat
import subprocess

_WINDOWS_PRIVATE = r"""
$ErrorActionPreference = 'Stop'
$p = $env:MEOW_PRIVATE_DIRECTORY
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetOwner($sid)
$acl.SetAccessRuleProtection($true, $false)
$rule = New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
$acl.AddAccessRule($rule)
if (![IO.Directory]::Exists($p)) {
    [IO.Directory]::CreateDirectory($p, $acl) | Out-Null
}
$d = Get-Item -Force -LiteralPath $p
if (!$d.PSIsContainer -or ($d.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Unsafe directory' }
$a = $d.GetAccessControl()
$r = @($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
if (!$a.AreAccessRulesProtected -or $a.GetOwner([Security.Principal.SecurityIdentifier]) -ne $sid -or $r.Count -ne 1 -or $r[0].IdentityReference -ne $sid -or $r[0].AccessControlType -ne 'Allow' -or $r[0].FileSystemRights -ne 'FullControl' -or $r[0].InheritanceFlags -ne $rule.InheritanceFlags -or $r[0].PropagationFlags -ne 'None') { throw 'Unsafe private directory permissions' }
"""


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


def protect_directory(path: Path) -> None:
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError("Expected an absolute private directory")
    for ancestor in (*reversed(path.parents), path):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT):
            raise ValueError("Unsafe directory component")
    if os.name == "nt":
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PRIVATE],
                       env={**os.environ, "MEOW_PRIVATE_DIRECTORY": str(path)}, check=True,
                       stdout=subprocess.DEVNULL)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe private directory permissions")


def verify_role_file(path: Path, *, require_safe_unix_parents: bool = False) -> None:
    """Validate an existing service credential without changing it."""
    if not path.is_absolute() or ".." in path.parts or (os.name == "nt" and path.drive.startswith("\\\\")):
        raise PermissionError("Expected a local absolute bridge configuration")
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        if require_safe_unix_parents and os.name != "nt" and entry != path:
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                raise PermissionError("Unsafe credential parent directory")
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
            raise PermissionError("Unsafe bridge configuration path")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("Expected a regular bridge role file")
    if os.name != "nt":
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe bridge role file permissions")
        return
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = r"""
$ErrorActionPreference = 'Stop'
$trusted = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,
    'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
$item = Get-Item -Force -LiteralPath $env:MEOW_ROLE_FILE
$file = $true
while ($null -ne $item) {
    $acl = $item.GetAccessControl()
    if ($trusted -notcontains $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value) {throw 'Untrusted configuration owner'}
    foreach ($r in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
        if ($r.AccessControlType -ne 'Allow' -or ($r.PropagationFlags -band 'InheritOnly') -or $trusted -contains $r.IdentityReference.Value) {continue}
        # The file must remain confidential. Ancestors must resist replacement.
        $mask = if ($file) {0x1F01FF} else {0xD0150}
        if (([int]$r.FileSystemRights -band $mask) -ne 0) {throw 'Unsafe bridge configuration ACL'}
    }
    if ($file) {$item=$item.Directory} else {$item=$item.Parent}
    $file=$false
}
"""
    subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                   env={**os.environ, "MEOW_ROLE_FILE": str(path)}, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

