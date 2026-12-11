"""
db.py -- the single SQLite database behind the whole app (hub.db).

One `leads` table is the source of truth for every stage: scraped, enriched,
judged, drafted, sent, replied. Everything else (jobs, schedules, suppression
list, campaigns, events, settings) sits alongside it.
"""
import difflib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

import config
import directory
import persistence
import schema
import userctx

_DB_PATH = None


def set_path(p):
    """Point the app at a different database file (used by tests)."""
    global _DB_PATH
    _DB_PATH = p


def path():
    """The database for the current user (see userctx); otherwise the test/legacy file."""
    return userctx.db_path() or _DB_PATH or config.db_path()


class LimitError(ValueError):
    """A per-account limit (see MAX_LEADS_PER_USER) was reached."""


@contextmanager
def get_conn():
    shared = getattr(_batch, "conn", None)
    if shared is not None:              # inside batch(): reuse the one open transaction
        yield shared
        return
    p = path()
    conn = sqlite3.connect(p, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    before = conn.total_changes
    try:
        yield conn
        conn.commit()
        if conn.total_changes != before:          # something was written -> copy it to outside storage soon
            persistence.mark_dirty(p)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_batch = threading.local()


@contextmanager
def batch():
    """Run many db.* calls as ONE transaction on one connection (one disk sync instead of
    one per call). Makes imports and bulk edits many times faster, especially on the slow
    disks of free hosts. Everything inside commits together when the block ends."""
    if getattr(_batch, "conn", None) is not None:
        yield                           # already inside a batch
        return
    with get_conn() as conn:
        _batch.conn = conn
        try:
            yield
        finally:
            _batch.conn = None


def bulk_set(ids, column, value):
    """Set one simple column (stage / do_not_contact) on many leads with a single statement per chunk."""
    if column not in ("stage", "do_not_contact", "shortlist"):
        raise ValueError("Unsupported bulk column")
    if column == "stage" and value not in schema.STAGES:
        raise ValueError(f"invalid stage '{value}'")
    value = schema.to_bool_int(value) if column == "do_not_contact" else value
    now, n = schema.now_iso(), 0
    with get_conn() as conn:
        if column == "shortlist":
            value = _same_spelling(conn, schema.clean_shortlist(value))
        for i in range(0, len(ids), 500):
            chunk = list(ids[i:i + 500])
            n += conn.execute(
                f"UPDATE leads SET {column} = ?, updated_at = ? WHERE id IN ({','.join('?' for _ in chunk)})",
                (value, now, *chunk)).rowcount
    return n


SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign TEXT DEFAULT '',
    source TEXT DEFAULT '',
    business_name TEXT DEFAULT '',
    contact_name TEXT DEFAULT '',
    trade TEXT DEFAULT '',
    category_raw TEXT DEFAULT '',
    address TEXT DEFAULT '',
    city TEXT DEFAULT '',
    state TEXT DEFAULT '',
    review_count INTEGER DEFAULT 0,
    phone TEXT DEFAULT '',
    phone_raw TEXT DEFAULT '',
    email TEXT DEFAULT '',
    website TEXT DEFAULT '',
    has_website INTEGER DEFAULT 0,
    instagram_url TEXT DEFAULT '',
    facebook_url TEXT DEFAULT '',
    linkedin_url TEXT DEFAULT '',
    yelp_url TEXT DEFAULT '',
    google_maps_url TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    score INTEGER DEFAULT 0,
    score_reasons TEXT DEFAULT '',
    fit INTEGER,                         -- NULL = not judged yet, 1 = fits, 0 = rejected
    fit_confidence TEXT DEFAULT '',
    fit_reason TEXT DEFAULT '',
    enrichment_notes TEXT DEFAULT '',
    enriched_at TEXT,
    judged_at TEXT,
    channel TEXT DEFAULT 'unknown',
    channel_locked INTEGER DEFAULT 0,    -- 1 = channel was chosen by hand
    stage TEXT DEFAULT 'new',
    send_status TEXT DEFAULT 'unsent',
    message TEXT DEFAULT '',
    template_used TEXT DEFAULT '',
    sent_at TEXT,
    last_sent_at TEXT,
    follow_up_count INTEGER DEFAULT 0,
    email_message_id TEXT DEFAULT '',
    do_not_contact INTEGER DEFAULT 0,
    dnc_reason TEXT DEFAULT '',
    website_domain TEXT DEFAULT '',
    name_key TEXT DEFAULT '',
    last_query TEXT DEFAULT '',
    place_id TEXT DEFAULT '',
    rating REAL,
    opening_hours TEXT DEFAULT '',
    country TEXT DEFAULT '',
    phone_kind TEXT DEFAULT '',
    reply_category TEXT DEFAULT '',
    email_check TEXT DEFAULT '',
    shortlist TEXT DEFAULT '',
    contact_title TEXT DEFAULT '',
    employee_count INTEGER,
    annual_revenue INTEGER,
    certifications TEXT DEFAULT '',
    meeting_status TEXT DEFAULT '',
    meeting_at TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_phone ON leads(phone);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS idx_leads_domain ON leads(website_domain);
CREATE INDEX IF NOT EXISTS idx_leads_namekey ON leads(name_key);
CREATE INDEX IF NOT EXISTS idx_leads_campaign ON leads(campaign);
CREATE INDEX IF NOT EXISTS idx_leads_stage ON leads(stage);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    kind TEXT,
    detail TEXT DEFAULT '',
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_lead ON events(lead_id);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,
    params TEXT DEFAULT '{}',
    status TEXT DEFAULT 'queued',        -- queued / running / done / error / stopped
    progress INTEGER DEFAULT 0,
    total INTEGER DEFAULT 0,
    summary TEXT DEFAULT '',
    log TEXT DEFAULT '',
    created_at TEXT,
    finished_at TEXT,
    campaign TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT,
    query TEXT,
    location TEXT DEFAULT '',
    max_results INTEGER DEFAULT 30,
    campaign TEXT DEFAULT '',
    interval_hours INTEGER DEFAULT 24,
    last_run_at TEXT,
    next_run_at TEXT,
    active INTEGER DEFAULT 1,
    only_no_website INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS suppression (
    value TEXT PRIMARY KEY,              -- lowercased email / E.164 phone / profile URL
    kind TEXT,
    reason TEXT DEFAULT '',
    added_at TEXT
);

CREATE TABLE IF NOT EXISTS campaigns (
    name TEXT PRIMARY KEY,
    criteria TEXT DEFAULT '',
    created_at TEXT,
    description TEXT DEFAULT '',
    status TEXT DEFAULT 'active',        -- active / archived
    business_info TEXT DEFAULT '',       -- overrides Settings > About you when not blank
    templates TEXT DEFAULT '',           -- JSON list; overrides global templates when set
    channel_priority TEXT DEFAULT ''     -- JSON list; overrides global channel order when set
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS usage (
    month TEXT,
    key TEXT,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (month, key)
);
"""


def _columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn):
    """Bring a database created by an older version up to date."""
    for table, cols in {
        "campaigns": {"description": "TEXT DEFAULT ''", "status": "TEXT DEFAULT 'active'",
                      "business_info": "TEXT DEFAULT ''", "templates": "TEXT DEFAULT ''",
                      "channel_priority": "TEXT DEFAULT ''", "country_code": "TEXT DEFAULT ''",
                      "score_no_website": "TEXT DEFAULT ''", "followup_steps": "TEXT DEFAULT ''",
                      "inbox_ids": "TEXT DEFAULT ''"},
        "jobs": {"campaign": "TEXT DEFAULT ''"},
        "schedules": {"only_no_website": "INTEGER DEFAULT 0"},
        "leads": {"place_id": "TEXT DEFAULT ''", "rating": "REAL", "opening_hours": "TEXT DEFAULT ''",
                  "country": "TEXT DEFAULT ''", "phone_kind": "TEXT DEFAULT ''",
                  "reply_category": "TEXT DEFAULT ''", "email_check": "TEXT DEFAULT ''",
                  "shortlist": "TEXT DEFAULT ''", "contact_title": "TEXT DEFAULT ''",
                  "employee_count": "INTEGER", "annual_revenue": "INTEGER", "certifications": "TEXT DEFAULT ''",
                  "meeting_status": "TEXT DEFAULT ''", "meeting_at": "TEXT"},
    }.items():
        have = _columns(conn, table)
        added = []
        for col, ddl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                added.append(col)
        if table == "leads" and "phone_kind" in added:
            # Fill the new derived columns in for leads saved by an older version, and move
            # landlines off WhatsApp (they can't receive it).
            for r in conn.execute("SELECT id, phone, google_maps_url, channel, channel_locked FROM leads").fetchall():
                key = schema.place_key("", r["google_maps_url"])
                kind = schema.phone_kind(r["phone"])
                fields = {"phone_kind": kind, "place_id": key.split(":", 1)[1] if key else ""}
                if r["channel"] == "whatsapp" and kind == "landline" and not r["channel_locked"]:
                    fields["channel"] = "phone"
                conn.execute(f"UPDATE leads SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?",
                             (*fields.values(), r["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_place ON leads(place_id)")
    # The old "default" criteria row becomes a plain setting (it isn't a campaign).
    row = conn.execute("SELECT criteria FROM campaigns WHERE name = 'default'").fetchone()
    if row is not None:
        if (row["criteria"] or "").strip():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('default_criteria', ?)",
                         (json.dumps(row["criteria"]),))
        conn.execute("DELETE FROM campaigns WHERE name = 'default'")
    # Every campaign tag already on a lead becomes a real campaign.
    now = schema.now_iso()
    for r in conn.execute("SELECT DISTINCT campaign FROM leads WHERE campaign != ''").fetchall():
        conn.execute("INSERT OR IGNORE INTO campaigns(name, created_at) VALUES(?, ?)", (r["campaign"], now))
    conn.execute("UPDATE campaigns SET status = 'active' WHERE status IS NULL OR status = ''")


def init_db():
    with get_conn() as conn:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        conn.executescript(SCHEMA)
        _migrate(conn)
        # A job can't survive a restart -- don't leave it showing as running.
        conn.execute(
            "UPDATE jobs SET status='error', summary='Interrupted by a restart', finished_at=? "
            "WHERE status IN ('queued','running')",
            (schema.now_iso(),),
        )
        # Run history is for looking back a little, not forever: keep the newest 300.
        conn.execute("DELETE FROM jobs WHERE id <= (SELECT MAX(id) FROM jobs) - 300")
    try:
        repair_missing_names()      # names an older import left in the notes (e.g. "Clinic Name: ...")
    except Exception:  # noqa: BLE001 -- a tidy-up must never stop the app from opening a database
        pass


# ------------------------------------------------------------------ settings

DEFAULT_SETTINGS = {
    "business_info": "",
    "templates": [],   # [{"name":..., "channel":..., "body":...}]
    "channel_priority": schema.DEFAULT_CHANNEL_PRIORITY,
    "email_daily_limit": config.env_int("EMAIL_DAILY_LIMIT", 40),
    "email_send_delay_seconds": config.env_int("EMAIL_SEND_DELAY_SECONDS", 45),
    "warmup_enabled": config.env_bool("EMAIL_WARMUP_ENABLED", True),
    "followup_delay_days": config.env_int("FOLLOWUP_DELAY_DAYS", 3),
    "max_followups": config.env_int("MAX_FOLLOWUPS", 2),
    "email_footer": "If you'd rather not hear from me, just reply STOP and I won't contact you again.",
    "sending_started_at": "",
    "default_criteria": "",   # fit criteria for leads whose campaign has none of its own
    "auto_remove_rejected": False,   # delete a lead outright the moment Judge fit rejects it
    "score_no_website": True,        # the 0-10 score favours businesses without a website (website sellers)
    "auto_pace": False,              # spread the day's emails evenly over the sending window
    "max_bounce_rate": 5,
    "followup_steps": [],
    "inbox_state": {},
    "send_plans": {},                # daily plans, one per campaign ("" = all campaigns): {campaign: plan}
    "send_plan": {},                 # a repeating send: {count, days, campaign, only_fit, start_day, until_day, last_day, active}               # extra inboxes: {id: {"started_at": ..., "imap_state": {...}}}            # [{days, body}] -- a sequence; empty = one message, max_followups times            # % of recent emails bouncing at which sending pauses (0 = never)
    "exact_templates": False,        # draft by filling in the template's blanks, with no AI rewriting
    "followup_template": "",         # fixed follow-up text (placeholders allowed); blank = the AI writes one
    "reply_check_minutes": 30,       # look for replies on a timer when the inbox is connected; 0 = only by hand
    "last_reply_check_at": "",
    "imap_state": {},                # where the last inbox check got to
    "timezone": "",                  # e.g. America/Chicago; blank = UTC. Used for "today" and sending hours
    "send_window_enabled": False,    # bulk sends only inside the hours below
    "send_days": [0, 1, 2, 3, 4],    # Monday = 0
    "send_start_hour": 8,
    "send_end_hour": 18,
}


def get_settings(conn=None):
    def _load(c):
        out = json.loads(json.dumps(DEFAULT_SETTINGS))
        for r in c.execute("SELECT key, value FROM settings").fetchall():
            try:
                out[r["key"]] = json.loads(r["value"])
            except (TypeError, ValueError):
                pass
        return out
    if conn is not None:
        return _load(conn)
    with get_conn() as c:
        return _load(c)


def get_setting(key):
    return get_settings().get(key)


def set_settings(values):
    with get_conn() as conn:
        for k, v in values.items():
            if k in DEFAULT_SETTINGS:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v)),
                )
    return get_settings()


# --------------------------------------------------------------------- leads

LIFECYCLE_WRITABLE = {
    "campaign", "source", "stage", "send_status", "message", "template_used",
    "sent_at", "last_sent_at", "follow_up_count", "email_message_id",
    "do_not_contact", "dnc_reason", "fit", "fit_confidence", "fit_reason",
    "enrichment_notes", "enriched_at", "judged_at", "last_query", "reply_category", "email_check", "shortlist",
    "meeting_status", "meeting_at",
}


def _d(row):
    return dict(row) if row is not None else None


def get_lead(lead_id):
    with get_conn() as conn:
        return _d(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())


def _priority(conn, campaign=""):
    """Channel order for a lead: its campaign's own order if set, else the global one."""
    p = None
    if campaign:
        r = conn.execute("SELECT channel_priority FROM campaigns WHERE name = ?", (campaign,)).fetchone()
        if r and r["channel_priority"]:
            try:
                p = json.loads(r["channel_priority"])
            except ValueError:
                p = None
    if not p:
        p = get_settings(conn).get("channel_priority") or schema.DEFAULT_CHANNEL_PRIORITY
    return [x for x in p if x in schema.CHANNELS] or schema.DEFAULT_CHANNEL_PRIORITY


def _campaign_prefs(conn, campaign=""):
    """(calling code, favour-no-website) for leads in this campaign: its own values if set,
    else the account's."""
    cc, favor = "", ""
    if campaign:
        r = conn.execute("SELECT country_code, score_no_website FROM campaigns WHERE name = ?",
                         (campaign,)).fetchone()
        if r:
            cc, favor = r["country_code"] or "", r["score_no_website"] or ""
    if favor not in ("yes", "no"):
        favor = "yes" if get_settings(conn).get("score_no_website", True) else "no"
    return cc, favor == "yes"


def campaign_calling_code(campaign):
    with get_conn() as conn:
        return _campaign_prefs(conn, canonical_campaign(conn, campaign))[0]


def canonical_campaign(conn, name):
    """Campaign names are case-insensitive: 'DFW' and 'dfw' are the same campaign."""
    name = (name or "").strip()
    if not name:
        return ""
    r = conn.execute("SELECT name FROM campaigns WHERE lower(name) = lower(?)", (name,)).fetchone()
    return r["name"] if r else name


def ensure_campaign(conn, name):
    if name:
        conn.execute("INSERT OR IGNORE INTO campaigns(name, created_at) VALUES(?, ?)",
                     (name, schema.now_iso()))


_BRANCH_SPLIT = re.compile(r"\s+(?:-|\u2013|\u2014|\||@)\s+|\s*\(([^)]*)\)\s*$")


def branch_label(name):
    """'Prime Dental - Al Reem' -> 'alreem'; '' when the name carries no branch part."""
    parts = _BRANCH_SPLIT.split(name or "")
    tail = [p for p in parts[1:] if p]
    return re.sub(r"[^a-z0-9]", "", tail[-1].lower()) if tail else ""


def _different_place(row, n):
    """True when two records clearly describe two different places, even though they share a
    phone, website or name: both carry Google place ids that differ, or both carry branch
    names that differ ('Prime Dental - Reem' vs 'Prime Dental - Yas')."""
    a = schema.place_key(row["place_id"] if "place_id" in row.keys() else "", row["google_maps_url"])
    b = schema.place_key(n.get("place_id"), n.get("google_maps_url"))
    if a and b and a.split(":", 1)[0] == b.split(":", 1)[0] and a != b:
        return True
    la, lb = branch_label(row["business_name"]), branch_label(n.get("business_name"))
    if la and lb and la != lb:
        return True
    # Different names on top of a different phone or a different street address: a sibling
    # branch that shares the group's website or central number, not a second copy.
    na, nb = (row["name_key"] or "").partition("|")[0], (n.get("name_key") or "").partition("|")[0]
    if na and nb and na != nb and difflib.SequenceMatcher(None, na, nb).ratio() < 0.85:
        if row["phone"] and n.get("phone") and row["phone"] != n["phone"]:
            return True
        if _addresses_differ(row["address"], n.get("address")):
            return True
    return False


def _conflicts(row, n):
    """For a match on the name alone: do the two records disagree on anything that identifies a
    business? Two "Smile Dental Clinic"s in one city with different phones are two clinics."""
    if _different_place(row, n):
        return True
    if row["website_domain"] and n.get("website_domain") and row["website_domain"] != n["website_domain"]:
        return True
    # Different phones alone could be one clinic's landline (Maps) and mobile (Instagram); with
    # two different street addresses as well, it's two clinics.
    if row["phone"] and n.get("phone") and row["phone"] != n["phone"]:
        return _addresses_differ(row["address"], n.get("address"))
    return False


def _addr_tokens(a):
    return {t for t in re.findall(r"[a-z0-9]+", (a or "").lower()) if len(t) > 2}


def _addresses_differ(a, b):
    ta, tb = _addr_tokens(a), _addr_tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) < 0.6


def find_existing(conn, n, exclude_id=None):
    """Find a lead that is probably the same business. Checks, in order: Google place id, phone,
    email, real-website domain, social/listing URLs, then business name (+city).
    A shared phone or website isn't enough when the two are clearly different places (chain
    branches), and a shared name isn't enough when phones or websites disagree."""
    excl = " AND id != ?" if exclude_id else ""
    xp = (exclude_id,) if exclude_id else ()
    if n.get("place_id"):
        row = conn.execute(f"SELECT * FROM leads WHERE place_id = ?{excl} LIMIT 1", (n["place_id"], *xp)).fetchone()
        if row:
            return row
    for col in ("phone", "email", "website_domain", "instagram_url",
                "facebook_url", "yelp_url", "google_maps_url"):
        val = n.get(col)
        if val:
            for row in conn.execute(f"SELECT * FROM leads WHERE {col} = ?{excl} LIMIT 25", (val, *xp)).fetchall():
                if col == "google_maps_url" or not _different_place(row, n):
                    return row
    key = n.get("name_key")
    if key:
        name_part, _, city_part = key.partition("|")
        for r in conn.execute(f"SELECT * FROM leads WHERE name_key LIKE ?{excl}", (name_part + "|%", *xp)).fetchall():
            row_city = (r["name_key"] or "").partition("|")[2]
            if (not city_part or not row_city or city_part == row_city) and not _conflicts(r, n):
                return r
    return None


def already_emailed(email, exclude_id):
    """Another lead with this exact address that has already been emailed, or None."""
    if not email:
        return None
    with get_conn() as conn:
        r = conn.execute("SELECT id, business_name FROM leads WHERE lower(email) = lower(?) AND id != ? "
                         "AND (send_status = 'sent' OR sent_at IS NOT NULL) LIMIT 1", (email, exclude_id)).fetchone()
    return dict(r) if r else None


def branches_of(lead):
    """Other leads that are probably branches of the same business (shared phone or website)."""
    conds, params = [], []
    for col in ("phone", "website_domain"):
        if lead.get(col):
            conds.append(f"{col} = ?")
            params.append(lead[col])
    if not conds:
        return []
    with get_conn() as conn:
        rows = conn.execute(f"SELECT id, business_name, address, stage, send_status FROM leads "
                            f"WHERE ({' OR '.join(conds)}) AND id != ? ORDER BY id LIMIT 50",
                            (*params, lead["id"])).fetchall()
    return [dict(r) for r in rows]


def _write_data(conn, lead_id, merged, extra=None):
    """Normalise a merged lead dict and write all data columns, plus the
    derived channel and score. `extra` = additional column values to set."""
    cc, favor = _campaign_prefs(conn, merged.get("campaign") or "")
    with schema.calling_code(cc):
        n = schema.normalize_lead(merged)
    score, reasons = schema.score_lead(n, favor)
    cols = {c: n[c] for c in schema.DATA_COLUMNS}
    cols["score"], cols["score_reasons"] = score, reasons
    if not merged.get("channel_locked"):
        cols["channel"] = schema.derive_channel(n, _priority(conn, merged.get("campaign") or ""))
    if extra:
        cols.update(extra)
    cols["updated_at"] = schema.now_iso()
    sets = ", ".join(f"{k} = ?" for k in cols)
    conn.execute(f"UPDATE leads SET {sets} WHERE id = ?", (*cols.values(), lead_id))


def upsert_lead(raw, campaign="", source="", query=""):
    """Insert a lead, or merge into an existing one (blank fields only -- a
    value you already have is never overwritten). Returns (id, is_new)."""
    with get_conn() as conn:
        cc, favor = _campaign_prefs(conn, canonical_campaign(conn, campaign))
        with schema.calling_code(cc):
            n = schema.normalize_lead(raw)
        existing = find_existing(conn, n)
        if existing:
            merged = dict(existing)
            changed = False
            for k in schema.DATA_COLUMNS:
                if k in schema.DERIVED_COLUMNS:
                    continue
                cur, new = merged.get(k), n.get(k)
                if k == "review_count":
                    if new and new > (cur or 0):
                        merged[k], changed = new, True
                elif cur in ("", None) and new not in ("", None):
                    merged[k], changed = new, True
            if changed:
                _write_data(conn, existing["id"], merged)
            return existing["id"], False

        cap = config.env_int("MAX_LEADS_PER_USER", 5000)          # 0 = unlimited
        import plans
        plan_cap = plans.cap("leads")
        if plan_cap is not None:
            cap = min(cap, plan_cap) if cap else plan_cap
        if cap and conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] >= cap:
            raise LimitError(f"You've reached the limit of {cap:,} leads for this account. Export a CSV, then delete "
                             "leads you no longer need -- or upgrade the plan (ask the admin).")
        now = schema.now_iso()
        campaign = canonical_campaign(conn, campaign)
        ensure_campaign(conn, campaign)
        score, reasons = schema.score_lead(n, favor)
        row = {c: n[c] for c in schema.DATA_COLUMNS}
        row.update({
            "campaign": campaign, "source": source or "", "last_query": query or "",
            "score": score, "score_reasons": reasons,
            "channel": schema.derive_channel(n, _priority(conn, campaign)),
            "created_at": now, "updated_at": now,
        })
        cur = conn.execute(
            f"INSERT INTO leads ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        lead_id = cur.lastrowid
        conn.execute(
            "INSERT INTO events(lead_id, kind, detail, created_at) VALUES (?,?,?,?)",
            (lead_id, "created", source or "manual", now),
        )
        return lead_id, True


def update_lead(lead_id, fields):
    """Apply changes to a lead. Data fields are re-normalised (so a phone typed
    as '(214) 555-0100' is stored as +12145550100); channel and score are
    recomputed. Raises ValueError for invalid stage/status/channel values."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if row is None:
            return None
        merged = dict(row)
        extra = {}
        f = dict(fields)

        if "stage" in f and f["stage"] not in schema.STAGES:
            raise ValueError(f"invalid stage '{f['stage']}'")
        if "shortlist" in f:
            f["shortlist"] = _same_spelling(conn, schema.clean_shortlist(f["shortlist"]))
        if "send_status" in f and f["send_status"] not in schema.SEND_STATUSES:
            raise ValueError(f"invalid send_status '{f['send_status']}'")
        if "phone" in f:
            merged["phone_raw"] = f["phone"]
        if "channel" in f:
            ch = f.pop("channel")
            if ch in ("", None, "auto"):
                merged["channel_locked"] = 0
                extra["channel_locked"] = 0
            elif ch in schema.CHANNELS:
                merged["channel_locked"] = 1
                extra.update({"channel_locked": 1, "channel": ch})
            else:
                raise ValueError(f"invalid channel '{ch}'")
        for k, v in f.items():
            if k == "campaign":
                v = canonical_campaign(conn, v)
                ensure_campaign(conn, v)
                merged["campaign"] = v
                extra["campaign"] = v
            elif k in schema.DATA_COLUMNS:
                merged[k] = v
            elif k in LIFECYCLE_WRITABLE:
                if k == "do_not_contact":
                    v = schema.to_bool_int(v)
                if k == "fit" and v not in (None, ""):
                    v = 1 if str(v).lower() in ("1", "true", "yes") else 0
                if k == "fit" and v == "":
                    v = None
                extra[k] = v
        _write_data(conn, lead_id, merged, extra)
        return _d(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())


SEND_EVENT_KINDS = ("email_sent", "followup_sent", "manual_sent", "manual_followup")


def _same_spelling(conn, name):
    """'vip' joins an existing 'VIP' category instead of starting a second one."""
    if not name or name in schema.SHORTLISTS:
        return name
    row = conn.execute("SELECT shortlist FROM leads WHERE shortlist = ? COLLATE NOCASE LIMIT 1", (name,)).fetchone()
    return row[0] if row else name


def shortlist_categories():
    """Built-in categories first (even when empty), then the custom ones in use, with lead counts."""
    with get_conn() as conn:
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT shortlist, COUNT(*) FROM leads WHERE shortlist != '' GROUP BY shortlist").fetchall()}
    out = [{"name": k, "builtin": True, "count": counts.pop(k, 0)} for k in schema.SHORTLISTS]
    out += [{"name": k, "builtin": False, "count": v} for k, v in sorted(counts.items(), key=lambda kv: kv[0].lower())]
    return out


def emailed_lead_ids(ids):
    """The ids among `ids` of leads that have been contacted: send_status 'sent', sent_at or
    last_sent_at set, or any send event recorded for them."""
    ids = [int(i) for i in ids or []]
    out = set()
    with get_conn() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            q = ",".join("?" for _ in chunk)
            for r in conn.execute(f"SELECT id FROM leads WHERE id IN ({q}) AND (send_status = 'sent' OR "
                                  f"COALESCE(sent_at, '') != '' OR COALESCE(last_sent_at, '') != '')", chunk):
                out.add(r[0])
            k = ",".join("?" for _ in SEND_EVENT_KINDS)
            for r in conn.execute(f"SELECT DISTINCT lead_id FROM events WHERE lead_id IN ({q}) AND kind IN ({k})",
                                  (*chunk, *SEND_EVENT_KINDS)):
                out.add(r[0])
    return out


def campaign_lead_ids(name):
    with get_conn() as conn:
        name = canonical_campaign(conn, name)
        return [r[0] for r in conn.execute("SELECT id FROM leads WHERE campaign = ?", (name,)).fetchall()]


def leads_in_stages(ids, stages):
    ids = [int(i) for i in ids or []]
    n = 0
    with get_conn() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            q, k = ",".join("?" for _ in chunk), ",".join("?" for _ in stages)
            n += conn.execute(f"SELECT COUNT(*) FROM leads WHERE id IN ({q}) AND stage IN ({k})",
                              (*chunk, *stages)).fetchone()[0]
    return n


def delete_leads(ids):
    if not ids:
        return 0
    with get_conn() as conn:
        q = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM events WHERE lead_id IN ({q})", tuple(ids))
        return conn.execute(f"DELETE FROM leads WHERE id IN ({q})", tuple(ids)).rowcount


def recompute_channels(campaign=None):
    """Re-derive the channel for every lead that isn't hand-locked (after a
    channel-order setting changes). campaign=None means all campaigns."""
    with get_conn() as conn:
        cache = {}
        sql = "SELECT * FROM leads WHERE channel_locked = 0"
        params = ()
        if campaign is not None:
            sql += " AND campaign = ?"
            params = (campaign,)
        for r in conn.execute(sql, params).fetchall():
            camp = r["campaign"] or ""
            if camp not in cache:
                cache[camp] = _priority(conn, camp)
            ch = schema.derive_channel(dict(r), cache[camp])
            if ch != r["channel"]:
                conn.execute("UPDATE leads SET channel = ? WHERE id = ?", (ch, r["id"]))


_SORTS = {
    "score": "score DESC, id DESC",
    "newest": "id DESC",
    "oldest": "id ASC",
    "name": "business_name COLLATE NOCASE ASC",
}


def _where(f):
    clauses, params = [], []
    f = f or {}
    if f.get("ids"):
        clauses.append(f"id IN ({','.join('?' for _ in f['ids'])})")
        params += list(f["ids"])
    if f.get("q"):
        q = str(f["q"]).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{q}%"
        clauses.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in (
            "business_name", "email", "phone", "phone_raw", "city", "notes", "contact_name")) + ")")
        params += [like] * 7
    if f.get("campaign") == "__none__":          # leads that aren't in any campaign
        clauses.append("campaign = ''")
    # company size and revenue: leads with no figure pass, so they aren't silently dropped
    for key, col, op in (("min_employees", "employee_count", ">="), ("max_employees", "employee_count", "<="),
                         ("min_revenue", "annual_revenue", ">=")):
        if f.get(key) not in (None, ""):
            try:
                clauses.append(f"({col} IS NULL OR {col} {op} ?)")
                params.append(int(float(f[key])))
            except (TypeError, ValueError):
                clauses.pop()
                raise ValueError(f"{key} must be a number")
    if f.get("shortlist") == "__none__":
        clauses.append("shortlist = ''")
    for col in ("campaign", "stage", "channel", "source", "trade", "send_status", "shortlist"):
        if f.get(col) and not (f[col] == "__none__" and col in ("campaign", "shortlist")):
            clauses.append(f"{col} = ?")
            params.append(f[col])
    fit = f.get("fit")
    if fit in ("1", "0", 1, 0):
        clauses.append("fit = ?")
        params.append(int(fit))
    elif fit in ("null", "unjudged"):
        clauses.append("fit IS NULL")
    if f.get("not_rejected"):
        clauses.append("(fit IS NULL OR fit = 1)")
    if f.get("enriched") == "yes":
        clauses.append("enriched_at IS NOT NULL")
    elif f.get("enriched") == "no":
        clauses.append("enriched_at IS NULL")
    if f.get("drafted") == "yes":
        clauses.append("message != ''")
    elif f.get("drafted") == "no":
        clauses.append("message = ''")
    if f.get("min_score") not in (None, ""):
        clauses.append("score >= ?")
        params.append(int(f["min_score"]))
    if f.get("dnc") == "no":
        clauses.append("do_not_contact = 0")
    has = f.get("has")
    if has == "email":
        clauses.append("email != ''")
    elif has == "phone":
        clauses.append("(phone != '' OR phone_raw != '')")
    elif has == "no_email":
        clauses.append("email = ''")
    elif has == "website":
        clauses.append("has_website = 1")
    elif has == "no_website":
        clauses.append("has_website = 0")
    if f.get("sent") == "drafted":                # written, not sent yet
        clauses.append("message != '' AND send_status = 'unsent'")
    elif f.get("sent") == "none":                 # nothing written
        clauses.append("message = '' AND send_status = 'unsent'")
    elif f.get("sent") in ("sent", "failed"):
        clauses.append("send_status = ?")
        params.append(f["sent"])
    if f.get("hand"):                             # reachable, but not by email: sent by a person
        clauses.append("channel NOT IN ('email', 'unknown')")
    if f.get("open_stage"):
        clauses.append("stage IN ('new', 'contacted')")
    if f.get("reachable"):
        clauses.append("channel != 'unknown'")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_leads(filters=None, sort="score", limit=50, offset=0):
    where, params = _where(filters)
    order = _SORTS.get(sort, _SORTS["score"])
    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM leads{where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM leads{where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows], total


def select_ids(filters=None, limit=None):
    where, params = _where(filters)
    sql = f"SELECT id FROM leads{where} ORDER BY score DESC, id ASC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with get_conn() as conn:
        return [r["id"] for r in conn.execute(sql, params).fetchall()]


def repair_missing_names():
    """Leads imported before name columns like "Clinic Name" were recognised have a blank
    business name, with the real one parked in their notes as "Clinic Name: Acme Dental".
    Move it back where it belongs. Safe to run any number of times. Returns how many were fixed."""
    with get_conn() as conn:
        rows = conn.execute("SELECT id, notes FROM leads WHERE business_name = '' AND notes LIKE '%:%'").fetchall()
    fixed = 0
    for r in rows:
        parts = [p for p in (r["notes"] or "").split("; ")]
        for i, part in enumerate(parts):
            header, sep, value = part.partition(": ")
            key = re.sub(r"[^a-z0-9]+", "_", header.strip().lower()).strip("_")
            if sep and value.strip() and len(header) <= 60 and schema.name_header_target(key) == "business_name":
                update_lead(r["id"], {"business_name": value.strip(),
                                      "notes": "; ".join(parts[:i] + parts[i + 1:])})
                fixed += 1
                break
    return fixed


def renormalize_phones():
    """Re-read every phone number that couldn't be understood before (for instance after the
    default country code changes). Returns how many now have a usable number."""
    with get_conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM leads WHERE phone = '' AND phone_raw != ''").fetchall()]
    fixed = 0
    with batch():
        for i in ids:
            lead = update_lead(i, {})
            fixed += bool(lead and lead["phone"])
    return fixed


def replies_waiting(campaign="", limit=25):
    """Leads who answered and haven't been dealt with yet (stage is still 'replied'),
    newest reply first, each with the opening of what they wrote."""
    where, params = "l.stage = 'replied' AND l.do_not_contact = 0", []
    if campaign:
        where += " AND l.campaign = ?"
        params.append(campaign)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT l.id, l.business_name, l.campaign, l.channel, l.email, l.phone, l.updated_at, l.reply_category,
                       (SELECT e.detail FROM events e WHERE e.lead_id = l.id AND e.kind = 'reply'
                        ORDER BY e.id DESC LIMIT 1) AS reply,
                       (SELECT e.created_at FROM events e WHERE e.lead_id = l.id AND e.kind IN ('reply', 'stage')
                        ORDER BY e.id DESC LIMIT 1) AS replied_at
                FROM leads l WHERE {where}
                ORDER BY CASE l.reply_category WHEN 'interested' THEN 0 WHEN 'question' THEN 1 WHEN 'wrong_person' THEN 2
                         WHEN 'not_now' THEN 4 WHEN 'not_interested' THEN 5 ELSE 3 END,
                         replied_at DESC, l.id DESC LIMIT ?""", (*params, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["snippet"] = (json.loads(d.pop("reply") or "{}") or {}).get("snippet", "")
        except (ValueError, AttributeError):
            d["snippet"] = ""
        out.append(d)
    return out


def listing_urls():
    """Every Google Maps / Yelp listing URL already stored, so a scrape can skip
    listings it has saved before instead of opening them again."""
    with get_conn() as conn:
        rows = conn.execute("SELECT google_maps_url g, yelp_url y FROM leads "
                            "WHERE google_maps_url != '' OR yelp_url != ''").fetchall()
    return [u for r in rows for u in (r["g"], r["y"]) if u]


SUGGEST_FIELDS = ("scrape_query", "scrape_location", "lead_search")


def suggest(field, q, limit=8, context=""):
    """Autocomplete with no outside service. Search terms and places come first from this
    account's own past scrapes and leads, then from the built-in directory (business types;
    ~57,000 places). The All leads box suggests names / cities / trades of leads already here."""
    if field not in SUGGEST_FIELDS:
        raise ValueError("Unknown suggestion field")
    q = re.sub(r"\s+", " ", (q or "")).strip()
    if len(q) < 3:
        return []
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    limit = max(1, min(int(limit or 8), 20))
    cands = []
    with get_conn() as conn:
        if field in ("scrape_query", "scrape_location"):
            key = "query" if field == "scrape_query" else "location"
            for r in conn.execute("SELECT params FROM jobs WHERE kind = 'scrape' ORDER BY id DESC LIMIT 300"):
                try:
                    p = json.loads(r["params"] or "{}") or {}
                except ValueError:
                    continue
                if isinstance(p, dict):       # a run can hold several terms / places: "a; b; c"
                    cands += re.split(r"[;\n]+", str(p.get(key) or ""))
            for r in conn.execute(f"SELECT {key} v FROM schedules ORDER BY id DESC LIMIT 100"):
                cands += re.split(r"[;\n]+", str(r["v"] or ""))
            if field == "scrape_query":
                cands += [r["v"] for r in conn.execute(
                    "SELECT last_query v, COUNT(*) c FROM leads WHERE last_query LIKE ? ESCAPE '\\' "
                    "GROUP BY last_query ORDER BY c DESC LIMIT 20", (like,))]
            else:
                cands += [f"{r['city']}, {r['state']}" if r["state"] else r["city"] for r in conn.execute(
                    "SELECT city, state, COUNT(*) c FROM leads WHERE city LIKE ? ESCAPE '\\' "
                    "GROUP BY city, state ORDER BY c DESC LIMIT 20", (like,))]
        else:
            for col in ("business_name", "city", "contact_name", "trade"):
                cands += [r["v"] for r in conn.execute(
                    f"SELECT {col} v, COUNT(*) c FROM leads WHERE {col} LIKE ? ESCAPE '\\' "
                    f"GROUP BY {col} ORDER BY c DESC, {col} LIMIT ?", (like, limit))]
    ql, seen, starts, contains = q.lower(), set(), [], []
    for c in cands:
        c = re.sub(r"\s+", " ", str(c or "")).strip()
        cl = c.lower()
        if not c or cl in seen or ql not in cl or cl == ql:
            continue
        seen.add(cl)
        (starts if cl.startswith(ql) else contains).append(c[:120])
    out = starts + contains
    if field != "lead_search" and len(out) < limit:
        if field == "scrape_query":
            extra = directory.services(q, limit * 2)
        else:
            # places this account already works in (", TX" / ", India") are listed first
            # ...and so are places like the ones already typed into the box (`context`)
            typed = re.split(r"[;\n]+", str(context or ""))[:-1]
            prefer = {c.rsplit(", ", 1)[-1] for c in list(map(str, cands)) + typed if ", " in c}
            extra = directory.places(q, limit * 2, prefer={p.strip() for p in prefer})
        for c in extra:
            if c.lower() not in seen and c.lower() != ql:
                seen.add(c.lower())
                out.append(c)
    return out[:limit]


# -------------------------------------------------------------------- events

def set_meeting(lead_id, status, when=None, note=""):
    """Record a call with the lead: booked (with its time), held, no-show or cancelled ("" clears it).
    Booked or held moves a new / contacted / replied lead to qualified, so the funnel stays right;
    it never moves a lead backwards (won, lost and dead stay as they are)."""
    status = str(status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if status not in schema.MEETING_STATUSES:
        raise ValueError("Meeting status must be booked, held, no_show or cancelled")
    lead = get_lead(lead_id)
    if lead is None:
        return None
    fields = {"meeting_status": status}
    if when not in (None, ""):
        try:
            t = datetime.fromisoformat(str(when).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Give the call time as a date and time, e.g. 2026-12-15T10:30")
        if t.tzinfo is None:                       # typed in the page: the account's own time zone
            t = t.replace(tzinfo=local_zone())
        fields["meeting_at"] = t.isoformat(timespec="minutes")
    elif status == "":
        fields["meeting_at"] = None
    if status in ("booked", "held") and lead["stage"] in ("new", "contacted", "replied"):
        fields["stage"] = "qualified"
    update_lead(lead_id, fields)
    add_event(lead_id, f"meeting_{status or 'cleared'}",
              " ".join(x for x in (fields.get("meeting_at") or "", str(note or "")[:300]) if x))
    return get_lead(lead_id)


def add_event(lead_id, kind, detail=""):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO events(lead_id, kind, detail, created_at) VALUES (?,?,?,?)",
            (lead_id, kind, detail if isinstance(detail, str) else json.dumps(detail), schema.now_iso()),
        )


def list_events(lead_id, limit=50):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE lead_id = ? ORDER BY id DESC LIMIT ?", (lead_id, limit)
        ).fetchall()
    return [dict(r) for r in rows]


def event_exists(kind, needle):
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM events WHERE kind = ? AND detail LIKE ? LIMIT 1", (kind, f"%{needle}%")
        ).fetchone() is not None


