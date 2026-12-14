"""Pure-Python Windows native Antigravity quota reader (no PowerShell dependency).

Ports every security invariant from scripts/read_antigravity_quota.ps1 directly onto
Win32 APIs via ctypes and direct loopback http.client:
- Rejects reparse points along every binary and hub-file ancestor path.
- Verifies Authenticode signature validity via WinVerifyTrust and extracts the
  signer certificate from the SAME verified hWVTStateData chain (CN=Google LLC).
- Verifies hub-file size (<=4096), owner SID, non-NULL DACL, and ACE permissions
  (failing closed on conditional/object/unknown allow ACE types).
- Matches current user SID and Windows SessionId for Antigravity.exe and its
  child resources/bin/language_server.exe, checking process creation FILETIME
  before and after every RPC call to detect PID reuse/replacement.
- Verifies total IPv4 + IPv6 listener uniqueness on the target port via
  GetExtendedTcpTable, requiring exactly one 127.0.0.1:<port> listener owned by
  the verified language_server PID.
- Enforces hard per-request (5s) and overall collection (20s) deadlines with
  direct loopback HTTP/1.1 POST (no proxy, no redirects, bounded response size).
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any


WIN32_LOCAL_ERRORS = frozenset((
    "desktop_missing_or_ambiguous",
    "server_missing_or_ambiguous",
    "hub_missing_or_ambiguous",
    "invalid_hub",
    "unsafe_path",
    "unsafe_hub",
    "untrusted_hub_owner",
    "untrusted_hub_access",
    "untrusted_binary",
    "untrusted_listener",
    "server_replaced",
    "quota_request_failed",
    "local_quota_unavailable",
    "process_identity_unavailable",
))

ALLOWED_TIERS = frozenset(("Google AI Plus", "Google AI Pro", "Google AI Ultra", "Free"))
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
AUTHENTICATED_USERS_SID = "S-1-5-11"
BASE_TRUSTED_SIDS = frozenset(("S-1-5-18", "S-1-5-32-544", "S-1-3-4"))

# Win32 constants
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x00000001
DACL_SECURITY_INFORMATION = 0x00000004
ACL_SIZE_INFORMATION_CLASS = 2
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
ACCESS_ALLOWED_COMPOUND_ACE_TYPE = 4
ACCESS_ALLOWED_OBJECT_ACE_TYPE = 5
ACCESS_DENIED_OBJECT_ACE_TYPE = 6
ACCESS_ALLOWED_CALLBACK_ACE_TYPE = 9
ACCESS_DENIED_CALLBACK_ACE_TYPE = 10
ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE = 11
ACCESS_DENIED_CALLBACK_OBJECT_ACE_TYPE = 12
DENY_ACE_TYPES = frozenset((
    ACCESS_DENIED_ACE_TYPE,
    ACCESS_DENIED_OBJECT_ACE_TYPE,
    ACCESS_DENIED_CALLBACK_ACE_TYPE,
    ACCESS_DENIED_CALLBACK_OBJECT_ACE_TYPE,
))
INHERIT_ONLY_ACE = 0x08

# Access mask bits matching Assert-HubAcl in read_antigravity_quota.ps1
FILE_READ_DATA = 0x0001
FILE_WRITE_DATA = 0x0002          # CreateFiles on directory
FILE_APPEND_DATA = 0x0004         # CreateDirectories on directory
FILE_WRITE_EA = 0x0010
FILE_DELETE_CHILD = 0x0040        # DeleteSubdirectoriesAndFiles
FILE_WRITE_ATTRIBUTES = 0x0100
DELETE_RIGHT = 0x00010000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
GENERIC_ALL = 0x10000000
GENERIC_WRITE = 0x40000000
GENERIC_READ = 0x80000000

MUTATING_RIGHTS = (
    FILE_WRITE_DATA
    | FILE_APPEND_DATA
    | FILE_WRITE_EA
    | FILE_DELETE_CHILD
    | FILE_WRITE_ATTRIBUTES
    | DELETE_RIGHT
    | WRITE_DAC
    | WRITE_OWNER
)
DIR_BLOCKED_MASK = MUTATING_RIGHTS | GENERIC_WRITE | GENERIC_ALL
FILE_BLOCKED_MASK = DIR_BLOCKED_MASK | FILE_READ_DATA | GENERIC_READ

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
ERROR_NO_MORE_FILES = 18

AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_LISTENER = 3
ERROR_INSUFFICIENT_BUFFER = 122

# WinVerifyTrust / Crypt32 constants
WTD_UI_NONE = 2
WTD_REVOKE_NONE = 0
WTD_CHOICE_FILE = 1
WTD_STATEACTION_VERIFY = 1
WTD_STATEACTION_CLOSE = 2
WTD_REVOCATION_CHECK_NONE = 0x00000010
WTD_CACHE_ONLY_URL_RETRIEVAL = 0x00001000

X509_ASN_ENCODING = 0x00000001
CERT_X500_NAME_STR = 3

REQUEST_TIMEOUT_SECONDS = 5.0
TOTAL_COLLECTION_TIMEOUT_SECONDS = 20.0

GOOGLE_CN_RE = re.compile(r'(^|,\s*)CN=(?:"Google LLC"|Google LLC)(,|$)')
CLAUDE_GPT_LABEL_RE = re.compile(r"^(Claude|GPT)")


class NativeQuotaError(ValueError):
    """Sanitized native Windows quota error code."""


# ---------------------------------------------------------------------------
# ctypes Win32 structures
# ---------------------------------------------------------------------------

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


WINTRUST_ACTION_GENERIC_VERIFY_V2 = GUID(
    0x00AAC56B,
    0xCD44,
    0x11D0,
    (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
)


class WINTRUST_FILE_INFO(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class WINTRUST_DATA(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD),
        ("fdwRevocationChecks", wintypes.DWORD),
        ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
        ("dwStateAction", wintypes.DWORD),
        ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPCWSTR),
        ("dwProvFlags", wintypes.DWORD),
        ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


class CRYPT_DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.c_void_p)]


class CRYPT_ALGORITHM_IDENTIFIER(ctypes.Structure):
    _fields_ = [("pszObjId", ctypes.c_char_p), ("Parameters", CRYPT_DATA_BLOB)]


class CERT_PUBLIC_KEY_INFO(ctypes.Structure):
    _fields_ = [("Algorithm", CRYPT_ALGORITHM_IDENTIFIER), ("PublicKey", CRYPT_DATA_BLOB)]


class CERT_INFO(ctypes.Structure):
    _fields_ = [
        ("dwVersion", wintypes.DWORD),
        ("SerialNumber", CRYPT_DATA_BLOB),
        ("SignatureAlgorithm", CRYPT_ALGORITHM_IDENTIFIER),
        ("Issuer", CRYPT_DATA_BLOB),
        ("NotBefore", wintypes.FILETIME),
        ("NotAfter", wintypes.FILETIME),
        ("Subject", CRYPT_DATA_BLOB),
        ("SubjectPublicKeyInfo", CERT_PUBLIC_KEY_INFO),
    ]


class CERT_CONTEXT(ctypes.Structure):
    _fields_ = [
        ("dwCertEncodingType", wintypes.DWORD),
        ("pbCertEncoded", ctypes.c_void_p),
        ("cbCertEncoded", wintypes.DWORD),
        ("pCertInfo", ctypes.POINTER(CERT_INFO)),
        ("hCertStore", ctypes.c_void_p),
    ]


class CRYPT_PROVIDER_CERT(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pCert", ctypes.POINTER(CERT_CONTEXT)),
        ("fCommercial", wintypes.BOOL),
        ("fTrustedRoot", wintypes.BOOL),
        ("fSelfSigned", wintypes.BOOL),
        ("fTestCert", wintypes.BOOL),
        ("dwRevokedReason", wintypes.DWORD),
        ("dwConfidence", wintypes.DWORD),
        ("dwError", wintypes.DWORD),
        ("pTrustListContext", ctypes.c_void_p),
        ("fTrustListSignerCert", wintypes.BOOL),
        ("pCtlContext", ctypes.c_void_p),
        ("dwCtlError", wintypes.DWORD),
        ("fIsCyclic", wintypes.BOOL),
        ("pChainElement", ctypes.c_void_p),
    ]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", wintypes.WORD),
    ]


class ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [
        ("Header", ACE_HEADER),
        ("Mask", wintypes.DWORD),
        ("SidStart", wintypes.DWORD),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


def _win32_libs():
    if os.name != "nt":
        raise NativeQuotaError("windows_native_client_required")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    wintrust = ctypes.WinDLL("wintrust", use_last_error=True)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)

    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcessId.argtypes = []
    kernel32.GetCurrentProcessId.restype = wintypes.DWORD
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL

    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    iphlpapi.GetExtendedTcpTable.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
        wintypes.ULONG, ctypes.c_int, wintypes.ULONG,
    ]
    iphlpapi.GetExtendedTcpTable.restype = wintypes.DWORD

    wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.c_void_p]
    wintrust.WinVerifyTrust.restype = wintypes.LONG
    wintrust.WTHelperProvDataFromStateData.argtypes = [wintypes.HANDLE]
    wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    wintrust.WTHelperGetProvCertFromChain.restype = ctypes.POINTER(CRYPT_PROVIDER_CERT)

    crypt32.CertNameToStrW.argtypes = [
        wintypes.DWORD, ctypes.POINTER(CRYPT_DATA_BLOB), wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD,
    ]
    crypt32.CertNameToStrW.restype = wintypes.DWORD

    return kernel32, advapi32, iphlpapi, wintrust, crypt32


def _sid_to_str(kernel32, advapi32, sid_ptr) -> str:
    if not sid_ptr:
        raise NativeQuotaError("process_identity_unavailable")
    out = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
        raise NativeQuotaError("process_identity_unavailable")
    try:
        return str(out.value)
    finally:
        kernel32.LocalFree(out)


def _filetime_to_int(ft: wintypes.FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _filetime_to_utc(ft_int: int) -> datetime:
    unix_100ns = ft_int - 116444736000000000
    return datetime.fromtimestamp(unix_100ns / 10_000_000, tz=timezone.utc)


def _token_user_sid(kernel32, advapi32, proc_handle) -> str:
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(proc_handle, TOKEN_QUERY, ctypes.byref(token)):
        raise NativeQuotaError("process_identity_unavailable")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise NativeQuotaError("process_identity_unavailable")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, buf, needed.value, ctypes.byref(needed)):
            raise NativeQuotaError("process_identity_unavailable")
        user = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
        return _sid_to_str(kernel32, advapi32, user.User.Sid)
    finally:
        kernel32.CloseHandle(token)


def assert_local_path(path: Path, *, _get_attrs=None) -> None:
    """Reject missing paths or any reparse point along the path or its ancestors."""
    if _get_attrs is None:
        kernel32, *_ = _win32_libs()
        _get_attrs = kernel32.GetFileAttributesW
    cur = Path(os.path.abspath(str(path)))
    seen: set[str] = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        attrs = int(_get_attrs(key))
        if attrs == INVALID_FILE_ATTRIBUTES or (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
            raise NativeQuotaError("unsafe_path")
        if cur.parent == cur:
            break
        cur = cur.parent


def assert_google_binary(path: Path) -> None:
    """Verify Authenticode signature and extract CN=Google LLC from the SAME hWVTStateData."""
    assert_local_path(path)
    _, _, _, wintrust, crypt32 = _win32_libs()
    path_str = os.path.abspath(str(path))

    file_info = WINTRUST_FILE_INFO()
    file_info.cbStruct = ctypes.sizeof(WINTRUST_FILE_INFO)
    file_info.pcwszFilePath = path_str

    wtd = WINTRUST_DATA()
    wtd.cbStruct = ctypes.sizeof(WINTRUST_DATA)
    wtd.dwUIChoice = WTD_UI_NONE
    wtd.fdwRevocationChecks = WTD_REVOKE_NONE
    wtd.dwUnionChoice = WTD_CHOICE_FILE
    wtd.pFile = ctypes.pointer(file_info)
    wtd.dwStateAction = WTD_STATEACTION_VERIFY
    wtd.dwProvFlags = WTD_REVOCATION_CHECK_NONE | WTD_CACHE_ONLY_URL_RETRIEVAL

    status = wintrust.WinVerifyTrust(None, ctypes.byref(WINTRUST_ACTION_GENERIC_VERIFY_V2), ctypes.byref(wtd))
    try:
        if status != 0 or not wtd.hWVTStateData:
            raise NativeQuotaError("untrusted_binary")
        prov_data = wintrust.WTHelperProvDataFromStateData(wtd.hWVTStateData)
        if not prov_data:
            raise NativeQuotaError("untrusted_binary")
        prov_signer = wintrust.WTHelperGetProvSignerFromChain(prov_data, 0, False, 0)
        if not prov_signer:
            raise NativeQuotaError("untrusted_binary")
        prov_cert = wintrust.WTHelperGetProvCertFromChain(prov_signer, 0)
        if not prov_cert or not prov_cert.contents.pCert or not prov_cert.contents.pCert.contents.pCertInfo:
            raise NativeQuotaError("untrusted_binary")
        subject_blob = prov_cert.contents.pCert.contents.pCertInfo.contents.Subject
        chars = crypt32.CertNameToStrW(
            X509_ASN_ENCODING, ctypes.byref(subject_blob), CERT_X500_NAME_STR, None, 0,
        )
        if chars <= 1:
            raise NativeQuotaError("untrusted_binary")
        name_buf = ctypes.create_unicode_buffer(chars)
        crypt32.CertNameToStrW(
            X509_ASN_ENCODING, ctypes.byref(subject_blob), CERT_X500_NAME_STR, name_buf, chars,
        )
        if not GOOGLE_CN_RE.search(name_buf.value):
            raise NativeQuotaError("untrusted_binary")
    finally:
        if wtd.hWVTStateData:
            wtd.dwStateAction = WTD_STATEACTION_CLOSE
            wintrust.WinVerifyTrust(None, ctypes.byref(WINTRUST_ACTION_GENERIC_VERIFY_V2), ctypes.byref(wtd))


def validate_hub_acl_entries(
    *,
    owner_sid: str,
    dacl_present: bool,
    aces: list[tuple[int, int, int, str]],
    user_sid: str,
    is_dir: bool,
    system_root_dir: bool = False,
) -> None:
    """Pure-Python ACL rule evaluation matching Assert-HubAcl, failing closed on unknown/conditional allow ACEs."""
    trusted = BASE_TRUSTED_SIDS | {user_sid}
    windows_root = system_root_dir and is_dir and owner_sid == TRUSTED_INSTALLER_SID
    if not windows_root and owner_sid not in trusted:
        raise NativeQuotaError("untrusted_hub_owner")
    if not dacl_present:
        raise NativeQuotaError("untrusted_hub_access")
    blocked = DIR_BLOCKED_MASK if is_dir else FILE_BLOCKED_MASK
    for ace_type, ace_flags, mask, sid in aces:
        if ace_type in DENY_ACE_TYPES:
            continue
        if ace_type != ACCESS_ALLOWED_ACE_TYPE:
            # Fail closed on conditional allow, object allow, compound allow, or unknown ACE types.
            raise NativeQuotaError("untrusted_hub_access")
        if not (ace_flags & INHERIT_ONLY_ACE) and sid not in trusted and (mask & blocked):
            if windows_root and sid == AUTHENTICATED_USERS_SID and mask == FILE_APPEND_DATA:
                continue
            raise NativeQuotaError("untrusted_hub_access")


def assert_hub_acl(path: Path, user_sid: str, *, is_dir: bool, system_root_dir: bool = False) -> None:
    """Read owner SID and DACL via GetNamedSecurityInfoW and verify strict hub access."""
    kernel32, advapi32, *_ = _win32_libs()
    p_owner = ctypes.c_void_p()
    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        os.path.abspath(str(path)),
        SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(p_owner),
        None,
        ctypes.byref(p_dacl),
        None,
        ctypes.byref(p_sd),
    )
    if rc != 0 or not p_sd.value:
        raise NativeQuotaError("untrusted_hub_access")
    try:
        owner_sid = _sid_to_str(kernel32, advapi32, p_owner.value)
        dacl_present = bool(p_dacl.value)
        aces: list[tuple[int, int, int, str]] = []
        if dacl_present:
            acl_info = ACL_SIZE_INFORMATION()
            if not advapi32.GetAclInformation(
                p_dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), ACL_SIZE_INFORMATION_CLASS,
            ):
                raise NativeQuotaError("untrusted_hub_access")
            for idx in range(acl_info.AceCount):
                p_ace = ctypes.c_void_p()
                if not advapi32.GetAce(p_dacl, idx, ctypes.byref(p_ace)):
                    raise NativeQuotaError("untrusted_hub_access")
                hdr = ctypes.cast(p_ace, ctypes.POINTER(ACE_HEADER)).contents
                if hdr.AceType == ACCESS_ALLOWED_ACE_TYPE:
                    ace = ctypes.cast(p_ace, ctypes.POINTER(ACCESS_ALLOWED_ACE)).contents
                    sid_ptr = ctypes.c_void_p(p_ace.value + ACCESS_ALLOWED_ACE.SidStart.offset)
                    sid_str = _sid_to_str(kernel32, advapi32, sid_ptr)
                    aces.append((hdr.AceType, hdr.AceFlags, int(ace.Mask), sid_str))
                elif hdr.AceType in DENY_ACE_TYPES:
                    aces.append((hdr.AceType, hdr.AceFlags, 0, ""))
                else:
                    # Pass non-standard/conditional allow ACEs through to validate_hub_acl_entries to fail closed.
                    aces.append((hdr.AceType, hdr.AceFlags, 0, ""))
        validate_hub_acl_entries(
            owner_sid=owner_sid,
            dacl_present=dacl_present,
            aces=aces,
            user_sid=user_sid,
            is_dir=is_dir,
            system_root_dir=system_root_dir,
        )
    finally:
        kernel32.LocalFree(p_sd)


def assert_hub_access(path: Path, user_sid: str, *, display_only: bool) -> None:
    """Validate hub file integrity, size, reparse safety, and full ancestor ACL chain."""
    assert_local_path(path)
    try:
        st = os.lstat(path)
    except OSError:
        raise NativeQuotaError("unsafe_hub") from None
    if not path.is_file() or st.st_size > 4096:
        raise NativeQuotaError("unsafe_hub")
    assert_hub_acl(path, user_sid, is_dir=False)
    sys_drive_root = (os.environ.get("SystemDrive", "C:").rstrip("\\") + "\\").casefold()
    cur = Path(os.path.abspath(str(path))).parent
    seen: set[str] = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        is_root = cur.parent == cur
        sys_root = bool(display_only and is_root and key.casefold() == sys_drive_root)
        assert_hub_acl(cur, user_sid, is_dir=True, system_root_dir=sys_root)
        if is_root:
            break
        cur = cur.parent


def _query_process_details(kernel32, advapi32, pid: int, expected_session: int, expected_sid: str) -> tuple[str, int] | None:
    sess = wintypes.DWORD(0)
    if not kernel32.ProcessIdToSessionId(pid, ctypes.byref(sess)) or sess.value != expected_session:
        return None
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        try:
            owner_sid = _token_user_sid(kernel32, advapi32, handle)
        except NativeQuotaError:
            return None
        if owner_sid != expected_sid:
            return None
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        creation, exit_t, kernel_t, user_t = (
            wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(),
        )
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t),
        ):
            return None
        return buf.value, _filetime_to_int(creation)
    finally:
        kernel32.CloseHandle(handle)


def _process_start_filetime(kernel32, pid: int) -> int:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        raise NativeQuotaError("server_replaced")
    try:
        creation, exit_t, kernel_t, user_t = (
            wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(),
        )
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t),
        ):
            raise NativeQuotaError("server_replaced")
        return _filetime_to_int(creation)
    finally:
        kernel32.CloseHandle(handle)


def _snapshot_processes(kernel32) -> list[tuple[int, int, str]]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise NativeQuotaError("process_identity_unavailable")
    entries: list[tuple[int, int, str]] = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ctypes.set_last_error(0)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            raise NativeQuotaError("process_identity_unavailable")
        while True:
            entries.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID), str(pe.szExeFile)))
            ctypes.set_last_error(0)
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                err = ctypes.get_last_error()
                if err not in (0, ERROR_NO_MORE_FILES):
                    raise NativeQuotaError("process_identity_unavailable")
                break
    finally:
        kernel32.CloseHandle(snap)
    return entries


def _query_tcp_listeners(iphlpapi, family: int, row_cls) -> list[tuple[str, int, int]]:
    """Return list of (local_addr_str, local_port, owning_pid) for all listeners in family."""
    size = wintypes.DWORD(0)
    rc = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
    if rc == 0 and size.value == 0:
        return []
    if rc != ERROR_INSUFFICIENT_BUFFER or size.value < 4:
        raise NativeQuotaError("untrusted_listener")
    buf = ctypes.create_string_buffer(size.value)
    rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
    if rc != 0:
        raise NativeQuotaError("untrusted_listener")
    num_entries = wintypes.DWORD.from_buffer(buf, 0).value
    row_size = ctypes.sizeof(row_cls)
    if 4 + num_entries * row_size > size.value:
        raise NativeQuotaError("untrusted_listener")
    listeners: list[tuple[str, int, int]] = []
    for idx in range(num_entries):
        row = row_cls.from_buffer(buf, 4 + idx * row_size)
        local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        if family == AF_INET:
            addr = socket.inet_ntoa(int(row.dwLocalAddr).to_bytes(4, "little"))
        else:
            addr = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
        listeners.append((addr, local_port, int(row.dwOwningPid)))
    return listeners


def validate_port_listeners(listeners: list[tuple[str, int, int]], port: int, owner_pid: int) -> None:
    """Confirm exactly one listener across IPv4+IPv6 on port, bound to 127.0.0.1 and owned by owner_pid."""
    matches = [item for item in listeners if item[1] == port]
    if len(matches) != 1 or matches[0][0] != "127.0.0.1" or matches[0][2] != owner_pid:
        raise NativeQuotaError("untrusted_listener")


def assert_loopback_listener(port: int, owner_pid: int) -> None:
    """Confirm across both IPv4 and IPv6 that only 127.0.0.1:<port> owned by owner_pid listens."""
    _, _, iphlpapi, _, _ = _win32_libs()
    listeners = _query_tcp_listeners(iphlpapi, AF_INET, MIB_TCPROW_OWNER_PID)
    listeners.extend(_query_tcp_listeners(iphlpapi, AF_INET6, MIB_TCP6ROW_OWNER_PID))
    validate_port_listeners(listeners, port, owner_pid)


def _check_deadline(deadline: float, *, clock=time.monotonic) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise NativeQuotaError("quota_request_failed")
    return remaining


def _post_loopback_rpc(
    port: int,
    csrf_token: str,
    method: str,
    *,
    max_bytes: int,
    deadline: float,
    request_timeout: float = REQUEST_TIMEOUT_SECONDS,
    clock=time.monotonic,
    conn_factory=http.client.HTTPConnection,
) -> dict[str, Any]:
    """Direct loopback Connect-RPC POST with hard per-request + overall deadlines and bounded read."""
    req_deadline = min(deadline, clock() + request_timeout)
    initial_timeout = _check_deadline(req_deadline, clock=clock)
    conn = conn_factory("127.0.0.1", port, timeout=initial_timeout)
    try:
        conn.request(
            "POST",
            f"/exa.language_server_pb.LanguageServerService/{method}",
            body=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-Codeium-Csrf-Token": csrf_token,
                "Connect-Protocol-Version": "1",
                "Connection": "close",
            },
        )
        rem = _check_deadline(req_deadline, clock=clock)
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(rem)
        resp = conn.getresponse()
        if resp.status != 200:
            raise NativeQuotaError("quota_request_failed")
        chunks: list[bytes] = []
        total = 0
        while True:
            rem = _check_deadline(req_deadline, clock=clock)
            if getattr(conn, "sock", None) is not None:
                conn.sock.settimeout(rem)
            to_read = min(8192, max_bytes + 1 - total)
            chunk = resp.read(to_read)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise NativeQuotaError("quota_request_failed")
            chunks.append(chunk)
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(parsed, dict):
            raise NativeQuotaError("quota_request_failed")
        return parsed
    except NativeQuotaError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise NativeQuotaError("quota_request_failed") from None
    finally:
        conn.close()


def project_display_response(first_status: dict[str, Any], quota_doc: dict[str, Any], second_status: dict[str, Any] | None) -> dict[str, Any]:
    """Project allowlisted display payload matching read_antigravity_quota.ps1 -DisplayOnly."""
    tier: str | None = None
    second_user = (second_status or {}).get("userStatus") if isinstance(second_status, dict) else None
    if isinstance(second_user, dict):
        user_tier = second_user.get("userTier")
        name = user_tier.get("name") if isinstance(user_tier, dict) else None
        if isinstance(name, str) and name in ALLOWED_TIERS:
            tier = name

    first_user = first_status.get("userStatus") if isinstance(first_status, dict) else None
    identity: str | None = None
    if (
        isinstance(first_user, dict)
        and isinstance(second_user, dict)
        and isinstance(first_user.get("email"), str)
        and first_user["email"].strip()
        and isinstance(second_user.get("email"), str)
        and first_user["email"] == second_user["email"]
        and isinstance(first_user.get("userTier"), dict)
        and first_user["userTier"].get("name") == tier
    ):
        digest = hashlib.sha256(first_user["email"].strip().lower().encode("utf-8")).digest()
        identity = base64.b64encode(digest).decode("ascii")

    response = quota_doc.get("response") if isinstance(quota_doc, dict) else None
    groups = response.get("groups") if isinstance(response, dict) else None
    if not isinstance(groups, list):
        raise NativeQuotaError("quota_request_failed")

    seen: set[str] = set()
    windows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        display_name = group.get("displayName")
        key = display_name.strip().casefold() if isinstance(display_name, str) else ""
        if key == "gemini models":
            pool = "gemini"
        elif key == "claude and gpt models":
            pool = "antigravity_claude_gpt"
        else:
            continue
        if pool in seen:
            raise NativeQuotaError("quota_request_failed")
        seen.add(pool)
        raw_buckets = group.get("buckets")
        if raw_buckets is not None and not isinstance(raw_buckets, list):
            raise NativeQuotaError("quota_request_failed")
        for bucket in raw_buckets or []:
            if not isinstance(bucket, dict):
                continue
            if bucket.get("remainingFraction") is None or bucket.get("applicable") is False:
                continue
            win = bucket.get("window")
            frac = bucket.get("remainingFraction")
            reset = bucket.get("resetTime")
            if not isinstance(win, str) or type(frac) not in (int, float) or (reset is not None and not isinstance(reset, str)):
                raise NativeQuotaError("quota_request_failed")
            windows.append({"pool": pool, "window": win, "fraction": frac, "reset": reset})

    details: list[dict[str, Any]] = []
    for status_view in (first_user, second_user):
        models: list[dict[str, Any]] = []
        cascade = status_view.get("cascadeModelConfigData") if isinstance(status_view, dict) else None
        configs = cascade.get("clientModelConfigs") if isinstance(cascade, dict) else None
        if isinstance(configs, list):
            for model in configs:
                if not isinstance(model, dict):
                    continue
                label = model.get("label")
                if isinstance(label, str) and CLAUDE_GPT_LABEL_RE.match(label):
                    qinfo = model.get("quotaInfo") if isinstance(model.get("quotaInfo"), dict) else {}
                    frac = qinfo.get("remainingFraction")
                    reset = qinfo.get("resetTime")
                    models.append({
                        "label": label,
                        "fraction": frac if type(frac) in (int, float) else None,
                        "reset": reset if isinstance(reset, str) else None,
                    })
        details.append({"models": models})

    return {"plan": tier, "windows": windows, "identity": identity, "details": details}


def project_signed_response(quota_doc: dict[str, Any]) -> dict[str, Any]:
    """Project allowlisted accountId + groups payload matching read_antigravity_quota.ps1."""
    quota = quota_doc.get("response") if isinstance(quota_doc, dict) else None
    if not isinstance(quota, dict):
        raise NativeQuotaError("quota_request_failed")
    raw_groups = quota.get("groups")
    if raw_groups is not None and not isinstance(raw_groups, list):
        raise NativeQuotaError("quota_request_failed")
    groups_out = []
    for g in raw_groups or []:
        if not isinstance(g, dict):
            continue
        raw_buckets = g.get("buckets")
        if raw_buckets is not None and not isinstance(raw_buckets, list):
            raise NativeQuotaError("quota_request_failed")
        buckets_out = []
        for b in raw_buckets or []:
            if not isinstance(b, dict):
                continue
            buckets_out.append({
                "window": b.get("window") if isinstance(b.get("window"), str) else None,
                "remainingFraction": b.get("remainingFraction") if type(b.get("remainingFraction")) in (int, float) else None,
                "resetTime": b.get("resetTime") if isinstance(b.get("resetTime"), str) else None,
                "applicable": b.get("applicable") if isinstance(b.get("applicable"), bool) else None,
            })
        groups_out.append({"id": g.get("id") if isinstance(g.get("id"), str) else None, "buckets": buckets_out})
    account_id = quota.get("accountId")
    return {"accountId": account_id if isinstance(account_id, str) else None, "groups": groups_out}


def read_antigravity_native_win32(*, display_only: bool = False, total_timeout: float = TOTAL_COLLECTION_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Read Antigravity native quota strictly via Win32 APIs + loopback Connect-RPC."""
    deadline = time.monotonic() + total_timeout
    kernel32, advapi32, *_ = _win32_libs()

    user_sid = _token_user_sid(kernel32, advapi32, kernel32.GetCurrentProcess())
    cur_session = wintypes.DWORD(0)
    if not kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(cur_session)):
        raise NativeQuotaError("process_identity_unavailable")
    session_id = int(cur_session.value)

    procs = _snapshot_processes(kernel32)
    desktop_pids: set[int] = set()
    desktop_paths: dict[str, str] = {}
    for pid, _ppid, name in procs:
        if name.casefold() != "antigravity.exe":
            continue
        info = _query_process_details(kernel32, advapi32, pid, session_id, user_sid)
        if info is None:
            continue
        exe_path, _ = info
        desktop_pids.add(pid)
        desktop_paths[exe_path.casefold()] = exe_path

    if len(desktop_paths) != 1:
        raise NativeQuotaError("desktop_missing_or_ambiguous")
    desktop_exe = Path(next(iter(desktop_paths.values())))
    assert_google_binary(desktop_exe)

    expected_server = desktop_exe.parent / "resources" / "bin" / "language_server.exe"
    expected_server_norm = os.path.normcase(os.path.abspath(str(expected_server)))
    servers: list[tuple[int, int]] = []
    for pid, ppid, name in procs:
        if name.casefold() != "language_server.exe" or ppid not in desktop_pids:
            continue
        info = _query_process_details(kernel32, advapi32, pid, session_id, user_sid)
        if info is None:
            continue
        exe_path, created_ft = info
        if os.path.normcase(os.path.abspath(exe_path)) == expected_server_norm:
            servers.append((pid, created_ft))

    if len(servers) != 1:
        raise NativeQuotaError("server_missing_or_ambiguous")
    assert_google_binary(expected_server)
    server_pid, started_ft = servers[0]
    started_utc = _filetime_to_utc(started_ft)

    daemon_dir = Path.home() / ".gemini" / "antigravity" / "daemon"
    assert_local_path(daemon_dir)
    hubs: list[dict[str, Any]] = []
    cutoff = started_utc - timedelta(seconds=2)
    try:
        candidates = sorted(daemon_dir.glob("hub_*.json"))
    except OSError:
        raise NativeQuotaError("hub_missing_or_ambiguous") from None

    for hub_file in candidates:
        _check_deadline(deadline)
        if not hub_file.is_file():
            continue
        try:
            mtime_utc = datetime.fromtimestamp(hub_file.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime_utc < cutoff:
            continue
        assert_hub_access(hub_file, user_sid, display_only=display_only)
        try:
            with hub_file.open("rb") as stream:
                raw_hub = stream.read(4097)
            if len(raw_hub) > 4096:
                raise NativeQuotaError("unsafe_hub")
            hub_doc = json.loads(raw_hub.decode("utf-8"))
        except NativeQuotaError:
            raise
        except (OSError, ValueError):
            raise NativeQuotaError("invalid_hub") from None
        if isinstance(hub_doc, dict) and hub_doc.get("pid") == server_pid:
            hubs.append(hub_doc)

    if len(hubs) != 1:
        raise NativeQuotaError("hub_missing_or_ambiguous")
    hub = hubs[0]

    raw_port = hub.get("httpPort")
    try:
        port = int(str(raw_port))
    except (TypeError, ValueError):
        raise NativeQuotaError("invalid_hub") from None
    csrf = hub.get("csrfToken")
    if not (1 <= port <= 65535) or not isinstance(csrf, str) or not csrf or len(csrf) > 512:
        raise NativeQuotaError("invalid_hub")

    def verify_server() -> None:
        _check_deadline(deadline)
        assert_loopback_listener(port, server_pid)
        if _process_start_filetime(kernel32, server_pid) != started_ft:
            raise NativeQuotaError("server_replaced")

    verify_server()
    max_bytes = 1048576 if display_only else 65536
    first_status: dict[str, Any] = {}
    if display_only:
        first_status = _post_loopback_rpc(port, csrf, "GetUserStatus", max_bytes=max_bytes, deadline=deadline)
        verify_server()

    quota_doc = _post_loopback_rpc(port, csrf, "RetrieveUserQuotaSummary", max_bytes=max_bytes, deadline=deadline)
    verify_server()

    if display_only:
        second_status: dict[str, Any] | None = None
        try:
            second_status = _post_loopback_rpc(port, csrf, "GetUserStatus", max_bytes=max_bytes, deadline=deadline)
        except NativeQuotaError:
            second_status = None
        verify_server()
        return project_display_response(first_status, quota_doc, second_status)

    return project_signed_response(quota_doc)
