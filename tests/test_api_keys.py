"""
API keys for Artemis (Option 2, "operate, kept light"): the admin makes a key (password + two-step
code), Artemis calls the existing /api/* operating routes with it. Everything is off unless the
server sets ARTEMIS_API_ENABLED=true; with it off the app behaves exactly as before.
"""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from common import ApiBase  # noqa: E402

import accounts  # noqa: E402

ON = {"ARTEMIS_API_ENABLED": "true"}


class KeyBase(ApiBase):
    def setUp(self):
        super().setUp()
        self._flag = mock.patch.dict(os.environ, ON)
        self._flag.start()

    def tearDown(self):
        self._flag.stop()
        super().tearDown()

    def turn_on_2fa(self, client=None):
        c = client or self.client
        secret = c.post("/api/auth/2fa/setup").get_json()["secret"]
        r = c.post("/api/auth/2fa/enable", json={"code": accounts._totp_at(secret, time.time())})
        assert r.status_code == 200, r.get_json()
        self.secret = secret
        return r.get_json()["backup_codes"]

    def code(self):
        return accounts._totp_at(self.secret, time.time())

    def make_key(self, name="Artemis"):
        r = self.client.post("/api/keys", json={"password": "correct horse", "code": self.code(), "name": name})
        assert r.status_code == 200, r.get_json()
        return r.get_json()


