"""
Step 4 of the MSP vs machine-shop test: booked and held calls are recorded on the lead (next to
the stage, which keeps its meaning), counted per campaign.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402

import db  # noqa: E402


class TestMeetings(ApiBase):
    def lead(self, stage="replied", campaign="test-msp", sent=True):
        lid, _ = db.upsert_lead({"business_name": f"Lead {stage}", "email": f"{stage}@x{stage}.example"}, campaign=campaign)
        fields = {"stage": stage}
        if sent:
            fields.update({"send_status": "sent", "sent_at": "2026-12-01T10:00:00+00:00"})
        db.update_lead(lid, fields)
        return lid

    def meet(self, lid, **b):
        return self.client.post(f"/api/leads/{lid}/meeting", json=b)

    def test_booked_moves_a_replied_lead_to_qualified_and_logs_it(self):
        lid = self.lead("replied")
        r = self.meet(lid, status="booked", when="2026-12-15T10:30:00-05:00", note="Zoom with Dana")
        lead = r.get_json()["lead"]
        self.assertEqual((lead["meeting_status"], lead["stage"]), ("booked", "qualified"))
        self.assertEqual(lead["meeting_at"], "2026-12-15T10:30-05:00")
        ev = db.list_events(lid)[0]
        self.assertEqual(ev["kind"], "meeting_booked")
        self.assertIn("Zoom with Dana", ev["detail"])

    def test_a_time_without_a_zone_uses_the_accounts_zone(self):
        db.set_settings({"timezone": "America/New_York"})
        lid = self.lead("contacted")
        lead = self.meet(lid, status="booked", when="2026-12-15T10:30").get_json()["lead"]
        self.assertEqual(lead["meeting_at"], "2026-12-15T10:30-05:00")

    def test_never_moves_a_lead_backwards(self):
        for stage in ("won", "lost", "dead", "qualified"):
            lid = self.lead(stage)
            self.meet(lid, status="booked", when="2026-12-15T10:30:00+00:00")
            self.assertEqual(db.get_lead(lid)["stage"], stage, stage)
            self.meet(lid, status="held")
            self.assertEqual(db.get_lead(lid)["stage"], stage, stage)

    def test_held_no_show_cancelled_and_clear(self):
        lid = self.lead("replied")
        self.meet(lid, status="booked", when="2026-12-15T10:30:00+00:00")
        for st in ("held", "no_show", "cancelled"):
            self.assertEqual(self.meet(lid, status=st).get_json()["lead"]["meeting_status"], st)
        self.assertEqual(self.meet(lid, status="no-show").get_json()["lead"]["meeting_status"], "no_show")
        lead = self.meet(lid, status="").get_json()["lead"]
        self.assertEqual((lead["meeting_status"], lead["meeting_at"]), ("", None))
        self.assertEqual([e["kind"] for e in db.list_events(lid)][:2], ["meeting_cleared", "meeting_no_show"])

    def test_bad_input(self):
        lid = self.lead()
        self.assertEqual(self.meet(lid, status="maybe").status_code, 400)
        self.assertEqual(self.meet(lid, status="booked", when="next tuesday").status_code, 400)
        self.assertEqual(self.meet(99999, status="booked").status_code, 404)
        self.assertEqual(db.get_lead(lid)["meeting_status"], "")

    def test_patch_cant_set_it(self):
        lid = self.lead()
        self.client.patch(f"/api/leads/{lid}", json={"meeting_status": "held", "notes": "x"})
        self.assertEqual(db.get_lead(lid)["meeting_status"], "")

    def test_performance_counts_booked_and_held_per_campaign(self):
        a, b, c = self.lead("replied"), self.lead("contacted"), self.lead("new", campaign="test-shops")
        db.update_lead(c, {"send_status": "sent", "sent_at": "2026-12-01T10:00:00+00:00"})
        self.meet(a, status="booked", when="2026-12-15T10:30:00+00:00")
        self.meet(b, status="held")
        rows = {r["name"]: r for r in self.client.get("/api/performance").get_json()["by_campaign"]}
        self.assertEqual((rows["test-msp"]["booked"], rows["test-msp"]["held"]), (2, 1))
        self.assertEqual((rows["test-shops"]["booked"], rows["test-shops"]["held"]), (0, 0))

    def test_export_has_the_meeting_columns(self):
        head = self.client.get("/api/export.csv").data.decode().splitlines()[0]
        self.assertIn("meeting_status", head)
        self.assertIn("meeting_at", head)


if __name__ == "__main__":
    unittest.main()
