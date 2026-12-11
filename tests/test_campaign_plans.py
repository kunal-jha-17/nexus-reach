"""
Step 3 of the MSP vs machine-shop test: each campaign has its own daily send plan, so both tests
send every day. The old single plan keeps working.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402

import db  # noqa: E402
import outreach  # noqa: E402

TOMORROW = lambda: datetime.now(timezone.utc) + timedelta(days=1)   # noqa: E731


class PlanBase(ApiBase):
    def setUp(self):
        super().setUp()
        db.set_settings({"warmup_enabled": False, "email_send_delay_seconds": 0, "email_daily_limit": 10})
        self._smtp = mock.patch.object(outreach, "smtp_configured", return_value=True)
        self._smtp.start()
        self.addCleanup(self._smtp.stop)

    def plan(self, campaign, count=20, days=5):
        return outreach.make_send_plan(count, "daily", days, campaign)

    def run_due(self, now=None):
        """What the scheduler does each minute: start the first due plan and mark it ran."""
        due = outreach.daily_send_due(now=now)
        if due:
            outreach.mark_plan_ran(due["plan_day"], due["campaign"])
        return due


class TestPerCampaignPlans(PlanBase):
    def test_two_campaigns_both_run_once_a_day(self):
        self.plan("test-msp", 20)
        self.plan("test-shops", 25)
        first, second, third = self.run_due(), self.run_due(), self.run_due()
        self.assertEqual({first["campaign"], second["campaign"]}, {"test-msp", "test-shops"})
        self.assertEqual({first["max"], second["max"]}, {20, 25})
        self.assertIsNone(third)                                   # each at most once today
        tomorrow = [self.run_due(TOMORROW()), self.run_due(TOMORROW()), self.run_due(TOMORROW())]
        self.assertEqual(sorted(d["campaign"] for d in tomorrow if d), ["test-msp", "test-shops"])
        plans = db.get_settings()["send_plans"]
        self.assertEqual((plans["test-msp"]["runs"], plans["test-shops"]["runs"]), (2, 2))

    def test_the_daily_limit_covers_all_plans_together(self):
        r1, r2 = self.plan("test-msp", 20), self.plan("test-shops", 25)
        self.assertTrue(r1["raised_limit"] and r2["raised_limit"])
        self.assertEqual(db.get_settings()["email_daily_limit"], 45)
        self.plan("test-msp", 10)                                   # replacing a plan never lowers the limit
        self.assertEqual(db.get_settings()["email_daily_limit"], 45)
        self.assertEqual(db.get_settings()["send_plans"]["test-msp"]["count"], 10)

    def test_stop_one_or_all(self):
        self.plan("test-msp")
        self.plan("test-shops")
        r = self.client.delete("/api/send-plan?campaign=test-msp")
        self.assertFalse(r.get_json()["plan"]["active"])
        plans = db.get_settings()["send_plans"]
        self.assertEqual((plans["test-msp"]["active"], plans["test-shops"]["active"]), (False, True))
        self.assertEqual(self.run_due()["campaign"], "test-shops")
        self.plan("test-msp")
        self.client.delete("/api/send-plan")                        # no campaign: every plan stops
        self.assertFalse(any(p["active"] for p in db.get_settings()["send_plans"].values()))
        self.assertIsNone(outreach.daily_send_due(now=TOMORROW()))

    def test_an_old_single_plan_keeps_working(self):
        today = outreach._local_day(db.get_settings())
        old = {"count": 7, "days": 3, "campaign": "legacy", "only_fit": False, "start_day": today.isoformat(),
               "until_day": (today + timedelta(days=2)).isoformat(), "last_day": "", "runs": 0, "active": True}
        db.set_settings({"send_plan": old, "send_plans": {}})
        self.assertIn("legacy", outreach.send_plans_status())
        due = self.run_due()
        self.assertEqual((due["campaign"], due["max"]), ("legacy", 7))
        self.assertEqual(db.get_settings()["send_plans"]["legacy"]["runs"], 1)
        self.plan("test-msp")                                       # adding another keeps the old one
        self.assertEqual(set(outreach.send_plans_status()), {"legacy", "test-msp"})

    def test_finished_plans_switch_off(self):
        self.plan("test-msp", days=1)
        self.plan("test-shops", days=3)
        self.run_due(), self.run_due()
        later = datetime.now(timezone.utc) + timedelta(days=2)
        self.assertEqual(self.run_due(later)["campaign"], "test-shops")
        self.assertFalse(db.get_settings()["send_plans"]["test-msp"]["active"])

    def test_email_status_lists_every_plan(self):
        self.plan("test-msp")
        self.plan("test-shops")
        st = self.client.get("/api/email-status").get_json()
        self.assertEqual(set(st["plans"]), {"test-msp", "test-shops"})
        self.assertEqual(st["plan"]["campaign"], "test-shops")      # the last one, as the old screen expects


class TestKeyLimitGuardCountsAllPlans(PlanBase):
    def test_a_key_cant_stack_plans_past_the_limit(self):
        import time
        import accounts
        with mock.patch.dict(os.environ, {"ARTEMIS_API_ENABLED": "true"}):
            secret = self.client.post("/api/auth/2fa/setup").get_json()["secret"]
            self.client.post("/api/auth/2fa/enable", json={"code": accounts._totp_at(secret, time.time())})
            key = self.client.post("/api/keys", json={"password": "correct horse",
                                                       "code": accounts._totp_at(secret, time.time())}).get_json()["secret"]
            bare = self.appmod.test_client()
            call = lambda b: bare.post("/api/send-plan", json=b, headers={"Authorization": f"Bearer {key}"})  # noqa: E731
            with mock.patch.object(outreach, "daily_send_due", return_value=None):
                self.assertEqual(call({"count": 6, "mode": "daily", "days": 2, "campaign": "a"}).status_code, 200)
                r = call({"count": 6, "mode": "daily", "days": 2, "campaign": "b"})          # 6 + 6 > 10
                self.assertEqual((r.status_code, r.get_json()["code"]), (400, "limit_change_not_allowed"))
                self.assertEqual(call({"count": 4, "mode": "daily", "days": 2, "campaign": "b"}).status_code, 200)
                self.assertEqual(call({"count": 6, "mode": "daily", "days": 2, "campaign": "a"}).status_code, 200)  # replaces a
        self.assertEqual(db.get_settings()["email_daily_limit"], 10)


if __name__ == "__main__":
    unittest.main()
