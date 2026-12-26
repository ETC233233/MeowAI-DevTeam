"""S1-01 acceptance tests: V1 single-DB four-table engine, legacy migration, single-slot,
Owner audit override, idempotency, role write boundaries, reconciliation, and 8770 wiring."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config, TaskInput
from meowteam.server import build_app
from meowteam.store import Store as LegacyStore
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1 import (
    CURRENT_SCHEMA_VERSION,
    EngineError,
    V1ControlEngine,
    apply_migrations,
    load_model_profiles,
    migrate_legacy_sqlite,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class V1EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = FakeClock()
        self.engine = V1ControlEngine(self.root / "meowai_v1.sqlite3", clock=self.clock)
        self.addCleanup(self.engine.close)

    def _new_task(self, **kwargs) -> dict:
        defaults = {
            "actor": "owner",
            "objective": "Add offline filter regression test",
            "repo_ref": "meowlauncher",
            "base_sha": "f67848a32570bacb8d6dc8549d58ae4ce5ed3a84",
            "verify_cmd_id": "test_resource_filters",
        }
        defaults.update(kwargs)
        return self.engine.create_task(**defaults)

    def test_schema_migrations_idempotent_and_events_append_only(self) -> None:
        self.assertEqual(self.engine.schema_version, CURRENT_SCHEMA_VERSION)
        with self.engine._lock:
            v2 = apply_migrations(self.engine._conn)
            self.assertEqual(v2, CURRENT_SCHEMA_VERSION)
            tables = {
                r[0]
                for r in self.engine._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        for required in ("tasks", "attempts", "sessions", "events", "schema_migrations", "pool_states", "audit_overrides", "approvals"):
            self.assertIn(required, tables)

        task = self._new_task()
        events = self.engine.list_events(task_id=task["task_id"])
        self.assertEqual(len(events), 1)
        with self.engine._lock:
            with self.assertRaises(sqlite3.IntegrityError):
                self.engine._conn.execute("UPDATE events SET event_type='tampered' WHERE seq=?", (events[0]["seq"],))
            with self.assertRaises(sqlite3.IntegrityError):
                self.engine._conn.execute("DELETE FROM events WHERE seq=?", (events[0]["seq"],))

    def test_legacy_db_migration_drill_freezes_queued_and_pending_owner_and_blocks_dispatch(self) -> None:
        legacy_path = self.root / "legacy_copy.sqlite3"
        legacy = LegacyStore(legacy_path)
        t_queued = legacy.create(
            "leader",
            TaskInput(
                objective="legacy queued diagnostic",
                context="never claimed",
                acceptance_criteria=["report fact"],
                assignee="gemini-neon",
                risk="low",
                operation="analysis",
            ),
        )
        t_pending = legacy.create(
            "leader",
            TaskInput(
                objective="legacy pending_owner review",
                context="medium risk waiting owner",
                acceptance_criteria=["verify wiring"],
                assignee="gemini-neon",
                risk="medium",
                operation="analysis",
            ),
        )
        t_done = legacy.create(
            "leader",
            TaskInput(
                objective="legacy finished task",
                context="done",
                acceptance_criteria=["ok"],
                assignee="gemini-neon",
                risk="low",
                operation="analysis",
            ),
        )
        # Move t_done to failed so we also test archived historical statuses
        claimed = legacy.claim("gemini-neon", 60, runner="bridge", task_id=t_done["task_id"])
        self.assertIsNotNone(claimed)
        legacy.fail(t_done["task_id"], "gemini-neon", claimed[1], "historical_failure")

        # First migration
        summary1 = migrate_legacy_sqlite(legacy_path, self.engine, legacy_source_label="drill_copy")
        self.assertEqual(summary1["migrated_tasks"], 3)
        self.assertEqual(summary1["skipped_tasks"], 0)
        self.assertGreaterEqual(summary1["migrated_events"], 5)
        self.assertEqual(set(summary1["frozen_open_task_ids"]), {t_queued["task_id"], t_pending["task_id"]})

        # Second migration must be idempotent
        summary2 = migrate_legacy_sqlite(legacy_path, self.engine, legacy_source_label="drill_copy")
        self.assertEqual(summary2["migrated_tasks"], 0)
        self.assertEqual(summary2["skipped_tasks"], 3)
        self.assertEqual(summary2["migrated_events"], 0)

        # Verify original IDs, OPEN + dispatch_frozen state, and scheduler dispatch refusal
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        for tid, old_st in ((t_queued["task_id"], "queued"), (t_pending["task_id"], "pending_owner")):
            migrated = self.engine.get_task(tid)
            self.assertEqual(migrated["status"], "OPEN")
            self.assertTrue(migrated["dispatch_frozen"])
            self.assertEqual(migrated["legacy_status"], old_st)
            with self.assertRaises(EngineError) as ctx:
                self.engine.dispatch_attempt(
                    actor="scheduler",
                    task_id=tid,
                    dispatch_id=f"disp-frozen-{tid[:8]}",
                    model="gemini-neon",
                )
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "DISPATCH_FROZEN")

        # Non-owner cannot unfreeze or close; Owner can close or explicitly unfreeze
        with self.assertRaises(EngineError) as ctx:
            self.engine.unfreeze_task(actor="leader", task_id=t_queued["task_id"], reason="nope")
        self.assertEqual(ctx.exception.code, "AUTH_FAILED")

        closed = self.engine.close_task(actor="owner", task_id=t_pending["task_id"], close_reason="superseded by S0")
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(closed["close_reason"], "superseded by S0")

        unfrozen = self.engine.unfreeze_task(actor="owner", task_id=t_queued["task_id"], reason="re-authorized")
        self.assertFalse(unfrozen["dispatch_frozen"])
        res = self.engine.dispatch_attempt(
            actor="owner", task_id=t_queued["task_id"], dispatch_id="disp-after-unfreeze", model="gemini-neon"
        )
        self.assertEqual(res["outcome"], "ACCEPTED")

    def test_model_profiles_strict_validation_and_paused_claude(self) -> None:
        reg = load_model_profiles()
        self.assertEqual(reg.schema_version, "1")
        self.assertEqual(reg.active_route_models, ("gemini-neon", "gemini-hydrogen"))
        self.assertEqual(reg.qa_route_models, ("gemini-hydrogen",))
        prof, effort = reg.resolve_for_dispatch("gemini-neon")
        self.assertEqual((prof.model_id, effort), ("gemini-neon", "high"))
        qa_prof, qa_eff = reg.resolve_for_qa_dispatch("gemini-hydrogen")
        self.assertEqual((qa_prof.model_id, qa_eff), ("gemini-hydrogen", "medium"))
        self.assertIsNone(qa_prof.escalation)

        task = self._new_task()
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)

        for model, eff, expected_code in (
            ("non-existent-model", None, "MODEL_UNKNOWN"),
            ("claude-sonnet-5.5", None, "MODEL_PAUSED"),
            ("claude-opus-5.5", None, "MODEL_PAUSED"),
            ("deepseek-v4.1-flash-1017", None, "ROUTE_NOT_ENABLED_IN_STAGE_1"),
            ("gpt-6.2-sol", None, "ROUTE_NOT_ENABLED_IN_STAGE_1"),
            ("gemini-neon", "ultra-invalid", "UNSUPPORTED_EFFORT"),
        ):
            with self.subTest(model=model, eff=eff):
                with self.assertRaises(EngineError) as ctx:
                    self.engine.dispatch_attempt(
                        actor="owner",
                        task_id=task["task_id"],
                        dispatch_id=f"disp-bad-{model}-{eff}",
                        model=model,
                        effort=eff,
                    )
                self.assertEqual(ctx.exception.code, expected_code)

    def test_unknown_and_expired_quota_blocked_until_owner_onetime_audit_override(self) -> None:
        t1 = self._new_task(objective="Task 1")
        t2 = self._new_task(objective="Task 2")

        # Default pool state is UNKNOWN -> auto-dispatch blocked
        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(actor="leader", task_id=t1["task_id"], dispatch_id="disp-unk-1")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "QUOTA_UNKNOWN")

        # Non-owner cannot grant override
        with self.assertRaises(EngineError) as ctx:
            self.engine.grant_audit_override(
                actor="leader", reason="try bypass", account_ref="google-pro-1", pool_id="gemini", task_id=t1["task_id"]
            )
        self.assertEqual(ctx.exception.status, 403)

        # Owner grants one-time audit override
        ov = self.engine.grant_audit_override(
            actor="owner",
            reason="Stage 1 verified manual run",
            account_ref="google-pro-1",
            pool_id="gemini",
            task_id=t1["task_id"],
            ttl_seconds=120.0,
        )
        accepted = self.engine.dispatch_attempt(
            actor="owner", task_id=t1["task_id"], dispatch_id="disp-ov-1", override_id=ov["override_id"]
        )
        self.assertEqual(accepted["outcome"], "ACCEPTED")
        att1 = accepted["attempt"]
        self.assertEqual(att1["override_id"], ov["override_id"])

        # Finish att1 cleanly so slot is free
        self.engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            report_id="rep-fail-1",
            event_type="FAILED",
            payload={"reason": "test done"},
        )

        # Override is single-use: reusing it fails
        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(
                actor="owner", task_id=t1["task_id"], dispatch_id="disp-ov-reuse", override_id=ov["override_id"]
            )
        self.assertEqual(ctx.exception.code, "OVERRIDE_INVALID")

        # Expired AVAILABLE observation is treated as QUOTA_EXPIRED
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=60.0)
        self.clock.advance(61.0)
        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(actor="leader", task_id=t2["task_id"], dispatch_id="disp-exp-1")
        self.assertEqual(ctx.exception.code, "QUOTA_EXPIRED")

        # COOLDOWN and EXHAUSTED ALWAYS block even with a fresh Owner override
        ov2 = self.engine.grant_audit_override(
            actor="owner", reason="cannot bypass cooldown", account_ref="google-pro-1", pool_id="gemini", task_id=t2["task_id"]
        )
        for hard_state, expected_code in (("COOLDOWN", "QUOTA_COOLDOWN"), ("EXHAUSTED", "QUOTA_EXHAUSTED")):
            self.engine.set_pool_state(pool_id="gemini", availability=hard_state, max_slots=1)
            with self.assertRaises(EngineError) as ctx:
                self.engine.dispatch_attempt(
                    actor="owner", task_id=t2["task_id"], dispatch_id=f"disp-{hard_state}", override_id=ov2["override_id"]
                )
            self.assertEqual(ctx.exception.code, expected_code)

    def test_concurrent_single_slot_enforcement(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t1 = self._new_task(objective="Race task A")
        t2 = self._new_task(objective="Race task B")
        barrier = threading.Barrier(2, timeout=5)

        def try_dispatch(tid: str, did: str) -> str:
            barrier.wait()
            try:
                res = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id=did)
                return res["outcome"]
            except EngineError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda args: try_dispatch(*args), [(t1["task_id"], "race-a"), (t2["task_id"], "race-b")]))
        self.assertEqual(sorted(outcomes), ["ACCEPTED", "SLOT_OCCUPIED"])
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)

    def test_dispatch_idempotency_replay_and_payload_conflict(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t1 = self._new_task(objective="Idem task")
        first = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-idem-01", effort="high")
        self.assertEqual(first["outcome"], "ACCEPTED")

        # Same dispatch_id + same payload -> ALREADY_ACCEPTED with same attempt_id
        replay = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-idem-01", effort="high")
        self.assertEqual(replay["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(replay["attempt"]["attempt_id"], first["attempt"]["attempt_id"])

        # Same dispatch_id + different payload -> IDEMPOTENCY_CONFLICT (409)
        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-idem-01", effort="medium")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_progress_cannot_revive_expired_attempt(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        task = self._new_task()
        att = self.engine.dispatch_attempt(
            actor="owner", task_id=task["task_id"], dispatch_id="late", lease_seconds=30.0
        )["attempt"]
        self.clock.advance(30.0)
        for status in ("DISPATCHING", "RECONCILING"):
            with self.subTest(status=status):
                with self.assertRaises(EngineError) as ctx:
                    self.engine.receive_client_report(
                        task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id="late",
                        report_id=status, event_type="PROGRESS",
                    )
                self.assertEqual(ctx.exception.code, "INVALID_STATE")
                self.assertEqual(self.engine.get_attempt(att["attempt_id"])["status"], status)
                self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
            self.clock.advance(1.0)
            self.engine.reconcile_timeouts()

    def test_cancel_blocks_new_progress_but_allows_retry_and_stop_confirmation(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        task = self._new_task()
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"], dispatch_id="stop")["attempt"]
        ids = dict(task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id="stop")
        progress = dict(**ids, report_id="first", event_type="PROGRESS")
        self.engine.receive_client_report(**progress)
        self.engine.request_cancel(**ids, actor="owner", reason="stop")
        self.assertEqual(self.engine.receive_client_report(**progress)["outcome"], "DUPLICATE")
        with self.assertRaises(EngineError) as ctx:
            self.engine.receive_client_report(**ids, report_id="late", event_type="PROGRESS")
        self.assertEqual(ctx.exception.code, "INVALID_STATE")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
        self.engine.receive_client_report(**ids, report_id="stopped", event_type="CANCELLED")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)

    def test_duplicate_report_checks_bound_session_first(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t1 = self._new_task()
        att = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-rep-01")["attempt"]

        sess = self.engine.bind_session(
            adapter_id="antigravity-8766",
            provider_account_ref="google-pro-1",
            external_session_ref="conv-002",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
            verified_model=None,
            verified_effort=None,
            verification_basis="short-lived bridge session token",
            session_token="s1-short-lived-token-001",
        )
        self.engine.attach_attempt_session(
            attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], session_id=sess["session_id"]
        )
        report = dict(task_id=t1["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                      report_id="progress", event_type="PROGRESS")
        self.engine.receive_client_report(**report, session_id=sess["session_id"])
        with self.assertRaises(EngineError) as ctx:
            self.engine.receive_client_report(**report, session_id="wrong-session")
        self.assertEqual(ctx.exception.code, "SESSION_MISMATCH")

    def test_client_report_dedup_payload_conflict_and_role_boundary(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t1 = self._new_task()
        att = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-rep-01")["attempt"]

        # Client attempting to self-certify VERIFIED / MERGED / CLOSED / DONE is rejected & audited
        for forbidden in ("VERIFIED", "MERGED", "CLOSED", "DONE"):
            with self.assertRaises(EngineError) as ctx:
                self.engine.receive_client_report(
                    task_id=t1["task_id"],
                    attempt_id=att["attempt_id"],
                    dispatch_id=att["dispatch_id"],
                    report_id=f"rep-forbid-{forbidden}",
                    event_type=forbidden,
                )
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.code, "FORBIDDEN_ROLE_TRANSITION")

        # SUBMITTED without commit_sha is rejected
        with self.assertRaises(EngineError) as ctx:
            self.engine.receive_client_report(
                task_id=t1["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                report_id="rep-nosha",
                event_type="SUBMITTED",
            )
        self.assertEqual(ctx.exception.status, 422)

        # Valid SUBMITTED
        r1 = self.engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            report_id="rep-sub-1",
            event_type="SUBMITTED",
            commit_sha="1111111111111111111111111111111111111111",
            payload={"summary": "added regression test"},
        )
        self.assertEqual(r1["outcome"], "RECORDED")
        self.assertEqual(r1["attempt"]["status"], "SUBMITTED")

        # Exact duplicate report_id -> DUPLICATE
        r2 = self.engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            report_id="rep-sub-1",
            event_type="SUBMITTED",
            commit_sha="1111111111111111111111111111111111111111",
            payload={"summary": "added regression test"},
        )
        self.assertEqual(r2["outcome"], "DUPLICATE")

        # Same report_id with different payload -> IDEMPOTENCY_CONFLICT
        with self.assertRaises(EngineError) as ctx:
            self.engine.receive_client_report(
                task_id=t1["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                report_id="rep-sub-1",
                event_type="SUBMITTED",
                commit_sha="2222222222222222222222222222222222222222",
                payload={"summary": "tampered"},
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_timeout_reconciling_and_cancel_requested_hold_slot_until_confirmed(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=1200)
        t1 = self._new_task(objective="Timeout task")
        t2 = self._new_task(objective="Waiting task")
        att = self.engine.dispatch_attempt(
            actor="owner", task_id=t1["task_id"], dispatch_id="disp-to-1", lease_seconds=30.0
        )["attempt"]

        # Lease timeout transitions attempt to RECONCILING without releasing slot
        self.clock.advance(31.0)
        moved = self.engine.reconcile_timeouts()
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["status"], "RECONCILING")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)

        # Re-dispatch on t1 or competing dispatch on t2 MUST be blocked during RECONCILING
        with self.assertRaises(EngineError) as ctx1:
            self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-to-2")
        self.assertEqual(ctx1.exception.code, "ATTEMPT_IN_FLIGHT")
        with self.assertRaises(EngineError) as ctx2:
            self.engine.dispatch_attempt(actor="owner", task_id=t2["task_id"], dispatch_id="disp-t2-blocked")
        self.assertEqual(ctx2.exception.code, "SLOT_OCCUPIED")

        # UNKNOWN reconciliation result keeps RECONCILING and holds slot
        still = self.engine.resolve_reconciliation(
            attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], observed_status="UNKNOWN", reason="bridge timeout"
        )
        self.assertEqual(still["status"], "RECONCILING")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)

        # CANCEL_REQUESTED also does NOT release slot
        req = self.engine.request_cancel(
            actor="owner", task_id=t1["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], reason="abort"
        )
        self.assertEqual(req["outcome"], "CANCEL_REQUESTED")
        self.assertTrue(req["attempt"]["cancel_requested"])
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
        with self.assertRaises(EngineError) as ctx3:
            self.engine.dispatch_attempt(actor="owner", task_id=t2["task_id"], dispatch_id="disp-t2-still-blocked")
        self.assertEqual(ctx3.exception.code, "SLOT_OCCUPIED")

        # Confirmed CANCELLED finally releases slot and allows t2
        done = self.engine.resolve_reconciliation(
            attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], observed_status="CANCELLED", reason="confirmed"
        )
        self.assertEqual(done["status"], "CANCELLED")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)
        ok_t2 = self.engine.dispatch_attempt(actor="owner", task_id=t2["task_id"], dispatch_id="disp-t2-ok")
        self.assertEqual(ok_t2["outcome"], "ACCEPTED")

    def test_session_binding_mismatch_and_lost_session_semantics(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        # Verifiable mismatch must be rejected
        with self.assertRaises(EngineError) as ctx:
            self.engine.bind_session(
                adapter_id="antigravity-8766",
                provider_account_ref="google-pro-1",
                external_session_ref="conv-001",
                trust_level="L2",
                requested_model="gemini-neon",
                requested_effort="high",
                verified_model="deepseek-v4.1-flash-1017",
            )
        self.assertEqual(ctx.exception.code, "SESSION_MISMATCH")

        # L2 with unverifiable model/effort recorded as None (unknown)
        sess = self.engine.bind_session(
            adapter_id="antigravity-8766",
            provider_account_ref="google-pro-1",
            external_session_ref="conv-002",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
            verified_model=None,
            verified_effort=None,
            verification_basis="short-lived bridge session token",
            session_token="s1-short-lived-token-001",
        )
        self.assertIsNone(sess["verified_model"])
        t1 = self._new_task()
        att = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-sess-1")["attempt"]
        attached = self.engine.attach_attempt_session(
            attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], session_id=sess["session_id"]
        )
        self.assertEqual(attached["status"], "RUNNING")

        # Marking session LOST keeps attempt intact (requires reconciliation, no auto-redispatch)
        lost = self.engine.mark_session_lost(session_id=sess["session_id"], reason="disconnect")
        self.assertEqual(lost["status"], "LOST")
        self.assertEqual(self.engine.get_attempt(att["attempt_id"])["status"], "RUNNING")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)

    def test_reconciliation_cannot_turn_readonly_reviewer_into_candidate(self):
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)
        task = self._new_task()
        review = self.engine.dispatch_qa_review(actor="owner", task_id=task["task_id"],
                                                dispatch_id="qa-not-builder", target_commit_sha="a" * 40)["attempt"]
        ids = {k: review[k] for k in ("attempt_id","dispatch_id")}
        self.engine.hold_uncertain_dispatch(**ids, source="fixture")
        with self.assertRaises(EngineError) as err:
            self.engine.resolve_reconciliation(**ids, observed_status="SUBMITTED",
                                               source="owner", commit_sha="b" * 40)
        self.assertEqual(err.exception.code, "FORBIDDEN_ROLE_TRANSITION")
        self.assertEqual(self.engine.get_attempt(ids["attempt_id"])["status"], "RECONCILING")
        self.assertIsNone(self.engine.get_task(task["task_id"])["verified_attempt_id"])

    def test_reopen_cannot_resurrect_any_invalidated_candidate(self):
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)
        tid = self._new_task()["task_id"]
        for idx, sha in enumerate(("a" * 40,"b" * 40)):
            att = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id=f"dev-{idx}")["attempt"]
            self.engine.receive_client_report(task_id=tid, attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"], report_id="submit", event_type="SUBMITTED", commit_sha=sha)
            self.engine.record_verification(actor="verifier", task_id=tid, attempt_id=att["attempt_id"],
                commit_sha=sha, verify_cmd_id="test_resource_filters", exit_code=0, evidence_ref="fixture")
            self.engine.reopen_verified_task(actor="owner", task_id=tid, reason="requires new candidate",
                attempt_id=att["attempt_id"], commit_sha=sha)
        last = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id="dev-again")["attempt"]
        with self.assertRaises(EngineError) as err:
            self.engine.receive_client_report(task_id=tid, attempt_id=last["attempt_id"],
                dispatch_id=last["dispatch_id"], report_id="old-candidate", event_type="SUBMITTED", commit_sha="a" * 40)
        self.assertEqual(err.exception.code, "INVALID_CANDIDATE")
        self.assertIsNone(self.engine.get_task(tid)["verified_attempt_id"])

    def test_verifier_and_owner_approval_lifecycle_and_stale_approval_rejection(self) -> None:
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t1 = self._new_task()
        att1 = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-ver-1")["attempt"]
        sha1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        self.engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            report_id="rep-ver-1",
            event_type="SUBMITTED",
            commit_sha=sha1,
        )

        # Non-verifier cannot record verification
        with self.assertRaises(EngineError) as ctx:
            self.engine.record_verification(
                actor="client",
                task_id=t1["task_id"],
                attempt_id=att1["attempt_id"],
                commit_sha=sha1,
                verify_cmd_id="test_resource_filters",
                exit_code=0,
                evidence_ref="logs/v1.log",
            )
        self.assertEqual(ctx.exception.code, "FORBIDDEN_ROLE_TRANSITION")

        # Verifier failure -> attempt FAILED, task remains OPEN, slot released
        failed = self.engine.record_verification(
            actor="verifier",
            task_id=t1["task_id"],
            attempt_id=att1["attempt_id"],
            commit_sha=sha1,
            verify_cmd_id="test_resource_filters",
            exit_code=1,
            evidence_ref="logs/v1_fail.log",
            log_summary="1 test failed",
        )
        self.assertEqual(failed["attempt"]["status"], "FAILED")
        self.assertEqual(failed["task"]["status"], "OPEN")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)

        # Owner cannot merge before VERIFIED
        with self.assertRaises(EngineError) as ctx:
            self.engine.approve_merge(
                actor="owner",
                task_id=t1["task_id"],
                attempt_id=att1["attempt_id"],
                commit_sha=sha1,
                evidence_ref="logs/v1_fail.log",
                merged_sha="cccccccccccccccccccccccccccccccccccccccc",
            )
        self.assertEqual(ctx.exception.code, "TASK_NOT_VERIFIED")

        # Second attempt passes verification
        att2 = self.engine.dispatch_attempt(actor="owner", task_id=t1["task_id"], dispatch_id="disp-ver-2")["attempt"]
        sha2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        self.engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            report_id="rep-ver-2",
            event_type="SUBMITTED",
            commit_sha=sha2,
        )
        passed = self.engine.record_verification(
            actor="verifier",
            task_id=t1["task_id"],
            attempt_id=att2["attempt_id"],
            commit_sha=sha2,
            verify_cmd_id="test_resource_filters",
            exit_code=0,
            evidence_ref="logs/v2_pass.log",
            log_summary="11 tests OK",
        )
        self.assertEqual(passed["attempt"]["status"], "VERIFIED")
        self.assertEqual(passed["task"]["status"], "VERIFIED")

        # Stale SHA / stale evidence rejected
        with self.assertRaises(EngineError) as ctx:
            self.engine.approve_merge(
                actor="owner",
                task_id=t1["task_id"],
                attempt_id=att2["attempt_id"],
                commit_sha=sha1,
                evidence_ref="logs/v2_pass.log",
                merged_sha="dddddddddddddddddddddddddddddddddddddddd",
            )
        self.assertEqual(ctx.exception.code, "STALE_APPROVAL")

        # A deterministic verifier alone cannot replace independent QA.
        with self.assertRaises(EngineError) as ctx:
            self.engine.approve_merge(actor="owner", task_id=t1["task_id"], attempt_id=att2["attempt_id"],
                                      commit_sha=sha2, evidence_ref="logs/v2_pass.log", merged_sha="d" * 40)
        self.assertEqual(ctx.exception.code, "QA_REQUIRED")

    def test_8770_hub_v1_engine_routes_enforce_auth_csrf_and_owner_gate(self) -> None:
        origin = "http://127.0.0.1:8770"
        owner_tok = "owner-secret-token-" + "x" * 24
        bridge_tok = "bridge-secret-token-" + "y" * 24
        state = self.root / "hub_state"
        boot = self.root / "hub_boot"
        neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=neon), base_url="http://127.0.0.1:8766") as c:
                return await c.request(req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content)

        hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": neon.state.tokens["leader"]},
            state_dir=state,
            bootstrap_dir=boot,
            require_default_leader=False,
            owner_token=owner_tok,
        )
        hub = TestClient(hub_app, base_url=origin)
        self.addCleanup(hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

        # Unauthenticated request rejected
        self.assertEqual(hub.get("/api/v1/engine/tasks").status_code, 401)

        # Same-origin OTP login
        code = "s1-hub-otp-code-0001"
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (boot / f"{digest}.json").write_text(json.dumps({"role": "leader", "expires_at": time.time() + 120}), encoding="utf-8")
        login = hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": origin})
        self.assertEqual(login.status_code, 200)
        csrf = login.json()["csrf_token"]
        sess_headers = {"Origin": origin, "X-CSRF-Token": csrf}

        # Missing CSRF rejected
        self.assertEqual(hub.post("/api/v1/engine/tasks", json={"objective": "no csrf"}, headers={"Origin": origin}).status_code, 403)

        # Create task via authenticated session
        created = hub.post("/api/v1/engine/tasks", json={"objective": "8770 v1 task"}, headers=sess_headers)
        self.assertEqual(created.status_code, 201, created.text)
        tid = created.json()["task_id"]

        # Dispatch blocked while gemini pool is UNKNOWN
        blocked = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess_headers, "Idempotency-Key": "s1-hub-disp-0001"},
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "QUOTA_UNKNOWN")

        # Web session cannot grant Owner override; wrong Owner token rejected; valid Owner token succeeds
        ov_body = {"reason": "manual Stage 1", "account_ref": "google-pro-1", "pool_id": "gemini", "task_id": tid}
        self.assertEqual(hub.post("/api/v1/engine/overrides", json=ov_body, headers=sess_headers).status_code, 403)
        self.assertEqual(
            hub.post("/api/v1/engine/overrides", json=ov_body, headers={"Origin": origin, "Authorization": f"Bearer {bridge_tok}"}).status_code,
            403,
        )
        ov_res = hub.post(
            "/api/v1/engine/overrides",
            json=ov_body,
            headers={"Origin": origin, "Authorization": f"Bearer {owner_tok}"},
        )
        self.assertEqual(ov_res.status_code, 201, ov_res.text)
        override_id = ov_res.json()["override_id"]

        # Dispatch succeeds using Owner override
        ok = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon", "override_id": override_id},
            headers={**sess_headers, "Idempotency-Key": "s1-hub-disp-0002"},
        )
        self.assertEqual(ok.status_code, 201, ok.text)
        att = ok.json()["attempt"]

        # Client report attempting VERIFIED via HTTP is rejected with 403
        forbid = hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": tid,
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-http-forbid",
                "event_type": "VERIFIED",
            },
            headers={"Origin": origin, "Authorization": f"Bearer {bridge_tok}"},
        )
        self.assertEqual(forbid.status_code, 403)
        self.assertEqual(forbid.json()["code"], "AUTH_FAILED")


if __name__ == "__main__":
    unittest.main()
