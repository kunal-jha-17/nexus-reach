"""
Steps 5 and 6 of the MSP vs machine-shop test: the side-by-side scoreboard with its verdict
rules, and the bounce stop per campaign for campaigns on their own inboxes.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402
from test_phase2 import EXTRA, FakeCtx, SmtpBase  # noqa: E402

import db  # noqa: E402
import outreach  # noqa: E402


def fill(campaign, sent, bounced=0, replied=0, positive=0, booked=0, held=0, offset=0):
    """`sent` contacted leads in a campaign, with the given counts of each outcome."""
    if not db.get_campaign(campaign):
        db.create_campaign(campaign)
    with db.batch():
        for i in range(sent):
            lid, _ = db.upsert_lead({"business_name": f"{campaign} {offset + i}",
                                     "email": f"l{offset + i}@{campaign}{offset + i}.example"}, campaign=campaign)
            f = {"send_status": "sent", "sent_at": "2026-12-01T10:00:00+00:00", "stage": "contacted"}
            if i < replied:
                f["stage"] = "replied"
                if i < positive:
                    f["reply_category"] = "interested"
            if i < booked:
                f["meeting_status"] = "held" if i < held else "booked"
            db.update_lead(lid, f)
            if i < replied:
                db.add_event(lid, "reply", "{}")
            if sent - bounced <= i:
                db.add_event(lid, "bounced", "")


class TestScoreboard(ApiBase):
    def report(self, *names, target=400):
        r = self.client.get(f"/api/experiment?campaigns={','.join(names)}&target={target}")
        self.assertEqual(r.status_code, 200)
        return {row["campaign"]: row for row in r.get_json()["rows"]}

    def test_working(self):
        fill("test-msp", 400, replied=6, positive=3, booked=2, held=1)
        r = self.report("test-msp")["test-msp"]
        self.assertEqual((r["delivered"], r["replied"], r["booked"], r["held"]), (400, 6, 2, 1))
        self.assertEqual(r["verdict"], "working: run the calls")
        self.assertEqual((r["reply_rate"], r["positive_rate"], r["booked_per_400"], r["progress"]), (1.5, 0.75, 2.0, 100))

    def test_running(self):
        fill("test-shops", 300, replied=2)
        r = self.report("test-shops")["test-shops"]
        self.assertEqual(r["verdict"], "running: 300 of 400 delivered")
        self.assertEqual(r["progress"], 75)

    def test_bounce_stop(self):
        fill("test-shops", 50, bounced=4)
        r = self.report("test-shops")["test-shops"]
        self.assertEqual((r["bounced"], r["bounce_rate"]), (4, 8.0))
        self.assertEqual(r["verdict"], "stop: bounces over 3% -- clean the list")

    def test_per_delivered_not_per_sent(self):
        fill("test-msp", 410, bounced=10, replied=8, booked=4)
        r = self.report("test-msp")["test-msp"]
        self.assertEqual(r["delivered"], 400)
        self.assertEqual(r["booked_per_400"], 4.0)                 # 400 * 4 / 400, not / 410

    def test_other_verdicts(self):
        fill("quiet", 400, replied=3)
        self.assertTrue(self.report("quiet")["quiet"]["verdict"].startswith("fix deliverability"))
        fill("no-calls", 400, replied=10, booked=1)
        self.assertTrue(self.report("no-calls")["no-calls"]["verdict"].startswith("change one thing"))
        fill("dead-segment", 800, replied=10, booked=1)
        self.assertTrue(self.report("dead-segment")["dead-segment"]["verdict"].startswith("stop this segment"))

    def test_side_by_side_and_limits(self):
        fill("test-msp", 10)
        fill("test-shops", 20, offset=100)
        rows = self.client.get("/api/experiment?campaigns=test-msp,test-shops,test-msp").get_json()["rows"]
        self.assertEqual([r["campaign"] for r in rows], ["test-msp", "test-shops"])
        self.assertEqual(self.client.get("/api/experiment").get_json()["rows"], [])
        self.assertEqual(self.client.get("/api/experiment?campaigns=x&target=abc").get_json()["target"], 400)


class TestBounceStopPerCampaign(SmtpBase):
    def with_inboxes(self):
        import userctx
        user = dict(userctx.get_user() or {"id": 1, "is_admin": True})
        user["secrets"] = dict(user.get("secrets") or {}, INBOXES=EXTRA)
        return mock.patch.object(userctx, "get_user", return_value=user)

    def sent_events(self, campaign, n, bounced, offset):
        fill(campaign, n, bounced=bounced, offset=offset)
        for lid in db.select_ids({"campaign": campaign}):
            db.add_event(lid, "email_sent", "{}")

    def test_a_bad_list_pauses_only_its_own_pinned_campaign(self):
        db.set_settings({"max_bounce_rate": 3, "email_daily_limit": 500})
        with self.with_inboxes():
            self.sent_events("test-shops", 50, 10, 0)                # 20% bounces
            self.sent_events("test-msp", 60, 0, 1000)
            db.save_campaign("test-shops", {"inbox_ids": ["ib3"]})
            db.save_campaign("test-msp", {"inbox_ids": ["ib2"]})
            settings = db.get_settings()
            self.assertIn("test-shops: Paused", outreach.too_many_bounces(settings, "test-shops"))
            self.assertEqual(outreach.too_many_bounces(settings, "test-msp"), "")
            ids = []
            for i in range(2):
                lid, _ = db.upsert_lead({"business_name": f"New msp {i}", "email": f"n{i}@newmsp{i}.example"},
                                        campaign="test-msp")
                db.update_lead(lid, {"message": "Subject: Hi\n\nHello"})
                ids.append(lid)
            msg = outreach.run_send_bulk(FakeCtx(), {"campaign": "test-msp"})
            self.assertTrue(msg.startswith("2 sent"), msg)
            with self.assertRaises(outreach.SendError):
                outreach.run_send_bulk(FakeCtx(), {"campaign": "test-shops"})

    def test_unpinned_campaigns_and_all_campaigns_keep_the_account_wide_check(self):
        db.set_settings({"max_bounce_rate": 3})
        self.sent_events("test-shops", 50, 10, 0)
        self.sent_events("test-msp", 60, 0, 1000)
        settings = db.get_settings()
        self.assertIn("Paused", outreach.too_many_bounces(settings, "test-msp"))   # shared mailbox: everything counts
        self.assertIn("Paused", outreach.too_many_bounces(settings))
        self.assertFalse(outreach.too_many_bounces(settings).startswith("test-"))


if __name__ == "__main__":
    unittest.main()