def local_zone(settings=None):
    """The account's time zone (Settings > Sending), UTC when none is set or it isn't recognised."""
    name = ((settings if settings is not None else get_settings()).get("timezone") or "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 -- unknown name, or no time-zone data on this machine
            pass
    return timezone.utc


def count_jobs_today(kind, settings=None):
    """How many runs of this kind were started today (the account's own calendar day)."""
    now = datetime.now(local_zone(settings))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = ? AND created_at >= ?",
                            (kind, start.isoformat(timespec="seconds"))).fetchone()[0]


def count_events_today(kinds, settings=None):
    """How many of these events happened today -- "today" being the account's own calendar day."""
    now = datetime.now(local_zone(settings))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    q = ",".join("?" for _ in kinds)
    with get_conn() as conn:
        return conn.execute(
            f"SELECT COUNT(*) c FROM events WHERE kind IN ({q}) AND created_at >= ?",
            (*kinds, start.isoformat(timespec="seconds")),
        ).fetchone()["c"]


# --------------------------------------------------------------------- stats

def stats(campaign=""):
    where = "WHERE campaign = ?" if campaign else ""
    params = (campaign,) if campaign else ()
    with get_conn() as conn:
        def grp(col):
            return {r[0]: r[1] for r in conn.execute(
                f"SELECT {col}, COUNT(*) FROM leads {where} GROUP BY {col}", params).fetchall()}

        def one(extra):
            w = f"{where} AND {extra}" if where else f"WHERE {extra}"
            return conn.execute(f"SELECT COUNT(*) FROM leads {w}", params).fetchone()[0]

        total = conn.execute(f"SELECT COUNT(*) FROM leads {where}", params).fetchone()[0]
        return {
            "total": total,
            "by_stage": grp("stage"),
            "by_channel": grp("channel"),
            "by_send_status": grp("send_status"),
            "fit": {"yes": one("fit = 1"), "no": one("fit = 0"), "unjudged": one("fit IS NULL")},
            "enriched": one("enriched_at IS NOT NULL"),
            "drafted": one("message != ''"),
            "dnc": one("do_not_contact = 1"),
        }


