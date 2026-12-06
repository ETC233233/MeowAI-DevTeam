"""Tests for the P0 organisation model (contract section 2)."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from meowteam.org import FORBIDDEN_STATUS_SOURCES, STATUSES, OrgStore


class OrgStoreTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "org.sqlite3"
        self.store = OrgStore(self.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def add_member(self, member_id="neon-1", **overrides):
        payload = dict(
            member_id=member_id,
            name="Neon",
            model="deepseek-v3",
            provider="deepseek",
            group_id="gemini",
            role="member",
        )
        payload.update(overrides)
        return self.store.upsert_member(**payload)


class ApiSignatureTests(OrgStoreTestBase):
    def test_constants_match_contract(self):
        self.assertEqual(
            STATUSES,
            ("ONLINE", "IDLE", "BUSY", "SLEEPING", "OFFLINE", "ERROR", "NEEDS_APPROVAL"),
        )
        self.assertEqual(FORBIDDEN_STATUS_SOURCES, ("port", "ping", "tcp"))

    def test_public_methods_exist(self):
        for name in (
            "upsert_group",
            "list_groups",
            "upsert_member",
            "get_member",
            "list_members",
            "set_status",
            "tree",
            "close",
        ):
            self.assertTrue(callable(getattr(self.store, name)), name)

    def test_upsert_accepts_positional_arguments(self):
        # unified.py calls these positionally, so positional order must work.
        group = self.store.upsert_group("gemini", "Gemini")
        self.assertEqual(group["group_id"], "gemini")
        member = self.store.upsert_member(
            "neon-1", "Neon", "deepseek-v3", "deepseek", "gemini", "member"
        )
        self.assertEqual(member["member_id"], "neon-1")

    def test_create_accepts_keyword_arguments_only(self):
        member = self.store.upsert_member(
            member_id="kw-1",
            name="Keyword",
            model="m",
            provider="p",
            group_id="g",
            role="member",
        )
        self.assertEqual(member["member_id"], "kw-1")


class GroupTests(OrgStoreTestBase):
    def test_upsert_group_and_list(self):
        self.store.upsert_group(group_id="root", name="Root Group")
        self.store.upsert_group(group_id="child", name="Child", parent_id="root", budget_cny=5.5)
        groups = {g["group_id"]: g for g in self.store.list_groups()}
        self.assertEqual(set(groups), {"root", "child"})
        self.assertEqual(groups["child"]["parent_id"], "root")
        self.assertAlmostEqual(groups["child"]["budget_cny"], 5.5)

    def test_upsert_group_is_idempotent(self):
        first = self.store.upsert_group(group_id="g", name="One")
        second = self.store.upsert_group(group_id="g", name="Two")
        self.assertEqual(first["created_at"], second["created_at"])
        self.assertEqual(second["name"], "Two")
        self.assertEqual(len(self.store.list_groups()), 1)

    def test_unknown_parent_rejected(self):
        with self.assertRaises(ValueError):
            self.store.upsert_group(group_id="g", name="G", parent_id="missing")

    def test_self_parent_rejected(self):
        with self.assertRaises(ValueError):
            self.store.upsert_group(group_id="g", name="G", parent_id="g")

    def test_negative_budget_rejected(self):
        with self.assertRaises(ValueError):
            self.store.upsert_group(group_id="g", name="G", budget_cny=-1)

    def test_cycle_rejected(self):
        self.store.upsert_group(group_id="a", name="A")
        self.store.upsert_group(group_id="b", name="B", parent_id="a")
        with self.assertRaises(ValueError):
            self.store.upsert_group(group_id="a", name="A", parent_id="b")


class MemberTests(OrgStoreTestBase):
    def test_upsert_and_get_member(self):
        member = self.add_member(
            capabilities=["python", "sqlite"],
            permissions=["read"],
            duties="额度门禁",
            client_kind="cli",
            client_endpoint="http://127.0.0.1:1",
            session_id="s-1",
            pool_id="deepseek",
        )
        self.assertEqual(member["capabilities"], ["python", "sqlite"])
        self.assertEqual(member["permissions"], ["read"])
        self.assertEqual(member["duties"], "额度门禁")
        self.assertEqual(member["pool_id"], "deepseek")
        stored = self.store.get_member("neon-1")
        self.assertEqual(stored, member)

    def test_default_status_is_offline(self):
        member = self.add_member()
        self.assertEqual(member["status"], "OFFLINE")
        self.assertIsNone(member["status_source"])
        self.assertIsNone(member["status_at"])
        self.assertIsNone(member["current_task"])

    def test_get_member_missing_returns_none(self):
        self.assertIsNone(self.store.get_member("nobody"))

    def test_member_auto_creates_missing_group(self):
        self.add_member(group_id="fresh-group")
        self.assertIn("fresh-group", [g["group_id"] for g in self.store.list_groups()])

    def test_list_members_filters_by_group(self):
        self.add_member("a-1", group_id="ga")
        self.add_member("b-1", group_id="gb")
        self.assertEqual([m["member_id"] for m in self.store.list_members("ga")], ["a-1"])
        self.assertEqual(len(self.store.list_members()), 2)

    def test_upsert_member_is_idempotent(self):
        first = self.add_member()
        second = self.add_member()
        mutable = ("updated_at",)
        self.assertEqual(
            {k: v for k, v in first.items() if k not in mutable},
            {k: v for k, v in second.items() if k not in mutable},
        )
        self.assertEqual(len(self.store.list_members()), 1)

    def test_invalid_default_status_rejected(self):
        with self.assertRaises(ValueError):
            self.add_member(status="ONLINE_FOREVER")

    def test_empty_member_id_rejected(self):
        with self.assertRaises(ValueError):
            self.add_member("")

    def test_bad_capabilities_rejected(self):
        with self.assertRaises(ValueError):
            self.add_member(capabilities=[1, 2])


class StatusTests(OrgStoreTestBase):
    def test_set_status_updates_fields(self):
        self.add_member()
        member = self.store.set_status("neon-1", "BUSY", source="cli", observed_at=1234.0)
        self.assertEqual(member["status"], "BUSY")
        self.assertEqual(member["status_source"], "cli")
        self.assertAlmostEqual(member["status_at"], 1234.0)

    def test_set_status_source_is_lowercased(self):
        self.add_member()
        member = self.store.set_status("neon-1", "ONLINE", source="Heartbeat")
        self.assertEqual(member["status_source"], "heartbeat")

    def test_forbidden_sources_rejected_and_status_untouched(self):
        self.add_member()
        self.store.set_status("neon-1", "ONLINE", source="cli")
        for source in FORBIDDEN_STATUS_SOURCES:
            with self.assertRaises(ValueError) as ctx:
                self.store.set_status("neon-1", "ONLINE", source=source)
            self.assertEqual(str(ctx.exception), "status source not acceptable")
            self.assertEqual(self.store.get_member("neon-1")["status"], "ONLINE")

    def test_forbidden_source_mixed_case_rejected(self):
        self.add_member()
        with self.assertRaises(ValueError):
            self.store.set_status("neon-1", "ONLINE", source="Port")

    def test_empty_source_rejected(self):
        self.add_member()
        with self.assertRaises(ValueError):
            self.store.set_status("neon-1", "ONLINE", source="  ")

    def test_invalid_status_rejected(self):
        self.add_member()
        with self.assertRaises(ValueError):
            self.store.set_status("neon-1", "DREAMING", source="cli")
        self.assertEqual(self.store.get_member("neon-1")["status"], "OFFLINE")

    def test_unknown_member_raises_keyerror(self):
        with self.assertRaises(KeyError):
            self.store.set_status("ghost", "ONLINE", source="cli")

    def test_upsert_default_status_overrides_observation(self):
        self.add_member()
        self.store.set_status("neon-1", "BUSY", source="cli", observed_at=99.0)
        member = self.add_member()  # no status kwarg -> OFFLINE would clobber
        self.assertEqual(member["status"], "OFFLINE")
        after = self.store.get_member("neon-1")
        self.assertEqual(after["status"], "OFFLINE")
        self.assertEqual(after["status_source"], "upsert")


class TreeTests(OrgStoreTestBase):
    def test_tree_nests_children_and_members(self):
        self.store.upsert_group(group_id="root", name="Root")
        self.store.upsert_group(group_id="child", name="Child", parent_id="root")
        self.store.upsert_group(group_id="isolated", name="Isolated")
        self.add_member("root-member", group_id="root")
        self.add_member("child-member", group_id="child")
        tree = self.store.tree()
        roots = {g["group_id"]: g for g in tree["groups"]}
        self.assertEqual(set(roots), {"root", "isolated"})
        self.assertEqual([m["member_id"] for m in roots["root"]["members"]], ["root-member"])
        self.assertEqual([g["group_id"] for g in roots["root"]["children"]], ["child"])
        child = roots["root"]["children"][0]
        self.assertEqual(child["parent_id"], "root")
        self.assertEqual([m["member_id"] for m in child["members"]], ["child-member"])
        self.assertEqual(roots["isolated"]["children"], [])

    def test_tree_empty(self):
        self.assertEqual(self.store.tree(), {"groups": []})


class PersistenceAndConcurrencyTests(OrgStoreTestBase):
    def test_reopen_keeps_data(self):
        self.add_member()
        self.store.set_status("neon-1", "ONLINE", source="cli")
        self.store.close()
        self.store = OrgStore(self.db_path)
        member = self.store.get_member("neon-1")
        self.assertEqual(member["status"], "ONLINE")
        self.assertEqual(member["status_source"], "cli")

    def test_concurrent_upsert_is_idempotent(self):
        errors = []
        barrier = threading.Barrier(8)

        def worker(index):
            try:
                barrier.wait(timeout=10)
                self.store.upsert_member(
                    "shared-1",
                    "Shared",
                    "m",
                    "p",
                    "g",
                    "member",
                    capabilities=["a", "b"],
                )
            except BaseException as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        members = self.store.list_members()
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["member_id"], "shared-1")
        self.assertEqual(members[0]["capabilities"], ["a", "b"])
        rows = self.store._conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
        self.assertEqual(rows, 1)


if __name__ == "__main__":
    unittest.main()
