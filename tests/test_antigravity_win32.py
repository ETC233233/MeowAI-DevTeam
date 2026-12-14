"""Offline unit tests for pure-Python Win32 Antigravity quota reader security invariants."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from meowteam.v1.antigravity_quota import AntigravityQuotaUnavailable, read_native_quota
from meowteam.v1.antigravity_win32 import (
    ACCESS_ALLOWED_ACE_TYPE,
    ACCESS_ALLOWED_CALLBACK_ACE_TYPE,
    ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE,
    ACCESS_ALLOWED_COMPOUND_ACE_TYPE,
    ACCESS_ALLOWED_OBJECT_ACE_TYPE,
    ACCESS_DENIED_ACE_TYPE,
    AF_INET,
    AUTHENTICATED_USERS_SID,
    CERT_CONTEXT,
    CERT_INFO,
    CRYPT_PROVIDER_CERT,
    ERROR_INSUFFICIENT_BUFFER,
    FILE_APPEND_DATA,
    FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_READ_DATA,
    FILE_WRITE_DATA,
    GENERIC_READ,
    GENERIC_WRITE,
    INHERIT_ONLY_ACE,
    INVALID_FILE_ATTRIBUTES,
    MIB_TCPROW_OWNER_PID,
    TRUSTED_INSTALLER_SID,
    WTD_STATEACTION_CLOSE,
    WTD_STATEACTION_VERIFY,
    NativeQuotaError,
    _post_loopback_rpc,
    _query_tcp_listeners,
    assert_google_binary,
    assert_local_path,
    project_display_response,
    project_signed_response,
    validate_hub_acl_entries,
    validate_port_listeners,
)

USER_SID = "S-1-5-21-1000-2000-3000-1001"
OTHER_SID = "S-1-5-21-1000-2000-3000-1002"


class AntigravityWin32Tests(unittest.TestCase):
    def test_assert_local_path_rejects_reparse_and_missing(self) -> None:
        assert_local_path(Path(r"C:\Users\demo\hub.json"), _get_attrs=lambda _p: 0x20)
        with self.assertRaises(NativeQuotaError) as ctx:
            assert_local_path(
                Path(r"C:\Users\demo\hub.json"),
                _get_attrs=lambda p: FILE_ATTRIBUTE_REPARSE_POINT if p.endswith("demo") else 0x20,
            )
        self.assertEqual(str(ctx.exception), "unsafe_path")
        with self.assertRaises(NativeQuotaError) as ctx:
            assert_local_path(Path(r"C:\Users\demo\hub.json"), _get_attrs=lambda _p: INVALID_FILE_ATTRIBUTES)
        self.assertEqual(str(ctx.exception), "unsafe_path")

    def test_assert_google_binary_binds_signer_to_same_wvt_state_before_close(self) -> None:
        # F1: Verify signer cert is read from hWVTStateData BEFORE WTD_STATEACTION_CLOSE, and closed on both pass/fail.
        for subject, should_pass in (("CN=Google LLC, O=Google LLC, L=Mountain View", True), ("CN=Evil Corp", False)):
            with self.subTest(subject=subject):
                events: list[str] = []
                cert_info = CERT_INFO()
                cert_ctx = CERT_CONTEXT()
                cert_ctx.pCertInfo = ctypes.pointer(cert_info)
                prov_cert = CRYPT_PROVIDER_CERT()
                prov_cert.pCert = ctypes.pointer(cert_ctx)

                wintrust = MagicMock()
                def fake_wvt(_hwnd, _guid, wtd_ptr):
                    wtd = wtd_ptr._obj
                    if wtd.dwStateAction == WTD_STATEACTION_VERIFY:
                        events.append("verify")
                        wtd.hWVTStateData = 0x1234
                        return 0
                    if wtd.dwStateAction == WTD_STATEACTION_CLOSE:
                        events.append("close")
                        return 0
                    return -1

                def fake_prov_data(state_handle):
                    self.assertEqual(state_handle, 0x1234)
                    self.assertNotIn("close", events)
                    events.append("prov_data")
                    return 0x5678

                wintrust.WinVerifyTrust.side_effect = fake_wvt
                wintrust.WTHelperProvDataFromStateData.side_effect = fake_prov_data
                wintrust.WTHelperGetProvSignerFromChain.return_value = 0x9ABC
                wintrust.WTHelperGetProvCertFromChain.return_value = ctypes.pointer(prov_cert)

                crypt32 = MagicMock()
                def fake_name_to_str(_enc, _blob, _flags, buf, size):
                    events.append("cert_name")
                    if buf is None:
                        return len(subject) + 1
                    buf.value = subject
                    return len(subject) + 1
                crypt32.CertNameToStrW.side_effect = fake_name_to_str

                with (
                    patch("meowteam.v1.antigravity_win32.assert_local_path"),
                    patch("meowteam.v1.antigravity_win32._win32_libs", return_value=(None, None, None, wintrust, crypt32)),
                ):
                    if should_pass:
                        assert_google_binary(Path(r"C:\Program Files\Antigravity\Antigravity.exe"))
                    else:
                        with self.assertRaises(NativeQuotaError) as ctx:
                            assert_google_binary(Path(r"C:\Program Files\Antigravity\Antigravity.exe"))
                        self.assertEqual(str(ctx.exception), "untrusted_binary")
                self.assertEqual(events[0], "verify")
                self.assertEqual(events[-1], "close")
                self.assertLess(events.index("prov_data"), events.index("close"))

    def test_validate_hub_acl_entries_enforces_owner_dacl_and_conditional_aces(self) -> None:
        # Trusted user file with read/write for self + SYSTEM + deny ACE passes
        validate_hub_acl_entries(
            owner_sid=USER_SID,
            dacl_present=True,
            aces=[
                (ACCESS_DENIED_ACE_TYPE, 0, 0, OTHER_SID),
                (ACCESS_ALLOWED_ACE_TYPE, 0, FILE_READ_DATA | FILE_WRITE_DATA, USER_SID),
                (ACCESS_ALLOWED_ACE_TYPE, 0, GENERIC_READ | GENERIC_WRITE, "S-1-5-18"),
            ],
            user_sid=USER_SID,
            is_dir=False,
        )
        # F2: Conditional / object / compound / unknown allow ACE types must fail closed
        for bad_ace_type in (
            ACCESS_ALLOWED_COMPOUND_ACE_TYPE,
            ACCESS_ALLOWED_OBJECT_ACE_TYPE,
            ACCESS_ALLOWED_CALLBACK_ACE_TYPE,
            ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE,
            99,
        ):
            with self.subTest(bad_ace_type=bad_ace_type):
                with self.assertRaises(NativeQuotaError) as ctx:
                    validate_hub_acl_entries(
                        owner_sid=USER_SID,
                        dacl_present=True,
                        aces=[(bad_ace_type, 0, FILE_READ_DATA, USER_SID)],
                        user_sid=USER_SID,
                        is_dir=False,
                    )
                self.assertEqual(str(ctx.exception), "untrusted_hub_access")
        # Untrusted owner rejected
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_hub_acl_entries(
                owner_sid=OTHER_SID, dacl_present=True, aces=[], user_sid=USER_SID, is_dir=False,
            )
        self.assertEqual(str(ctx.exception), "untrusted_hub_owner")
        # NULL DACL rejected
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_hub_acl_entries(
                owner_sid=USER_SID, dacl_present=False, aces=[], user_sid=USER_SID, is_dir=False,
            )
        self.assertEqual(str(ctx.exception), "untrusted_hub_access")
        # Untrusted read on hub file rejected, but read/list on directory allowed
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_hub_acl_entries(
                owner_sid=USER_SID,
                dacl_present=True,
                aces=[(ACCESS_ALLOWED_ACE_TYPE, 0, FILE_READ_DATA, OTHER_SID)],
                user_sid=USER_SID,
                is_dir=False,
            )
        self.assertEqual(str(ctx.exception), "untrusted_hub_access")
        validate_hub_acl_entries(
            owner_sid=USER_SID,
            dacl_present=True,
            aces=[(ACCESS_ALLOWED_ACE_TYPE, 0, FILE_READ_DATA, OTHER_SID)],
            user_sid=USER_SID,
            is_dir=True,
        )
        # Untrusted write on directory rejected unless INHERIT_ONLY_ACE
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_hub_acl_entries(
                owner_sid=USER_SID,
                dacl_present=True,
                aces=[(ACCESS_ALLOWED_ACE_TYPE, 0, FILE_WRITE_DATA, OTHER_SID)],
                user_sid=USER_SID,
                is_dir=True,
            )
        self.assertEqual(str(ctx.exception), "untrusted_hub_access")
        validate_hub_acl_entries(
            owner_sid=USER_SID,
            dacl_present=True,
            aces=[(ACCESS_ALLOWED_ACE_TYPE, INHERIT_ONLY_ACE, FILE_WRITE_DATA, OTHER_SID)],
            user_sid=USER_SID,
            is_dir=True,
        )
        # Windows system volume root allows TrustedInstaller + Authenticated Users CreateDirectories ONLY when flagged
        validate_hub_acl_entries(
            owner_sid=TRUSTED_INSTALLER_SID,
            dacl_present=True,
            aces=[(ACCESS_ALLOWED_ACE_TYPE, 0, FILE_APPEND_DATA, AUTHENTICATED_USERS_SID)],
            user_sid=USER_SID,
            is_dir=True,
            system_root_dir=True,
        )
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_hub_acl_entries(
                owner_sid=TRUSTED_INSTALLER_SID,
                dacl_present=True,
                aces=[(ACCESS_ALLOWED_ACE_TYPE, 0, FILE_APPEND_DATA, AUTHENTICATED_USERS_SID)],
                user_sid=USER_SID,
                is_dir=True,
                system_root_dir=False,
            )
        self.assertEqual(str(ctx.exception), "untrusted_hub_owner")

    def test_dual_stack_listener_uniqueness_and_truncated_table_fail_closed(self) -> None:
        # F3: Single IPv4 127.0.0.1 listener owned by PID passes
        validate_port_listeners([("127.0.0.1", 5555, 42), ("::1", 9999, 10)], 5555, 42)
        # IPv6 co-listener on same port rejected
        with self.assertRaises(NativeQuotaError) as ctx:
            validate_port_listeners([("127.0.0.1", 5555, 42), ("::1", 5555, 42)], 5555, 42)
        self.assertEqual(str(ctx.exception), "untrusted_listener")
        # Non-loopback or wrong PID rejected
        for bad in ([("0.0.0.0", 5555, 42)], [("127.0.0.1", 5555, 99)], [("::1", 5555, 42)], []):
            with self.assertRaises(NativeQuotaError) as ctx:
                validate_port_listeners(bad, 5555, 42)
            self.assertEqual(str(ctx.exception), "untrusted_listener")
        # Truncated TCP table buffer fails closed
        iphlpapi = MagicMock()
        def fake_table(buf, size_ptr, *_args):
            if buf is None:
                size_ptr._obj.value = 8
                return ERROR_INSUFFICIENT_BUFFER
            wintypes.DWORD.from_buffer(buf, 0).value = 5  # claims 5 rows in an 8-byte buffer
            return 0
        iphlpapi.GetExtendedTcpTable.side_effect = fake_table
        with self.assertRaises(NativeQuotaError) as ctx:
            _query_tcp_listeners(iphlpapi, AF_INET, MIB_TCPROW_OWNER_PID)
        self.assertEqual(str(ctx.exception), "untrusted_listener")

    def test_post_loopback_rpc_enforces_hard_deadline_and_size_bound(self) -> None:
        # F4: Slow-drip chunked response exceeding 5s request deadline aborts cleanly with quota_request_failed
        now = [100.0]
        class FakeResp:
            status = 200
            def __init__(self, chunks):
                self._chunks = list(chunks)
            def read(self, _n):
                now[0] += 3.0
                return self._chunks.pop(0) if self._chunks else b""

        class FakeConn:
            def __init__(self, chunks):
                self.sock = MagicMock()
                self._chunks = chunks
                self.closed = False
            def request(self, *_a, **_kw):
                pass
            def getresponse(self):
                return FakeResp(self._chunks)
            def close(self):
                self.closed = True

        slow_conn = FakeConn([b'{"a":', b'1}'])
        with self.assertRaises(NativeQuotaError) as ctx:
            _post_loopback_rpc(
                12345, "tok", "RetrieveUserQuotaSummary", max_bytes=1024,
                deadline=120.0, request_timeout=5.0, clock=lambda: now[0],
                conn_factory=lambda *_a, **_kw: slow_conn,
            )
        self.assertEqual(str(ctx.exception), "quota_request_failed")
        self.assertTrue(slow_conn.closed)

        # Oversized body fails closed
        now[0] = 100.0
        big_conn = FakeConn([b"x" * 200])
        with self.assertRaises(NativeQuotaError) as ctx:
            _post_loopback_rpc(
                12345, "tok", "RetrieveUserQuotaSummary", max_bytes=64,
                deadline=120.0, request_timeout=5.0, clock=lambda: 100.0,
                conn_factory=lambda *_a, **_kw: big_conn,
            )
        self.assertEqual(str(ctx.exception), "quota_request_failed")
        self.assertTrue(big_conn.closed)

    def test_project_display_response_case_insensitive_groups_and_identity(self) -> None:
        status = {
            "userStatus": {
                "email": " Demo@Example.com ",
                "userTier": {"name": "Google AI Pro"},
                "cascadeModelConfigData": {
                    "clientModelConfigs": [
                        {"label": "Claude Opus 5.5 (High)", "quotaInfo": {"remainingFraction": 1, "resetTime": "2030-01-01T00:00:00Z"}},
                        {"label": "Gemini 4 Neon", "quotaInfo": {"remainingFraction": 0.5, "resetTime": "2030-01-01T00:00:00Z"}},
                    ]
                },
            }
        }
        quota = {
            "response": {
                "groups": [
                    {"displayName": "Gemini Models", "buckets": [{"window": "5h", "remainingFraction": 0.4, "resetTime": "2030-01-01T01:00:00Z"}]},
                    {"displayName": "Claude and GPT models", "buckets": [
                        {"window": "5h", "remainingFraction": 1.0, "resetTime": None},
                        {"window": "weekly", "remainingFraction": 0.85, "resetTime": "2030-01-07T00:00:00Z"},
                        {"window": "ignored", "applicable": False, "remainingFraction": 0.2},
                    ]},
                ]
            }
        }
        projected = project_display_response(status, quota, status)
        expected_id = base64.b64encode(hashlib.sha256(b"demo@example.com").digest()).decode("ascii")
        self.assertEqual(projected["plan"], "Google AI Pro")
        self.assertEqual(projected["identity"], expected_id)
        self.assertEqual([(w["pool"], w["window"], w["fraction"]) for w in projected["windows"]], [
            ("gemini", "5h", 0.4),
            ("antigravity_claude_gpt", "5h", 1.0),
            ("antigravity_claude_gpt", "weekly", 0.85),
        ])
        self.assertEqual(len(projected["details"][0]["models"]), 1)
        self.assertEqual(projected["details"][0]["models"][0]["label"], "Claude Opus 5.5 (High)")
        # Mismatched email across before/after clears identity
        other_status = {"userStatus": {**status["userStatus"], "email": "other@example.com"}}
        self.assertIsNone(project_display_response(status, quota, other_status)["identity"])
        # Duplicate pool or malformed buckets type fails closed
        dup_quota = {"response": {"groups": [quota["response"]["groups"][0], quota["response"]["groups"][0]]}}
        with self.assertRaises(NativeQuotaError) as ctx:
            project_display_response(status, dup_quota, status)
        self.assertEqual(str(ctx.exception), "quota_request_failed")
        bad_buckets = {"response": {"groups": [{"displayName": "Gemini Models", "buckets": "not-a-list"}]}}
        with self.assertRaises(NativeQuotaError) as ctx:
            project_display_response(status, bad_buckets, status)
        self.assertEqual(str(ctx.exception), "quota_request_failed")

    def test_project_signed_response_and_error_sanitization(self) -> None:
        raw = {"response": {"accountId": "acct-1", "extra": "drop", "groups": [
            {"id": "g1", "secret": "drop", "buckets": [{"window": "5h", "remainingFraction": 0.5, "resetTime": "t", "applicable": True, "leak": "x"}]}
        ]}}
        out = project_signed_response(raw)
        self.assertEqual(out, {
            "accountId": "acct-1",
            "groups": [{"id": "g1", "buckets": [{"window": "5h", "remainingFraction": 0.5, "resetTime": "t", "applicable": True}]}],
        })
        with patch("meowteam.v1.antigravity_quota.os.name", "nt"), patch(
            "meowteam.v1.antigravity_quota.read_antigravity_native_win32",
            side_effect=NativeQuotaError("secret_internal_trace"),
        ):
            with self.assertRaises(AntigravityQuotaUnavailable) as ctx:
                read_native_quota(display_only=True)
            self.assertEqual(str(ctx.exception), "local_quota_unavailable")


if __name__ == "__main__":
    unittest.main()