def performance(campaign=""):
    """What's working: for every template, channel and campaign -- how many leads were contacted,
    how many answered, how many were interested, bounced or opted out. A lead counts once, however
    many follow-ups it got."""
    where, params = "WHERE l.sent_at IS NOT NULL", []
    if campaign:
        where += " AND l.campaign = ?"
        params.append(campaign)
    def rows(group_sql):
        with get_conn() as conn:
            out = []
            for r in conn.execute(f"""
                SELECT {group_sql} AS name, COUNT(*) AS contacted,
                       SUM(EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'reply')) AS replied,
                       SUM(l.reply_category IN ('interested', 'question')) AS interested,
                       SUM(EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'bounced')) AS bounced,
                       SUM(EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'optout')) AS opted_out,
                       SUM(l.stage IN ('qualified', 'won')) AS qualified, SUM(l.stage = 'won') AS won,
                       SUM(l.meeting_status IN ('booked', 'held')) AS booked, SUM(l.meeting_status = 'held') AS held,
                       SUM(l.follow_up_count > 0 AND EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'reply'
                           AND e.id > (SELECT MIN(f.id) FROM events f WHERE f.lead_id = l.id
                                       AND f.kind IN ('followup_sent', 'manual_followup')))) AS replied_after_followup
                FROM leads l {where} GROUP BY 1 ORDER BY contacted DESC LIMIT 50""", params).fetchall():
                d = {k: (r[k] or 0) if k != "name" else r[k] for k in r.keys()}
                n = d["contacted"] or 1
                d["reply_rate"] = round(100 * d["replied"] / n, 1)
                d["interested_rate"] = round(100 * d["interested"] / n, 1)
                d["bounce_rate"] = round(100 * d["bounced"] / n, 1)
                out.append(d)
            return out
    return {
        "by_template": rows("COALESCE(NULLIF(l.template_used, ''), '(written by the AI, no template)')"),
        "by_channel": rows("l.channel"),
        "by_campaign": [] if campaign else rows("COALESCE(NULLIF(l.campaign, ''), '(no campaign)')"),
    }


