import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from routing import Model, Quota, Request, Session, preview, quota_alert

class PilotTest(unittest.TestCase):
    def setUp(self):
        self.req = Request("builder", "demo", "task")
        self.session = Session("s1", "demo", "task", "neon", "medium")
        self.ctx = {
            "defaults": {"builder": ("neon", "medium")},
            "catalog": {"neon": Model(frozenset({"medium"}), True, True),
                        "claude": Model(frozenset({"medium"}), True, True, True)},
            "quotas": {m: Quota(25, "sample") for m in ("neon", "claude")},
            "sessions": (self.session,),
        }

    def get(self, req=None, **overrides):
        return preview(req or self.req, **(self.ctx | overrides))

    def test_auto_reuses_matching_task_only(self):
        self.assertEqual(self.get().session_id, "s1")
        for change in ({"task":"next"}, {"project":"other"}):
            self.assertEqual(self.get(replace(self.req, **change)).kind, "new")

    def test_explicit_new_and_reuse(self):
        self.assertEqual(self.get(replace(self.req, mode="new")).kind, "new")
        self.assertEqual(self.get(replace(self.req, mode="reuse")).reason, "SESSION_REQUIRED")
        self.assertEqual(self.get(replace(self.req, mode="reuse", session_id="bad")).reason,
                         "SESSION_NOT_COMPATIBLE")

    def test_unsupported_capability(self):
        self.assertEqual(self.get(replace(self.req, effort="high")).reason, "EFFORT_UNSUPPORTED")
        catalog = {"neon": Model(frozenset({"medium"}), False, True)}
        self.assertEqual(self.get(replace(self.req, mode="new"), catalog=catalog).reason,
                         "NEW_UNSUPPORTED")

    def test_role_change_does_not_bypass_approval(self):
        defaults = {"builder": ("claude", "medium")}
        self.assertEqual(self.get(defaults=defaults).reason, "APPROVAL_PENDING")
        self.assertEqual(self.get(defaults=defaults, owner_approved=True).model, "claude")

    def test_unknown_empty_and_expired_quota(self):
        for item, reason in ((Quota(None,""), "QUOTA_UNKNOWN"), (Quota(0,"sample"),"QUOTA_EXHAUSTED"),
                (Quota(45,"sample",stale=True),"QUOTA_UNKNOWN"),
                (Quota(45,"sample",datetime.now(timezone.utc)-timedelta(seconds=1)), "QUOTA_UNKNOWN")):
            with self.subTest(item=item):
                self.assertEqual(self.get(quotas={"neon": item}).reason, reason)

    def test_no_invented_default_effort_after_model_override(self):
        self.assertEqual(self.get(replace(self.req, model="claude")).reason, "EFFORT_UNSUPPORTED")

    def test_quota_alert_crosses_threshold_once(self):
        a,b,c = Quota(20,"sample"),Quota(10,"sample"),Quota(0,"sample")
        self.assertEqual(quota_alert(a,b),"QUOTA_LOW")
        self.assertIsNone(quota_alert(b,c))
        self.assertEqual(quota_alert(c,a),"QUOTA_RECOVERED")
        self.assertIsNone(quota_alert(c,Quota(None,"")))

if __name__ == "__main__":
    unittest.main()