class TestKeyManagement(KeyBase):
    def test_needs_two_step_sign_in_switched_on(self):
        r = self.client.post("/api/keys", json={"password": "correct horse", "code": "123456"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("two-step", r.get_json()["error"].lower())
        self.assertFalse(self.client.get("/api/keys").get_json()["totp"])

    def test_create_needs_password_and_code(self):
        self.turn_on_2fa()
        for bad in ({"password": "wrong", "code": self.code()}, {"password": "correct horse", "code": "000000"},
                    {"password": "correct horse"}, {"code": self.code()}, {}):
            r = self.client.post("/api/keys", json=bad)
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.client.get("/api/keys").get_json()["keys"], [])

    def test_key_shown_once_and_stored_only_as_a_hash(self):
        self.turn_on_2fa()
        made = self.make_key("Artemis on Mac")
        secret = made["secret"]
        self.assertTrue(secret.startswith("nrk_"))
        listed = self.client.get("/api/keys").get_json()["keys"]
        self.assertEqual([(k["name"], k["hint"], k["last_used_at"], k["revoked_at"]) for k in listed],
                         [("Artemis on Mac", secret[-4:], None, None)])
        self.assertNotIn(secret, str(listed))
        with accounts._conn() as c:
            stored = [tuple(r) for r in c.execute("SELECT * FROM api_keys").fetchall()]
        self.assertNotIn(secret, str(stored))
        self.assertIn(accounts._key_hash(secret), str(stored))

    def test_revoke_needs_password_and_code(self):
        self.turn_on_2fa()
        kid = self.make_key()["key"]["id"]
        self.assertEqual(self.client.post(f"/api/keys/{kid}/revoke", json={"password": "wrong", "code": self.code()}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/keys/{kid}/revoke", json={"password": "correct horse", "code": "000000"}).status_code, 400)
        self.assertIsNone(self.client.get("/api/keys").get_json()["keys"][0]["revoked_at"])
        r = self.client.post(f"/api/keys/{kid}/revoke", json={"password": "correct horse", "code": self.code()})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(self.client.get("/api/keys").get_json()["keys"][0]["revoked_at"])

    def test_backup_code_works_as_the_second_factor(self):
        backups = self.turn_on_2fa()
        r = self.client.post("/api/keys", json={"password": "correct horse", "code": backups[0]})
        self.assertEqual(r.status_code, 200)

    def test_only_the_admin(self):
        c = self.signup("someone@example.com")
        self.turn_on_2fa(c)
        self.assertEqual(c.get("/api/keys").status_code, 403)
        r = c.post("/api/keys", json={"password": "correct horse", "code": self.code()})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("artemis_api", c.get("/api/auth/me").get_json())
        self.assertTrue(self.client.get("/api/auth/me").get_json()["artemis_api"])

    def test_lifecycle_revokes_every_key(self):
        def fresh_key():
            return self.make_key()["secret"]

        def live(secret):
            return accounts.user_for_key(secret)[0] is not None

        self.turn_on_2fa()
        k = fresh_key()
        self.assertTrue(live(k))
        self.client.post("/api/auth/password", json={"current": "correct horse", "new": "correct horse two"})
        self.assertTrue(live(k))                                    # an ordinary password change keeps keys
        token = accounts.reset_token("owner@example.com")
        accounts.reset_password(token, "correct horse three")       # a password reset revokes them
        self.assertFalse(live(k))
        self.client = self.new_client()
        self.client.post("/api/auth/login", json={"email": "owner@example.com", "password": "correct horse three",
                                                  "code": self.code()})
        r = self.client.post("/api/keys", json={"password": "correct horse three", "code": self.code()})
        k2 = r.get_json()["secret"]
        self.assertTrue(live(k2))
        self.client.post("/api/auth/2fa/disable", json={"password": "correct horse three"})
        self.assertFalse(live(k2))                                  # two-step off revokes them

    def test_no_longer_admin_revokes_on_the_spot(self):
        self.turn_on_2fa()
        k = self.make_key()["secret"]
        with accounts._conn() as c:
            c.execute("UPDATE users SET is_admin = 0 WHERE id = 1")
        self.assertEqual(accounts.user_for_key(k), (None, None))
        with accounts._conn() as c:
            c.execute("UPDATE users SET is_admin = 1 WHERE id = 1")
        self.assertEqual(accounts.user_for_key(k), (None, None))     # still revoked
        self.assertIsNotNone(self.client.get("/api/keys").get_json()["keys"][0]["revoked_at"])

    def test_deleting_the_account_deletes_its_keys(self):
        self.turn_on_2fa()
        self.make_key()
        accounts.delete_user(1)
        with accounts._conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0], 0)


class TestFlagOff(ApiBase):
    """ARTEMIS_API_ENABLED unset: no keys card, no key routes, no key auth -- the app as before."""

    def test_key_routes_and_card_are_absent(self):
        self.assertEqual(self.client.get("/api/keys").status_code, 404)
        self.assertEqual(self.client.post("/api/keys", json={}).status_code, 404)
        self.assertEqual(self.client.post("/api/keys/1/revoke", json={}).status_code, 404)
        self.assertNotIn("artemis_api", self.client.get("/api/auth/me").get_json())


class KeyClient(KeyBase):
    """A signed-in browser (self.client) with 2FA on, a key, and a bare client that has no session
    and no X-Requested-With header -- like Artemis."""

    def setUp(self):
        super().setUp()
        self.turn_on_2fa()
        self.key = self.make_key()["secret"]
        self.bare = self.appmod.test_client()

    def call(self, method, path, key=None, **kw):
        headers = {"Authorization": f"Bearer {key or self.key}"}
        return getattr(self.bare, method)(path, headers=headers, **kw)


class TestKeyAuth(KeyClient):
    def test_reads_and_acts_without_a_session_or_csrf_header(self):
        lid = self.client.post("/api/leads", json={"business_name": "Acme Dental"}).get_json()["lead"]["id"]
        r = self.call("get", "/api/leads")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), self.client.get("/api/leads").get_json())       # same as the browser sees
        r = self.call("post", "/api/leads", json={"business_name": "Made by Artemis"})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.client.get("/api/leads").get_json()["total"], 2)
        self.assertEqual(self.call("get", f"/api/leads/{lid}").status_code, 200)

    def test_bad_revoked_and_malformed_keys_are_refused(self):
        for bad in ("nrk_not-a-real-key", "garbage", self.key + "x", ""):
            r = self.call("get", "/api/leads", key=bad or " ")
            self.assertEqual((r.status_code, r.get_json()["code"]), (401, "auth_failed"), bad)
        kid = self.client.get("/api/keys").get_json()["keys"][0]["id"]
        self.client.post(f"/api/keys/{kid}/revoke", json={"password": "correct horse", "code": self.code()})
        r = self.call("get", "/api/leads")
        self.assertEqual((r.status_code, r.get_json()["code"]), (401, "auth_failed"))

    def test_a_bad_key_never_falls_back_to_the_browser_session(self):
        r = self.client.get("/api/leads", headers={"Authorization": "Bearer nrk_wrong"})
        self.assertEqual((r.status_code, r.get_json()["code"]), (401, "auth_failed"))

    def test_every_route_outside_the_allowlist_is_refused(self):
        import app as appmod
        checked = 0
        for rule in self.appmod.url_map.iter_rules():
            if rule.endpoint == "static":
                continue
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                if (method, rule.rule) in appmod.KEY_ROUTES:
                    continue
                path = (rule.rule.replace("<int:user_id>", "2").replace("<int:uid>", "2").replace("<int:key_id>", "1")
                        .replace("<iid>", "x").replace("<token>", "t").replace("<path:filename>", "app.js")
                        .replace("<token>", "t"))
                path = __import__("re").sub(r"<[^>]+>", "1", path)
                r = self.call(method.lower(), path, json={})
                self.assertEqual(r.status_code, 403, f"{method} {rule.rule}")
                self.assertEqual(r.get_json()["code"], "not_allowed_for_key", f"{method} {rule.rule}")
                checked += 1
        self.assertGreater(checked, 40)
        # and nothing changed on the way: settings, connections and keys are as they were
        self.assertEqual(len(self.client.get("/api/keys").get_json()["keys"]), 1)

    def test_admin_surfaces_named_in_the_brief(self):
        for method, path, body in (
                ("get", "/api/settings", None), ("put", "/api/settings", {"email_daily_limit": 9999}),
                ("get", "/api/connections", None), ("put", "/api/connections", {"set": {"SMTP_PASS": "x"}}),
                ("post", "/api/connections/test", {}), ("get", "/oauth/google/start", None),
                ("get", "/api/inboxes", None), ("post", "/api/inboxes", {"smtp_user": "a@b.in"}),
                ("get", "/api/team", None), ("post", "/api/team/invite", {"email": "x@y.in"}),
                ("get", "/api/plan", None), ("get", "/api/admin/users", None),
                ("post", "/api/auth/2fa/disable", {"password": "correct horse"}),
                ("post", "/api/auth/password", {"current": "correct horse", "new": "something else"}),
                ("get", "/api/keys", None), ("post", "/api/keys", {}), ("post", "/api/keys/1/revoke", {}),
                ("delete", "/api/suppression", {"value": "a@b.in"}), ("get", "/api/export/my-data.zip", None),
                ("put", "/api/account", {"name": "x"})):
            r = self.call(method, path, json=body) if body is not None else self.call(method, path)
            self.assertEqual((r.status_code, r.get_json()["code"]), (403, "not_allowed_for_key"), path)
        self.assertTrue(self.client.get("/api/auth/me").get_json()["totp"])         # 2FA still on

    def test_session_requests_keep_their_checks(self):
        no_csrf = self.appmod.test_client()
        no_csrf.set_cookie("session", self.client.get_cookie("session").value)
        self.assertEqual(no_csrf.post("/api/leads", json={"business_name": "x"}).status_code, 403)   # CSRF header still required
        self.assertEqual(self.appmod.test_client().get("/api/leads").status_code, 401)

    def test_logs_carry_ids_route_and_status_never_message_text(self):
        lid = self.client.post("/api/leads", json={"business_name": "Acme"}).get_json()["lead"]["id"]
        with self.assertLogs("nexusreach.apikey", "INFO") as logs:
            self.call("patch", f"/api/leads/{lid}", json={"message": "Subject: SECRET-SUBJECT\n\nSECRET-BODY-TEXT"})
            self.call("get", "/api/leads?q=private-search-term")
            self.call("get", "/api/settings")
            self.call("get", "/api/leads", key="nrk_wrong")
        text = "\n".join(logs.output)
        kid = self.client.get("/api/keys").get_json()["keys"][0]["id"]
        self.assertIn(f"api_key={kid} PATCH /api/leads/<int:lead_id> -> 200", text)
        self.assertIn(f"api_key={kid} GET /api/leads -> 200", text)
        self.assertIn(f"api_key={kid} GET /api/settings -> 403", text)
        self.assertIn("api_key=invalid GET /api/leads -> 401", text)
        for secret in ("SECRET", "private-search-term", self.key, "Acme"):
            self.assertNotIn(secret, text)

    def test_last_used_is_recorded(self):
        self.call("get", "/api/leads")
        self.assertIsNotNone(self.client.get("/api/keys").get_json()["keys"][0]["last_used_at"])