def experiment_report(campaigns, target=400):
    """Side-by-side numbers for an A/B test between campaigns, judged per DELIVERED first email
    (sent minus bounced), with the pilot kit's stop / keep-going rules applied as a verdict."""
    out = []
    with get_conn() as conn:
        for name in campaigns:
            name = canonical_campaign(conn, name)
            r = conn.execute("""
                SELECT COUNT(*) AS contacted,
                  SUM(EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'bounced')) AS bounced,
                  SUM(EXISTS(SELECT 1 FROM events e WHERE e.lead_id = l.id AND e.kind = 'reply')) AS replied,
                  SUM(l.reply_category IN ('interested', 'question')) AS positive,
                  SUM(l.meeting_status IN ('booked', 'held')) AS booked,
                  SUM(l.meeting_status = 'held') AS held
                FROM leads l WHERE l.campaign = ? AND l.sent_at IS NOT NULL""", (name,)).fetchone()
            d = {k: r[k] or 0 for k in r.keys()}
            d["campaign"] = name
            d["exists"] = bool(conn.execute("SELECT 1 FROM campaigns WHERE name = ?", (name,)).fetchone())
            d["delivered"] = max(0, d["contacted"] - d["bounced"])
            n = d["delivered"] or 1
            d["bounce_rate"] = round(100 * d["bounced"] / (d["contacted"] or 1), 1)
            d["reply_rate"] = round(100 * d["replied"] / n, 2)
            d["positive_rate"] = round(100 * d["positive"] / n, 2)
            d["booked_per_400"] = round(400 * d["booked"] / n, 1)
            d["target"] = target
            d["progress"] = min(100, round(100 * d["delivered"] / target)) if target else 100
            d["verdict"] = experiment_verdict(d, target)
            out.append(d)
    return out


