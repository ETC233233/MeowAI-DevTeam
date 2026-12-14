"""Offline unit tests for pure-Python Win32 Antigravity quota reader security invariants."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from meowteam.v1.antigravity_quota import AntigravityQuotaUnavailable, read_native_quota
from meowteam.v1.antigravity_win32 import (
    ACCESS_ALLOWED_ACE_TYPE,
    AUTHENTICATED_USERS_SID,
    FILE_APPEND_DATA,
    FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_READ_DATA,
    FILE_WRITE_DATA,
    GENERIC_READ,
    GENERIC_WRITE,
    INHERIT_ONLY_ACE,
    INVALID_FILE_ATTRIBUTES,
    TRUSTED_INSTALLER_SID,
    NativeQuotaError,
    assert_local_path,
    project_display_response,
    project_signed_response,
    validate_hub_acl_entries,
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

    def test_validate_hub_acl_entries_enforces_owner_dacl_and_permissions(self) -> None:
        # Trusted user file with read/write for self + SYSTEM passes
        validate_hub_acl_entries(
            owner_sid=USER_SID,
            dacl_present=True,
            aces=[
                (ACCESS_ALLOWED_ACE_TYPE, 0, FILE_READ_DATA | FILE_WRITE_DATA, USER_SID),
                (ACCESS_ALLOWED_ACE_TYPE, 0, GENERIC_READ | GENERIC_WRITE, "S-1-5-18"),
            ],
            user_sid=USER_SID,
            is_dir=False,
        )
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
        # Duplicate pool fails closed
        dup_quota = {"response": {"groups": [quota["response"]["groups"][0], quota["response"]["groups"][0]]}}
        with self.assertRaises(NativeQuotaError) as ctx:
            project_display_response(status, dup_quota, status)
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
