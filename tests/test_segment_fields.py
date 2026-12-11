"""
Step 1 of the MSP vs machine-shop test: job title, employee count, annual revenue and
certifications as real lead fields -- imported from Apollo-style files, filterable, judged on.
"""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402

import db  # noqa: E402
import filtering  # noqa: E402
import importer  # noqa: E402
import schema  # noqa: E402

APOLLO = ("First Name,Last Name,Title,Company,# Employees,Annual Revenue,Email,Certifications\n"
          "Dana,Reyes,Owner,Precision Parts LLC,45,\"$5,200,000\",dana@precisionparts.example,\"ISO 9001, AS9100\"\n"
          "Sam,Lee,President,Tiny Tools,11-50,$900K,sam@tinytools.example,\n"
          "Ann,Ko,CEO,Mystery Mfg,,,ann@mystery.example,\n")


class TestParseIntLoose(unittest.TestCase):
    def test_values(self):
        cases = {"1,200": 1200, "11-50": 50, "51-200": 200, "$5.2M": 5_200_000, "5.2 million": 5_200_000,
                 "$900K": 900_000, "1.5B": 1_500_000_000, "": None, "n/a": None, None: None, 45: 45, "10+": 10}
        for raw, want in cases.items():
            self.assertEqual(schema.parse_int_loose(raw), want, raw)


class TestApolloImport(ApiBase):
    def test_title_size_revenue_and_certifications_map_to_fields(self):
        mapping, _ = importer.map_headers(APOLLO.splitlines()[0].split(","))
        self.assertEqual(mapping["Title"], "contact_title")
        self.assertEqual(mapping["# Employees"], "employee_count")
        self.assertEqual(mapping["Annual Revenue"], "annual_revenue")
        self.assertEqual(mapping["Certifications"], "certifications")
        self.assertEqual(mapping["Company"], "business_name")
        importer.import_csv_bytes(APOLLO.encode(), campaign="test-shops", filename="apollo.csv")
        rows = {l["business_name"]: l for l in db.list_leads({}, limit=50)[0]}
        p = rows["Precision Parts LLC"]
        self.assertEqual((p["contact_title"], p["employee_count"], p["annual_revenue"], p["certifications"]),
                         ("Owner", 45, 5_200_000, "ISO 9001, AS9100"))
        self.assertNotIn("Owner", p["notes"])
        self.assertNotIn("Employees", p["notes"])
        self.assertEqual((rows["Tiny Tools"]["employee_count"], rows["Tiny Tools"]["annual_revenue"]), (50, 900_000))
        self.assertIsNone(rows["Mystery Mfg"]["employee_count"])

    def test_filters_keep_unknowns(self):
        importer.import_csv_bytes(APOLLO.encode(), filename="apollo.csv")
        names = lambda q: sorted(l["business_name"] for l in self.client.get("/api/leads?" + q).get_json()["leads"])
        self.assertEqual(names("min_revenue=5000000"), ["Mystery Mfg", "Precision Parts LLC"])
        self.assertEqual(names("min_employees=20&max_employees=200"), ["Mystery Mfg", "Precision Parts LLC", "Tiny Tools"])
        self.assertEqual(names("min_employees=46"), ["Mystery Mfg", "Tiny Tools"])
        self.assertEqual(names("max_employees=10"), ["Mystery Mfg"])
        self.assertEqual(self.client.get("/api/leads?min_revenue=lots").status_code, 400)

    def test_edit_by_hand_and_export(self):
        lid = self.client.post("/api/leads", json={"business_name": "Acme IT"}).get_json()["lead"]["id"]
        r = self.client.patch(f"/api/leads/{lid}", json={"contact_title": "Founder", "employee_count": "12",
                                                         "annual_revenue": "$2M", "certifications": "SOC 2"})
        lead = r.get_json()["lead"]
        self.assertEqual((lead["contact_title"], lead["employee_count"], lead["annual_revenue"]), ("Founder", 12, 2_000_000))
        head = self.client.get("/api/export.csv").data.decode().splitlines()[0]
        for col in ("contact_title", "employee_count", "annual_revenue", "certifications"):
            self.assertIn(col, head)

    def test_merge_fills_blanks_only(self):
        a, _ = db.upsert_lead({"business_name": "Precision Parts LLC", "email": "dana@precisionparts.example",
                               "employee_count": 30})
        db.upsert_lead({"business_name": "Precision Parts LLC", "email": "dana@precisionparts.example",
                        "employee_count": 45, "annual_revenue": "$5M"})
        lead = db.get_lead(a)
        self.assertEqual((lead["employee_count"], lead["annual_revenue"]), (30, 5_000_000))

    def test_judge_sees_the_new_fields_only_when_known(self):
        full = filtering.lead_summary({"business_name": "X", "contact_title": "Owner", "employee_count": 45,
                                       "annual_revenue": 5_200_000, "certifications": "ISO 9001"})
        for part in ("contact_title: Owner", "employees: 45", "annual_revenue_usd: 5200000", "certifications: ISO 9001"):
            self.assertIn(part, full)
        bare = filtering.lead_summary({"business_name": "X"})
        self.assertEqual(bare, "business_name: X\nhas_website: no")

    def test_old_import_without_new_headers_is_unchanged(self):
        csv = "Business Name,Phone,Title\nJoe's Plumbing,(214) 555-0100,Joe's Plumbing LLC\n"
        mapping, _ = importer.map_headers(csv.splitlines()[0].split(","))
        self.assertEqual(mapping["Business Name"], "business_name")
        self.assertEqual(mapping["Title"], "contact_title")      # a bare Title next to a business column is a job title


class TestMigration(unittest.TestCase):
    def test_an_old_database_gets_the_new_columns_empty(self):
        new = ("contact_title", "employee_count", "annual_revenue", "certifications", "meeting_status", "meeting_at")
        old_schema = "\n".join(l for l in db.SCHEMA.splitlines() if l.strip().split(" ")[0] not in new)
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(old_schema)
        self.assertFalse(set(new) & {r[1] for r in conn.execute("PRAGMA table_info(leads)")})
        conn.execute("INSERT INTO leads(business_name) VALUES ('Old Co')")
        db._migrate(conn)
        self.assertTrue(set(new) <= {r[1] for r in conn.execute("PRAGMA table_info(leads)")})
        row = conn.execute("SELECT business_name, contact_title, employee_count, meeting_status FROM leads").fetchone()
        self.assertEqual(tuple(row), ("Old Co", "", None, ""))

if __name__ == "__main__":
    unittest.main()