def experiment_verdict(d, target=400):
    """The kill rules from the pilot kit, applied automatically (checked in this order)."""
    if d["contacted"] >= 40 and d["bounce_rate"] > 3:
        return "stop: bounces over 3% -- clean the list"
    if d["delivered"] >= 2 * target and d["booked"] < 2:
        return f"stop this segment: {d['delivered']} delivered and under 2 calls booked"
    if d["delivered"] < target:
        return f"running: {d['delivered']} of {target} delivered"
    if d["replied"] < target * 0.01:
        return "fix deliverability: under 1% replies -- test inbox placement before changing copy"
    if d["booked"] < 2:
        return "change one thing (subject, offer or segment) and send another 400"
    return "working: run the calls"


# ----------------------------------------------------------------- campaigns
# A campaign is a named push at one audience (e.g. "dallas-hvac"): its own leads,
# its own dashboard, and optionally its own fit criteria, "about you" text,
# message templates and channel order. Anything a campaign doesn't set falls back
# to the account-wide Settings.

CAMPAIGN_FIELDS = ("description", "status", "criteria", "business_info", "templates", "channel_priority",
                   "country_code", "score_no_website", "followup_steps", "inbox_ids")


def _campaign_row(r):
    d = dict(r)
    for k in ("templates", "channel_priority", "followup_steps", "inbox_ids"):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else None
        except ValueError:
            d[k] = None
    return d


