"""
Gemini recovering from a retired model, the same search on several sources at once, and the
phone/website/email counts in a scrape's summary.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402

import llm  # noqa: E402


def resp(status, payload=None, text=""):
    r = mock.Mock(status_code=status, text=text or str(payload), headers={})
    r.json.return_value = payload or {}
    return r


OK = {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}
GONE = ('{"error": {"code": 404, "message": "This model models/gemini-2.5-flash is no longer available to new users. '
        'Please update your code to use models/gemini-3.5-flash-lite for the latest features"}}')
ENV = {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "k", "GEMINI_MODEL": "gemini-2.5-flash"}


class TestGeminiRetiredModel(unittest.TestCase):
    def setUp(self):
        llm._gemini_swaps.clear()
        self.addCleanup(llm._gemini_swaps.clear)

    def test_default_is_the_current_model(self):
        self.assertEqual(llm.DEFAULT_MODELS["gemini"], "gemini-3.5-flash-lite")

    def test_switches_to_the_model_google_names_and_remembers_it(self):
        with mock.patch.dict(os.environ, ENV), \
                mock.patch("llm.requests.post", side_effect=[resp(404, text=GONE), resp(200, OK), resp(200, OK)]) as post:
            self.assertEqual(llm.complete("hi"), "OK")
            self.assertIn("models/gemini-3.5-flash-lite:generateContent", post.call_args_list[1].args[0])
            self.assertEqual(llm.model_for("gemini"), "gemini-3.5-flash-lite")
            self.assertEqual(llm.complete("again"), "OK")                     # straight to the new model
            self.assertIn("gemini-3.5-flash-lite", post.call_args_list[2].args[0])
            self.assertEqual(post.call_count, 3)

    def test_without_a_named_model_it_picks_the_newest_flash(self):
        listing = {"models": [
            {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.5-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4.0-flash-preview", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.5-pro", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]}]}
        with mock.patch.dict(os.environ, ENV), \
                mock.patch("llm.requests.get", return_value=resp(200, listing)), \
                mock.patch("llm.requests.post", side_effect=[resp(404, text='{"error":{"message":"model not found"}}'),
                                                             resp(200, OK)]) as post:
            self.assertEqual(llm.complete("hi"), "OK")
            self.assertIn("models/gemini-3.5-flash-lite:", post.call_args_list[1].args[0])

    def test_a_replacement_that_also_fails_reports_the_original_error(self):
        with mock.patch.dict(os.environ, ENV), \
                mock.patch("llm.requests.post", side_effect=[resp(404, text=GONE), resp(403, text="denied")]):
            with self.assertRaises(llm.LLMError) as e:
                llm.complete("hi")
        self.assertIn("403", str(e.exception))
        self.assertEqual(llm._gemini_swaps, {})

    def test_other_providers_untouched(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k"}), \
                mock.patch("llm.requests.post", return_value=resp(404, text="no such model")) as post:
            with self.assertRaises(llm.LLMError):
                llm.complete("hi")
        self.assertEqual(post.call_count, 1)


class TestSeveralSources(ApiBase):
    def setUp(self):
        super().setUp()
        self.started = []
        import jobs
        patcher = mock.patch.object(jobs, "start_job", side_effect=lambda kind, params, fn, queue_lock=None:
                                    self.started.append(params) or len(self.started))
        patcher.start()
        self.addCleanup(patcher.stop)
        import scraper
        b = mock.patch.object(scraper, "browser_available", return_value=True)
        b.start()
        self.addCleanup(b.stop)

    def go(self, **kw):
        body = {"platform": "google_maps", "query": "dental clinic", "location": "Dallas, TX", "max_results": 20}
        body.update(kw)
        return self.client.post("/api/scrape", json=body)

    def test_one_job_per_source_with_the_pipeline_only_after_the_last(self):
        with mock.patch.dict(os.environ, {"IG_USERNAME": "u", "IG_PASSWORD": "p"}):
            r = self.go(platforms=["google_maps", "yelp", "instagram"], then_pipeline=True)
        d = r.get_json()
        self.assertEqual(r.status_code, 200, d)
        self.assertEqual([j["platform"] for j in d["jobs"]], ["google_maps", "yelp", "instagram"])
        self.assertEqual(d["skipped"], [])
        self.assertEqual([p["then_pipeline"] for p in self.started], [False, False, True])
        self.assertEqual(self.started[2]["query"], "dentalclinic")                 # a hashtag is one word
        self.assertEqual(self.started[0]["location"], "Dallas, TX")

    def test_sources_that_cant_run_are_skipped_with_the_reason(self):
        with mock.patch.dict(os.environ, {"IG_USERNAME": "", "IG_PASSWORD": "", "APIFY_TOKEN": ""}):
            r = self.go(location="Pune, Maharashtra", platforms=["google_maps", "yelp", "instagram", "apify_maps"])
        d = r.get_json()
        self.assertEqual([j["platform"] for j in d["jobs"]], ["google_maps"])
        text = " ".join(d["skipped"])
        for name in ("Yelp", "Instagram", "Apify"):
            self.assertIn(name, text)

    def test_nothing_runnable_is_an_error_and_starts_nothing(self):
        with mock.patch.dict(os.environ, {"IG_USERNAME": "", "IG_PASSWORD": ""}):
            r = self.go(location="Pune, Maharashtra", platforms=["yelp", "instagram"])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.started, [])

    def test_a_single_source_list_takes_the_old_path(self):
        r = self.go(platforms=["google_maps"])
        self.assertEqual(r.get_json(), {"job_id": 1, "searches": 1})

    def test_the_old_request_is_unchanged(self):
        r = self.go()
        self.assertEqual(r.get_json(), {"job_id": 1, "searches": 1})


class TestReachCounts(ApiBase):
    def test_summary_counts_phones_sites_and_emails(self):
        import scraper
        rows = [{"business_name": "A", "phone": "+1 214 555 0100", "website": "https://a.example", "email": "x@a.example"},
                {"business_name": "B", "phone": "+1 214 555 0101"},
                {"business_name": "C", "website": "https://c.example"}]
        ctx = mock.Mock(stopped=False)
        ctx.sleep.return_value = False
        with mock.patch.object(scraper, "scrape_google_maps", return_value=rows):
            msg = scraper.run_scrape(ctx, {"platform": "google_maps", "query": "x", "location": "Dallas, TX"})
        self.assertIn("3 scraped -> 3 new", msg)
        self.assertIn("(2 with phone, 2 with website, 1 with email)", msg)


if __name__ == "__main__":
    unittest.main()


class TestDetailTabs(unittest.TestCase):
    def tabs(self, limit, env=""):
        import scraper
        with mock.patch.object(scraper, "_memory_limit_mb", return_value=limit), \
                mock.patch.dict(os.environ, {"SCRAPER_DETAIL_TABS": env}):
            return scraper.detail_tabs()

    def test_follows_memory_unless_set(self):
        self.assertEqual([self.tabs(512), self.tabs(1024), self.tabs(2048), self.tabs(0)], [1, 2, 4, 3])
        self.assertEqual(self.tabs(4096, "1"), 1)          # an explicit setting still wins
        self.assertEqual(self.tabs(512, "9"), 4)           # and is kept within 1-4


class TestShortlist(ApiBase):
    def lead(self, name, **kw):
        r = self.client.post("/api/leads", json={"business_name": name, **kw})
        return r.get_json()["lead"]["id"]

    def test_set_change_clear_and_validate(self):
        lid = self.lead("Acme")
        self.assertEqual(self.client.get(f"/api/leads/{lid}").get_json()["lead"]["shortlist"], "")
        for v in ("hot", "Warm", "cold", ""):
            r = self.client.patch(f"/api/leads/{lid}", json={"shortlist": v})
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertEqual(r.get_json()["lead"]["shortlist"], v.lower())
        for bad in ("x" * 41, "__none__", "bad\x01name"):
            self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"shortlist": bad}).status_code, 400, bad)

    def test_filter_bulk_export_and_campaign_counts(self):
        self.client.post("/api/campaigns", json={"name": "Pune dentists"})
        a, b, c = (self.lead(n, campaign="Pune dentists") for n in ("A", "B", "C"))
        r = self.client.post("/api/leads/bulk", json={"ids": [a, b], "action": "set_shortlist", "value": "warm"})
        self.assertEqual(r.get_json()["affected"], 2)
        self.client.patch(f"/api/leads/{c}", json={"shortlist": "hot"})
        names = lambda q: sorted(l["business_name"] for l in self.client.get("/api/leads?" + q).get_json()["leads"])
        self.assertEqual(names("shortlist=warm"), ["A", "B"])
        self.assertEqual(names("shortlist=hot&campaign=Pune%20dentists"), ["C"])
        self.client.post("/api/leads/bulk", json={"ids": [b], "action": "set_shortlist", "value": ""})
        self.assertEqual(names("shortlist=__none__"), ["B"])
        self.assertEqual(self.client.post("/api/leads/bulk", json={"ids": [a], "action": "set_shortlist",
                                                                    "value": "y" * 41}).status_code, 400)
        self.assertIn("shortlist", self.client.get("/api/export.csv").data.decode().splitlines()[0])
        d = self.client.get("/api/campaigns/Pune%20dentists").get_json()
        self.assertEqual(d["shortlist"], {"warm": 1, "hot": 1})

    def test_custom_categories(self):
        a, b, c = self.lead("A"), self.lead("B"), self.lead("C")
        r = self.client.patch(f"/api/leads/{a}", json={"shortlist": "  Follow up   Monday "})
        self.assertEqual(r.get_json()["lead"]["shortlist"], "Follow up Monday")
        self.client.patch(f"/api/leads/{b}", json={"shortlist": "VIP"})
        r = self.client.post("/api/leads/bulk", json={"ids": [c], "action": "set_shortlist", "value": "vip"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(f"/api/leads/{c}").get_json()["lead"]["shortlist"], "VIP")   # joins, not a 2nd category
        self.client.patch(f"/api/leads/{a}", json={"shortlist": "HOT"})
        self.client.patch(f"/api/leads/{a}", json={"shortlist": "Follow up Monday"})
        cats = self.client.get("/api/shortlists").get_json()["categories"]
        self.assertEqual([(x["name"], x["builtin"], x["count"]) for x in cats],
                         [("hot", True, 0), ("warm", True, 0), ("cold", True, 0),
                          ("Follow up Monday", False, 1), ("VIP", False, 2)])
        names = sorted(l["business_name"] for l in self.client.get("/api/leads?shortlist=VIP").get_json()["leads"])
        self.assertEqual(names, ["B", "C"])
        self.client.post("/api/leads/bulk", json={"ids": [b, c], "action": "set_shortlist", "value": ""})
        self.assertNotIn("VIP", [x["name"] for x in self.client.get("/api/shortlists").get_json()["categories"]])

    def test_stage_and_sending_untouched(self):
        lid = self.lead("Acme", email="a@acme.example")
        self.client.patch(f"/api/leads/{lid}", json={"shortlist": "hot"})
        l = self.client.get(f"/api/leads/{lid}").get_json()["lead"]
        self.assertEqual((l["stage"], l["send_status"], l["do_not_contact"]), ("new", "unsent", 0))