class TestKeyRateLimit(KeyBase):
    def test_a_key_has_its_own_bucket(self):
        with mock.patch.dict(os.environ, {"RATE_LIMIT_PER_MIN": "5"}):
            import app as appmod
            self.appmod = appmod.create_app(start_threads=False)
            browser = self.new_client()
            browser.post("/api/auth/login", json={"email": "owner@example.com", "password": "correct horse"})
            self.client = browser
            self.turn_on_2fa()
            key = self.make_key()["secret"]
            bare = self.appmod.test_client()
            codes = [bare.get("/api/stats", headers={"Authorization": f"Bearer {key}"}).status_code for _ in range(30)]
            self.assertIn(429, codes)
            self.assertEqual(browser.get("/api/stats").status_code, 200)            # the browser isn't slowed down


class TestKeyWithFlagOff(KeyClient):
    def test_switching_the_flag_off_turns_key_auth_off(self):
        with mock.patch.dict(os.environ, {"ARTEMIS_API_ENABLED": "false"}):
            r = self.call("get", "/api/leads")
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.get_json(), {"error": "Please sign in.", "auth": True})   # exactly the no-session answer
            r = self.client.get("/api/leads", headers={"Authorization": f"Bearer {self.key}"})
            self.assertEqual(r.status_code, 200)                                     # the header is ignored; session as before
            self.assertNotIn("artemis_api", self.client.get("/api/auth/me").get_json())