def create_campaign(name, description=""):
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the campaign a name")
    if len(name) > 60 or "/" in name or "\\" in name:
        raise ValueError("Campaign names can be up to 60 characters and can't contain / or \\")
    if name.lower() == "default":
        raise ValueError("'default' is reserved -- pick another name")
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM campaigns WHERE lower(name) = lower(?)", (name,)).fetchone():
            raise ValueError(f"A campaign called '{name}' already exists")
        conn.execute("INSERT INTO campaigns(name, description, created_at) VALUES(?,?,?)",
                     (name, (description or "").strip(), schema.now_iso()))
    return name


def get_campaign(name):
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM campaigns WHERE name = ?", (canonical_campaign(conn, name),)).fetchone()
    return _campaign_row(r) if r else None


def list_campaigns():
    """All campaigns with the headline numbers shown on their cards."""
    with get_conn() as conn:
        stats = {r["campaign"]: dict(r) for r in conn.execute(
            """SELECT campaign, COUNT(*) AS leads,
                      SUM(CASE WHEN fit = 1 THEN 1 ELSE 0 END) AS fit_yes,
                      SUM(CASE WHEN send_status = 'sent' THEN 1 ELSE 0 END) AS contacted,
                      SUM(CASE WHEN stage IN ('replied','qualified','won') THEN 1 ELSE 0 END) AS replied,
                      SUM(CASE WHEN stage = 'won' THEN 1 ELSE 0 END) AS won
               FROM leads WHERE campaign != '' GROUP BY campaign""").fetchall()}
        rows = conn.execute("SELECT * FROM campaigns ORDER BY (status = 'archived'), lower(name)").fetchall()
    out = []
    for r in rows:
        d = _campaign_row(r)
        st = stats.get(d["name"], {})
        d.update({"leads": st.get("leads", 0), "fit_yes": st.get("fit_yes") or 0,
                  "contacted": st.get("contacted") or 0, "replied": st.get("replied") or 0,
                  "won": st.get("won") or 0,
                  "has_overrides": bool(d["business_info"] or d["templates"] or d["channel_priority"])})
        out.append(d)
    return out


def count_unassigned():
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM leads WHERE campaign = ''").fetchone()[0]


