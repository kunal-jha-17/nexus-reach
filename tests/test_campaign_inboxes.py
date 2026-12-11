"""
Step 2 of the MSP vs machine-shop test: a campaign can be pinned to its own sending inboxes, so
one campaign's list can't hurt the other's sender reputation and results don't mix.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from test_phase2 import EXTRA, FakeCtx, FakeSMTP, SmtpBase  # noqa: E402

import db  # noqa: E402
import outreach  # noqa: E402


class PinBase(SmtpBase):
    def with_inboxes(self, boxes=EXTRA):
        import userctx
        user = dict(userctx.get_user() or {"id": 1, "is_admin": True})
        user["secrets"] = dict(user.get("secrets") or {}, INBOXES=boxes)
        return mock.patch.object(userctx, "get_user", return_value=user)

    def campaign_leads(self, camp, n, start=0):
        db.create_campaign(camp) if not db.get_campaign(camp) else None
        ids = []
        for i in range(start, start + n):
            lid, _ = db.upsert_lead({"business_name": f"{camp} {i}", "email": f"x{i}@{camp}{i}.example"}, campaign=camp)
            db.update_lead(lid, {"message": f"Subject: Hi {i}\n\nHello"})
            ids.append(lid)
        return ids

    def hosts(self):
        return [h for h, _, _ in FakeSMTP.sent]


class TestPinnedInboxes(PinBase):
    def test_a_pinned_campaign_only_sends_from_its_inbox(self):
        db.set_settings({"email_daily_limit": 10})              # main has far more room than ib2 (3)
        with self.with_inboxes():
            self.campaign_leads("test-msp", 5)
            c = db.save_campaign("test-msp", {"inbox_ids": ["ib2", "nonsense"]})
            self.assertEqual(c["inbox_ids"], ["ib2"])           # unknown ids are dropped
            msg = outreach.run_send_bulk(FakeCtx(), {"campaign": "test-msp"})
        self.assertEqual(set(self.hosts()), {"smtp.second.example"})
        self.assertEqual(len(self.hosts()), 3)                  # ib2's limit, then it stops
        self.assertTrue(msg.startswith("3 sent"), msg)

    def test_a_full_pinned_inbox_gives_the_campaign_message_and_leaves_others_alone(self):
        with self.with_inboxes():
            ids = self.campaign_leads("test-shops", 4)
            db.save_campaign("test-shops", {"inbox_ids": ["ib3"]})
            for lid in ids[:3]:
                outreach.send_lead_email(lid)
            with self.assertRaises(outreach.CampaignFull) as e:
                outreach.send_lead_email(ids[3])
        self.assertIn("This campaign's inboxes have reached today's limit", str(e.exception))
        self.assertEqual(e.exception.code, 429)
        self.assertEqual(set(self.hosts()), {"smtp.third.example"})

    def test_an_all_campaigns_run_skips_only_the_full_campaign(self):
        db.set_settings({"email_daily_limit": 10})
        with self.with_inboxes():
            self.campaign_leads("test-shops", 5)
            self.campaign_leads("test-msp", 4, start=100)
            db.save_campaign("test-shops", {"inbox_ids": ["ib3"]})      # 3 a day
            msg = outreach.run_send_bulk(FakeCtx(), {})
        shops = [m for _, _, m in FakeSMTP.sent if m["From"] == "three@third.example"]
        self.assertEqual(len(shops), 3)
        self.assertEqual(len(self.hosts()), 7)                  # 3 shops (its inbox full) + all 4 msp
        self.assertTrue(msg.startswith("7 sent"), msg)

    def test_an_unpinned_campaign_behaves_as_before(self):
        db.set_settings({"email_daily_limit": 3})
        with self.with_inboxes():
            self.campaign_leads("plain", 9)
            msg = outreach.run_send_bulk(FakeCtx(), {"campaign": "plain"})
        self.assertEqual(msg, "9 sent, 0 failed, 0 skipped")
        self.assertEqual(set(self.hosts()), {"smtp.main.example", "smtp.second.example", "smtp.third.example"})

    def test_deleting_an_inbox_unpins_it(self):
        with self.with_inboxes():
            self.campaign_leads("test-msp", 1)
            db.save_campaign("test-msp", {"inbox_ids": ["ib2", "ib3"]})
        db.drop_inbox_from_campaigns("ib2")
        self.assertEqual(db.get_campaign("test-msp")["inbox_ids"], ["ib3"])
        db.drop_inbox_from_campaigns("ib3")
        self.assertIsNone(db.get_campaign("test-msp")["inbox_ids"])

    def test_a_campaign_whose_inboxes_are_gone_says_so(self):
        with self.with_inboxes():
            ids = self.campaign_leads("test-msp", 1)
            db.save_campaign("test-msp", {"inbox_ids": ["ib2"]})
        with self.with_inboxes(EXTRA[1:]):                      # ib2 removed without the clean-up
            with self.assertRaises(outreach.CampaignFull) as e:
                outreach.send_lead_email(ids[0])
        self.assertIn("pick them again", str(e.exception))
        self.assertEqual(FakeSMTP.sent, [])

    def test_campaign_capacity(self):
        db.set_settings({"email_daily_limit": 10})
        with self.with_inboxes():
            self.assertEqual(outreach.total_daily_limit(allowed=["ib2", "ib3"]), 6)
            self.assertEqual(outreach.total_daily_limit(), 16)


if __name__ == "__main__":
    unittest.main()