class TestKeyGuards(KeyClient):
    """Step 3: what a key can never do, even on an allowed route. Each refusal leaves everything as it was."""

    def setUp(self):
        super().setUp()
        import db
        import outreach
        self.db, self.outreach = db, outreach
        db.set_settings({"warmup_enabled": False, "email_send_delay_seconds": 0, "email_daily_limit": 40})
        self.deliver = mock.patch.object(outreach, "_deliver", return_value=True).start()
        self.addCleanup(mock.patch.stopall)

    def new_lead(self, name="Clinic", **kw):
        kw.setdefault("email", f"{name.lower().replace(' ', '')}@{name.lower().replace(' ', '')}.example")
        lid, _ = self.db.upsert_lead({"business_name": name, **kw}, campaign=kw.pop("campaign", "") if "campaign" in kw else "")
        self.db.update_lead(lid, {"message": "Subject: Hi\n\nHello there"})
        return lid

    def emailed_lead(self, name="Sent Clinic", campaign=""):
        lid, _ = self.db.upsert_lead({"business_name": name, "email": f"{name.lower().replace(' ', '')}@x.example"},
                                     campaign=campaign)
        self.db.update_lead(lid, {"message": "Subject: Hi\n\nHello there"})
        r = self.client.post(f"/api/leads/{lid}/send-email")           # the web app sends it
        assert r.status_code == 200, r.get_json()
        return lid

    def snapshot(self, *ids):
        return [dict(self.db.get_lead(i) or {}) for i in ids], len(self.db.list_events(ids[0])) if ids else 0

    def refused(self, r, code):
        self.assertEqual(r.status_code, 400, r.get_json())
        self.assertEqual(r.get_json()["code"], code)
        return r.get_json()["error"]

    # --- force_not_allowed
    def test_force_on_single_send(self):
        lid = self.emailed_lead()
        before, sends = self.snapshot(lid), self.deliver.call_count
        self.refused(self.call("post", f"/api/leads/{lid}/send-email", json={"force": True}), "force_not_allowed")
        self.refused(self.call("post", f"/api/leads/{lid}/send-email", json={"force": "true"}), "force_not_allowed")
        self.assertEqual((self.snapshot(lid), self.deliver.call_count), (before, sends))
        fresh = self.new_lead("Fresh Clinic")
        self.assertEqual(self.call("post", f"/api/leads/{fresh}/send-email", json={}).status_code, 200)   # plain send works
        r = self.call("post", f"/api/leads/{lid}/send-email", json={})
        self.assertEqual(r.status_code, 400)                              # and the already-sent check still holds
        self.assertNotIn("code", r.get_json())                            # an existing error, unchanged

    def test_redo_force_on_enrich_judge_draft_is_allowed(self):
        for path in ("/api/draft", "/api/judge", "/api/enrich"):
            r = self.call("post", path, json={"force": True, "ids": [self.new_lead(path.strip("/api"))]})
            self.assertNotEqual(r.get_json().get("code"), "force_not_allowed", path)
            self.assertNotEqual(r.status_code, 403, path)

    # --- limit_change_not_allowed
    def test_daily_plan_above_the_limit(self):
        self.new_lead()
        msg = self.refused(self.call("post", "/api/send-plan", json={"count": 41, "mode": "daily", "days": 3}),
                           "limit_change_not_allowed")
        self.assertIn("40", msg)
        st = self.db.get_settings()
        self.assertEqual((st["email_daily_limit"], st["send_plan"]), (40, {}))
        self.deliver.assert_not_called()
        r = self.call("post", "/api/send-plan", json={"count": 40, "mode": "daily", "days": 3})   # at the limit: fine
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.db.get_settings()["email_daily_limit"], 40)

    def test_a_once_send_never_raises_the_limit(self):
        self.new_lead()
        r = self.call("post", "/api/send-plan", json={"count": 500, "mode": "once"})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.db.get_settings()["email_daily_limit"], 40)

    # --- field_locked
    def test_send_status_is_locked(self):
        lid = self.emailed_lead()
        before = self.snapshot(lid)
        self.refused(self.call("patch", f"/api/leads/{lid}", json={"send_status": "unsent"}), "field_locked")
        self.assertEqual(self.snapshot(lid), before)
        self.call("post", "/api/send-bulk", json={})
        self.assertEqual(self.deliver.call_count, 1)                      # still only the web app's one send
        r = self.call("patch", f"/api/leads/{lid}", json={"send_status": "sent", "notes": "ok"})   # unchanged value: fine
        self.assertEqual(r.status_code, 200)

    def test_closed_stages_cant_be_reopened(self):
        lid = self.emailed_lead()
        self.db.update_lead(lid, {"stage": "replied"})
        before = self.snapshot(lid)
        for stage in ("contacted", "new"):
            self.refused(self.call("patch", f"/api/leads/{lid}", json={"stage": stage}), "field_locked")
        self.assertEqual(self.snapshot(lid), before)
        self.call("post", "/api/followups", json={})
        self.assertEqual(self.deliver.call_count, 1)                      # no follow-up to someone who replied
        self.assertEqual(self.call("patch", f"/api/leads/{lid}", json={"stage": "won"}).status_code, 200)   # closed -> closed
        other = self.new_lead("Open Clinic")
        self.assertEqual(self.call("patch", f"/api/leads/{other}", json={"stage": "lost"}).status_code, 200)  # open -> closed

    def test_do_not_contact_can_be_added_never_cleared(self):
        lid = self.new_lead()
        self.assertEqual(self.call("patch", f"/api/leads/{lid}", json={"do_not_contact": True}).status_code, 200)
        before = self.snapshot(lid)
        for off in (False, 0, "false", ""):
            self.refused(self.call("patch", f"/api/leads/{lid}", json={"do_not_contact": off}), "field_locked")
        self.assertEqual(self.snapshot(lid), before)
        self.call("post", f"/api/leads/{lid}/send-email", json={})
        self.deliver.assert_not_called()

    def test_bulk_do_not_contact_can_be_added_never_cleared(self):
        a, b = self.new_lead("A Clinic"), self.new_lead("B Clinic")
        self.assertEqual(self.call("post", "/api/leads/bulk", json={"ids": [a], "action": "set_dnc", "value": True}).status_code, 200)
        before = self.snapshot(a, b)
        self.refused(self.call("post", "/api/leads/bulk", json={"ids": [a, b], "action": "set_dnc", "value": False}), "field_locked")
        self.assertEqual(self.snapshot(a, b), before)

    def test_bulk_stage_refuses_the_whole_request_if_any_lead_is_closed(self):
        a, b, c = self.new_lead("A Clinic"), self.new_lead("B Clinic"), self.new_lead("C Clinic")
        self.db.update_lead(b, {"stage": "dead"})
        before = self.snapshot(a, b, c)
        msg = self.refused(self.call("post", "/api/leads/bulk", json={"ids": [a, b, c], "action": "set_stage",
                                                                      "value": "contacted"}), "field_locked")
        self.assertIn("1 of the selected", msg)
        self.assertEqual(self.snapshot(a, b, c), before)                 # nothing changed, not even a and c
        r = self.call("post", "/api/leads/bulk", json={"ids": [a, c], "action": "set_stage", "value": "contacted"})
        self.assertEqual(r.status_code, 200)

    # --- delete_not_allowed
    def test_contacted_leads_cant_be_deleted_by_any_measure(self):
        by_status = self.emailed_lead("By Status")
        by_sent_at = self.new_lead("By Sent At")
        self.db.update_lead(by_sent_at, {"notes": "x"})
        with self.db.get_conn() as conn:
            conn.execute("UPDATE leads SET sent_at = ? WHERE id = ?", ("2026-11-30T10:00:00+00:00", by_sent_at))
        by_last = self.new_lead("By Last Sent")
        with self.db.get_conn() as conn:
            conn.execute("UPDATE leads SET last_sent_at = ? WHERE id = ?", ("2026-11-30T10:00:00+00:00", by_last))
        by_event = self.new_lead("By Event")
        self.client.post(f"/api/leads/{by_event}/mark-sent", json={"channel": "whatsapp"})     # a manual send event
        with self.db.get_conn() as conn:
            conn.execute("UPDATE leads SET send_status = 'unsent', sent_at = NULL, last_sent_at = NULL WHERE id = ?", (by_event,))
        for lid in (by_status, by_sent_at, by_last, by_event):
            before = self.snapshot(lid)
            self.refused(self.call("delete", f"/api/leads/{lid}"), "delete_not_allowed")
            self.assertEqual(self.snapshot(lid), before)
        fresh = self.new_lead("Never Contacted")
        self.assertEqual(self.call("delete", f"/api/leads/{fresh}").status_code, 200)
        self.assertIsNone(self.db.get_lead(fresh))

    def test_bulk_delete_is_all_or_nothing(self):
        sent1, sent2 = self.emailed_lead("Sent One"), self.emailed_lead("Sent Two")
        fresh = self.new_lead("Fresh Clinic")
        sent_today = self.outreach.emails_sent_today()
        msg = self.refused(self.call("post", "/api/leads/bulk", json={"ids": [fresh, sent1, sent2], "action": "delete"}),
                           "delete_not_allowed")
        self.assertIn("2 of the selected", msg)
        self.assertTrue(all(self.db.get_lead(i) for i in (fresh, sent1, sent2)))      # nothing deleted, not even fresh
        self.assertEqual(self.outreach.emails_sent_today(), sent_today)               # today's count untouched
        msg = self.refused(self.call("post", "/api/leads/bulk", json={"filters": {}, "action": "delete"}),
                           "delete_not_allowed")                                       # "everything matching" too
        self.assertIn("2 of the selected", msg)
        self.assertEqual(self.call("post", "/api/leads/bulk", json={"ids": [fresh], "action": "delete"}).status_code, 200)

    def test_campaign_delete_with_its_leads(self):
        self.client.post("/api/campaigns", json={"name": "Dentists Pune"})
        sent = self.emailed_lead("Sent Dentist", campaign="Dentists Pune")
        fresh = self.new_lead("Fresh Dentist", campaign="Dentists Pune")
        msg = self.refused(self.call("delete", "/api/campaigns/Dentists Pune?delete_leads=1"), "delete_not_allowed")
        self.assertIn("1 leads", msg)
        self.assertIsNotNone(self.db.get_campaign("Dentists Pune"))
        self.assertTrue(self.db.get_lead(sent) and self.db.get_lead(fresh))
        r = self.call("delete", "/api/campaigns/Dentists Pune")         # keeping the leads: allowed
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.db.get_lead(sent) and self.db.get_lead(fresh))

    # --- create can't set locked fields
    def test_create_ignores_send_and_tracking_fields(self):
        r = self.call("post", "/api/leads", json={"business_name": "New Place", "email": "a@new.example",
                                                  "send_status": "sent", "stage": "won", "do_not_contact": True,
                                                  "sent_at": "2026-01-01T00:00:00+00:00", "follow_up_count": 3})
        lead = r.get_json()["lead"]
        self.assertEqual((lead["send_status"], lead["stage"], lead["do_not_contact"], lead["sent_at"],
                          lead["follow_up_count"]), ("unsent", "new", 0, None, 0))

    # --- the web app is unaffected
    def test_the_browser_session_can_still_do_all_of_it(self):
        lid = self.emailed_lead()
        self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"stage": "replied"}).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"stage": "contacted"}).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"do_not_contact": True}).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"do_not_contact": False}).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/leads/{lid}", json={"send_status": "unsent"}).status_code, 200)
        r = self.client.post("/api/send-plan", json={"count": 300, "mode": "daily", "days": 2})
        self.assertTrue(r.get_json()["raised_limit"])
        self.assertEqual(self.client.delete(f"/api/leads/{lid}").status_code, 200)


if __name__ == "__main__":
    unittest.main()