def save_campaign(name, fields):
    """Update a campaign's description, status, criteria and its settings overrides.
    templates / channel_priority: a list sets the override, None/[] clears it."""
    with get_conn() as conn:
        name = canonical_campaign(conn, name)
        if not conn.execute("SELECT 1 FROM campaigns WHERE name = ?", (name,)).fetchone():
            raise ValueError("Campaign not found")
        sets, vals = [], []
        for k, v in fields.items():
            if k not in CAMPAIGN_FIELDS:
                continue
            if k == "status" and v not in ("active", "archived"):
                raise ValueError("status must be active or archived")
            if k == "channel_priority":
                v = [c for c in (v or []) if c in schema.CHANNELS and c != "unknown"]
                v = json.dumps(v) if v else ""
            elif k == "country_code":
                v = re.sub(r"\D", "", str(v or ""))
                if v and not (1 <= len(v) <= 4):
                    raise ValueError("Country code should be 1-4 digits, e.g. 971 for the UAE")
            elif k == "score_no_website":
                v = v if v in ("yes", "no") else ""
            elif k == "followup_steps":
                v = clean_followup_steps(v)
                v = json.dumps(v) if v else ""
            elif k == "inbox_ids":
                # which mailboxes this campaign sends from; empty = any inbox, exactly as before
                import inboxes
                known = {"main"} | {ib["id"] for ib in inboxes.extra()}
                v = list(dict.fromkeys(str(x) for x in (v or []) if str(x) in known))
                v = json.dumps(v) if v else ""
            elif k == "templates":
                v = [t for t in (v or []) if (t.get("name") or "").strip() and (t.get("body") or "").strip()
                     and t.get("channel") in schema.CHANNELS]
                v = json.dumps([{"name": t["name"].strip(), "channel": t["channel"], "body": t["body"].strip()}
                                for t in v]) if v else ""
            else:
                v = (v or "").strip() if isinstance(v, str) or v is None else v
            sets.append(f"{k} = ?")
            vals.append(v)
        if sets:
            conn.execute(f"UPDATE campaigns SET {', '.join(sets)} WHERE name = ?", (*vals, name))
    if "channel_priority" in fields:
        recompute_channels(name)
    if "country_code" in fields or "score_no_website" in fields:
        refresh_campaign_leads(name, reread_phones="country_code" in fields)
    return get_campaign(name)


def drop_inbox_from_campaigns(inbox_id):
    """An inbox was deleted: take it off every campaign that was pinned to it."""
    with get_conn() as conn:
        for r in conn.execute("SELECT name, inbox_ids FROM campaigns WHERE inbox_ids != ''").fetchall():
            try:
                ids = json.loads(r["inbox_ids"])
            except ValueError:
                continue
            if inbox_id in ids:
                ids = [x for x in ids if x != inbox_id]
                conn.execute("UPDATE campaigns SET inbox_ids = ? WHERE name = ?", (json.dumps(ids) if ids else "", r["name"]))


def clean_followup_steps(steps):
    """[{days, body}, ...] -> up to 10 steps with 1-365 days; body may be '' (the AI writes it)."""
    out = []
    for x in (steps or [])[:10]:
        if not isinstance(x, dict):
            continue
        try:
            days = int(x.get("days"))
        except (TypeError, ValueError):
            raise ValueError("Each follow-up step needs a number of days to wait.")
        if not 1 <= days <= 365:
            raise ValueError("Follow-up steps wait between 1 and 365 days.")
        out.append({"days": days, "body": str(x.get("body") or "").strip()[:4000]})
    return out


def rescore_all():
    """Recompute every lead's score (after the account-wide scoring choice changes)."""
    with get_conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM leads").fetchall()]
    with batch():
        for i in ids:
            update_lead(i, {})


def refresh_campaign_leads(campaign, reread_phones=False):
    """Recompute score/channel for a campaign's leads (after its scoring or country changes);
    reread_phones also re-reads numbers that were written without a country code."""
    with get_conn() as conn:
        rows = conn.execute("SELECT id, phone_raw FROM leads WHERE campaign = ?", (campaign,)).fetchall()
    with batch():
        for r in rows:
            raw = (r["phone_raw"] or "").strip()
            if reread_phones and raw and not raw.startswith(("+", "00")):
                update_lead(r["id"], {"phone": raw})
            else:
                update_lead(r["id"], {})


def set_campaign_criteria(name, criteria):
    """Save fit criteria for a campaign ('default' = the account-wide fallback)."""
    if (name or "").strip().lower() == "default":
        set_settings({"default_criteria": criteria})
        return
    with get_conn() as conn:
        canon = canonical_campaign(conn, name)
        ensure_campaign(conn, canon)
    save_campaign(canon, {"criteria": criteria})


def get_campaign_criteria(name):
    with get_conn() as conn:
        if name:
            r = conn.execute("SELECT criteria FROM campaigns WHERE name = ?",
                             (canonical_campaign(conn, name),)).fetchone()
            if r and (r["criteria"] or "").strip():
                return r["criteria"]
        return get_settings(conn).get("default_criteria", "") or ""


def delete_campaign(name, delete_leads=False):
    """Remove a campaign. Its leads are kept (un-tagged) unless delete_leads."""
    with get_conn() as conn:
        name = canonical_campaign(conn, name)
        ids = [r["id"] for r in conn.execute("SELECT id FROM leads WHERE campaign = ?", (name,)).fetchall()]
        if delete_leads and ids:
            q = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM events WHERE lead_id IN ({q})", ids)
            conn.execute(f"DELETE FROM leads WHERE id IN ({q})", ids)
        else:
            conn.execute("UPDATE leads SET campaign = '' WHERE campaign = ?", (name,))
        conn.execute("DELETE FROM schedules WHERE campaign = ?", (name,))
        conn.execute("DELETE FROM campaigns WHERE name = ?", (name,))
    recompute_channels("")
    return len(ids)


def effective_settings(campaign=""):
    """Account settings with the campaign's overrides applied (blank = inherit)."""
    with get_conn() as conn:
        s = get_settings(conn)
        if campaign:
            r = conn.execute("SELECT * FROM campaigns WHERE name = ?", (campaign,)).fetchone()
            if r:
                d = _campaign_row(r)
                if (d["business_info"] or "").strip():
                    s["business_info"] = d["business_info"]
                if d["templates"]:
                    s["templates"] = d["templates"]
                if d["channel_priority"]:
                    s["channel_priority"] = d["channel_priority"]
                if d.get("followup_steps"):
                    s["followup_steps"] = d["followup_steps"]
    return s


def _group(conn, col, campaign, limit=8):
    return [{"name": r[0] or "(none)", "count": r[1]} for r in conn.execute(
        f"SELECT {col}, COUNT(*) c FROM leads WHERE campaign = ? GROUP BY {col} ORDER BY c DESC LIMIT ?",
        (campaign, limit)).fetchall()]


def campaign_dashboard(name):
    """Everything the campaign's own dashboard shows."""
    with get_conn() as conn:
        name = canonical_campaign(conn, name)
        camp = conn.execute("SELECT * FROM campaigns WHERE name = ?", (name,)).fetchone()
        if camp is None:
            return None

        def one(extra=""):
            sql = "SELECT COUNT(*) FROM leads WHERE campaign = ?" + (f" AND {extra}" if extra else "")
            return conn.execute(sql, (name,)).fetchone()[0]

        in_play = "(fit IS NULL OR fit = 1) AND do_not_contact = 0"
        total = one()
        funnel = [
            {"key": "leads", "label": "Leads", "count": total},
            {"key": "in_play", "label": "Still in play", "count": one(in_play)},
            {"key": "contacted", "label": "Contacted", "count": one("send_status = 'sent'")},
            {"key": "replied", "label": "Replied", "count": one("stage IN ('replied','qualified','won')")},
            {"key": "qualified", "label": "Qualified", "count": one("stage IN ('qualified','won')")},
            {"key": "won", "label": "Won", "count": one("stage = 'won'")},
        ]
        f = {x["key"]: x["count"] for x in funnel}
        judged = one("fit IS NOT NULL")
        rates = {
            "reply_rate": round(100 * f["replied"] / f["contacted"], 1) if f["contacted"] else None,
            "win_rate": round(100 * f["won"] / f["contacted"], 1) if f["contacted"] else None,
            "fit_rate": round(100 * one("fit = 1") / judged, 1) if judged else None,
        }
        progress = {"enriched": one("enriched_at IS NOT NULL"), "judged": judged,
                    "drafted": one("message != ''"), "total": total}
        ready = "send_status = 'unsent' AND message != '' AND stage IN ('new','contacted') AND " + in_play
        queue = {
            "needs_enrich": one("enriched_at IS NULL AND do_not_contact = 0"),
            "needs_judge": one("fit IS NULL AND do_not_contact = 0"),
            "needs_draft": one(f"message = '' AND {in_play}"),
            "ready_email": one(f"channel = 'email' AND {ready}"),
            "hand_queue": one(f"channel NOT IN ('email','unknown') AND {ready}"),
        }

        # last 14 days of activity
        today = datetime.now(timezone.utc).date()
        days = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
        sent = {d: 0 for d in days}
        replies = {d: 0 for d in days}
        for r in conn.execute(
                """SELECT substr(e.created_at, 1, 10) d, e.kind, COUNT(*) c FROM events e
                   JOIN leads l ON l.id = e.lead_id
                   WHERE l.campaign = ? AND e.created_at >= ?
                     AND e.kind IN ('email_sent','followup_sent','manual_sent','reply')
                   GROUP BY d, e.kind""", (name, days[0])).fetchall():
            target = replies if r["kind"] == "reply" else sent
            target[r["d"]] = target.get(r["d"], 0) + r["c"]
        series = [{"date": d, "sent": sent[d], "replies": replies[d]} for d in days]

        recent = [dict(r) for r in conn.execute(
            """SELECT e.id, e.kind, e.detail, e.created_at, l.id AS lead_id, l.business_name
               FROM events e JOIN leads l ON l.id = e.lead_id
               WHERE l.campaign = ? AND e.kind IN
                 ('email_sent','followup_sent','manual_sent','reply','optout','stage','enriched')
               ORDER BY e.id DESC LIMIT 12""", (name,)).fetchall()]

        return {
            "campaign": _campaign_row(camp), "funnel": funnel, "rates": rates, "progress": progress,
            "queue": queue, "series": series, "recent": recent,
            "by_channel": _group(conn, "channel", name), "by_trade": _group(conn, "trade", name),
            "by_city": _group(conn, "city", name, 6), "by_source": _group(conn, "source", name),
            "by_stage": _group(conn, "stage", name),
            "shortlist": {r[0]: r[1] for r in conn.execute(
                "SELECT shortlist, COUNT(*) FROM leads WHERE campaign = ? AND shortlist != '' GROUP BY shortlist",
                (name,)).fetchall()},
        }


# --------------------------------------------------------------- suppression

def suppression_values_for(lead):
    """Every identifier of a lead that a do-not-contact entry could match."""
    vals = [lead.get("email"), lead.get("phone"), lead.get("instagram_url"), lead.get("facebook_url")]
    return [v.lower() for v in vals if v]


def is_suppressed(lead):
    vals = suppression_values_for(lead)
    if not vals:
        return False
    with get_conn() as conn:
        q = ",".join("?" for _ in vals)
        return conn.execute(f"SELECT 1 FROM suppression WHERE value IN ({q}) LIMIT 1", vals).fetchone() is not None


def add_suppression(value, reason="manual"):
    """Add an email, phone, or Instagram/Facebook URL to the do-not-contact
    list, and flag every matching lead."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("value is required")
    email = schema.norm_email(raw)
    if email:
        v, kind = email, "email"
    elif schema.norm_phone(raw):
        v, kind = schema.norm_phone(raw), "phone"
    elif "instagram" in raw.lower() or raw.startswith("@"):
        v, kind = schema.norm_instagram(raw).lower(), "instagram"
    elif "facebook" in raw.lower() or "fb.com" in raw.lower():
        v, kind = schema.norm_facebook(raw).lower(), "facebook"
    else:
        raise ValueError("Enter an email, a phone number, or an Instagram/Facebook URL")
    if not v:
        raise ValueError("Couldn't read that value")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO suppression(value, kind, reason, added_at) VALUES(?,?,?,?) "
            "ON CONFLICT(value) DO UPDATE SET reason=excluded.reason",
            (v, kind, reason, schema.now_iso()),
        )
        col = {"email": "email", "phone": "phone", "instagram": "instagram_url", "facebook": "facebook_url"}[kind]
        conn.execute(
            f"UPDATE leads SET do_not_contact = 1, dnc_reason = ?, updated_at = ? WHERE lower({col}) = ?",
            (reason, schema.now_iso(), v),
        )
    return v


def list_suppression():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM suppression ORDER BY added_at DESC").fetchall()]


def remove_suppression(value):
    """Take an entry off the list, and un-flag the leads it had flagged -- unless another
    entry (say their phone number) still covers them."""
    v = (value or "").strip().lower()
    with get_conn() as conn:
        row = conn.execute("SELECT kind FROM suppression WHERE value = ?", (v,)).fetchone()
        n = conn.execute("DELETE FROM suppression WHERE value = ?", (v,)).rowcount
        col = {"email": "email", "phone": "phone", "instagram": "instagram_url",
               "facebook": "facebook_url"}.get(row["kind"] if row else "")
        leads = [dict(r) for r in conn.execute(
            f"SELECT * FROM leads WHERE do_not_contact = 1 AND lower({col}) = ?", (v,)).fetchall()] if col else []
    for lead in leads:
        if not is_suppressed(lead):
            with get_conn() as conn:
                conn.execute("UPDATE leads SET do_not_contact = 0, dnc_reason = '', updated_at = ? WHERE id = ?",
                             (schema.now_iso(), lead["id"]))
    return n


# ---------------------------------------------------------------------- jobs

def create_job(kind, params=None):
    campaign = ((params or {}).get("campaign") or "") if isinstance(params, dict) else ""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO jobs(kind, params, status, created_at, campaign) VALUES(?,?,?,?,?)",
            (kind, json.dumps(params or {}), "queued", schema.now_iso(), campaign),
        )
        return cur.lastrowid


def update_job(job_id, **fields):
    if not fields:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), job_id),
        )


def get_job(job_id):
    with get_conn() as conn:
        return _d(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


LOG_TAIL_LINES = 12


def list_jobs(kinds=None, limit=15, campaign=None, full_logs=None):
    """Recent runs, newest first. full_logs: None = every log in full; otherwise a set of job ids
    whose whole log is wanted -- the rest carry only their last few lines (log_more = True), which
    keeps the page's every-two-seconds refresh small."""
    clauses, params = [], []
    if kinds:
        clauses.append(f"kind IN ({','.join('?' for _ in kinds)})")
        params += list(kinds)
    if campaign is not None:
        clauses.append("campaign = ?")
        params.append(campaign)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn() as conn:
        rows = conn.execute(f"SELECT * FROM jobs{where} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
    out = [dict(r) for r in rows]
    if full_logs is not None:
        for j in out:
            lines = (j["log"] or "").split("\n")
            j["log_more"] = j["id"] not in full_logs and len(lines) > LOG_TAIL_LINES
            if j["log_more"]:
                j["log"] = "\n".join(lines[-LOG_TAIL_LINES:])
    return out


# ----------------------------------------------------------------- schedules

def create_schedule(platform, query, location, max_results, campaign, interval_hours, only_no_website=False):
    now = schema.now_iso()
    with get_conn() as conn:
        return conn.execute(
            "INSERT INTO schedules(platform, query, location, max_results, campaign, interval_hours, next_run_at, "
            "active, only_no_website) VALUES(?,?,?,?,?,?,?,1,?)",
            (platform, query, location, max_results, campaign, interval_hours, now, 1 if only_no_website else 0),
        ).lastrowid


def list_schedules():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM schedules ORDER BY id DESC").fetchall()]


def set_schedule_active(sid, active):
    with get_conn() as conn:
        conn.execute("UPDATE schedules SET active = ? WHERE id = ?", (1 if active else 0, sid))


def delete_schedule(sid):
    with get_conn() as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (sid,))


def due_schedules():
    now = schema.now_iso()
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM schedules WHERE active = 1 AND next_run_at <= ?", (now,)).fetchall()]


def mark_schedule_ran(sid, interval_hours):
    now = datetime.now(timezone.utc)
    nxt = (now + timedelta(hours=interval_hours)).isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute("UPDATE schedules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                     (now.isoformat(timespec="seconds"), nxt, sid))


# -------------------------------------------------------------------- usage

def _month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def usage_get(key):
    with get_conn() as conn:
        r = conn.execute("SELECT count FROM usage WHERE month = ? AND key = ?", (_month(), key)).fetchone()
        return r["count"] if r else 0


def usage_add(key, n=1):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO usage(month, key, count) VALUES(?,?,?) "
            "ON CONFLICT(month, key) DO UPDATE SET count = count + excluded.count",
            (_month(), key, n),
        )
