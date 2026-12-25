"""
RTC Service Desk - Smart Campus & Lab Resource Issue Tracker (version 2)
IT HAPPENS @ RAALE #15 - Rathinam Technical Campus - team THE WARRIORS

Single-file Flask + SQLite backend. Every business rule (roles, approval workflow, status
transitions, money visibility, validation, duplicates, SLA) is enforced here on the server,
never only in the browser.

Workflow (normal ticket):
  Open -> Assigned (nearest technician) -> technician inspects -> Pending Approval
  -> Service Manager approves -> Awaiting Quotation -> Management Team prices materials + labour
  -> Quote Review -> Service Manager approves -> Approved -> In Progress
  -> technician marks it fixed (photo) -> Awaiting Verification -> reporter confirms -> Resolved
Emergency tickets skip the approvals (Assigned -> In Progress) and alert all three admin levels.

Run:   pip install -r requirements.txt
       python app.py                  -> http://127.0.0.1:5000  (first visit: create the Super Admin)
       python app.py --demo           -> sample users + tickets in an EMPTY database (practice only)
       python app.py --run-jobs       -> run scheduled maintenance / escalation checks once (for a cron task)
"""
import calendar
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps

from flask import Flask, g, has_request_context, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash

import webpush

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path=os.path.join(BASE_DIR, ".env")):
    """Tiny .env reader (KEY=value per line) so settings work on Windows without extra packages."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()

# --------------------------------------------------------------------------
# Domain constants
# --------------------------------------------------------------------------
CATEGORIES = ["Electrical", "Plumbing", "Carpentry", "Civil / Masonry", "Painting", "Air Conditioning",
              "IT / Computers", "Network / Wi-Fi", "Housekeeping / Cleaning", "Other"]
OLD_CATEGORY_MAP = {"Hardware": "IT / Computers", "Software": "IT / Computers", "Network": "Network / Wi-Fi",
                    "Facility": "Other"}
PRIORITIES = ["Low", "Medium", "High"]
OLD_PRIORITY_MAP = {"Critical": "High"}
SLA_HOURS = {"High": 8, "Medium": 24, "Low": 72}

OPEN, ASSIGNED, PENDING = "Open", "Assigned", "Pending Approval"
AWAIT_Q, QREVIEW, APPROVED = "Awaiting Quotation", "Quote Review", "Approved"
PROGRESS, AV, RESOLVED = "In Progress", "Awaiting Verification", "Resolved"
CANCELLED, DUPLICATE = "Cancelled", "Duplicate"
STATUSES = [OPEN, ASSIGNED, PENDING, AWAIT_Q, QREVIEW, APPROVED, PROGRESS, AV, RESOLVED, CANCELLED, DUPLICATE]
CLOSED = (RESOLVED, CANCELLED, DUPLICATE)
WITH_TECH = (ASSIGNED, PENDING, AWAIT_Q, QREVIEW, APPROVED, PROGRESS, AV)   # a technician owns the job
PAUSED = (PENDING, AWAIT_Q, QREVIEW)          # waiting for approvals -> the SLA clock is paused

ROLES = ["reporter", "technician", "superadmin", "manager", "management"]
ROLE_LABELS = {"reporter": "Student / Staff", "technician": "Technician", "superadmin": "Super Admin",
               "manager": "Service Manager", "management": "Management Team"}
ROLE_ALIASES = {"admin": "superadmin", "super admin": "superadmin", "service manager": "manager",
                "management team": "management", "student": "reporter", "staff": "reporter"}
ADMIN_ROLES = ("superadmin", "manager", "management")   # the three admin levels: see everything, see money
APPROVERS = ("superadmin", "manager")                  # assign, approve inspections and quotations
QUOTERS = ("superadmin", "management")                 # price materials + labour
AVAILABILITY = ["available", "off_shift", "on_leave"]
AVAILABILITY_LABELS = {"available": "Available", "off_shift": "Off shift", "on_leave": "On leave"}

EMERGENCY_TYPES = {
    "Fire or smoke": "Other",
    "Sparking wires / electric shock": "Electrical",
    "Gas smell": "Other",
    "Major water leak / flooding": "Plumbing",
    "Someone trapped (lift or locked room)": "Other",
    "Other danger to people": "Other",
}
EMERGENCY_COOLDOWN_MINUTES = 60
ASSET_KINDS = ["Projector", "Air conditioner", "Water cooler / purifier", "Computer", "Printer", "Fan",
               "Light fitting", "Lift", "Generator / UPS", "Other"]
REPLACE_AFTER_REPAIRS = 4          # repairs in the last 180 days that trigger "consider replacing"
RAISE_PRIORITY_AT = (3, 6)         # people affected ("Me too") at which priority goes up one level
DEPARTMENTS = [
    "AI&DS", "CSE", "CSE (AI&ML)", "IT", "ECE", "EEE", "MECH", "CIVIL",
    "MBA", "Library", "Hostel", "Administration", "IT Services", "Facilities",
]
APP_TZ = timezone(timedelta(minutes=int(os.environ.get("TZ_OFFSET_MINUTES", "330") or 330)))   # IST
ESCALATE_HOURS = float(os.environ.get("ESCALATE_HOURS", "12") or 12)


def load_rooms():
    """Official campus rooms (static/campus_locations.json, made by tools/import_rooms.py)."""
    path = os.path.join(BASE_DIR, "static", "campus_locations.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("rooms", [])
    except (OSError, ValueError):
        return []


CAMPUS_ROOMS = load_rooms()
ROOM_BY_LABEL = {r["label"]: r for r in CAMPUS_ROOMS}
KNOWN_LOCATIONS = [r["label"] for r in CAMPUS_ROOMS]
ALLOWED_PHOTO_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                       "gif": "image/gif", "webp": "image/webp"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENTS_PER_TICKET = 12
MAX_MONEY = 10000000               # Rs 1 crore cap per line
SESSION_HOURS = 12
DEMO_PASSWORD = "demo123"          # only used by --demo sample data and tests
MIN_PASSWORD = 8
LOGIN_MAX_FAILS = 5
SCHEMA_VERSION = 2

# --------------------------------------------------------------------------
# Database schema (version 2)
# --------------------------------------------------------------------------
USERS_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('reporter','technician','superadmin','manager','management')),
    department    TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    lat           REAL,
    lng           REAL,
    loc_acc       REAL,
    loc_at        TEXT,
    availability  TEXT NOT NULL DEFAULT 'available' CHECK (availability IN ('available','off_shift','on_leave')),
    availability_note TEXT
);
"""
USER_COLUMNS = ["user_id", "name", "email", "password_hash", "role", "department", "active", "created_at",
                "lat", "lng", "loc_acc", "loc_at", "availability", "availability_note"]

TICKETS_SQL = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    description      TEXT NOT NULL,
    category         TEXT NOT NULL CHECK (category IN ('Electrical','Plumbing','Carpentry','Civil / Masonry','Painting',
                         'Air Conditioning','IT / Computers','Network / Wi-Fi','Housekeeping / Cleaning','Other')),
    priority         TEXT NOT NULL CHECK (priority IN ('Low','Medium','High')),
    location         TEXT NOT NULL,
    location_key     TEXT NOT NULL,
    room_key         TEXT NOT NULL DEFAULT '',
    department       TEXT,
    reporter_id      INTEGER NOT NULL REFERENCES users(user_id),
    technician_id    INTEGER REFERENCES users(user_id),
    status           TEXT NOT NULL CHECK (status IN ('Open','Assigned','Pending Approval','Awaiting Quotation','Quote Review',
                         'Approved','In Progress','Awaiting Verification','Resolved','Cancelled','Duplicate')),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    due_at           TEXT NOT NULL,
    resolved_at      TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    feedback_rating  INTEGER,
    feedback_comment TEXT,
    reporter_lat     REAL,
    reporter_lng     REAL,
    reporter_acc     REAL,
    fixed_at         TEXT,
    source           TEXT NOT NULL DEFAULT 'report' CHECK (source IN ('report','emergency','scheduled')),
    is_emergency     INTEGER NOT NULL DEFAULT 0,
    emergency_type   TEXT,
    emergency_downgraded INTEGER NOT NULL DEFAULT 0,
    asset_id         INTEGER REFERENCES assets(asset_id),
    plan_id          INTEGER,
    merged_into      INTEGER,
    cancelled_from   TEXT,
    stage_since      TEXT,
    sla_paused_at    TEXT,
    sla_paused_secs  INTEGER NOT NULL DEFAULT 0,
    escalated_stage  TEXT,
    escalated_at     TEXT,
    overdue_notified INTEGER NOT NULL DEFAULT 0,
    auto_raised      INTEGER NOT NULL DEFAULT 0
);
"""
TICKET_COLUMNS = ["ticket_id", "title", "description", "category", "priority", "location", "location_key", "room_key",
                  "department", "reporter_id", "technician_id", "status", "created_at", "updated_at", "due_at",
                  "resolved_at", "version", "feedback_rating", "feedback_comment", "reporter_lat", "reporter_lng",
                  "reporter_acc", "fixed_at", "source", "is_emergency", "emergency_type", "emergency_downgraded",
                  "asset_id", "plan_id", "merged_into", "cancelled_from", "stage_since", "sla_paused_at",
                  "sla_paused_secs", "escalated_stage", "escalated_at", "overdue_notified", "auto_raised"]

# purge_lock lets the Super Admin permanently delete one ticket; otherwise the record tables refuse edits/deletes.
REST_SQL = """
CREATE INDEX IF NOT EXISTS idx_tickets_loc ON tickets(location_key, status);
CREATE INDEX IF NOT EXISTS idx_tickets_room ON tickets(room_key, category, status);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
CREATE INDEX IF NOT EXISTS idx_tickets_tech ON tickets(technician_id, status);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS purge_lock (ticket_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(user_id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL REFERENCES tickets(ticket_id),
    file_name     TEXT NOT NULL,
    file_type     TEXT NOT NULL,
    file_path     TEXT NOT NULL,
    file_size     INTEGER NOT NULL,
    uploaded_by   INTEGER NOT NULL REFERENCES users(user_id),
    uploaded_at   TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'report'
);
CREATE INDEX IF NOT EXISTS idx_att_ticket ON attachments(ticket_id);
CREATE TABLE IF NOT EXISTS ticket_history (
    history_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id   INTEGER NOT NULL REFERENCES tickets(ticket_id),
    changed_by  INTEGER NOT NULL REFERENCES users(user_id),
    action      TEXT NOT NULL,
    old_status  TEXT,
    new_status  TEXT,
    note        TEXT,
    changed_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hist_ticket ON ticket_history(ticket_id);
CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON ticket_history
BEGIN SELECT RAISE(ABORT, 'ticket_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON ticket_history
WHEN NOT EXISTS (SELECT 1 FROM purge_lock WHERE ticket_id = OLD.ticket_id)
BEGIN SELECT RAISE(ABORT, 'ticket_history is append-only'); END;
CREATE TABLE IF NOT EXISTS resolutions (
    resolution_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id       INTEGER NOT NULL REFERENCES tickets(ticket_id),
    technician_id   INTEGER NOT NULL REFERENCES users(user_id),
    resolution_note TEXT NOT NULL,
    resolved_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(user_id),
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
CREATE TABLE IF NOT EXISTS cost_estimates (
    estimate_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL REFERENCES tickets(ticket_id),
    technician_id INTEGER NOT NULL REFERENCES users(user_id),
    parts_cost    REAL NOT NULL CHECK (parts_cost >= 0),
    labour_cost   REAL NOT NULL CHECK (labour_cost >= 0),
    total_cost    REAL NOT NULL CHECK (total_cost >= 0),
    note          TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS estimates_no_update BEFORE UPDATE ON cost_estimates
BEGIN SELECT RAISE(ABORT, 'cost_estimates is append-only'); END;
CREATE TRIGGER IF NOT EXISTS estimates_no_delete BEFORE DELETE ON cost_estimates
WHEN NOT EXISTS (SELECT 1 FROM purge_lock WHERE ticket_id = OLD.ticket_id)
BEGIN SELECT RAISE(ABORT, 'cost_estimates is append-only'); END;
CREATE TABLE IF NOT EXISTS reviews (
    review_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL REFERENCES tickets(ticket_id),
    technician_id INTEGER NOT NULL REFERENCES users(user_id),
    findings      TEXT NOT NULL,
    materials     TEXT,
    rough_cost    REAL CHECK (rough_cost IS NULL OR rough_cost >= 0),
    created_at    TEXT NOT NULL,
    decision      TEXT CHECK (decision IS NULL OR decision IN ('approved','rejected')),
    decided_by    INTEGER REFERENCES users(user_id),
    decided_at    TEXT,
    decision_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_ticket ON reviews(ticket_id);
CREATE TRIGGER IF NOT EXISTS reviews_lock BEFORE UPDATE ON reviews
WHEN OLD.decision IS NOT NULL OR NEW.findings IS NOT OLD.findings OR NEW.materials IS NOT OLD.materials
  OR NEW.rough_cost IS NOT OLD.rough_cost OR NEW.ticket_id IS NOT OLD.ticket_id
  OR NEW.technician_id IS NOT OLD.technician_id OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'an inspection report cannot be changed after it is sent'); END;
CREATE TRIGGER IF NOT EXISTS reviews_no_delete BEFORE DELETE ON reviews
WHEN NOT EXISTS (SELECT 1 FROM purge_lock WHERE ticket_id = OLD.ticket_id)
BEGIN SELECT RAISE(ABORT, 'reviews are append-only'); END;
CREATE TABLE IF NOT EXISTS quotations (
    quotation_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id      INTEGER NOT NULL REFERENCES tickets(ticket_id),
    prepared_by    INTEGER NOT NULL REFERENCES users(user_id),
    material_total REAL NOT NULL CHECK (material_total >= 0),
    labour_total   REAL NOT NULL CHECK (labour_total >= 0),
    total          REAL NOT NULL CHECK (total >= 0),
    note           TEXT,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','superseded')),
    created_at     TEXT NOT NULL,
    decided_by     INTEGER REFERENCES users(user_id),
    decided_at     TEXT,
    decision_note  TEXT
);
CREATE INDEX IF NOT EXISTS idx_quotes_ticket ON quotations(ticket_id);
CREATE TRIGGER IF NOT EXISTS quotations_lock BEFORE UPDATE ON quotations
WHEN OLD.status != 'pending' OR NEW.ticket_id IS NOT OLD.ticket_id OR NEW.total IS NOT OLD.total
  OR NEW.material_total IS NOT OLD.material_total OR NEW.labour_total IS NOT OLD.labour_total
  OR NEW.note IS NOT OLD.note OR NEW.prepared_by IS NOT OLD.prepared_by OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'a quotation cannot be changed once it is decided'); END;
CREATE TRIGGER IF NOT EXISTS quotations_no_delete BEFORE DELETE ON quotations
WHEN NOT EXISTS (SELECT 1 FROM purge_lock WHERE ticket_id = OLD.ticket_id)
BEGIN SELECT RAISE(ABORT, 'quotations are append-only'); END;
CREATE TABLE IF NOT EXISTS quotation_items (
    item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    quotation_id INTEGER NOT NULL REFERENCES quotations(quotation_id),
    kind         TEXT NOT NULL CHECK (kind IN ('material','labour')),
    description  TEXT NOT NULL,
    qty          REAL NOT NULL CHECK (qty > 0),
    unit_cost    REAL NOT NULL CHECK (unit_cost >= 0),
    amount       REAL NOT NULL CHECK (amount >= 0)
);
CREATE TRIGGER IF NOT EXISTS qitems_no_update BEFORE UPDATE ON quotation_items
BEGIN SELECT RAISE(ABORT, 'quotation items are append-only'); END;
CREATE TRIGGER IF NOT EXISTS qitems_no_delete BEFORE DELETE ON quotation_items
WHEN NOT EXISTS (SELECT 1 FROM purge_lock p JOIN quotations q ON q.ticket_id = p.ticket_id
                 WHERE q.quotation_id = OLD.quotation_id)
BEGIN SELECT RAISE(ABORT, 'quotation items are append-only'); END;
CREATE TABLE IF NOT EXISTS comments (
    comment_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id   INTEGER NOT NULL REFERENCES tickets(ticket_id),
    user_id     INTEGER NOT NULL REFERENCES users(user_id),
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_ticket ON comments(ticket_id);
CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id),
    ticket_id       INTEGER REFERENCES tickets(ticket_id),
    message         TEXT NOT NULL,
    is_read         INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, is_read);
CREATE TABLE IF NOT EXISTS ticket_reporters (
    ticket_id  INTEGER NOT NULL REFERENCES tickets(ticket_id),
    user_id    INTEGER NOT NULL REFERENCES users(user_id),
    joined_at  TEXT NOT NULL,
    note       TEXT,
    merge_id   INTEGER,
    PRIMARY KEY (ticket_id, user_id)
);
CREATE TABLE IF NOT EXISTS merges (
    merge_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    INTEGER NOT NULL REFERENCES tickets(ticket_id),
    target_id    INTEGER NOT NULL REFERENCES tickets(ticket_id),
    merged_by    INTEGER NOT NULL REFERENCES users(user_id),
    merged_at    TEXT NOT NULL,
    prev_status  TEXT NOT NULL,
    note         TEXT,
    moved_attachments TEXT NOT NULL DEFAULT '[]',
    undone_at    TEXT,
    undone_by    INTEGER REFERENCES users(user_id)
);
CREATE TABLE IF NOT EXISTS emergency_acks (
    ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id),
    user_id   INTEGER NOT NULL REFERENCES users(user_id),
    seen_at   TEXT NOT NULL,
    PRIMARY KEY (ticket_id, user_id)
);
CREATE TABLE IF NOT EXISTS assets (
    asset_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL,
    room_label    TEXT NOT NULL,
    purchase_cost REAL,
    installed_on  TEXT,
    notes         TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    created_by    INTEGER REFERENCES users(user_id),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS maintenance_plans (
    plan_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    description   TEXT NOT NULL,
    category      TEXT NOT NULL,
    priority      TEXT NOT NULL,
    location      TEXT NOT NULL,
    asset_id      INTEGER REFERENCES assets(asset_id),
    technician_id INTEGER REFERENCES users(user_id),
    every_n       INTEGER NOT NULL CHECK (every_n >= 1),
    unit          TEXT NOT NULL CHECK (unit IN ('days','weeks','months')),
    next_due      TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1,
    created_by    INTEGER NOT NULL REFERENCES users(user_id),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_run_at   TEXT
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    sub_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(user_id),
    endpoint   TEXT NOT NULL UNIQUE,
    p256dh     TEXT NOT NULL,
    auth       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deleted_tickets (
    ticket_code TEXT NOT NULL,
    title       TEXT NOT NULL,
    location    TEXT,
    status      TEXT,
    reason      TEXT NOT NULL,
    deleted_by  INTEGER NOT NULL REFERENCES users(user_id),
    deleted_at  TEXT NOT NULL
);
"""
SCHEMA = USERS_SQL + TICKETS_SQL + REST_SQL
OLD_TRIGGERS = ("history_no_delete", "estimates_no_delete")   # re-created with the purge_lock exception


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def now_iso():
    return iso(utcnow())


def local_today(now=None):
    return (now or utcnow()).astimezone(APP_TZ).date()


def ticket_code(tid):
    return "TKT-%d" % tid


def parse_ticket_id(raw):
    m = re.fullmatch(r"(?i)(?:TKT-)?(\d+)", str(raw).strip())
    if not m:
        raise ApiError(404, "Ticket %s not found" % raw)
    return int(m.group(1))


def location_key(loc):
    return re.sub(r"[^a-z0-9]+", "", (loc or "").lower())


def room_part(loc):
    return (loc or "").split("\u00b7")[0].strip()


def room_key(loc):
    return location_key(room_part(loc))


def block_of(loc):
    r = ROOM_BY_LABEL.get(room_part(loc))
    return r["block"] if r else "Other places"


STOPWORDS = {"the", "and", "not", "for", "with", "is", "in", "on", "of", "a", "an", "to",
             "lab", "pc", "room", "issue", "problem", "working", "does", "doesnt", "isnt"}


def tokens(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in STOPWORDS}


def normalize_choice(value, allowed):
    if value is None:
        return None
    v = re.sub(r"\s+", " ", str(value).strip().lower())
    for a in allowed:
        if a.lower() == v:
            return a
    return None


def normalize_role(value):
    v = re.sub(r"\s+", " ", str(value or "").strip().lower())
    return normalize_choice(ROLE_ALIASES.get(v, v), ROLES)


def fmt_duration(hours):
    if hours is None:
        return "\u2014"
    mins = int(round(hours * 60))
    d, rem = divmod(mins, 1440)
    h, m = divmod(rem, 60)
    parts = []
    if d:
        parts.append("%dd" % d)
    if h:
        parts.append("%dh" % h)
    if m or not parts:
        parts.append("%dm" % m)
    return " ".join(parts)


def inr(v):
    v = int(round(v or 0))
    s_, neg = str(abs(v)), v < 0
    if len(s_) > 3:                       # Indian grouping: 12,34,567
        head, tail = s_[:-3], s_[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        s_ = head + "," + tail
    return ("-" if neg else "") + "\u20b9" + s_


def haversine_km(lat1, lng1, lat2, lng2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def fmt_distance(km):
    return "%d m" % round(km * 1000) if km < 1 else "%.1f km" % km


def parse_coord(value, lo, hi):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi and not math.isnan(v) else None


def sniff_image(head):
    """Check real file content (magic bytes) - never trust the extension alone."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def add_interval(d, n, unit):
    if unit == "days":
        return d + timedelta(days=n)
    if unit == "weeks":
        return d + timedelta(weeks=n)
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------
# Schema upgrade (v1 -> v2). Existing users, tickets, photos and history are kept.
# --------------------------------------------------------------------------
def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def table_cols(conn, name):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % name)]


def schema_version(conn):
    if not table_exists(conn, "settings"):
        return 1 if table_exists(conn, "users") else 0
    r = conn.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
    return int(r[0]) if r else (1 if table_exists(conn, "users") else 0)


def migrate(conn, db_path=None):
    """Upgrade an older database in place: admin -> Super Admin, old categories/priorities mapped,
    new columns added. A backup copy is written next to the database first."""
    if schema_version(conn) >= SCHEMA_VERSION or not table_exists(conn, "users"):
        return False
    if db_path and os.path.exists(db_path):
        backup = "%s.before-v2-%s.db" % (os.path.splitext(db_path)[0], utcnow().strftime("%Y%m%d-%H%M%S"))
        dst = sqlite3.connect(backup)
        conn.backup(dst)
        dst.close()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # users: role admin -> superadmin, availability column
        have = table_cols(conn, "users")
        conn.execute(USERS_SQL.replace("CREATE TABLE IF NOT EXISTS users (", "CREATE TABLE users_new ("))
        cols = [c for c in USER_COLUMNS if c in have and c != "role"]
        conn.execute("INSERT INTO users_new (%s, role) SELECT %s, CASE role WHEN 'admin' THEN 'superadmin' ELSE role END"
                     " FROM users" % (",".join(cols), ",".join(cols)))
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        # tickets: new categories / priorities / statuses + new columns
        if table_exists(conn, "tickets"):
            have = table_cols(conn, "tickets")
            rows = [dict(zip(have, r)) for r in conn.execute("SELECT * FROM tickets")]
            conn.execute(TICKETS_SQL.replace("CREATE TABLE IF NOT EXISTS tickets (", "CREATE TABLE tickets_new ("))
            for d in rows:
                d["category"] = OLD_CATEGORY_MAP.get(d.get("category"), d.get("category"))
                if d["category"] not in CATEGORIES:
                    d["category"] = "Other"
                d["priority"] = OLD_PRIORITY_MAP.get(d.get("priority"), d.get("priority"))
                if d["priority"] not in PRIORITIES:
                    d["priority"] = "Medium"
                d["room_key"] = room_key(d.get("location"))
                d["stage_since"] = d.get("updated_at")
                cols = [c for c in TICKET_COLUMNS if c in d]
                conn.execute("INSERT INTO tickets_new (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
                             [d[c] for c in cols])
            conn.execute("DROP TABLE tickets")
            conn.execute("ALTER TABLE tickets_new RENAME TO tickets")
        if table_exists(conn, "attachments") and "kind" not in table_cols(conn, "attachments"):
            conn.execute("ALTER TABLE attachments ADD COLUMN kind TEXT NOT NULL DEFAULT 'report'")
        for trg in OLD_TRIGGERS:
            conn.execute("DROP TRIGGER IF EXISTS %s" % trg)
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return True


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------
def create_app(config=None):
    app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"), static_url_path="/static")
    data_dir = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
    app.config.update(
        DATABASE=os.path.join(data_dir, "campus_tracker.db"),
        UPLOAD_DIR=os.path.join(data_dir, "uploads"),
        VAPID_KEY_FILE=None,            # default: <data folder>/vapid_private.pem
        MAX_CONTENT_LENGTH=MAX_PHOTO_BYTES + 1024 * 1024,
        SEED_DEMO=False,
        SEED_USERS=False,
        ALLOW_SIGNUP=os.environ.get("ALLOW_SIGNUP", "1") != "0",
        ALLOWED_EMAIL_DOMAIN=(os.environ.get("ALLOWED_EMAIL_DOMAIN") or "").strip().lower().lstrip("@"),
        SMTP_HOST=os.environ.get("SMTP_HOST", ""),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "587") or 587),
        SMTP_USER=os.environ.get("SMTP_USER", ""),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD", ""),
        SMTP_FROM=os.environ.get("SMTP_FROM", "") or os.environ.get("SMTP_USER", ""),
        APP_BASE_URL=os.environ.get("APP_BASE_URL", "").rstrip("/"),
        RESET_MINUTES=30,
        ESCALATE_HOURS=ESCALATE_HOURS,
        JOBS_EVERY_SECONDS=60,
    )
    try:
        app.json.sort_keys = False
    except AttributeError:
        pass
    if config:
        app.config.update(config)
    os.makedirs(os.path.dirname(os.path.abspath(app.config["DATABASE"])), exist_ok=True)
    os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
    login_fails = {}
    login_lock = threading.Lock()
    app.outbox = []       # e-mails recorded here when TESTING (nothing is really sent)
    app.pushbox = []      # push notifications recorded here when TESTING

    # ---------------- database ----------------
    def connect():
        conn = sqlite3.connect(app.config["DATABASE"], timeout=20, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        return conn

    def get_db():
        if "db" not in g:
            g.db = connect()
        return g.db

    @app.teardown_appcontext
    def close_db(exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    class Tx:
        """BEGIN IMMEDIATE ... COMMIT / ROLLBACK. Multi-step changes commit together or not at all."""

        def __enter__(self):
            self.db = get_db()
            self.db.execute("BEGIN IMMEDIATE")
            return self.db

        def __exit__(self, et, ev, tb):
            if et is None:
                self.db.execute("COMMIT")
                g.mail_ready = g.get("mail_ready", []) + g.pop("mail_queue", [])
            else:
                self.db.execute("ROLLBACK")
                g.pop("mail_queue", None)          # nothing is sent about a change that did not happen
            return False

    def init_db():
        conn = connect()
        conn.execute("PRAGMA journal_mode = WAL")
        migrate(conn, app.config["DATABASE"])
        for trg in OLD_TRIGGERS:
            conn.execute("DROP TRIGGER IF EXISTS %s" % trg)
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if n == 0 and (app.config["SEED_DEMO"] or app.config["SEED_USERS"]):
            seed(conn, with_tickets=app.config["SEED_DEMO"])
        conn.close()

    app.init_db = init_db
    app.connect_db = connect

    # ---------------- web push ----------------
    vapid_holder = {}

    def vapid():
        if not webpush.AVAILABLE:
            return None
        if "v" not in vapid_holder:
            path = app.config["VAPID_KEY_FILE"] or os.path.join(os.path.dirname(os.path.abspath(app.config["DATABASE"])),
                                                                "vapid_private.pem")
            try:
                vapid_holder["v"] = webpush.Vapid(path)
            except Exception as e:  # pragma: no cover
                app.logger.error("Push disabled: %s", e)
                vapid_holder["v"] = None
        return vapid_holder["v"]

    def push_subject():
        sender = app.config["SMTP_FROM"]
        return ("mailto:" + sender) if sender else (app.config["APP_BASE_URL"] or "mailto:service-desk@localhost")

    def send_pushes(subs, data, urgent):
        v = vapid()
        if v is None:
            return
        gone = []
        for s in subs:
            try:
                code = webpush.send(s, data, v, push_subject(), urgency="high" if urgent else "normal")
                if code in (404, 410):
                    gone.append(s["endpoint"])
            except Exception as e:
                app.logger.warning("Push to %s failed: %s", s["endpoint"][:40], e)
        if gone:
            c = connect()
            c.executemany("DELETE FROM push_subscriptions WHERE endpoint = ?", [(x,) for x in gone])
            c.close()

    # ---------------- error handling ----------------
    @app.errorhandler(ApiError)
    def handle_api_error(e):
        body_ = {"error": e.message}
        body_.update(e.extra)
        return jsonify(body_), e.status

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(e):
        return jsonify({"error": "Upload too large. Maximum photo size is %d MB." % (MAX_PHOTO_BYTES // (1024 * 1024))}), 413

    @app.errorhandler(HTTPException)
    def http_error(e):
        return jsonify({"error": e.description or e.name}), e.code

    @app.errorhandler(Exception)
    def unhandled(e):
        app.logger.exception("Unhandled error")
        return jsonify({"error": "Internal server error"}), 500

    # ---------------- auth ----------------
    def current_user():
        h = request.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return None
        row = get_db().execute(
            "SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.user_id = s.user_id WHERE s.token = ?",
            (h[7:].strip(),)).fetchone()
        if not row or parse_iso(row["expires_at"]) < utcnow() or not row["active"]:
            return None
        return dict(row)

    def auth_required(*roles):
        def deco(f):
            @wraps(f)
            def wrapper(*a, **kw):
                user = current_user()
                if not user:
                    raise ApiError(401, "Authentication required. Please sign in.")
                g.user = user
                if roles and user["role"] not in roles:
                    raise ApiError(403, "Forbidden: this needs %s (you are %s)."
                                   % (" or ".join(ROLE_LABELS[r] for r in roles), ROLE_LABELS[user["role"]]))
                return f(*a, **kw)
            return wrapper
        return deco

    def public_user(u):
        u = dict(u)
        d = {k: u.get(k) for k in ("user_id", "name", "email", "role", "department", "active", "created_at",
                                   "availability", "availability_note")}
        d["role_label"] = ROLE_LABELS.get(d["role"], d["role"])
        return d

    def is_admin(u=None):
        return (u or g.user)["role"] in ADMIN_ROLES

    def is_approver(u=None):
        return (u or g.user)["role"] in APPROVERS

    def is_quoter(u=None):
        return (u or g.user)["role"] in QUOTERS

    # ---------------- shared ticket helpers ----------------
    TICKET_SELECT = """
        SELECT t.*, r.name AS reporter_name, r.email AS reporter_email, tech.name AS technician_name,
               (SELECT COUNT(*) FROM ticket_reporters tr WHERE tr.ticket_id = t.ticket_id) AS co_count,
               a.code AS asset_code, a.name AS asset_name, a.kind AS asset_kind
        FROM tickets t
        JOIN users r ON r.user_id = t.reporter_id
        LEFT JOIN users tech ON tech.user_id = t.technician_id
        LEFT JOIN assets a ON a.asset_id = t.asset_id
    """

    def effective_due(d, now=None):
        due = parse_iso(d["due_at"])
        paused = d.get("sla_paused_secs") or 0
        if d.get("sla_paused_at"):
            paused += ((now or utcnow()) - parse_iso(d["sla_paused_at"])).total_seconds()
        return due + timedelta(seconds=paused)

    def serialize(t):
        d = dict(t)
        d.pop("location_key", None)
        d["id"] = d["ticket_id"]
        d["ticket_code"] = ticket_code(d["ticket_id"])
        d["affected_count"] = 1 + (d.get("co_count") or 0)
        d["is_emergency"] = bool(d.get("is_emergency"))
        now = utcnow()
        due = effective_due(d, now)
        d["effective_due_at"] = iso(due)
        d["sla_paused"] = d["status"] in PAUSED
        created = parse_iso(d["created_at"])
        fixed = parse_iso(d.get("fixed_at"))
        d["resolution_hours"] = d["resolution_time"] = d["met_sla"] = d["sla_seconds_remaining"] = None
        d["overdue"] = False
        if d["status"] == RESOLVED and d["resolved_at"]:
            hrs = (parse_iso(d["resolved_at"]) - created).total_seconds() / 3600.0
            d["resolution_hours"] = round(hrs, 2)
            d["resolution_time"] = fmt_duration(hrs)
            d["met_sla"] = (fixed or parse_iso(d["resolved_at"])) <= due
        elif d["status"] == AV:
            d["met_sla"] = bool(fixed and fixed <= due)
        elif d["status"] not in CLOSED:
            d["sla_seconds_remaining"] = int((due - now).total_seconds())
            d["overdue"] = not d["sla_paused"] and now > due
        d["age_hours"] = round((now - created).total_seconds() / 3600.0, 2)
        if d.get("merged_into"):
            d["merged_into_code"] = ticket_code(d["merged_into"])
        return d

    def load_ticket(db, tid):
        row = db.execute(TICKET_SELECT + " WHERE t.ticket_id = ?", (tid,)).fetchone()
        if not row:
            raise ApiError(404, "Ticket %s not found" % ticket_code(tid))
        return row

    def co_reporter_ids(db, tid):
        return [r[0] for r in db.execute("SELECT user_id FROM ticket_reporters WHERE ticket_id = ?", (tid,))]

    def is_reporter_of(db, user, t):
        return t["reporter_id"] == user["user_id"] or user["user_id"] in co_reporter_ids(db, t["ticket_id"])

    def can_view(db, user, t):
        return (user["role"] in ADMIN_ROLES or t["reporter_id"] == user["user_id"]
                or (t["technician_id"] is not None and t["technician_id"] == user["user_id"])
                or user["user_id"] in co_reporter_ids(db, t["ticket_id"]))

    def load_visible(db, raw_id):
        tid = parse_ticket_id(raw_id)
        t = load_ticket(db, tid)
        if not can_view(db, g.user, t):
            raise ApiError(403, "Forbidden: you do not have access to %s" % ticket_code(tid))
        return t

    def add_history(db, tid, user_id, action, old, new, note=None, at=None):
        db.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                   " VALUES (?,?,?,?,?,?,?)", (tid, user_id, action, old, new, note, at or now_iso()))

    def acting_id():
        u = g.get("user")
        return u["user_id"] if u else None

    def notify(db, user_ids, tid, message, email=True, urgent=False, exclude_self=True):
        """In-app notification + (after commit) e-mail and phone push to each person involved."""
        ts = now_iso()
        me = acting_id() if exclude_self else None
        for uid in sorted({u for u in user_ids if u and u != me}):
            db.execute("INSERT INTO notifications(user_id, ticket_id, message, created_at) VALUES (?,?,?,?)",
                       (uid, tid, message, ts))
            if email or urgent:
                g.mail_queue = g.get("mail_queue", []) + [(uid, tid, message, email, urgent)]

    def ids_with_roles(db, *roles):
        return [r[0] for r in db.execute("SELECT user_id FROM users WHERE active = 1 AND role IN (%s)"
                                         % ",".join("?" * len(roles)), roles)]

    def reporters_of(db, t):
        return [t["reporter_id"]] + co_reporter_ids(db, t["ticket_id"])

    def flush_outgoing(ready, base):
        db = connect()
        try:
            for uid, tid, message, email, urgent in ready:
                u = db.execute("SELECT name, email, active FROM users WHERE user_id = ?", (uid,)).fetchone()
                if not u or not u["active"]:
                    continue
                link = "%s/?ticket=%s" % (base, tid) if tid else base
                if email:
                    subject = ("[EMERGENCY] " if urgent else "[RTC Service Desk] ") + (message if len(message) < 90 else message[:87] + "...")
                    text = "Hello %s,\n\n%s\n\nOpen the ticket: %s\n\nRathinam Technical Campus - Service Desk" % (u["name"], message, link)
                    bar = "#c62828" if urgent else "linear-gradient(90deg,#f37021 33%,#1e88e5 33% 66%,#2e9b4f 66%)"
                    html_ = ("<div style='font-family:Segoe UI,Arial,sans-serif;max-width:560px'><div style='height:4px;background:%s'></div>"
                             "<h3 style='color:%s'>%s</h3><p>Hello %s,</p><p style='font-size:15px'>%s</p>"
                             "<p><a href='%s' style='display:inline-block;background:%s;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:600'>Open ticket</a></p>"
                             "<p style='color:#667085;font-size:12px'>Rathinam Technical Campus &middot; Service Desk</p></div>") % (
                        bar, "#c62828" if urgent else "#0a1d37", "Emergency alert" if urgent else "RTC Service Desk update",
                        html.escape(u["name"]), html.escape(message), html.escape(link), "#c62828" if urgent else "#1b4f9c")
                    deliver(u["email"], subject, text, html_)
                subs = [dict(s) for s in db.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = ?", (uid,))]
                if subs:
                    data = {"title": ("EMERGENCY - %s" % ticket_code(tid)) if urgent else "RTC Service Desk",
                            "body": message, "url": "/?ticket=%s" % tid if tid else "/", "tag": "tkt-%s" % tid,
                            "urgent": bool(urgent)}
                    if app.config.get("TESTING"):
                        app.pushbox.append({"user_id": uid, "data": data, "subs": len(subs)})
                    else:
                        threading.Thread(target=send_pushes, args=(subs, data, urgent), daemon=True).start()
        finally:
            db.close()

    @app.after_request
    def flush_mail(resp):
        ready = g.pop("mail_ready", [])
        if ready:
            flush_outgoing(ready, app.config["APP_BASE_URL"] or request.host_url.rstrip("/"))
        return resp

    def deliver(to, subject, text, html_=None):
        if app.config.get("TESTING"):
            app.outbox.append({"to": to, "subject": subject, "text": text})
        elif mail_configured():
            threading.Thread(target=send_email, args=(to, subject, text, html_), daemon=True).start()

    def body():
        if request.is_json:
            return request.get_json(silent=True) or {}
        return request.form.to_dict()

    def require_version(t, data):
        v = data.get("version")
        if v not in (None, "") and int(v) != t["version"]:
            raise ApiError(409, "Ticket was changed by someone else. Refresh and try again.",
                           current_version=t["version"], current_status=t["status"])

    def move(tx, t, new, ts=None, **fields):
        """Change status with a conditional UPDATE (only one concurrent change can win), keeping the
        SLA pause clock and stage timer right."""
        ts = ts or now_iso()
        old = t["status"]
        f = dict(fields)
        f.update(status=new, updated_at=ts, stage_since=ts)
        if new in PAUSED and old not in PAUSED:
            f["sla_paused_at"] = ts
        if old in PAUSED and new not in PAUSED and t["sla_paused_at"]:
            f["sla_paused_secs"] = (t["sla_paused_secs"] or 0) + max(0, int(
                (parse_iso(ts) - parse_iso(t["sla_paused_at"])).total_seconds()))
            f["sla_paused_at"] = None
        cur = tx.execute("UPDATE tickets SET %s, version = version + 1 WHERE ticket_id = ? AND status = ?"
                         % ", ".join("%s = ?" % k for k in f), list(f.values()) + [t["ticket_id"], old])
        if cur.rowcount != 1:
            raise ApiError(409, "Ticket changed while updating. Refresh and try again.")

    def text_field(data, key, label, lo, hi, required=True):
        v = (data.get(key) or "").strip()
        if not v and required:
            raise ApiError(400, "%s is required." % label, fields={key: "Required"})
        if v and not (lo <= len(v) <= hi):
            raise ApiError(400, "%s must be %d-%d characters." % (label, lo, hi), fields={key: "%d-%d characters" % (lo, hi)})
        return v

    def money(value, field, allow_empty=False):
        if allow_empty and value in (None, ""):
            return None
        try:
            v = round(float(value), 2)
        except (TypeError, ValueError):
            raise ApiError(400, "%s must be a number" % field.capitalize(), fields={field: "Enter a number"})
        if math.isnan(v) or v < 0 or v > MAX_MONEY:
            raise ApiError(400, "%s must be between 0 and %s" % (field.capitalize(), inr(MAX_MONEY)), fields={field: "Out of range"})
        return v

    # ---------------- photo validation ----------------
    def validate_photo(fs):
        name = (fs.filename or "").strip()
        if not name:
            raise ApiError(400, "Photo has no file name.")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in ALLOWED_PHOTO_TYPES:
            raise ApiError(400, "Unsupported file type '.%s'. Allowed: %s." % (ext, ", ".join(sorted(ALLOWED_PHOTO_TYPES))),
                           fields={"photo": "Unsupported file type"})
        data = fs.read(MAX_PHOTO_BYTES + 1)
        if len(data) == 0:
            raise ApiError(400, "Photo file is empty.", fields={"photo": "Empty file"})
        if len(data) > MAX_PHOTO_BYTES:
            raise ApiError(400, "Photo too large. Maximum size is %d MB." % (MAX_PHOTO_BYTES // (1024 * 1024)),
                           fields={"photo": "File too large"})
        declared = (fs.mimetype or "").lower()
        if declared and declared != "application/octet-stream" and declared not in ALLOWED_PHOTO_TYPES.values():
            raise ApiError(400, "Unsupported MIME type '%s'." % declared, fields={"photo": "Unsupported MIME type"})
        real = sniff_image(data[:16])
        if real is None:
            raise ApiError(400, "File content is not a valid image (content check failed).",
                           fields={"photo": "Not a real image"})
        return data, ext, real

    def optional_photo(field="photo"):
        fs = request.files.get(field)
        if fs is None or not fs.filename:
            return None
        return (fs.filename,) + validate_photo(fs)

    def store_photo(db, tid, fs_name, data, ext, mime, kind="report"):
        stored = "%s.%s" % (uuid.uuid4().hex, ext)
        path = os.path.join(app.config["UPLOAD_DIR"], stored)
        with open(path, "wb") as f:
            f.write(data)
        cur = db.execute(
            "INSERT INTO attachments(ticket_id, file_name, file_type, file_path, file_size, uploaded_by, uploaded_at, kind)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (tid, os.path.basename(fs_name)[:120], mime, stored, len(data), g.user["user_id"], now_iso(), kind))
        return cur.lastrowid, path

    class Files:
        """Remembers photos written during a request so they are removed again if the transaction fails."""

        def __init__(self):
            self.paths = []

        def __enter__(self):
            return self

        def add(self, path):
            self.paths.append(path)

        def __exit__(self, et, ev, tb):
            if et is not None:
                for p in self.paths:
                    if p and os.path.exists(p):
                        os.remove(p)
            return False

    # ---------------- nearest technician ----------------
    def nearest_technician(db, lat, lng, emergency=False):
        """Closest active, available technician with a known location. Fresh locations win; ties go to the
        lighter workload. In an emergency an off-shift technician is used if nobody available is found."""
        if lat is None or lng is None:
            return None
        rows = db.execute("""
            SELECT u.user_id, u.name, u.lat, u.lng, u.loc_at, u.availability,
              (SELECT COUNT(*) FROM tickets t WHERE t.technician_id = u.user_id
                 AND t.status IN ('Assigned','Pending Approval','Awaiting Quotation','Quote Review','Approved','In Progress')) AS load
            FROM users u WHERE u.role = 'technician' AND u.active = 1 AND u.availability != 'on_leave'
              AND u.lat IS NOT NULL AND u.lng IS NOT NULL""").fetchall()
        avail = [r for r in rows if r["availability"] == "available"]
        pool = avail or (rows if emergency else [])
        if not pool:
            return None
        cutoff = utcnow() - timedelta(minutes=60)
        fresh = [r for r in pool if r["loc_at"] and parse_iso(r["loc_at"]) >= cutoff]
        pool = fresh or pool
        best = min(pool, key=lambda r: (haversine_km(lat, lng, r["lat"], r["lng"]), r["load"]))
        return best, haversine_km(lat, lng, best["lat"], best["lng"])

    # ---------------- duplicates ----------------
    def find_similar(db, location, title="", category=None, exclude_id=None):
        key, rkey = location_key(location), room_key(location)
        if not key:
            return []
        rows = db.execute(
            "SELECT t.ticket_id, t.title, t.description, t.category, t.priority, t.status, t.location, t.location_key,"
            " t.room_key, t.created_at, t.is_emergency, (SELECT COUNT(*) FROM ticket_reporters tr WHERE tr.ticket_id = t.ticket_id) AS co"
            " FROM tickets t WHERE t.status NOT IN ('Resolved','Cancelled','Duplicate')"
            " AND (t.room_key = ? OR t.location_key = ? OR t.location_key LIKE ? OR ? LIKE t.location_key || '%')",
            (rkey, key, key + "%", key)).fetchall()
        want = tokens(title)
        out = []
        for r in rows:
            if exclude_id and r["ticket_id"] == exclude_id:
                continue
            exact = r["location_key"] == key
            same_room = bool(rkey) and r["room_key"] == rkey
            same_cat = bool(category) and r["category"] == category
            score = 0.6 if exact else (0.5 if same_room else 0.3)
            reasons = ["same spot" if exact else ("same room" if same_room else "same area (%s)" % r["location"])]
            if same_cat:
                score += 0.25
                reasons.append("same category")
            if want:
                inter = len(want & tokens(r["title"] + " " + r["description"]))
                if inter:
                    score += min(0.15, 0.15 * inter / float(len(want) or 1) * 2)
                    reasons.append("similar wording")
            out.append({
                "ticket_id": ticket_code(r["ticket_id"]), "id": r["ticket_id"], "title": r["title"],
                "status": r["status"], "category": r["category"], "priority": r["priority"],
                "location": r["location"], "created_at": r["created_at"], "affected_count": 1 + r["co"],
                "is_emergency": bool(r["is_emergency"]),
                "similarity": round(min(score, 1.0), 2), "match_type": "exact" if exact else ("room" if same_room else "nearby"),
                "same_problem": same_room and same_cat, "reasons": reasons,
            })
        out.sort(key=lambda m: (not m["same_problem"], -m["similarity"], m["id"]))
        return out

    def duplicate_payload(matches):
        if not matches:
            return {"duplicate_warning": False, "message": "No similar open tickets found.", "matches": [], "details": [],
                    "same_problem": []}
        same = [m for m in matches if m["same_problem"]]
        msg = ("This problem may already be reported in this room." if same else
               "A similar open ticket exists at this location." if any(m["match_type"] in ("exact", "room") for m in matches)
               else "Open tickets exist in the same area.")
        return {"duplicate_warning": True, "message": msg, "matches": [m["ticket_id"] for m in matches],
                "details": matches, "same_problem": [m["ticket_id"] for m in same]}

    def possible_duplicates(db, t):
        rows = db.execute("SELECT ticket_id, title, status, created_at FROM tickets WHERE room_key = ? AND category = ?"
                          " AND ticket_id != ? AND room_key != '' AND status NOT IN ('Resolved','Cancelled','Duplicate')",
                          (t["room_key"], t["category"], t["ticket_id"])).fetchall()
        return [{"id": r["ticket_id"], "ticket_code": ticket_code(r["ticket_id"]), "title": r["title"],
                 "status": r["status"], "created_at": r["created_at"]} for r in rows]

    def raise_priority_if_needed(tx, tid):
        """More people affected -> the ticket gets more urgent (one level at 3 people, another at 6)."""
        t = tx.execute("SELECT * FROM tickets WHERE ticket_id = ?", (tid,)).fetchone()
        affected = 1 + tx.execute("SELECT COUNT(*) FROM ticket_reporters WHERE ticket_id = ?", (tid,)).fetchone()[0]
        target = sum(1 for th in RAISE_PRIORITY_AT if affected >= th)
        pri, raised, changed = t["priority"], t["auto_raised"], False
        while raised < target:
            raised += 1
            if PRIORITIES.index(pri) < len(PRIORITIES) - 1:
                pri, changed = PRIORITIES[PRIORITIES.index(pri) + 1], True
        if raised != t["auto_raised"]:
            due = iso(parse_iso(t["created_at"]) + timedelta(hours=SLA_HOURS[pri]))
            due = min(due, t["due_at"])
            tx.execute("UPDATE tickets SET priority = ?, auto_raised = ?, due_at = ?, overdue_notified = 0, version = version + 1"
                       " WHERE ticket_id = ?", (pri, raised, due, tid))
            if changed:
                add_history(tx, tid, acting_id() or t["reporter_id"], "priority raised", t["status"], t["status"],
                            "Priority raised from %s to %s because %d people are affected" % (t["priority"], pri, affected))
        return pri if changed else None

    # ---------------- money helpers ----------------
    def approved_costs(db, ticket_ids=None):
        """ticket_id -> latest APPROVED quotation (the real repair cost)."""
        rows = db.execute("SELECT q.* FROM quotations q WHERE q.quotation_id IN (SELECT MAX(quotation_id) FROM quotations"
                          " WHERE status = 'approved' GROUP BY ticket_id)").fetchall()
        out = {r["ticket_id"]: dict(r) for r in rows}
        return out if ticket_ids is None else {k: v for k, v in out.items() if k in ticket_ids}

    def latest_quotes(db):
        rows = db.execute("SELECT q.* FROM quotations q WHERE q.quotation_id IN (SELECT MAX(quotation_id) FROM quotations"
                          " WHERE status != 'superseded' GROUP BY ticket_id)").fetchall()
        return {r["ticket_id"]: dict(r) for r in rows}

    def latest_reviews(db):
        rows = db.execute("SELECT * FROM reviews WHERE review_id IN (SELECT MAX(review_id) FROM reviews GROUP BY ticket_id)").fetchall()
        return {r["ticket_id"]: dict(r) for r in rows}

    def quotation_items(db, qid):
        return [dict(r) for r in db.execute("SELECT kind, description, qty, unit_cost, amount FROM quotation_items"
                                            " WHERE quotation_id = ? ORDER BY item_id", (qid,))]

    # ======================================================================
    # Pages, PWA files and health
    # ======================================================================
    @app.after_request
    def headers(resp):
        if request.path in ("/", "/sw.js") or request.path.endswith(".html"):
            resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return resp

    @app.route("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.route("/sw.js")
    def service_worker():
        resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.route("/manifest.webmanifest")
    def manifest():
        resp = send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/health")
    def health():
        try:
            get_db().execute("SELECT 1").fetchone()
            ok = "ok"
        except Exception:
            ok = "error"
        return jsonify({"status": "ok" if ok == "ok" else "degraded", "database": ok, "time": now_iso(),
                        "version": SCHEMA_VERSION})

    @app.route("/meta")
    def meta():
        v = vapid()
        return jsonify({
            "categories": CATEGORIES, "priorities": PRIORITIES, "statuses": STATUSES, "closed_statuses": list(CLOSED),
            "paused_statuses": list(PAUSED), "roles": ROLES, "role_labels": ROLE_LABELS,
            "departments": DEPARTMENTS, "sla_hours": SLA_HOURS, "rooms": CAMPUS_ROOMS,
            "emergency_types": list(EMERGENCY_TYPES), "emergency_cooldown_minutes": EMERGENCY_COOLDOWN_MINUTES,
            "asset_kinds": ASSET_KINDS, "availability": AVAILABILITY, "availability_labels": AVAILABILITY_LABELS,
            "escalate_hours": app.config["ESCALATE_HOURS"], "raise_priority_at": list(RAISE_PRIORITY_AT),
            "photo": {"allowed": sorted(ALLOWED_PHOTO_TYPES), "max_bytes": MAX_PHOTO_BYTES},
            "push": {"enabled": v is not None, "public_key": v.public_key if v else None},
        })

    # ======================================================================
    # Accounts
    # ======================================================================
    def issue_token(db, uid):
        token = secrets.token_urlsafe(32)
        now = utcnow()
        db.execute("INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                   (token, uid, iso(now), iso(now + timedelta(hours=SESSION_HOURS))))
        return token

    def validate_account(data, need_role=True):
        errors = {}
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        dept_raw = (data.get("department") or "").strip()
        dept = normalize_choice(dept_raw, DEPARTMENTS) if dept_raw else None
        role = normalize_role(data.get("role")) if need_role else "reporter"
        if len(name) < 2:
            errors["name"] = "Full name is required"
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            errors["email"] = "Enter a valid email address"
        if not role:
            errors["role"] = "Role must be one of: %s" % ", ".join(ROLE_LABELS.values())
        if dept_raw and not dept:
            errors["department"] = "Unknown department"
        if len(password) < MIN_PASSWORD:
            errors["password"] = "Password must be at least %d characters" % MIN_PASSWORD
        if errors:
            raise ApiError(400, "Validation failed: " + "; ".join(errors.values()), fields=errors)
        return name, email, password, role, dept

    def insert_user(tx, name, email, password, role, dept):
        try:
            cur = tx.execute(
                "INSERT INTO users(name, email, password_hash, role, department, active, created_at) VALUES (?,?,?,?,?,1,?)",
                (name, email, generate_password_hash(password), role, dept, now_iso()))
        except sqlite3.IntegrityError:
            raise ApiError(409, "An account with email %s already exists." % email, fields={"email": "Already registered"})
        return cur.lastrowid

    def mail_configured():
        return bool(app.config["SMTP_HOST"] and app.config["SMTP_FROM"])

    def send_email(to, subject, text, html_=None):
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, "RTC Service Desk <%s>" % app.config["SMTP_FROM"], to
        msg.set_content(text)
        if html_:
            msg.add_alternative(html_, subtype="html")
        port = app.config["SMTP_PORT"]
        try:
            if port == 465:
                srv = smtplib.SMTP_SSL(app.config["SMTP_HOST"], port, timeout=15)
            else:
                srv = smtplib.SMTP(app.config["SMTP_HOST"], port, timeout=15)
                srv.starttls()
            if app.config["SMTP_USER"]:
                srv.login(app.config["SMTP_USER"], app.config["SMTP_PASSWORD"])
            srv.send_message(msg)
            srv.quit()
            return True
        except Exception as e:
            app.logger.error("E-mail to %s failed: %s", to, e)
            return False

    def hash_token(t):
        return hashlib.sha256(t.encode()).hexdigest()

    @app.route("/auth/forgot", methods=["POST"])
    def forgot_password():
        email = (body().get("email") or "").strip().lower()
        generic = {"message": "If an account exists for that email, a password reset link has been sent. Check your inbox (and spam folder)."}
        if not email:
            raise ApiError(400, "Enter your email address.")
        key = "forgot:" + email
        with login_lock:
            recent = [t for t in login_fails.get(key, []) if t > time.time() - 900]
            if len(recent) >= 3:
                return jsonify(generic)
            login_fails[key] = recent + [time.time()]
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE email = ? AND active = 1", (email,)).fetchone()
        if not u:
            return jsonify(generic)
        token = secrets.token_urlsafe(32)
        now = utcnow()
        with Tx() as tx:
            tx.execute("INSERT INTO password_resets(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                       (hash_token(token), u["user_id"], iso(now), iso(now + timedelta(minutes=app.config["RESET_MINUTES"]))))
        base = app.config["APP_BASE_URL"] or request.host_url.rstrip("/")
        link = "%s/?reset=%s" % (base, token)
        app.last_reset_link = link
        text = ("Hello %s,\n\nWe received a request to reset your RTC Service Desk password.\n"
                "Open this link within %d minutes to choose a new password:\n\n%s\n\n"
                "If you did not request this, you can ignore this email.\n\nRathinam Technical Campus - Service Desk"
                % (u["name"], app.config["RESET_MINUTES"], link))
        html_ = ("<div style='font-family:Segoe UI,Arial,sans-serif;max-width:520px'><h2 style='color:#0a1d37'>Reset your password</h2>"
                 "<p>Hello %s,</p><p>We received a request to reset your <b>RTC Service Desk</b> password. This link is valid for %d minutes.</p>"
                 "<p><a href='%s' style='display:inline-block;background:#1b4f9c;color:#fff;padding:11px 18px;border-radius:8px;text-decoration:none;font-weight:600'>Choose a new password</a></p>"
                 "<p style='color:#667085;font-size:13px'>If you did not request this, ignore this email.<br>Rathinam Technical Campus &middot; Service Desk</p></div>"
                 % (html.escape(u["name"]), app.config["RESET_MINUTES"], html.escape(link)))
        if app.config.get("TESTING"):
            app.outbox.append({"to": u["email"], "subject": "Reset your RTC Service Desk password", "text": text})
        elif mail_configured():
            threading.Thread(target=send_email, args=(u["email"], "Reset your RTC Service Desk password", text, html_), daemon=True).start()
        else:
            print("\n[password reset] e-mail is not configured. Reset link for %s:\n%s\n" % (u["email"], link), flush=True)
        return jsonify(generic)

    @app.route("/auth/reset", methods=["POST"])
    def reset_password():
        data = body()
        token, new_pw = (data.get("token") or "").strip(), data.get("new_password") or ""
        if len(new_pw) < MIN_PASSWORD:
            raise ApiError(400, "Password must be at least %d characters." % MIN_PASSWORD, fields={"new_password": "Too short"})
        with Tx() as tx:
            r = tx.execute("SELECT * FROM password_resets WHERE token_hash = ?", (hash_token(token),)).fetchone()
            if not r or r["used_at"] or parse_iso(r["expires_at"]) < utcnow():
                raise ApiError(400, "This reset link is invalid or has expired. Please request a new one.")
            tx.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (generate_password_hash(new_pw), r["user_id"]))
            tx.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (now_iso(), r["user_id"]))
            tx.execute("DELETE FROM sessions WHERE user_id = ?", (r["user_id"],))
        return jsonify({"message": "Password updated. You can now sign in with your new password."})

    @app.route("/setup/status")
    def setup_status():
        n = get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return jsonify({"needs_setup": n == 0, "allow_signup": app.config["ALLOW_SIGNUP"],
                        "email_domain": app.config["ALLOWED_EMAIL_DOMAIN"] or None,
                        "departments": DEPARTMENTS, "min_password": MIN_PASSWORD, "mail": mail_configured()})

    @app.route("/setup", methods=["POST"])
    def setup():
        """First run only: create the Super Admin account."""
        name, email, password, _, dept = validate_account(body(), need_role=False)
        with Tx() as tx:
            if tx.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                raise ApiError(409, "Setup is already complete. Please sign in.")
            uid = insert_user(tx, name, email, password, "superadmin", dept or "Administration")
            token = issue_token(tx, uid)
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"token": token, "role": "superadmin", "user": public_user(u)}), 201

    @app.route("/auth/register", methods=["POST"])
    def register():
        """Self-service sign-up for students/staff. Always creates a reporter account."""
        if not app.config["ALLOW_SIGNUP"]:
            raise ApiError(403, "Self sign-up is disabled. Ask the Super Admin to create your account.")
        name, email, password, _, dept = validate_account(body(), need_role=False)
        domain = app.config["ALLOWED_EMAIL_DOMAIN"]
        if domain and not email.endswith("@" + domain):
            raise ApiError(400, "Please use your campus email address (@%s)." % domain, fields={"email": "Use @" + domain})
        with Tx() as tx:
            if tx.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
                raise ApiError(409, "The service desk has not been set up yet.")
            uid = insert_user(tx, name, email, password, "reporter", dept)
            token = issue_token(tx, uid)
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"token": token, "role": "reporter", "user": public_user(u), "message": "Account created"}), 201

    @app.route("/auth/change-password", methods=["POST"])
    @auth_required()
    def change_password():
        data = body()
        cur_pw, new_pw = data.get("current_password") or "", data.get("new_password") or ""
        if not check_password_hash(g.user["password_hash"], cur_pw):
            raise ApiError(400, "Current password is incorrect.", fields={"current_password": "Incorrect"})
        if len(new_pw) < MIN_PASSWORD:
            raise ApiError(400, "New password must be at least %d characters." % MIN_PASSWORD, fields={"new_password": "Too short"})
        token = request.headers.get("Authorization", "")[7:].strip()
        with Tx() as tx:
            tx.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (generate_password_hash(new_pw), g.user["user_id"]))
            tx.execute("DELETE FROM sessions WHERE user_id = ? AND token != ?", (g.user["user_id"], token))
        return jsonify({"message": "Password changed"})

    @app.route("/auth/login", methods=["POST"])
    def login():
        data = body()
        email = (data.get("email") or "").strip()
        password = data.get("password") or ""
        if not email or not password:
            raise ApiError(400, "Email and password are required.")
        key = email.lower()
        with login_lock:
            recent = [t for t in login_fails.get(key, []) if t > time.time() - 600]
            login_fails[key] = recent
        if len(recent) >= LOGIN_MAX_FAILS:
            raise ApiError(429, "Too many failed attempts. Try again in 10 minutes.")
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not u or not check_password_hash(u["password_hash"], password):
            with login_lock:
                login_fails.setdefault(key, []).append(time.time())
            raise ApiError(401, "Invalid email or password.")
        if not u["active"]:
            raise ApiError(403, "This account is deactivated. Contact the Super Admin.")
        with login_lock:
            login_fails.pop(key, None)
        with Tx() as tx:
            token = issue_token(tx, u["user_id"])
        return jsonify({"token": token, "role": u["role"], "user": public_user(u)})

    @app.route("/auth/logout", methods=["POST"])
    @auth_required()
    def logout():
        token = request.headers.get("Authorization", "")[7:].strip()
        with Tx() as tx:
            tx.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return jsonify({"message": "Signed out"})

    @app.route("/auth/me")
    @auth_required()
    def me():
        return jsonify({"user": public_user(g.user)})

    # ---------------- users (Super Admin) ----------------
    @app.route("/users", methods=["GET"])
    @auth_required("superadmin")
    def list_users():
        db = get_db()
        false_alerts = {r[0]: r[1] for r in db.execute(
            "SELECT reporter_id, COUNT(*) FROM tickets WHERE emergency_downgraded = 1 GROUP BY reporter_id")}
        out = []
        for r in db.execute("SELECT * FROM users ORDER BY CASE role WHEN 'superadmin' THEN 0 WHEN 'manager' THEN 1"
                            " WHEN 'management' THEN 2 WHEN 'technician' THEN 3 ELSE 4 END, name"):
            d = public_user(r)
            d["false_emergencies"] = false_alerts.get(r["user_id"], 0)
            out.append(d)
        return jsonify({"users": out})

    @app.route("/users", methods=["POST"])
    @auth_required("superadmin")
    def create_user():
        name, email, password, role, dept = validate_account(body())
        with Tx() as tx:
            uid = insert_user(tx, name, email, password, role, dept)
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"user": public_user(u), "message": "User created"}), 201

    def active_job_count(db, uid):
        return db.execute("SELECT COUNT(*) FROM tickets WHERE technician_id = ? AND status IN (%s)"
                          % ",".join("?" * len(WITH_TECH)), (uid,) + WITH_TECH).fetchone()[0]

    @app.route("/users/<int:uid>", methods=["PATCH"])
    @auth_required("superadmin")
    def update_user(uid):
        data = body()
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if not u:
            raise ApiError(404, "User not found")
        fields = {}
        supers = db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND active=1").fetchone()[0]
        if "active" in data:
            active = 1 if truthy(data["active"]) else 0
            if uid == g.user["user_id"] and not active:
                raise ApiError(400, "You cannot deactivate your own account.")
            if not active and u["role"] == "superadmin" and supers <= 1:
                raise ApiError(400, "Keep at least one active Super Admin.")
            fields["active"] = active
        if "department" in data:
            dept = normalize_choice(data["department"], DEPARTMENTS)
            if not dept:
                raise ApiError(400, "Unknown department")
            fields["department"] = dept
        if "role" in data:
            role = normalize_role(data["role"])
            if not role:
                raise ApiError(400, "Role must be one of: %s" % ", ".join(ROLE_LABELS.values()))
            if uid == g.user["user_id"] and role != "superadmin":
                raise ApiError(400, "You cannot remove your own Super Admin role.")
            if role != "technician" and u["role"] == "technician" and active_job_count(db, uid):
                raise ApiError(409, "Reassign this technician's active tickets before changing the role.")
            fields["role"] = role
        if "password" in data:
            if len(data["password"] or "") < MIN_PASSWORD:
                raise ApiError(400, "Password must be at least %d characters" % MIN_PASSWORD)
            fields["password_hash"] = generate_password_hash(data["password"])
        if not fields:
            raise ApiError(400, "Nothing to update")
        with Tx() as tx:
            for k, v in fields.items():
                tx.execute("UPDATE users SET %s = ? WHERE user_id = ?" % k, (v, uid))
            if fields.get("active") == 0 or "password_hash" in fields or "role" in fields:
                tx.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"user": public_user(u)})

    @app.route("/users/<int:uid>/availability", methods=["PATCH"])
    @auth_required()
    def set_availability(uid):
        """A technician switches themselves on leave / off shift; the Service Manager or Super Admin can too."""
        if not (is_approver() or uid == g.user["user_id"]):
            raise ApiError(403, "Only the technician, the Service Manager or the Super Admin can change availability.")
        data = body()
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
        if not u:
            raise ApiError(404, "User not found")
        if u["role"] != "technician":
            raise ApiError(400, "Availability applies to technicians only.")
        av = normalize_choice(str(data.get("availability", "")).replace(" ", "_"), AVAILABILITY)
        if not av:
            raise ApiError(400, "Availability must be one of: %s" % ", ".join(AVAILABILITY_LABELS.values()))
        note = (data.get("note") or "").strip()[:120] or None
        with Tx() as tx:
            tx.execute("UPDATE users SET availability = ?, availability_note = ? WHERE user_id = ?", (av, note, uid))
            jobs = active_job_count(tx, uid)
            if av == "on_leave" and jobs:
                notify(tx, ids_with_roles(tx, *APPROVERS), None,
                       "%s is now on leave with %d active ticket(s). Please reassign them." % (u["name"], jobs))
        return jsonify({"user": public_user(db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()),
                        "active_tickets": jobs,
                        "message": "%s is now %s" % (u["name"], AVAILABILITY_LABELS[av].lower())})

    @app.route("/technicians")
    @auth_required(*ADMIN_ROLES)
    def technicians():
        db = get_db()
        rows = db.execute("""
            SELECT u.user_id, u.name, u.email, u.department, u.active, u.lat, u.lng, u.loc_at, u.availability, u.availability_note,
              SUM(CASE WHEN t.status='Assigned' THEN 1 ELSE 0 END) AS assigned,
              SUM(CASE WHEN t.status IN ('Pending Approval','Awaiting Quotation','Quote Review') THEN 1 ELSE 0 END) AS waiting,
              SUM(CASE WHEN t.status='Approved' THEN 1 ELSE 0 END) AS approved,
              SUM(CASE WHEN t.status='In Progress' THEN 1 ELSE 0 END) AS in_progress
            FROM users u LEFT JOIN tickets t ON t.technician_id = u.user_id
            WHERE u.role = 'technician' GROUP BY u.user_id ORDER BY u.active DESC, u.name""").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("assigned", "waiting", "approved", "in_progress"):
                d[k] = d[k] or 0
            d["active_load"] = d["assigned"] + d["waiting"] + d["approved"] + d["in_progress"]
            d["availability_label"] = AVAILABILITY_LABELS.get(d["availability"], d["availability"])
            out.append(d)
        return jsonify({"technicians": out})

    @app.route("/me/location", methods=["POST"])
    @auth_required()
    def update_location():
        data = body()
        lat, lng = parse_coord(data.get("lat"), -90, 90), parse_coord(data.get("lng"), -180, 180)
        if lat is None or lng is None:
            raise ApiError(400, "Valid lat and lng are required")
        acc = parse_coord(data.get("accuracy"), 0, 100000)
        with Tx() as tx:
            tx.execute("UPDATE users SET lat = ?, lng = ?, loc_acc = ?, loc_at = ? WHERE user_id = ?",
                       (lat, lng, acc, now_iso(), g.user["user_id"]))
        return jsonify({"message": "Location updated"})

    # ======================================================================
    # Real-time feed + background jobs
    # ======================================================================
    def active_alerts(db, user):
        """Emergencies this person must see and has not acknowledged yet."""
        if user["role"] in ADMIN_ROLES:
            cond, args = "", []
        elif user["role"] == "technician":
            cond, args = " AND t.technician_id = ?", [user["user_id"]]
        else:
            return []
        rows = db.execute(
            "SELECT t.ticket_id, t.title, t.location, t.emergency_type, t.created_at, t.status, tech.name AS technician_name"
            " FROM tickets t LEFT JOIN users tech ON tech.user_id = t.technician_id"
            " WHERE t.is_emergency = 1 AND t.status NOT IN ('Resolved','Cancelled','Duplicate')" + cond +
            " AND NOT EXISTS (SELECT 1 FROM emergency_acks a WHERE a.ticket_id = t.ticket_id AND a.user_id = ?)"
            " ORDER BY t.ticket_id DESC", args + [user["user_id"]]).fetchall()
        return [{"id": r["ticket_id"], "ticket_code": ticket_code(r["ticket_id"]), "title": r["title"],
                 "location": r["location"], "emergency_type": r["emergency_type"], "created_at": r["created_at"],
                 "status": r["status"], "technician_name": r["technician_name"]} for r in rows]

    @app.route("/sync")
    @auth_required()
    def sync():
        """Cheap change-feed for the real-time UI: clients poll this every few seconds."""
        try:
            run_jobs()
        except Exception:
            app.logger.exception("Background jobs failed")
        db = get_db()
        one = lambda q: db.execute(q).fetchone()[0]
        rev = "%s.%s.%s.%s" % (one("SELECT COALESCE(MAX(history_id),0) FROM ticket_history"),
                               one("SELECT COALESCE(MAX(comment_id),0) FROM comments"),
                               one("SELECT COUNT(*) || '-' || COALESCE(MAX(user_id),0) || '-' || COALESCE(SUM(active),0)"
                                   " || '-' || COALESCE(SUM(availability='available'),0) FROM users"),
                               one("SELECT COALESCE(MAX(updated_at),'') FROM assets") + one("SELECT COALESCE(MAX(updated_at),'') FROM maintenance_plans"))
        unread = db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (g.user["user_id"],)).fetchone()[0]
        return jsonify({"rev": rev, "unread": unread, "time": now_iso(), "alerts": active_alerts(db, g.user)})

    jobs_seen = {}

    def run_jobs(now=None, force=False):
        """Scheduled maintenance, escalation to the Super Admin and overdue alerts. Runs at most once a
        minute across all server processes (the 'jobs_last_run' row is claimed inside a transaction)."""
        now = now or utcnow()
        every = app.config["JOBS_EVERY_SECONDS"]
        if not force:
            # cheap read first: most /sync calls stop here without taking the write lock
            if time.time() - jobs_seen.get("t", 0) < every:
                return {"skipped": True}
            last = get_db().execute("SELECT value FROM settings WHERE key = 'jobs_last_run'").fetchone()
            if last and (now - parse_iso(last[0])).total_seconds() < every:
                jobs_seen["t"] = time.time() - (now - parse_iso(last[0])).total_seconds()
                return {"skipped": True}
        jobs_seen["t"] = time.time()
        with Tx() as tx:
            last = tx.execute("SELECT value FROM settings WHERE key = 'jobs_last_run'").fetchone()
            if not force and last and (now - parse_iso(last[0])).total_seconds() < app.config["JOBS_EVERY_SECONDS"]:
                return {"skipped": True}
            tx.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('jobs_last_run', ?)", (iso(now),))
            made = run_due_plans(tx, now)
            escalated = escalate(tx, now)
            overdue = overdue_alerts(tx, now)
        return {"created": made, "escalated": escalated, "overdue": overdue}

    def escalate(tx, now):
        cutoff = iso(now - timedelta(hours=app.config["ESCALATE_HOURS"]))
        rows = tx.execute("SELECT * FROM tickets WHERE status IN ('Pending Approval','Quote Review') AND stage_since <= ?"
                          " AND (escalated_stage IS NULL OR escalated_stage != status)", (cutoff,)).fetchall()
        for t in rows:
            what = "inspection report" if t["status"] == PENDING else "quotation"
            hrs = int((now - parse_iso(t["stage_since"])).total_seconds() // 3600)
            notify(tx, ids_with_roles(tx, "superadmin"), t["ticket_id"],
                   "Escalation: %s (%s) has waited %d hours for the Service Manager to approve the %s."
                   % (ticket_code(t["ticket_id"]), t["title"], hrs, what), exclude_self=False)
            notify(tx, ids_with_roles(tx, "manager"), t["ticket_id"],
                   "Reminder: %s is waiting for your approval (%d hours). It has been escalated to the Super Admin."
                   % (ticket_code(t["ticket_id"]), hrs), exclude_self=False)
            tx.execute("UPDATE tickets SET escalated_stage = status, escalated_at = ? WHERE ticket_id = ?", (iso(now), t["ticket_id"]))
        return len(rows)

    def overdue_alerts(tx, now):
        n = 0
        for t in tx.execute("SELECT * FROM tickets WHERE overdue_notified = 0 AND status NOT IN ('Resolved','Cancelled','Duplicate',"
                            "'Awaiting Verification','Pending Approval','Awaiting Quotation','Quote Review')").fetchall():
            if now > effective_due(dict(t), now):
                notify(tx, ids_with_roles(tx, "manager"), t["ticket_id"],
                       "Overdue: %s (%s priority) at %s has passed its %dh target. Status: %s."
                       % (ticket_code(t["ticket_id"]), t["priority"], t["location"], SLA_HOURS[t["priority"]], t["status"]),
                       exclude_self=False)
                tx.execute("UPDATE tickets SET overdue_notified = 1 WHERE ticket_id = ?", (t["ticket_id"],))
                n += 1
        return n

    def run_due_plans(tx, now):
        today = local_today(now)
        made = []
        for p in tx.execute("SELECT * FROM maintenance_plans WHERE active = 1 AND next_due <= ?", (today.isoformat(),)).fetchall():
            nxt = date.fromisoformat(p["next_due"])
            while nxt <= today:
                nxt = add_interval(nxt, p["every_n"], p["unit"])
            still_open = tx.execute("SELECT ticket_id FROM tickets WHERE plan_id = ? AND status NOT IN ('Resolved','Cancelled','Duplicate')",
                                    (p["plan_id"],)).fetchone()
            if still_open:
                notify(tx, [p["created_by"]], still_open[0],
                       "Scheduled maintenance '%s' is due again, but %s from last time is still open, so no new ticket was made."
                       % (p["title"], ticket_code(still_open[0])), email=False, exclude_self=False)
            else:
                made.append(create_scheduled_ticket(tx, p, now))
            tx.execute("UPDATE maintenance_plans SET next_due = ?, last_run_at = ?, updated_at = ? WHERE plan_id = ?",
                       (nxt.isoformat(), iso(now), iso(now), p["plan_id"]))
        return made

    def create_scheduled_ticket(tx, p, now):
        ts = iso(now)
        tech = None
        if p["technician_id"]:
            tech = tx.execute("SELECT * FROM users WHERE user_id = ? AND role = 'technician' AND active = 1"
                              " AND availability != 'on_leave'", (p["technician_id"],)).fetchone()
        status = APPROVED if tech else OPEN
        cur = tx.execute(
            "INSERT INTO tickets(title, description, category, priority, location, location_key, room_key, department,"
            " reporter_id, technician_id, status, created_at, updated_at, due_at, source, asset_id, plan_id, stage_since)"
            " VALUES (?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,'scheduled',?,?,?)",
            (p["title"], p["description"], p["category"], p["priority"], p["location"], location_key(p["location"]),
             room_key(p["location"]), p["created_by"], tech["user_id"] if tech else None, status, ts, ts,
             iso(now + timedelta(hours=SLA_HOURS[p["priority"]])), p["asset_id"], p["plan_id"], ts))
        tid = cur.lastrowid
        every = "%d %s" % (p["every_n"], p["unit"] if p["every_n"] != 1 else p["unit"][:-1])
        add_history(tx, tid, p["created_by"], "scheduled", None, OPEN,
                    "Created automatically by the maintenance schedule (every %s). Pre-approved by the Service Manager." % every, ts)
        if tech:
            add_history(tx, tid, p["created_by"], "assigned", OPEN, APPROVED,
                        "Assigned to %s (scheduled job, ready to start)" % tech["name"], ts)
            notify(tx, [tech["user_id"]], tid, "Scheduled maintenance %s assigned to you: %s at %s"
                   % (ticket_code(tid), p["title"], p["location"]), exclude_self=False)
        else:
            notify(tx, ids_with_roles(tx, *APPROVERS), tid, "Scheduled maintenance %s needs a technician: %s at %s"
                   % (ticket_code(tid), p["title"], p["location"]), exclude_self=False)
        return tid

    def run_jobs_outside_request(now=None, force=True):
        with app.test_request_context("/"):
            res = run_jobs(now=now, force=force)
            ready = g.pop("mail_ready", [])
            if ready:
                flush_outgoing(ready, app.config["APP_BASE_URL"] or "http://localhost")
            return res

    app.run_jobs = run_jobs_outside_request

    # ======================================================================
    # Tickets
    # ======================================================================
    def check_asset(db, raw):
        if raw in (None, "", "0", 0):
            return None
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            raise ApiError(400, "Unknown equipment", fields={"asset_id": "Unknown"})
        a = db.execute("SELECT * FROM assets WHERE asset_id = ? AND active = 1", (aid,)).fetchone()
        if not a:
            raise ApiError(400, "Unknown equipment", fields={"asset_id": "Unknown"})
        return aid

    @app.route("/tickets/duplicate-check")
    @auth_required()
    def duplicate_check():
        location = (request.args.get("location") or "").strip()
        if not location:
            raise ApiError(400, "location query parameter is required")
        category = normalize_choice(request.args.get("category"), CATEGORIES)
        exclude = request.args.get("exclude")
        matches = find_similar(get_db(), location, request.args.get("title", ""), category,
                               parse_ticket_id(exclude) if exclude else None)
        return jsonify(duplicate_payload(matches))

    def ticket_fields(data, errors):
        title = (data.get("title") or "").strip()
        description = (data.get("description") or "").strip()
        location = re.sub(r"\s+", " ", (data.get("location") or "").strip())
        raw_cat, raw_pri = data.get("category"), data.get("priority")
        category = normalize_choice(raw_cat, CATEGORIES)
        priority = normalize_choice(raw_pri, PRIORITIES)
        if not title:
            errors["title"] = "Title is required"
        elif len(title) < 5 or len(title) > 120:
            errors["title"] = "Title must be 5-120 characters"
        if not description:
            errors["description"] = "Description is required"
        elif len(description) > 2000:
            errors["description"] = "Description must be at most 2000 characters"
        if not raw_cat:
            errors["category"] = "Category is required"
        elif not category:
            errors["category"] = "Invalid category '%s'. Allowed: %s" % (raw_cat, ", ".join(CATEGORIES))
        if not raw_pri:
            errors["priority"] = "Priority is required"
        elif not priority:
            errors["priority"] = "Invalid priority '%s'. Allowed: %s" % (raw_pri, ", ".join(PRIORITIES))
        if not location:
            errors["location"] = "Location is required"
        elif len(location) > 120 or not location_key(location):
            errors["location"] = "Location must be 1-120 characters and contain letters or numbers"
        return title, description, category, priority, location

    def gps(data, errors):
        lat = parse_coord(data.get("lat"), -90, 90)
        lng = parse_coord(data.get("lng"), -180, 180)
        acc = parse_coord(data.get("accuracy"), 0, 100000)
        if lat is None or lng is None:
            errors["gps"] = "Your current location is required. Allow location access and try again."
        return lat, lng, acc

    def insert_ticket(tx, f, now):
        cur = tx.execute(
            "INSERT INTO tickets(title, description, category, priority, location, location_key, room_key, department,"
            " reporter_id, technician_id, status, created_at, updated_at, due_at, reporter_lat, reporter_lng, reporter_acc,"
            " source, is_emergency, emergency_type, asset_id, stage_since)"
            " VALUES (?,?,?,?,?,?,?,?,?,NULL,'Open',?,?,?,?,?,?,?,?,?,?,?)",
            (f["title"], f["description"], f["category"], f["priority"], f["location"], location_key(f["location"]),
             room_key(f["location"]), f["department"], g.user["user_id"], iso(now), iso(now),
             iso(now + timedelta(hours=SLA_HOURS[f["priority"]])), f["lat"], f["lng"], f["acc"], f["source"],
             1 if f["source"] == "emergency" else 0, f.get("emergency_type"), f.get("asset_id"), iso(now)))
        return cur.lastrowid

    def auto_assign(tx, tid, lat, lng, priority, title, location, emergency=False):
        auto = nearest_technician(tx, lat, lng, emergency=emergency)
        if not auto:
            return None
        tech, km = auto
        tx.execute("UPDATE tickets SET technician_id = ?, status = 'Assigned', version = version + 1 WHERE ticket_id = ?",
                   (tech["user_id"], tid))
        off = " (off shift, called in for the emergency)" if tech["availability"] != "available" else ""
        add_history(tx, tid, g.user["user_id"], "auto-assigned", OPEN, ASSIGNED,
                    "Automatically assigned to %s, the nearest available technician (%s away)%s" % (tech["name"], fmt_distance(km), off))
        if emergency:
            notify(tx, [tech["user_id"]], tid, "EMERGENCY %s assigned to you (%s away): %s at %s. Go now - no approval needed."
                   % (ticket_code(tid), fmt_distance(km), title, location), urgent=True)
        else:
            notify(tx, [tech["user_id"]], tid, "New %s ticket %s assigned to you (%s away): %s at %s. Please visit and inspect it."
                   % (priority, ticket_code(tid), fmt_distance(km), title, location))
        return tech, km

    @app.route("/tickets", methods=["POST"])
    @auth_required()
    def create_ticket():
        data = body()
        errors = {}
        title, description, category, priority, location = ticket_fields(data, errors)
        dept_raw = (data.get("department") or "").strip()
        department = normalize_choice(dept_raw, DEPARTMENTS) if dept_raw else (g.user.get("department") or None)
        if dept_raw and not department:
            errors["department"] = "Unknown department '%s'" % dept_raw
        lat, lng, acc = gps(data, errors)
        photo = request.files.get("photo")
        if photo is None or not photo.filename:
            errors["photo"] = "A photo of the problem is required"
        if errors:
            raise ApiError(400, "Validation failed: " + "; ".join(errors.values()), fields=errors)
        photo_data = validate_photo(photo)
        db = get_db()
        asset_id = check_asset(db, data.get("asset_id"))
        matches = find_similar(db, location, title, category)
        now = utcnow()
        with Files() as files, Tx() as tx:
            tid = insert_ticket(tx, dict(title=title, description=description, category=category, priority=priority,
                                         location=location, department=department, lat=lat, lng=lng, acc=acc,
                                         source="report", asset_id=asset_id), now)
            note = "Ticket created"
            if matches:
                note += " (possible duplicate shown: %s)" % ", ".join(m["ticket_id"] for m in matches[:5])
            add_history(tx, tid, g.user["user_id"], "created", None, OPEN, note, iso(now))
            _, path = store_photo(tx, tid, photo.filename, *photo_data)
            files.add(path)
            add_history(tx, tid, g.user["user_id"], "attachment", OPEN, OPEN, "Photo attached: %s" % os.path.basename(photo.filename))
            notify(tx, ids_with_roles(tx, *APPROVERS), tid, "New %s ticket %s at %s: %s" % (priority, ticket_code(tid), location, title),
                   email=False)
            auto = auto_assign(tx, tid, lat, lng, priority, title, location)
        t = serialize(load_ticket(db, tid))
        resp = {"ticket_id": ticket_code(tid), "id": tid, "status": t["status"], "message": "Ticket created successfully",
                "ticket": t, "auto_assigned": ({"technician_id": t["technician_id"], "technician_name": t["technician_name"],
                                                "distance": fmt_distance(auto[1])} if auto else None)}
        resp.update({k: v for k, v in duplicate_payload(matches).items() if k != "message"})
        if matches:
            resp["duplicate_message"] = duplicate_payload(matches)["message"]
        return jsonify(resp), 201

    @app.route("/tickets/emergency", methods=["POST"])
    @auth_required()
    def create_emergency():
        """Emergency: terms accepted + typed confirmation. Skips approvals, alerts all three admin levels
        and the nearest technician. One per person per hour."""
        data = body()
        errors = {}
        if not truthy(data.get("terms_accepted")):
            errors["terms"] = "Read and accept the emergency terms first"
        if (data.get("confirm") or "").strip().upper() != "EMERGENCY":
            errors["confirm"] = "Type EMERGENCY to confirm"
        etype = None
        for k in EMERGENCY_TYPES:
            if k.lower() == (data.get("emergency_type") or "").strip().lower():
                etype = k
        if not etype:
            errors["emergency_type"] = "Choose what is happening"
        location = re.sub(r"\s+", " ", (data.get("location") or "").strip())
        if not location or len(location) > 120 or not location_key(location):
            errors["location"] = "Tell us where it is happening"
        description = (data.get("description") or "").strip()[:1000]
        lat, lng, acc = gps(data, errors)
        if errors:
            raise ApiError(400, "Validation failed: " + "; ".join(errors.values()), fields=errors)
        photo = optional_photo()
        db = get_db()
        if g.user["role"] not in ADMIN_ROLES:
            since = iso(utcnow() - timedelta(minutes=EMERGENCY_COOLDOWN_MINUTES))
            if db.execute("SELECT 1 FROM tickets WHERE reporter_id = ? AND source = 'emergency' AND created_at >= ?",
                          (g.user["user_id"], since)).fetchone():
                raise ApiError(429, "You can raise only one emergency per hour. If it is still happening, call campus security or 101 (fire) / 108 (ambulance).")
        now = utcnow()
        title = "EMERGENCY: %s" % etype
        with Files() as files, Tx() as tx:
            tid = insert_ticket(tx, dict(title=title, description=description or etype, category=EMERGENCY_TYPES[etype],
                                         priority="High", location=location, department=g.user.get("department"),
                                         lat=lat, lng=lng, acc=acc, source="emergency", emergency_type=etype), now)
            add_history(tx, tid, g.user["user_id"], "emergency", None, OPEN,
                        "Emergency reported: %s. Terms accepted and confirmed by typing EMERGENCY." % etype, iso(now))
            if photo:
                _, path = store_photo(tx, tid, photo[0], *photo[1:])
                files.add(path)
            msg = "EMERGENCY %s at %s: %s. Reported by %s%s" % (ticket_code(tid), location, etype, g.user["name"],
                                                                (" - " + description[:140]) if description else "")
            notify(tx, ids_with_roles(tx, *ADMIN_ROLES), tid, msg, urgent=True)
            auto = auto_assign(tx, tid, lat, lng, "High", title, location, emergency=True)
        t = serialize(load_ticket(db, tid))
        return jsonify({"ticket_id": ticket_code(tid), "id": tid, "status": t["status"], "ticket": t,
                        "message": "Emergency alert sent to the Super Admin, Service Manager and Management Team"
                                   + (" and %s (nearest technician)" % auto[0]["name"] if auto else ""),
                        "auto_assigned": ({"technician_name": auto[0]["name"], "distance": fmt_distance(auto[1])} if auto else None)}), 201

    @app.route("/tickets", methods=["GET"])
    @auth_required()
    def list_tickets():
        rows = query_tickets()
        return jsonify({"count": len(rows), "tickets": rows})

    def query_tickets():
        db = get_db()
        a = request.args
        where, args = [], []
        u = g.user
        mine = "(t.reporter_id = ? OR EXISTS (SELECT 1 FROM ticket_reporters tr WHERE tr.ticket_id = t.ticket_id AND tr.user_id = ?))"
        if u["role"] == "reporter" or a.get("scope") in ("mine", "reported"):
            where.append(mine)
            args += [u["user_id"], u["user_id"]]
        elif u["role"] == "technician":
            where.append("t.technician_id = ?")
            args.append(u["user_id"])

        def multi(param, allowed, col):
            vals = [v for v in a.getlist(param) for v in v.split(",") if v]
            if vals:
                norm = [normalize_choice(v, allowed) for v in vals]
                if None in norm:
                    raise ApiError(400, "Invalid %s filter. Allowed: %s" % (param, ", ".join(allowed)))
                where.append("%s IN (%s)" % (col, ",".join("?" * len(norm))))
                args.extend(norm)

        multi("status", STATUSES, "t.status")
        multi("priority", PRIORITIES, "t.priority")
        multi("category", CATEGORIES, "t.category")
        multi("department", DEPARTMENTS, "t.department")
        stage = a.get("stage")
        if stage == "active":
            where.append("t.status NOT IN ('Resolved','Cancelled','Duplicate')")
        elif stage == "closed":
            where.append("t.status IN ('Resolved','Cancelled','Duplicate')")
        elif stage == "approval":
            where.append("t.status IN ('Pending Approval','Awaiting Quotation','Quote Review')")
        if truthy(a.get("emergency", "")):
            where.append("t.is_emergency = 1")
        if a.get("source") in ("report", "emergency", "scheduled"):
            where.append("t.source = ?")
            args.append(a["source"])
        if a.get("asset_id"):
            where.append("t.asset_id = ?")
            args.append(int(a["asset_id"]))
        if a.get("technician_id") and u["role"] in ADMIN_ROLES:
            if a["technician_id"] == "none":
                where.append("t.technician_id IS NULL")
            else:
                where.append("t.technician_id = ?")
                args.append(int(a["technician_id"]))
        for p, op in (("date_from", ">="), ("date_to", "<=")):
            if a.get(p):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a[p]):
                    raise ApiError(400, "%s must be YYYY-MM-DD" % p)
                where.append("substr(t.created_at,1,10) %s ?" % op)
                args.append(a[p])
        if a.get("location"):
            where.append("t.location_key LIKE ?")
            args.append("%" + location_key(a["location"]) + "%")
        if a.get("q"):
            q = a["q"].strip()
            m = re.fullmatch(r"(?i)(?:tkt-)?(\d+)", q)
            like = "%" + q.lower() + "%"
            cond = "(lower(t.title) LIKE ? OR lower(t.description) LIKE ? OR lower(t.location) LIKE ? OR lower(t.category) LIKE ?"
            args.extend([like, like, like, like])
            if m:
                cond += " OR t.ticket_id = ?"
                args.append(int(m.group(1)))
            where.append(cond + ")")
        sql = TICKET_SELECT + (" WHERE " + " AND ".join(where) if where else "")
        sort = a.get("sort", "newest")
        order = {
            "newest": "t.created_at DESC, t.ticket_id DESC",
            "oldest": "t.created_at ASC",
            "priority": "t.is_emergency DESC, CASE t.priority WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END, t.created_at",
            "due": "t.due_at ASC",
            "updated": "t.updated_at DESC",
        }.get(sort, "t.created_at DESC")
        rows = [serialize(r) for r in db.execute(sql + " ORDER BY " + order + " LIMIT 1000", args)]
        if truthy(a.get("overdue", "")):
            rows = [r for r in rows if r["overdue"]]
        if sort == "due":
            rows.sort(key=lambda r: r["effective_due_at"])
        add_distance(rows)
        if u["role"] in ADMIN_ROLES and rows:
            ids = {r["ticket_id"] for r in rows}
            cost, quotes, reviews = approved_costs(db, ids), latest_quotes(db), latest_reviews(db)
            for r in rows:
                c, q, rv = cost.get(r["ticket_id"]), quotes.get(r["ticket_id"]), reviews.get(r["ticket_id"])
                r["cost_total"] = c["total"] if c else None
                r["quote_total"] = q["total"] if q else None
                r["quote_status"] = q["status"] if q else None
                r["rough_cost"] = rv["rough_cost"] if rv else None
        if sort == "nearest":
            rows.sort(key=lambda r: (r.get("distance_km") is None, r.get("distance_km") or 0))
        return rows

    def add_distance(rows):
        me = g.user
        if me.get("lat") is None or me.get("lng") is None:
            return
        for r in rows:
            if r.get("reporter_lat") is not None and r.get("reporter_lng") is not None:
                km = haversine_km(me["lat"], me["lng"], r["reporter_lat"], r["reporter_lng"])
                r["distance_km"] = round(km, 3)
                r["distance"] = fmt_distance(km)

    def permissions(db, u, t):
        """What this user may do on this ticket right now (the UI shows exactly these actions;
        every endpoint re-checks the same rules)."""
        st, role = t["status"], u["role"]
        approver, quoter = role in APPROVERS, role in QUOTERS
        owner = t["reporter_id"] == u["user_id"]
        co = u["user_id"] in co_reporter_ids(db, t["ticket_id"])
        tech = role == "technician" and t["technician_id"] == u["user_id"]
        emergency = bool(t["is_emergency"])
        open_ = st not in CLOSED
        edit = []
        if role == "superadmin" or (approver and open_):
            edit = ["title", "description", "category", "priority", "location", "department", "asset_id"]
        elif owner and st in (OPEN, ASSIGNED) and role != "management":
            edit = ["title", "description", "category", "priority", "location", "department", "asset_id"]
        elif tech and open_:
            edit = ["category", "location", "asset_id"]
        has_pending_q = db.execute("SELECT 1 FROM quotations WHERE ticket_id = ? AND status = 'pending'",
                                   (t["ticket_id"],)).fetchone() is not None
        return {
            "edit": edit, "edit_reason_required": bool(edit) and not (owner and st in (OPEN, ASSIGNED) and not approver and role != "superadmin"),
            "cancel": open_ and (approver or (owner and st in (OPEN, ASSIGNED))),
            "restore": approver and st == CANCELLED,
            "delete": role == "superadmin",
            "assign": approver and st == OPEN,
            "reassign": approver and st in (ASSIGNED, PENDING, AWAIT_Q, QREVIEW, APPROVED, PROGRESS),
            "return_open": approver and st in WITH_TECH,
            "review": tech and st == ASSIGNED and not emergency,
            "decide_review": approver and st == PENDING,
            "quote": quoter and ((st in (AWAIT_Q, QREVIEW)) or (emergency and st in (ASSIGNED, PROGRESS, AV, RESOLVED) and not has_pending_q)),
            "decide_quote": approver and has_pending_q and (st == QREVIEW or emergency),
            "start": (tech or approver) and (st == APPROVED or (emergency and st == ASSIGNED)),
            "start_override": approver and not tech and (st == APPROVED or (emergency and st == ASSIGNED)),
            "fix": tech and st == PROGRESS,
            "verify": owner and st == AV,
            "reject_fix": owner and st == AV,
            "reopen": st == RESOLVED and (owner or co or approver),
            "feedback": owner and st == RESOLVED,
            "merge": open_ and (approver or (role == "technician" and tech)),
            "unmerge": approver and st == DUPLICATE,
            "ack": emergency and open_ and (role in ADMIN_ROLES or tech),
            "downgrade": emergency and open_ and approver,
            "chat": True,
            "add_photo": open_,
        }

    @app.route("/tickets/<tid>", methods=["GET"])
    @auth_required()
    def get_ticket(tid):
        db = get_db()
        t = load_visible(db, tid)
        u = g.user
        i = t["ticket_id"]
        history = [dict(h) for h in db.execute(
            "SELECT h.*, u.name AS changed_by_name, u.role AS changed_by_role FROM ticket_history h"
            " JOIN users u ON u.user_id = h.changed_by WHERE h.ticket_id = ? ORDER BY h.history_id", (i,))]
        for h in history:
            h["changed_by_role_label"] = ROLE_LABELS.get(h["changed_by_role"], h["changed_by_role"])
        atts = [dict(r) for r in db.execute(
            "SELECT a.attachment_id, a.file_name, a.file_type, a.file_size, a.uploaded_at, a.kind, u.name AS uploaded_by_name"
            " FROM attachments a JOIN users u ON u.user_id = a.uploaded_by WHERE a.ticket_id = ? ORDER BY a.attachment_id", (i,))]
        for a_ in atts:
            a_["url"] = "/attachments/%d" % a_["attachment_id"]
        res = [dict(r) for r in db.execute(
            "SELECT r.*, u.name AS technician_name FROM resolutions r JOIN users u ON u.user_id = r.technician_id"
            " WHERE r.ticket_id = ? ORDER BY r.resolution_id", (i,))]
        d = serialize(t)
        add_distance([d])
        admin = u["role"] in ADMIN_ROLES
        tech = u["role"] == "technician" and t["technician_id"] == u["user_id"]
        d["reporters"] = [{"user_id": r["user_id"], "name": r["name"], "joined_at": r["joined_at"], "note": r["note"],
                           "via_merge": r["merge_id"] is not None} for r in db.execute(
            "SELECT tr.*, u.name FROM ticket_reporters tr JOIN users u ON u.user_id = tr.user_id WHERE tr.ticket_id = ?"
            " ORDER BY tr.joined_at", (i,))]
        reviews = [dict(r) for r in db.execute(
            "SELECT rv.*, u.name AS technician_name, dm.name AS decided_by_name FROM reviews rv JOIN users u ON u.user_id = rv.technician_id"
            " LEFT JOIN users dm ON dm.user_id = rv.decided_by WHERE rv.ticket_id = ? ORDER BY rv.review_id", (i,))]
        if not admin:
            for r in reviews:
                r.pop("rough_cost", None)
        if admin or tech:
            d["reviews"] = reviews
        if admin:
            qs = [dict(r) for r in db.execute(
                "SELECT q.*, u.name AS prepared_by_name, dm.name AS decided_by_name FROM quotations q JOIN users u ON u.user_id = q.prepared_by"
                " LEFT JOIN users dm ON dm.user_id = q.decided_by WHERE q.ticket_id = ? ORDER BY q.quotation_id DESC", (i,))]
            for q in qs:
                q["items"] = quotation_items(db, q["quotation_id"])
            d["quotations"] = qs
            d["legacy_estimates"] = [dict(r) for r in db.execute(
                "SELECT e.*, u.name AS technician_name FROM cost_estimates e JOIN users u ON u.user_id = e.technician_id"
                " WHERE e.ticket_id = ? ORDER BY e.estimate_id DESC", (i,))]
        elif tech:
            ap = db.execute("SELECT quotation_id FROM quotations WHERE ticket_id = ? AND status = 'approved'"
                            " ORDER BY quotation_id DESC LIMIT 1", (i,)).fetchone()
            d["approved_work"] = [{"kind": it["kind"], "description": it["description"], "qty": it["qty"]}
                                  for it in quotation_items(db, ap[0])] if ap else None
        if admin or tech:
            d["possible_duplicates"] = possible_duplicates(db, t) if t["status"] not in CLOSED else []
        d["merged_from"] = [{"id": r["source_id"], "ticket_code": ticket_code(r["source_id"]), "merged_at": r["merged_at"]}
                            for r in db.execute("SELECT * FROM merges WHERE target_id = ? AND undone_at IS NULL", (i,))]
        if t["is_emergency"] or t["emergency_downgraded"]:
            d["seen_by"] = [dict(r) for r in db.execute(
                "SELECT u.name, u.role, a.seen_at FROM emergency_acks a JOIN users u ON u.user_id = a.user_id"
                " WHERE a.ticket_id = ? ORDER BY a.seen_at", (i,))]
            for s in d["seen_by"]:
                s["role_label"] = ROLE_LABELS.get(s["role"], s["role"])
            d["acked_by_me"] = any(r[0] == u["user_id"] for r in db.execute("SELECT user_id FROM emergency_acks WHERE ticket_id = ?", (i,)))
        if t["plan_id"]:
            p = db.execute("SELECT title, every_n, unit FROM maintenance_plans WHERE plan_id = ?", (t["plan_id"],)).fetchone()
            d["plan"] = dict(p) if p else None
        d["can"] = permissions(db, u, t)
        d["is_reporter"] = is_reporter_of(db, u, t)
        d.update({"history": history, "attachments": atts, "resolutions": res,
                  "resolution": res[-1] if (res and t["status"] == RESOLVED) else None})
        return jsonify(d)

    # ---------------- edit / cancel / restore / delete ----------------
    @app.route("/tickets/<tid>", methods=["PATCH"])
    @auth_required()
    def edit_ticket(tid):
        db = get_db()
        t = load_visible(db, tid)
        data = body()
        if g.user["role"] == "management":
            raise ApiError(403, "The Management Team can only edit quotations.")
        can = permissions(db, g.user, t)
        allowed = can["edit"]
        if not allowed:
            if t["reporter_id"] == g.user["user_id"]:
                raise ApiError(403, "You can edit your ticket only before the technician has inspected it.")
            raise ApiError(403, "You cannot edit this ticket.")
        require_version(t, data)
        wanted = [k for k in ("title", "description", "category", "priority", "location", "department", "asset_id") if k in data]
        blocked = [k for k in wanted if k not in allowed]
        if blocked:
            raise ApiError(403, "You may change only: %s." % ", ".join(allowed), fields={k: "Not allowed" for k in blocked})
        reason = (data.get("reason") or "").strip()
        if can["edit_reason_required"] and len(reason) < 3:
            raise ApiError(400, "Give a reason for the change (it is recorded in the history).", fields={"reason": "Required"})
        new, changes = {}, []
        labels = {"title": "Title", "description": "Description", "category": "Category", "priority": "Priority",
                  "location": "Location", "department": "Department", "asset_id": "Equipment"}
        for k in wanted:
            v = data[k]
            if k == "title":
                v = text_field(data, "title", "Title", 5, 120)
            elif k == "description":
                v = text_field(data, "description", "Description", 1, 2000)
            elif k == "category":
                v = normalize_choice(v, CATEGORIES)
                if not v:
                    raise ApiError(400, "Invalid category. Allowed: %s" % ", ".join(CATEGORIES), fields={"category": "Invalid"})
            elif k == "priority":
                v = normalize_choice(v, PRIORITIES)
                if not v:
                    raise ApiError(400, "Invalid priority. Allowed: %s" % ", ".join(PRIORITIES), fields={"priority": "Invalid"})
            elif k == "location":
                v = re.sub(r"\s+", " ", str(v or "").strip())
                if not v or len(v) > 120 or not location_key(v):
                    raise ApiError(400, "Location must be 1-120 characters", fields={"location": "Invalid"})
            elif k == "department":
                v = normalize_choice(v, DEPARTMENTS) if v else None
                if data[k] and not v:
                    raise ApiError(400, "Unknown department", fields={"department": "Unknown"})
            elif k == "asset_id":
                v = check_asset(db, v)
            if v != t[k]:
                new[k] = v
                if k == "description":
                    changes.append("Description updated")
                elif k == "asset_id":
                    a_ = db.execute("SELECT code FROM assets WHERE asset_id = ?", (v,)).fetchone() if v else None
                    changes.append("Equipment: %s \u2192 %s" % (t["asset_code"] or "none", a_[0] if a_ else "none"))
                else:
                    changes.append("%s: %s \u2192 %s" % (labels[k], t[k] or "\u2014", v or "\u2014"))
        if not new:
            raise ApiError(400, "Nothing changed.")
        if "location" in new:
            new["location_key"], new["room_key"] = location_key(new["location"]), room_key(new["location"])
        if "priority" in new:
            new["due_at"] = iso(parse_iso(t["created_at"]) + timedelta(hours=SLA_HOURS[new["priority"]]))
            new["overdue_notified"] = 0
        new["updated_at"] = now_iso()
        note = "; ".join(changes) + (". Reason: %s" % reason if reason else "")
        with Tx() as tx:
            cur = tx.execute("UPDATE tickets SET %s, version = version + 1 WHERE ticket_id = ? AND version = ?"
                             % ", ".join("%s = ?" % k for k in new), list(new.values()) + [t["ticket_id"], t["version"]])
            if cur.rowcount != 1:
                raise ApiError(409, "Ticket was changed by someone else. Refresh and try again.")
            add_history(tx, t["ticket_id"], g.user["user_id"], "edited", t["status"], t["status"], note)
            notify(tx, reporters_of(tx, t) + [t["technician_id"]], t["ticket_id"],
                   "%s was edited by %s: %s" % (ticket_code(t["ticket_id"]), g.user["name"], note[:200]), email=False)
        return jsonify({"message": "Ticket updated", "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    @app.route("/tickets/<tid>/cancel", methods=["POST"])
    @auth_required()
    def cancel_ticket(tid):
        db = get_db()
        t = load_visible(db, tid)
        data = body()
        can = permissions(db, g.user, t)
        if not can["cancel"]:
            if t["status"] in CLOSED:
                raise ApiError(409, "%s is already %s." % (ticket_code(t["ticket_id"]), t["status"]))
            if t["reporter_id"] == g.user["user_id"]:
                raise ApiError(403, "You can cancel your ticket only before the technician has inspected it. Ask the Service Manager.")
            raise ApiError(403, "Only the reporter (before the visit), the Service Manager or the Super Admin can cancel a ticket.")
        reason = (data.get("reason") or "").strip()
        if len(reason) < 3:
            raise ApiError(400, "Give a reason for cancelling.", fields={"reason": "Required"})
        require_version(t, data)
        with Tx() as tx:
            move(tx, t, CANCELLED, cancelled_from=t["status"])
            add_history(tx, t["ticket_id"], g.user["user_id"], "cancelled", t["status"], CANCELLED, "Cancelled. Reason: %s" % reason)
            notify(tx, reporters_of(tx, t) + [t["technician_id"]], t["ticket_id"],
                   "%s was cancelled by %s. Reason: %s" % (ticket_code(t["ticket_id"]), g.user["name"], reason))
        return jsonify({"message": "%s cancelled" % ticket_code(t["ticket_id"]), "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    @app.route("/tickets/<tid>/restore", methods=["POST"])
    @auth_required(*APPROVERS)
    def restore_ticket(tid):
        db = get_db()
        t = load_visible(db, tid)
        if t["status"] != CANCELLED:
            raise ApiError(409, "Only cancelled tickets can be restored.")
        back = t["cancelled_from"] or OPEN
        tech = None
        if back != OPEN and t["technician_id"]:
            tech = db.execute("SELECT * FROM users WHERE user_id = ? AND active = 1 AND role = 'technician'", (t["technician_id"],)).fetchone()
        if back != OPEN and not tech:
            back = OPEN
        with Tx() as tx:
            move(tx, t, back, cancelled_from=None, technician_id=tech["user_id"] if tech else None)
            add_history(tx, t["ticket_id"], g.user["user_id"], "restored", CANCELLED, back,
                        (body().get("reason") or "").strip() or "Restored")
            notify(tx, reporters_of(tx, t) + ([tech["user_id"]] if tech else []), t["ticket_id"],
                   "%s was restored (%s)." % (ticket_code(t["ticket_id"]), back), email=False)
        return jsonify({"message": "Restored to %s" % back, "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    @app.route("/tickets/<tid>", methods=["DELETE"])
    @auth_required("superadmin")
    def delete_ticket(tid):
        """Permanent delete (spam / test tickets). Super Admin only, typed confirmation, logged."""
        db = get_db()
        t = load_ticket(db, parse_ticket_id(tid))
        data = body() or {}
        if not data and request.args:
            data = request.args.to_dict()
        if (data.get("confirm") or "").strip().upper() != "DELETE":
            raise ApiError(400, "Type DELETE to confirm. This cannot be undone.", fields={"confirm": "Type DELETE"})
        reason = (data.get("reason") or "").strip()
        if len(reason) < 3:
            raise ApiError(400, "Give a reason (it is kept in the deleted tickets log).", fields={"reason": "Required"})
        i = t["ticket_id"]
        files = [r[0] for r in db.execute("SELECT file_path FROM attachments WHERE ticket_id = ?", (i,))]
        with Tx() as tx:
            tx.execute("INSERT INTO purge_lock(ticket_id) VALUES (?)", (i,))
            tx.execute("DELETE FROM quotation_items WHERE quotation_id IN (SELECT quotation_id FROM quotations WHERE ticket_id = ?)", (i,))
            for table in ("quotations", "reviews", "cost_estimates", "ticket_history", "resolutions", "attachments",
                          "comments", "notifications", "ticket_reporters", "emergency_acks"):
                tx.execute("DELETE FROM %s WHERE ticket_id = ?" % table, (i,))
            tx.execute("DELETE FROM merges WHERE source_id = ? OR target_id = ?", (i, i))
            tx.execute("UPDATE tickets SET merged_into = NULL WHERE merged_into = ?", (i,))
            tx.execute("DELETE FROM tickets WHERE ticket_id = ?", (i,))
            tx.execute("DELETE FROM purge_lock WHERE ticket_id = ?", (i,))
            tx.execute("INSERT INTO deleted_tickets(ticket_code, title, location, status, reason, deleted_by, deleted_at)"
                       " VALUES (?,?,?,?,?,?,?)", (ticket_code(i), t["title"], t["location"], t["status"], reason,
                                                   g.user["user_id"], now_iso()))
        for f in files:
            p = os.path.join(app.config["UPLOAD_DIR"], os.path.basename(f))
            if os.path.exists(p):
                os.remove(p)
        return jsonify({"message": "%s permanently deleted" % ticket_code(i)})

    @app.route("/deleted-tickets")
    @auth_required("superadmin")
    def deleted_tickets():
        rows = [dict(r) for r in get_db().execute(
            "SELECT d.*, u.name AS deleted_by_name FROM deleted_tickets d JOIN users u ON u.user_id = d.deleted_by"
            " ORDER BY d.deleted_at DESC LIMIT 200")]
        return jsonify({"deleted": rows})

    # ---------------- Me too + merge ----------------
    @app.route("/tickets/<tid>/join", methods=["POST"])
    @auth_required()
    def join_ticket(tid):
        """'Me too': add yourself to an existing open ticket for the same room instead of making a new one."""
        db = get_db()
        t = load_ticket(db, parse_ticket_id(tid))
        data = body()
        if t["status"] in CLOSED:
            raise ApiError(409, "%s is already %s. Report it as a new ticket." % (ticket_code(t["ticket_id"]), t["status"]))
        if room_key(data.get("location")) != t["room_key"] or not t["room_key"]:
            raise ApiError(403, "You can only join a ticket for the room you are reporting.")
        if is_reporter_of(db, g.user, t):
            raise ApiError(409, "You are already on %s." % ticket_code(t["ticket_id"]))
        note = (data.get("note") or "").strip()[:500] or None
        photo = optional_photo()
        with Files() as files, Tx() as tx:
            tx.execute("INSERT INTO ticket_reporters(ticket_id, user_id, joined_at, note) VALUES (?,?,?,?)",
                       (t["ticket_id"], g.user["user_id"], now_iso(), note))
            n = 1 + tx.execute("SELECT COUNT(*) FROM ticket_reporters WHERE ticket_id = ?", (t["ticket_id"],)).fetchone()[0]
            add_history(tx, t["ticket_id"], g.user["user_id"], "me too", t["status"], t["status"],
                        "%s reported the same problem (%d people affected)%s" % (g.user["name"], n, (": " + note) if note else ""))
            if photo:
                _, path = store_photo(tx, t["ticket_id"], photo[0], *photo[1:])
                files.add(path)
            if note:
                tx.execute("INSERT INTO comments(ticket_id, user_id, body, created_at) VALUES (?,?,?,?)",
                           (t["ticket_id"], g.user["user_id"], "Me too: " + note, now_iso()))
            raised = raise_priority_if_needed(tx, t["ticket_id"])
            notify(tx, [t["reporter_id"], t["technician_id"]] + ids_with_roles(tx, *APPROVERS), t["ticket_id"],
                   "%s: %d people now affected (%s also reported it)%s" % (
                       ticket_code(t["ticket_id"]), n, g.user["name"], ("; priority raised to " + raised) if raised else ""),
                   email=False)
        return jsonify({"message": "You were added to %s. You will get every update." % ticket_code(t["ticket_id"]),
                        "affected_count": n, "priority_raised_to": raised, "id": t["ticket_id"],
                        "ticket_id": ticket_code(t["ticket_id"])}), 201

    @app.route("/tickets/<tid>/merge", methods=["POST"])
    @auth_required()
    def merge_ticket(tid):
        db = get_db()
        src = load_ticket(db, parse_ticket_id(tid))
        data = body()
        try:
            target = load_ticket(db, parse_ticket_id(data.get("into")))
        except ApiError:
            raise ApiError(400, "Choose the original ticket to merge into.", fields={"into": "Required"})
        u = g.user
        if not (can_view(db, u, src) or can_view(db, u, target)):
            raise ApiError(403, "Forbidden: you do not have access to these tickets.")
        allowed = u["role"] in APPROVERS or (u["role"] == "technician" and u["user_id"] in (src["technician_id"], target["technician_id"]))
        if not allowed:
            raise ApiError(403, "Only the Service Manager, the Super Admin or the technician on one of these tickets can merge them.")
        if src["ticket_id"] == target["ticket_id"]:
            raise ApiError(400, "A ticket cannot be merged into itself.")
        if src["status"] in CLOSED or target["status"] in CLOSED:
            raise ApiError(409, "Both tickets must be open to merge them.")
        note = (data.get("note") or "").strip()[:300]
        now = now_iso()
        with Tx() as tx:
            moved = [r[0] for r in tx.execute("SELECT attachment_id FROM attachments WHERE ticket_id = ?", (src["ticket_id"],))]
            cur = tx.execute("INSERT INTO merges(source_id, target_id, merged_by, merged_at, prev_status, note, moved_attachments)"
                             " VALUES (?,?,?,?,?,?,?)", (src["ticket_id"], target["ticket_id"], u["user_id"], now, src["status"],
                                                         note, json.dumps(moved)))
            mid = cur.lastrowid
            tx.execute("UPDATE attachments SET ticket_id = ? WHERE ticket_id = ?", (target["ticket_id"], src["ticket_id"]))
            on_target = set(reporters_of(tx, target))
            for uid_ in reporters_of(tx, src):
                if uid_ not in on_target:
                    tx.execute("INSERT INTO ticket_reporters(ticket_id, user_id, joined_at, note, merge_id) VALUES (?,?,?,?,?)",
                               (target["ticket_id"], uid_, now, "via %s" % ticket_code(src["ticket_id"]), mid))
            tx.execute("INSERT INTO comments(ticket_id, user_id, body, created_at) VALUES (?,?,?,?)",
                       (target["ticket_id"], u["user_id"], "Merged from %s (reported by %s): %s \u2014 %s" % (
                           ticket_code(src["ticket_id"]), src["reporter_name"], src["title"], src["description"][:600]), now))
            move(tx, src, DUPLICATE, ts=now, merged_into=target["ticket_id"])
            add_history(tx, src["ticket_id"], u["user_id"], "merged", src["status"], DUPLICATE,
                        "Same problem as %s - merged into it%s" % (ticket_code(target["ticket_id"]), (". " + note) if note else ""), now)
            add_history(tx, target["ticket_id"], u["user_id"], "merged in", target["status"], target["status"],
                        "%s merged into this ticket (%d photo(s) moved here)" % (ticket_code(src["ticket_id"]), len(moved)), now)
            raised = raise_priority_if_needed(tx, target["ticket_id"])
            notify(tx, reporters_of(tx, src), src["ticket_id"],
                   "Your report %s was the same problem as %s, so it was merged into it. You will get every update on %s."
                   % (ticket_code(src["ticket_id"]), ticket_code(target["ticket_id"]), ticket_code(target["ticket_id"])))
            notify(tx, [target["reporter_id"], target["technician_id"], src["technician_id"]], target["ticket_id"],
                   "%s was merged into %s%s" % (ticket_code(src["ticket_id"]), ticket_code(target["ticket_id"]),
                                                ("; priority raised to " + raised) if raised else ""), email=False)
        return jsonify({"message": "%s merged into %s" % (ticket_code(src["ticket_id"]), ticket_code(target["ticket_id"])),
                        "merge_id": mid, "ticket": serialize(load_ticket(db, target["ticket_id"]))})

    @app.route("/tickets/<tid>/unmerge", methods=["POST"])
    @auth_required(*APPROVERS)
    def unmerge_ticket(tid):
        db = get_db()
        src = load_visible(db, tid)
        m = db.execute("SELECT * FROM merges WHERE source_id = ? AND undone_at IS NULL ORDER BY merge_id DESC LIMIT 1",
                       (src["ticket_id"],)).fetchone()
        if src["status"] != DUPLICATE or not m:
            raise ApiError(409, "This ticket is not a merged duplicate.")
        back = m["prev_status"]
        tech = src["technician_id"]
        if back in WITH_TECH and not (tech and db.execute("SELECT 1 FROM users WHERE user_id = ? AND active = 1", (tech,)).fetchone()):
            back, tech = OPEN, None
        now = now_iso()
        with Tx() as tx:
            ids = json.loads(m["moved_attachments"] or "[]")
            for aid in ids:
                tx.execute("UPDATE attachments SET ticket_id = ? WHERE attachment_id = ? AND ticket_id = ?",
                           (src["ticket_id"], aid, m["target_id"]))
            tx.execute("DELETE FROM ticket_reporters WHERE merge_id = ?", (m["merge_id"],))
            tx.execute("UPDATE merges SET undone_at = ?, undone_by = ? WHERE merge_id = ?", (now, g.user["user_id"], m["merge_id"]))
            move(tx, src, back, ts=now, merged_into=None, technician_id=tech)
            add_history(tx, src["ticket_id"], g.user["user_id"], "unmerged", DUPLICATE, back,
                        "Merge undone - this is a different problem from %s" % ticket_code(m["target_id"]), now)
            add_history(tx, m["target_id"], g.user["user_id"], "unmerged", None, None,
                        "%s was split off again (different problem)" % ticket_code(src["ticket_id"]), now)
            tx.execute("INSERT INTO comments(ticket_id, user_id, body, created_at) VALUES (?,?,?,?)",
                       (m["target_id"], g.user["user_id"], "Merge undone: %s is a different problem." % ticket_code(src["ticket_id"]), now))
            notify(tx, reporters_of(tx, src), src["ticket_id"],
                   "%s is being handled separately again (it is a different problem from %s)."
                   % (ticket_code(src["ticket_id"]), ticket_code(m["target_id"])))
        return jsonify({"message": "Merge undone. %s is back to %s." % (ticket_code(src["ticket_id"]), back),
                        "ticket": serialize(load_ticket(db, src["ticket_id"]))})

    # ---------------- assignment ----------------
    def get_technician(db, raw, for_new=True):
        try:
            tech_id = int(raw)
        except (TypeError, ValueError):
            raise ApiError(400, "technician_id is required", fields={"technician_id": "Required"})
        tech = db.execute("SELECT * FROM users WHERE user_id = ?", (tech_id,)).fetchone()
        if not tech:
            raise ApiError(404, "User %s not found" % tech_id)
        if tech["role"] != "technician":
            raise ApiError(400, "Cannot assign to %s: selected user's role is '%s', not 'technician'."
                           % (tech["name"], tech["role"]), fields={"technician_id": "Must be a Technician"})
        if not tech["active"]:
            raise ApiError(400, "Technician %s is inactive and cannot receive tickets." % tech["name"])
        if tech["availability"] == "on_leave":
            raise ApiError(409, "%s is on leave. Choose another technician." % tech["name"])
        return tech

    @app.route("/tickets/<tid>/assign", methods=["PATCH"])
    @auth_required(*APPROVERS)
    def assign_ticket(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        if data.get("technician_id") in (None, ""):
            raise ApiError(400, "technician_id is required", fields={"technician_id": "Required"})
        tech = get_technician(db, data.get("technician_id"))
        if t["status"] != OPEN:
            raise ApiError(409, "Only Open tickets can be assigned. %s is '%s'. Use reassign for active tickets."
                           % (ticket_code(t["ticket_id"]), t["status"]), current_status=t["status"])
        require_version(t, data)
        note = (data.get("note") or "").strip() or None
        target = APPROVED if t["source"] == "scheduled" else ASSIGNED
        with Tx() as tx:
            move(tx, t, target, technician_id=tech["user_id"])
            add_history(tx, t["ticket_id"], g.user["user_id"], "assigned", OPEN, target,
                        "Assigned to %s" % tech["name"] + (" \u2014 %s" % note if note else ""))
            what = ("EMERGENCY - go now" if t["is_emergency"] else "scheduled job, ready to start" if target == APPROVED
                    else "please visit and inspect it")
            notify(tx, [tech["user_id"]], t["ticket_id"], "%s assigned to you (%s): %s at %s"
                   % (ticket_code(t["ticket_id"]), what, t["title"], t["location"]), urgent=bool(t["is_emergency"]))
            notify(tx, reporters_of(tx, t), t["ticket_id"], "%s assigned to technician %s" % (ticket_code(t["ticket_id"]), tech["name"]))
        return jsonify({"message": "Ticket assigned to %s" % tech["name"], "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    @app.route("/tickets/<tid>/reassign", methods=["PATCH"])
    @auth_required(*APPROVERS)
    def reassign_ticket(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        reason = (data.get("reason") or "").strip()
        if len(reason) < 3:
            raise ApiError(400, "A reason is required to reassign a ticket.", fields={"reason": "Required"})
        tech = get_technician(db, data.get("technician_id"))
        if t["status"] not in (ASSIGNED, PENDING, AWAIT_Q, QREVIEW, APPROVED, PROGRESS):
            raise ApiError(409, "Only tickets with a technician can be reassigned (ticket is %s)." % t["status"])
        if t["technician_id"] == tech["user_id"]:
            raise ApiError(400, "Ticket is already assigned to %s." % tech["name"])
        require_version(t, data)
        old_tech = t["technician_id"]
        new_status = t["status"]
        if t["status"] == PROGRESS:
            new_status = ASSIGNED if t["is_emergency"] else APPROVED       # the new technician has to start it
        with Tx() as tx:
            cur = tx.execute("UPDATE tickets SET technician_id = ?, updated_at = ?, version = version + 1"
                             " WHERE ticket_id = ? AND status = ? AND technician_id IS ?",
                             (tech["user_id"], now_iso(), t["ticket_id"], t["status"], old_tech))
            if cur.rowcount != 1:
                raise ApiError(409, "Ticket changed while reassigning. Refresh and try again.")
            if new_status != t["status"]:
                move(tx, dict(t), new_status)
            add_history(tx, t["ticket_id"], g.user["user_id"], "reassigned", t["status"], new_status,
                        "Reassigned from %s to %s. Reason: %s" % (t["technician_name"], tech["name"], reason))
            notify(tx, [tech["user_id"]], t["ticket_id"], "%s reassigned to you: %s at %s"
                   % (ticket_code(t["ticket_id"]), t["title"], t["location"]), urgent=bool(t["is_emergency"]))
            notify(tx, [old_tech], t["ticket_id"], "%s was reassigned away from you. Reason: %s" % (ticket_code(t["ticket_id"]), reason))
        return jsonify({"message": "Ticket reassigned to %s" % tech["name"], "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    # ---------------- inspection (technician) + approval (Service Manager) ----------------
    @app.route("/tickets/<tid>/review", methods=["POST"])
    @auth_required("technician")
    def submit_review(tid):
        """The technician visits, inspects and reports what is needed. Goes to the Service Manager."""
        db = get_db()
        t = load_visible(db, tid)
        if t["technician_id"] != g.user["user_id"]:
            raise ApiError(403, "Only the technician assigned to this ticket can send the inspection report.")
        if t["is_emergency"]:
            raise ApiError(409, "Emergency tickets do not need an inspection report - start work straight away.")
        if t["status"] != ASSIGNED:
            raise ApiError(409, "An inspection report can be sent while the ticket is Assigned (it is %s)." % t["status"])
        data = body()
        findings = (data.get("findings") or "").strip()
        if len(findings) < 10:
            raise ApiError(400, "Describe what you found (at least 10 characters).", fields={"findings": "At least 10 characters"})
        if len(findings) > 2000:
            raise ApiError(400, "Findings must be at most 2000 characters.")
        materials = (data.get("materials") or "").strip()[:2000] or None
        rough = money(data.get("rough_cost"), "rough cost", allow_empty=True)
        asset_id = check_asset(db, data.get("asset_id")) if data.get("asset_id") not in (None, "") else None
        require_version(t, data)
        photo = optional_photo()
        with Files() as files, Tx() as tx:
            tx.execute("INSERT INTO reviews(ticket_id, technician_id, findings, materials, rough_cost, created_at) VALUES (?,?,?,?,?,?)",
                       (t["ticket_id"], g.user["user_id"], findings, materials, rough, now_iso()))
            move(tx, t, PENDING, **({"asset_id": asset_id} if asset_id else {}))
            add_history(tx, t["ticket_id"], g.user["user_id"], "inspected", ASSIGNED, PENDING,
                        "Inspection: %s%s" % (findings, ("\nNeeded: " + materials) if materials else ""))
            if photo:
                _, path = store_photo(tx, t["ticket_id"], photo[0], *photo[1:], kind="inspection")
                files.add(path)
            notify(tx, ids_with_roles(tx, "manager"), t["ticket_id"],
                   "%s inspected by %s - waiting for your approval: %s" % (ticket_code(t["ticket_id"]), g.user["name"], findings[:160]))
            notify(tx, ids_with_roles(tx, "superadmin"), t["ticket_id"],
                   "%s inspected by %s - waiting for Service Manager approval" % (ticket_code(t["ticket_id"]), g.user["name"]), email=False)
            notify(tx, reporters_of(tx, t), t["ticket_id"],
                   "%s: the technician inspected the problem. The repair is now waiting for approval." % ticket_code(t["ticket_id"]),
                   email=False)
        return jsonify({"message": "Inspection report sent to the Service Manager", "ticket": serialize(load_ticket(db, t["ticket_id"]))}), 201

    @app.route("/tickets/<tid>/review-decision", methods=["POST"])
    @auth_required(*APPROVERS)
    def review_decision(tid):
        db = get_db()
        t = load_visible(db, tid)
        data = body()
        decision = (data.get("decision") or "").strip().lower()
        if decision not in ("approve", "reject"):
            raise ApiError(400, "decision must be approve or reject")
        if t["status"] != PENDING:
            raise ApiError(409, "%s is not waiting for inspection approval (it is %s)." % (ticket_code(t["ticket_id"]), t["status"]))
        note = (data.get("note") or "").strip()[:1000]
        if decision == "reject" and len(note) < 3:
            raise ApiError(400, "Tell the technician what to check again.", fields={"note": "Required"})
        require_version(t, data)
        rv = db.execute("SELECT * FROM reviews WHERE ticket_id = ? AND decision IS NULL ORDER BY review_id DESC LIMIT 1",
                        (t["ticket_id"],)).fetchone()
        code = ticket_code(t["ticket_id"])
        with Tx() as tx:
            if rv:
                tx.execute("UPDATE reviews SET decision = ?, decided_by = ?, decided_at = ?, decision_note = ? WHERE review_id = ?",
                           ("approved" if decision == "approve" else "rejected", g.user["user_id"], now_iso(), note or None, rv["review_id"]))
            if decision == "approve":
                move(tx, t, AWAIT_Q, escalated_stage=None)
                add_history(tx, t["ticket_id"], g.user["user_id"], "inspection approved", PENDING, AWAIT_Q,
                            "Approved by the Service Manager. Sent to the Management Team for a quotation." + (" " + note if note else ""))
                notify(tx, ids_with_roles(tx, "management"), t["ticket_id"],
                       "%s needs a quotation (materials + labour): %s at %s. Technician found: %s"
                       % (code, t["title"], t["location"], (rv["findings"] if rv else "")[:160]))
                notify(tx, [t["technician_id"]], t["ticket_id"], "%s: your inspection was approved. Waiting for the quotation." % code, email=False)
                notify(tx, reporters_of(tx, t), t["ticket_id"], "%s: repair approved, the cost is being worked out." % code, email=False)
            else:
                move(tx, t, ASSIGNED, escalated_stage=None)
                add_history(tx, t["ticket_id"], g.user["user_id"], "inspection rejected", PENDING, ASSIGNED,
                            "Sent back to the technician: %s" % note)
                notify(tx, [t["technician_id"]], t["ticket_id"], "%s: the Service Manager sent your inspection back: %s" % (code, note))
        return jsonify({"message": "Inspection %s" % ("approved - sent for quotation" if decision == "approve" else "sent back to the technician"),
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    # ---------------- quotation (Management Team) + approval (Service Manager) ----------------
    @app.route("/tickets/<tid>/quotations", methods=["POST"])
    @auth_required(*QUOTERS)
    def add_quotation(tid):
        db = get_db()
        t = load_visible(db, tid)
        can = permissions(db, g.user, t)
        if not can["quote"]:
            raise ApiError(409, "A quotation can be prepared when the ticket is Awaiting Quotation (it is %s)." % t["status"])
        data = request.get_json(silent=True) or {}
        items = data.get("items") or []
        if not isinstance(items, list) or not items:
            raise ApiError(400, "Add at least one material or labour line.", fields={"items": "Required"})
        if len(items) > 40:
            raise ApiError(400, "At most 40 lines per quotation.")
        clean = []
        for n, it in enumerate(items, 1):
            if not isinstance(it, dict):
                raise ApiError(400, "Line %d is not valid." % n)
            kind = (it.get("kind") or "").strip().lower()
            if kind not in ("material", "labour"):
                raise ApiError(400, "Line %d: type must be material or labour." % n)
            desc = (it.get("description") or "").strip()
            if not (2 <= len(desc) <= 200):
                raise ApiError(400, "Line %d: describe the item (2-200 characters)." % n)
            try:
                qty = round(float(it.get("qty", 1)), 2)
            except (TypeError, ValueError):
                raise ApiError(400, "Line %d: quantity must be a number." % n)
            if math.isnan(qty) or qty <= 0 or qty > 100000:
                raise ApiError(400, "Line %d: quantity must be more than 0." % n)
            unit = money(it.get("unit_cost"), "line %d cost" % n)
            amount = round(qty * unit, 2)
            if amount > MAX_MONEY:
                raise ApiError(400, "Line %d is too large." % n)
            clean.append((kind, desc, qty, unit, amount))
        mat = round(sum(c[4] for c in clean if c[0] == "material"), 2)
        lab = round(sum(c[4] for c in clean if c[0] == "labour"), 2)
        total = round(mat + lab, 2)
        note = (data.get("note") or "").strip()[:1000] or None
        code = ticket_code(t["ticket_id"])
        with Tx() as tx:
            replaced = tx.execute("UPDATE quotations SET status = 'superseded' WHERE ticket_id = ? AND status = 'pending'",
                                  (t["ticket_id"],)).rowcount
            cur = tx.execute("INSERT INTO quotations(ticket_id, prepared_by, material_total, labour_total, total, note, created_at)"
                             " VALUES (?,?,?,?,?,?,?)", (t["ticket_id"], g.user["user_id"], mat, lab, total, note, now_iso()))
            qid = cur.lastrowid
            tx.executemany("INSERT INTO quotation_items(quotation_id, kind, description, qty, unit_cost, amount) VALUES (?,?,?,?,?,?)",
                           [(qid,) + c for c in clean])
            if t["status"] == AWAIT_Q:
                move(tx, t, QREVIEW, escalated_stage=None)
                new_status = QREVIEW
            else:
                new_status = t["status"]
                tx.execute("UPDATE tickets SET updated_at = ?, version = version + 1 WHERE ticket_id = ?", (now_iso(), t["ticket_id"]))
            add_history(tx, t["ticket_id"], g.user["user_id"], "quotation" if not replaced else "quotation revised", t["status"], new_status,
                        "%s prepared a quotation with %d line(s)%s" % (g.user["name"], len(clean),
                                                                      " (replaces the earlier one)" if replaced else ""))
            notify(tx, ids_with_roles(tx, "manager") + ids_with_roles(tx, "superadmin"), t["ticket_id"],
                   "Quotation for %s (%s): %s total (materials %s, labour %s) - waiting for your approval."
                   % (code, t["title"], inr(total), inr(mat), inr(lab)))
        return jsonify({"message": "Quotation sent to the Service Manager", "quotation_id": qid, "total": total,
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))}), 201

    @app.route("/tickets/<tid>/quotation-decision", methods=["POST"])
    @auth_required(*APPROVERS)
    def quotation_decision(tid):
        db = get_db()
        t = load_visible(db, tid)
        data = body()
        decision = (data.get("decision") or "").strip().lower()
        if decision not in ("approve", "reject"):
            raise ApiError(400, "decision must be approve or reject")
        q = db.execute("SELECT * FROM quotations WHERE ticket_id = ? AND status = 'pending' ORDER BY quotation_id DESC LIMIT 1",
                       (t["ticket_id"],)).fetchone()
        if not q or (t["status"] != QREVIEW and not t["is_emergency"]):
            raise ApiError(409, "%s has no quotation waiting for approval." % ticket_code(t["ticket_id"]))
        note = (data.get("note") or "").strip()[:1000]
        if decision == "reject" and len(note) < 3:
            raise ApiError(400, "Tell the Management Team what to change.", fields={"note": "Required"})
        require_version(t, data)
        code = ticket_code(t["ticket_id"])
        with Tx() as tx:
            tx.execute("UPDATE quotations SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? WHERE quotation_id = ?",
                       ("approved" if decision == "approve" else "rejected", g.user["user_id"], now_iso(), note or None, q["quotation_id"]))
            if t["status"] == QREVIEW:
                new = APPROVED if decision == "approve" else AWAIT_Q
                move(tx, t, new, escalated_stage=None)
            else:
                new = t["status"]
                tx.execute("UPDATE tickets SET updated_at = ?, version = version + 1 WHERE ticket_id = ?", (now_iso(), t["ticket_id"]))
            if decision == "approve":
                add_history(tx, t["ticket_id"], g.user["user_id"], "quotation approved", t["status"], new,
                            "Quotation approved by the Service Manager. %s" % ("Work can start." if new == APPROVED else "Cost recorded.")
                            + (" " + note if note else ""))
                if new == APPROVED:
                    items = quotation_items(tx, q["quotation_id"])
                    mats = ", ".join("%s x%g" % (i["description"], i["qty"]) for i in items if i["kind"] == "material")
                    notify(tx, [t["technician_id"]], t["ticket_id"], "%s: work approved - you can start. %s"
                           % (code, ("Materials: " + mats) if mats else ""))
                    notify(tx, reporters_of(tx, t), t["ticket_id"], "%s: the repair is approved and will start soon." % code, email=False)
                notify(tx, ids_with_roles(tx, "management"), t["ticket_id"], "%s: your quotation (%s) was approved." % (code, inr(q["total"])), email=False)
            else:
                add_history(tx, t["ticket_id"], g.user["user_id"], "quotation rejected", t["status"], new,
                            "Quotation sent back to the Management Team: %s" % note)
                notify(tx, ids_with_roles(tx, "management"), t["ticket_id"], "%s: the Service Manager sent the quotation back: %s" % (code, note))
        return jsonify({"message": "Quotation %s" % ("approved" if decision == "approve" else "sent back for revision"),
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    # ---------------- status: start / fixed / verify / reopen / return ----------------
    @app.route("/tickets/<tid>/status", methods=["PATCH"])
    @auth_required()
    def update_status(tid):
        data = body()
        db = get_db()
        raw = data.get("status")
        new = normalize_choice(raw, STATUSES)
        if not new:
            raise ApiError(400, "Invalid status '%s'. Allowed: %s" % (raw, ", ".join(STATUSES)))
        t = load_visible(db, tid)
        old = t["status"]
        u = g.user
        note = (data.get("note") or data.get("resolution_note") or data.get("reason") or "").strip()
        approver = u["role"] in APPROVERS
        tech = u["role"] == "technician" and t["technician_id"] == u["user_id"]
        owner = t["reporter_id"] == u["user_id"]
        reporter = is_reporter_of(db, u, t)
        code = ticket_code(t["ticket_id"])
        if new == old:
            raise ApiError(409, "%s is already %s." % (code, old), current_status=old)
        if new in (ASSIGNED, PENDING, AWAIT_Q, QREVIEW, APPROVED, CANCELLED, DUPLICATE):
            hint = {ASSIGNED: "assign", PENDING: "review", AWAIT_Q: "review-decision", QREVIEW: "quotations",
                    APPROVED: "quotation-decision", CANCELLED: "cancel", DUPLICATE: "merge"}[new]
            raise ApiError(409, "Use the %s action to move a ticket to %s." % (hint, new), current_status=old)
        fix_photo, extra, hist_note, action = None, {}, note, None
        if new == PROGRESS and old == AV:
            if not owner:
                raise ApiError(403, "Only the person who reported it can say the fix did not work.")
            if len(note) < 3:
                raise ApiError(400, "Tell the technician what is still wrong.", fields={"note": "Reason required"})
            action, hist_note, extra = "fix rejected", "Reporter says the problem is not fixed: %s" % note, {"fixed_at": None}
        elif new == PROGRESS:
            if not (old == APPROVED or (old == ASSIGNED and t["is_emergency"])):
                if old in (ASSIGNED, PENDING, AWAIT_Q, QREVIEW):
                    raise ApiError(409, "Work can start only after the Service Manager approves the quotation (ticket is %s)." % old,
                                   current_status=old)
                raise ApiError(409, "Invalid transition %s \u2192 In Progress." % old, current_status=old)
            if not (tech or approver):
                raise ApiError(403, "Only the assigned technician (or the Service Manager as an override) can start work.")
            action = "started" if tech else "started (override)"
            hist_note = note or ("Work started" if tech else "Override by %s: work started" % ROLE_LABELS[u["role"]])
        elif new == AV:
            if old != PROGRESS:
                raise ApiError(409, "Invalid transition %s \u2192 Fixed. Start work on the ticket first." % old, current_status=old)
            if not tech:
                raise ApiError(403, "Only the assigned technician can mark this ticket as fixed.")
            if len(note) < 5:
                raise ApiError(400, "Describe what you fixed (at least 5 characters).", fields={"note": "Resolution note required"})
            fs = request.files.get("photo")
            if fs is None or not fs.filename:
                raise ApiError(400, "A photo showing the fix is required.", fields={"photo": "Proof photo required"})
            fix_photo = (fs.filename,) + validate_photo(fs)
            action = "fixed"
        elif new == RESOLVED:
            if old in (PROGRESS, APPROVED, ASSIGNED):
                raise ApiError(409, "Technicians mark a ticket as fixed; the reporter then verifies it and closes it.", current_status=old)
            if old != AV:
                raise ApiError(409, "Invalid transition %s \u2192 Resolved. Only a fixed ticket awaiting verification can be closed." % old,
                               current_status=old)
            if not owner:
                raise ApiError(403, "Only the person who reported this issue can confirm the fix and close it.")
            action, hist_note = "verified", "Reporter confirmed the fix" + (": %s" % note if note else "")
        elif new == OPEN:
            if old in WITH_TECH:
                if not approver:
                    raise ApiError(403, "Only the Service Manager or the Super Admin can return an active ticket to Open.")
                action = "returned"
            elif old == RESOLVED:
                if not (reporter or approver):
                    raise ApiError(403, "Only a reporter of this issue or the Service Manager can reopen it.")
                action = "reopened"
            else:
                raise ApiError(409, "Invalid transition %s \u2192 Open." % old, current_status=old)
            if len(note) < 3:
                raise ApiError(400, "A reason is required to %s a ticket." % ("return" if action == "returned" else "reopen"),
                               fields={"note": "Reason required"})
            hist_note = ("Returned to Open from %s. Reason: %s" % (t["technician_name"], note) if action == "returned"
                         else "Reopened \u2014 issue persists: %s" % note)
            extra = {"technician_id": None, "resolved_at": None, "fixed_at": None, "overdue_notified": 0}
        else:
            raise ApiError(409, "Invalid transition %s \u2192 %s." % (old, new), current_status=old)
        require_version(t, data)
        ts = now_iso()
        if new == AV:
            extra["fixed_at"] = ts
        if new == RESOLVED:
            extra["resolved_at"] = ts
        with Files() as files, Tx() as tx:
            move(tx, t, new, ts=ts, **extra)
            add_history(tx, t["ticket_id"], u["user_id"], action, old, new, hist_note, ts)
            people = reporters_of(tx, t)
            if new == AV:
                _, path = store_photo(tx, t["ticket_id"], fix_photo[0], *fix_photo[1:], kind="fix")
                files.add(path)
                tx.execute("INSERT INTO resolutions(ticket_id, technician_id, resolution_note, resolved_at) VALUES (?,?,?,?)",
                           (t["ticket_id"], u["user_id"], note, ts))
                notify(tx, [t["reporter_id"]], t["ticket_id"],
                       "%s was fixed by %s: %s. Please check it and confirm, or tell us if it is still not working." % (code, u["name"], note))
                notify(tx, people[1:], t["ticket_id"], "%s was fixed by %s: %s" % (code, u["name"], note), email=False)
            elif action == "verified":
                notify(tx, [t["technician_id"]] + people, t["ticket_id"], "%s was confirmed fixed by %s and is now closed." % (code, u["name"]))
            elif action == "fix rejected":
                notify(tx, [t["technician_id"]] + ids_with_roles(tx, *APPROVERS), t["ticket_id"],
                       "%s: the reporter says it is still not fixed: %s" % (code, note))
            elif action.startswith("started"):
                notify(tx, people, t["ticket_id"], "%s: %s started work on your issue." % (code, t["technician_name"] or u["name"]))
                if not tech:
                    notify(tx, [t["technician_id"]], t["ticket_id"], "%s was started by %s on your behalf." % (code, u["name"]))
            elif action == "reopened":
                notify(tx, [t["technician_id"]] + people + ids_with_roles(tx, *APPROVERS), t["ticket_id"],
                       "%s was reopened: %s" % (code, note))
            else:
                notify(tx, people + [t["technician_id"]], t["ticket_id"], "%s is now %s: %s" % (code, new, note))
        return jsonify({"message": "%s moved %s \u2192 %s" % (code, old, new), "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    # ---------------- emergency acknowledgement / downgrade ----------------
    @app.route("/tickets/<tid>/ack", methods=["POST"])
    @auth_required()
    def ack_emergency(tid):
        db = get_db()
        t = load_visible(db, tid)
        if not t["is_emergency"]:
            raise ApiError(409, "This is not an emergency ticket.")
        with Tx() as tx:
            cur = tx.execute("INSERT OR IGNORE INTO emergency_acks(ticket_id, user_id, seen_at) VALUES (?,?,?)",
                             (t["ticket_id"], g.user["user_id"], now_iso()))
            if cur.rowcount:
                add_history(tx, t["ticket_id"], g.user["user_id"], "seen", t["status"], t["status"],
                            "Emergency alert seen by %s (%s)" % (g.user["name"], ROLE_LABELS[g.user["role"]]))
        return jsonify({"message": "Marked as seen"})

    @app.route("/tickets/<tid>/downgrade", methods=["POST"])
    @auth_required(*APPROVERS)
    def downgrade_emergency(tid):
        db = get_db()
        t = load_visible(db, tid)
        if not t["is_emergency"] or t["status"] in CLOSED:
            raise ApiError(409, "Only an open emergency can be marked as not an emergency.")
        reason = (body().get("reason") or "").strip()
        if len(reason) < 3:
            raise ApiError(400, "Give a reason.", fields={"reason": "Required"})
        with Tx() as tx:
            tx.execute("UPDATE tickets SET is_emergency = 0, emergency_downgraded = 1, updated_at = ?, version = version + 1"
                       " WHERE ticket_id = ?", (now_iso(), t["ticket_id"]))
            add_history(tx, t["ticket_id"], g.user["user_id"], "not an emergency", t["status"], t["status"],
                        "Marked as NOT an emergency by %s: %s. It is now a normal ticket and counts against the reporter's record."
                        % (g.user["name"], reason))
            notify(tx, [t["reporter_id"]], t["ticket_id"],
                   "Your emergency report %s was reviewed and marked as not an emergency: %s. It will be handled as a normal ticket. "
                   "False emergency reports are recorded on your account." % (ticket_code(t["ticket_id"]), reason))
            notify(tx, [t["technician_id"]], t["ticket_id"], "%s is no longer an emergency: %s" % (ticket_code(t["ticket_id"]), reason))
        return jsonify({"message": "Marked as not an emergency", "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    # ---------------- chat, notes, feedback, photos ----------------
    @app.route("/tickets/<tid>/comments", methods=["GET"])
    @auth_required()
    def list_comments(tid):
        db = get_db()
        t = load_visible(db, tid)
        rows = [dict(r) for r in db.execute(
            "SELECT c.comment_id, c.body, c.created_at, c.user_id, u.name AS user_name, u.role AS user_role"
            " FROM comments c JOIN users u ON u.user_id = c.user_id WHERE c.ticket_id = ? ORDER BY c.comment_id", (t["ticket_id"],))]
        for r in rows:
            r["user_role_label"] = ROLE_LABELS.get(r["user_role"], r["user_role"])
        return jsonify({"comments": rows})

    @app.route("/tickets/<tid>/comments", methods=["POST"])
    @auth_required()
    def add_comment(tid):
        db = get_db()
        t = load_visible(db, tid)
        text = (body().get("body") or "").strip()
        if not text:
            raise ApiError(400, "Message cannot be empty", fields={"body": "Required"})
        if len(text) > 1000:
            raise ApiError(400, "Message must be at most 1000 characters")
        with Tx() as tx:
            cur = tx.execute("INSERT INTO comments(ticket_id, user_id, body, created_at) VALUES (?,?,?,?)",
                             (t["ticket_id"], g.user["user_id"], text, now_iso()))
            notify(tx, reporters_of(tx, t) + [t["technician_id"]], t["ticket_id"],
                   "New message on %s from %s: %s" % (ticket_code(t["ticket_id"]), g.user["name"], text[:140]))
        return jsonify({"comment_id": cur.lastrowid, "message": "Sent"}), 201

    @app.route("/tickets/<tid>/notes", methods=["POST"])
    @auth_required()
    def add_note(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        note = (data.get("note") or "").strip()
        if not note:
            raise ApiError(400, "Note text is required", fields={"note": "Required"})
        if len(note) > 1000:
            raise ApiError(400, "Note must be at most 1000 characters")
        with Tx() as tx:
            add_history(tx, t["ticket_id"], g.user["user_id"], "note", t["status"], t["status"], note)
            tx.execute("UPDATE tickets SET updated_at = ? WHERE ticket_id = ?", (now_iso(), t["ticket_id"]))
            notify(tx, reporters_of(tx, t) + [t["technician_id"]], t["ticket_id"],
                   "New update on %s from %s" % (ticket_code(t["ticket_id"]), g.user["name"]))
        return jsonify({"message": "Note added"}), 201

    @app.route("/tickets/<tid>/feedback", methods=["POST"])
    @auth_required()
    def feedback(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        if t["reporter_id"] != g.user["user_id"]:
            raise ApiError(403, "Only the reporter can give feedback.")
        if t["status"] != RESOLVED:
            raise ApiError(409, "Feedback can only be given on Resolved tickets.")
        try:
            rating = int(data.get("rating"))
        except (TypeError, ValueError):
            rating = 0
        if rating < 1 or rating > 5:
            raise ApiError(400, "Rating must be 1-5")
        comment = (data.get("comment") or "").strip()[:500]
        with Tx() as tx:
            tx.execute("UPDATE tickets SET feedback_rating = ?, feedback_comment = ? WHERE ticket_id = ?", (rating, comment, t["ticket_id"]))
            add_history(tx, t["ticket_id"], g.user["user_id"], "feedback", RESOLVED, RESOLVED,
                        "Rated %d/5" % rating + (": %s" % comment if comment else ""))
            notify(tx, [t["technician_id"]], t["ticket_id"], "%s feedback: %d/5" % (ticket_code(t["ticket_id"]), rating))
        return jsonify({"message": "Thanks for your feedback"}), 201

    @app.route("/tickets/<tid>/attachments", methods=["POST"])
    @auth_required()
    def upload_attachment(tid):
        db = get_db()
        t = load_visible(db, tid)
        if t["status"] in CLOSED:
            raise ApiError(409, "Photos cannot be added to a closed ticket.")
        fs = request.files.get("photo") or request.files.get("file")
        if fs is None or not fs.filename:
            raise ApiError(400, "No file uploaded. Send multipart field 'photo'.")
        n = db.execute("SELECT COUNT(*) FROM attachments WHERE ticket_id = ?", (t["ticket_id"],)).fetchone()[0]
        if n >= MAX_ATTACHMENTS_PER_TICKET:
            raise ApiError(400, "Maximum %d photos per ticket." % MAX_ATTACHMENTS_PER_TICKET)
        data, ext, mime = validate_photo(fs)
        with Files() as files, Tx() as tx:
            aid, path = store_photo(tx, t["ticket_id"], fs.filename, data, ext, mime)
            files.add(path)
            add_history(tx, t["ticket_id"], g.user["user_id"], "attachment", t["status"], t["status"],
                        "Photo attached: %s" % os.path.basename(fs.filename))
        return jsonify({"attachment_id": aid, "file_type": mime, "file_size": len(data),
                        "url": "/attachments/%d" % aid, "message": "Photo uploaded"}), 201

    @app.route("/attachments/<int:aid>")
    @auth_required()
    def get_attachment(aid):
        db = get_db()
        a = db.execute("SELECT * FROM attachments WHERE attachment_id = ?", (aid,)).fetchone()
        if not a:
            raise ApiError(404, "Attachment not found")
        load_visible(db, a["ticket_id"])
        path = os.path.join(app.config["UPLOAD_DIR"], os.path.basename(a["file_path"]))
        if not os.path.exists(path):
            raise ApiError(404, "Attachment file missing")
        return send_file(path, mimetype=a["file_type"], download_name=a["file_name"])

    # ---------------- export ----------------
    @app.route("/tickets/export.csv")
    @auth_required()
    def export_csv():
        rows = query_tickets()
        admin = g.user["role"] in ADMIN_ROLES
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Ticket", "Title", "Category", "Priority", "Status", "Emergency", "Location", "Block", "Department",
                    "Reporter", "People affected", "Technician", "Equipment", "Created", "Fixed", "Closed", "Resolution hours",
                    "Overdue", "Met SLA", "Rating", "Reporter latitude", "Reporter longitude"]
                   + (["Technician rough cost (INR)", "Approved cost (INR)"] if admin else []))
        for t in rows:
            w.writerow([t["ticket_code"], t["title"], t["category"], t["priority"], t["status"], "Yes" if t["is_emergency"] else "",
                        t["location"], block_of(t["location"]), t["department"] or "", t["reporter_name"], t["affected_count"],
                        t["technician_name"] or "", t["asset_code"] or "", t["created_at"], t.get("fixed_at") or "",
                        t["resolved_at"] or "", "" if t["resolution_hours"] is None else t["resolution_hours"],
                        "Yes" if t["overdue"] else "No", "" if t["met_sla"] is None else ("Yes" if t["met_sla"] else "No"),
                        t["feedback_rating"] or "", t.get("reporter_lat") or "", t.get("reporter_lng") or ""]
                       + ([("" if t.get("rough_cost") is None else t["rough_cost"]),
                           ("" if t.get("cost_total") is None else t["cost_total"])] if admin else []))
        resp = app.response_class("\ufeff" + out.getvalue(), mimetype="text/csv")
        resp.headers["Content-Disposition"] = "attachment; filename=rtc-tickets-%s.csv" % utcnow().strftime("%Y%m%d-%H%M")
        return resp

    # ---------------- approvals + quotation queue ----------------
    def brief(t, extra=None):
        d = serialize(t)
        keep = {k: d[k] for k in ("id", "ticket_code", "title", "category", "priority", "status", "location", "reporter_name",
                                  "technician_name", "created_at", "stage_since", "is_emergency", "affected_count", "overdue",
                                  "sla_paused", "effective_due_at", "escalated_at", "asset_code", "asset_name", "source")}
        if extra:
            keep.update(extra)
        return keep

    @app.route("/approvals")
    @auth_required(*APPROVERS)
    def approvals():
        db = get_db()
        rv, qs = latest_reviews(db), latest_quotes(db)
        reviews = []
        for t in db.execute(TICKET_SELECT + " WHERE t.status = 'Pending Approval' ORDER BY t.stage_since"):
            r = rv.get(t["ticket_id"]) or {}
            reviews.append(brief(t, {"findings": r.get("findings"), "materials": r.get("materials"), "rough_cost": r.get("rough_cost"),
                                     "inspected_at": r.get("created_at")}))
        quotes = []
        for t in db.execute(TICKET_SELECT + " WHERE t.ticket_id IN (SELECT ticket_id FROM quotations WHERE status = 'pending')"
                                            " ORDER BY t.stage_since"):
            q = qs.get(t["ticket_id"]) or {}
            quotes.append(brief(t, {"quotation_id": q.get("quotation_id"), "total": q.get("total"), "material_total": q.get("material_total"),
                                    "labour_total": q.get("labour_total"), "quote_note": q.get("note"), "quoted_at": q.get("created_at"),
                                    "items": quotation_items(db, q["quotation_id"]) if q else []}))
        emergencies = [brief(t) for t in db.execute(TICKET_SELECT + " WHERE t.is_emergency = 1 AND t.status NOT IN"
                                                    " ('Resolved','Cancelled','Duplicate') ORDER BY t.created_at DESC")]
        pairs = [{"a": {"id": r["a_id"], "ticket_code": ticket_code(r["a_id"]), "title": r["a_title"], "status": r["a_status"]},
                  "b": {"id": r["b_id"], "ticket_code": ticket_code(r["b_id"]), "title": r["b_title"], "status": r["b_status"]},
                  "location": r["location"], "category": r["category"]} for r in db.execute(
            "SELECT a.ticket_id AS a_id, a.title AS a_title, a.status AS a_status, b.ticket_id AS b_id, b.title AS b_title,"
            " b.status AS b_status, a.location, a.category FROM tickets a JOIN tickets b ON a.room_key = b.room_key"
            " AND a.category = b.category AND a.ticket_id < b.ticket_id AND a.room_key != ''"
            " WHERE a.status NOT IN ('Resolved','Cancelled','Duplicate') AND b.status NOT IN ('Resolved','Cancelled','Duplicate')"
            " ORDER BY b.ticket_id DESC LIMIT 50")]
        unassigned = [brief(t) for t in db.execute(TICKET_SELECT + " WHERE t.status = 'Open' ORDER BY t.is_emergency DESC, t.created_at")]
        return jsonify({"reviews": reviews, "quotations": quotes, "emergencies": emergencies, "duplicates": pairs,
                        "unassigned": unassigned, "escalate_hours": app.config["ESCALATE_HOURS"]})

    @app.route("/quotations/queue")
    @auth_required(*ADMIN_ROLES)
    def quotation_queue():
        db = get_db()
        rv = latest_reviews(db)
        waiting = []
        for t in db.execute(TICKET_SELECT + " WHERE t.status = 'Awaiting Quotation' ORDER BY t.is_emergency DESC, t.stage_since"):
            r = rv.get(t["ticket_id"]) or {}
            last = db.execute("SELECT status, decision_note, total FROM quotations WHERE ticket_id = ? AND status = 'rejected'"
                              " ORDER BY quotation_id DESC LIMIT 1", (t["ticket_id"],)).fetchone()
            waiting.append(brief(t, {"findings": r.get("findings"), "materials": r.get("materials"), "rough_cost": r.get("rough_cost"),
                                     "technician_name": t["technician_name"],
                                     "sent_back": ({"note": last["decision_note"], "total": last["total"]} if last else None)}))
        emerg = [brief(t) for t in db.execute(
            TICKET_SELECT + " WHERE t.is_emergency = 1 AND t.status != 'Cancelled' AND t.status != 'Duplicate'"
                            " AND NOT EXISTS (SELECT 1 FROM quotations q WHERE q.ticket_id = t.ticket_id AND q.status IN ('pending','approved'))"
                            " ORDER BY t.created_at DESC LIMIT 50")]
        recent = [dict(r) for r in db.execute(
            "SELECT q.quotation_id, q.ticket_id, q.total, q.status, q.created_at, q.decided_at, q.decision_note, t.title, u.name AS prepared_by_name"
            " FROM quotations q JOIN tickets t ON t.ticket_id = q.ticket_id JOIN users u ON u.user_id = q.prepared_by"
            " ORDER BY q.quotation_id DESC LIMIT 30")]
        for r in recent:
            r["ticket_code"] = ticket_code(r["ticket_id"])
        return jsonify({"waiting": waiting, "emergencies": emerg, "recent": recent})

    # ---------------- notifications ----------------
    @app.route("/notifications")
    @auth_required()
    def notifications():
        db = get_db()
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM notifications WHERE user_id = ? ORDER BY notification_id DESC LIMIT 40", (g.user["user_id"],))]
        unread = db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (g.user["user_id"],)).fetchone()[0]
        for r in rows:
            r["ticket_code"] = ticket_code(r["ticket_id"]) if r["ticket_id"] else None
        return jsonify({"unread": unread, "notifications": rows})

    @app.route("/notifications/read", methods=["POST"])
    @auth_required()
    def notifications_read():
        with Tx() as tx:
            tx.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (g.user["user_id"],))
        return jsonify({"message": "ok"})

    # ---------------- push subscriptions ----------------
    @app.route("/push/subscribe", methods=["POST"])
    @auth_required()
    def push_subscribe():
        if vapid() is None:
            raise ApiError(503, "Phone notifications are not available on this server.")
        data = request.get_json(silent=True) or {}
        endpoint = (data.get("endpoint") or "").strip()
        keys = data.get("keys") or {}
        p256dh, auth = (keys.get("p256dh") or "").strip(), (keys.get("auth") or "").strip()
        if not endpoint.startswith("https://") or len(endpoint) > 1000 or not p256dh or not auth:
            raise ApiError(400, "Invalid push subscription")
        try:
            if len(webpush.b64u_decode(p256dh)) != 65 or len(webpush.b64u_decode(auth)) < 16:
                raise ValueError
        except Exception:
            raise ApiError(400, "Invalid push subscription keys")
        with Tx() as tx:
            tx.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
            tx.execute("INSERT INTO push_subscriptions(user_id, endpoint, p256dh, auth, created_at) VALUES (?,?,?,?,?)",
                       (g.user["user_id"], endpoint, p256dh, auth, now_iso()))
        return jsonify({"message": "Phone notifications are on for this device"}), 201

    @app.route("/push/unsubscribe", methods=["POST"])
    @auth_required()
    def push_unsubscribe():
        endpoint = ((request.get_json(silent=True) or {}).get("endpoint") or "").strip()
        with Tx() as tx:
            tx.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?", (endpoint, g.user["user_id"]))
        return jsonify({"message": "Phone notifications are off for this device"})

    @app.route("/push/test", methods=["POST"])
    @auth_required()
    def push_test():
        with Tx() as tx:
            notify(tx, [g.user["user_id"]], None, "Test notification: phone alerts are working.", email=False, urgent=True,
                   exclude_self=False)
        return jsonify({"message": "Test notification sent"})

    # ======================================================================
    # Assets (equipment register + repair history)
    # ======================================================================
    def asset_stats(db, asset_ids=None):
        costs = approved_costs(db)
        stats = {}
        cutoff = iso(utcnow() - timedelta(days=180))
        for t in db.execute("SELECT ticket_id, asset_id, created_at, status FROM tickets WHERE asset_id IS NOT NULL"
                            " AND status NOT IN ('Cancelled','Duplicate')"):
            s = stats.setdefault(t["asset_id"], {"repairs": 0, "repairs_6m": 0, "total_cost": 0.0, "open": 0})
            s["repairs"] += 1
            s["repairs_6m"] += 1 if t["created_at"] >= cutoff else 0
            s["open"] += 1 if t["status"] not in CLOSED else 0
            if t["ticket_id"] in costs:
                s["total_cost"] += costs[t["ticket_id"]]["total"]
        return stats

    def replace_advice(a, s):
        if s["repairs_6m"] >= REPLACE_AFTER_REPAIRS:
            return "Repaired %d times in the last 6 months (%s). Consider replacing it." % (s["repairs_6m"], inr(s["total_cost"]))
        if a["purchase_cost"] and s["total_cost"] >= 0.5 * a["purchase_cost"]:
            return "Repairs have cost %s, %d%% of its price. Consider replacing it." % (inr(s["total_cost"]), round(100 * s["total_cost"] / a["purchase_cost"]))
        return None

    def asset_row(a, s, money_ok):
        d = dict(a)
        s = s or {"repairs": 0, "repairs_6m": 0, "total_cost": 0.0, "open": 0}
        d.update(repairs=s["repairs"], repairs_6m=s["repairs_6m"], open_tickets=s["open"])
        if money_ok:
            d["total_cost"] = round(s["total_cost"], 2)
            d["advice"] = replace_advice(a, s)
        else:
            d.pop("purchase_cost", None)
        d["block"] = block_of(a["room_label"])
        return d

    @app.route("/assets")
    @auth_required()
    def list_assets():
        db = get_db()
        a = request.args
        where, args = ["1=1"], []
        if a.get("room"):
            where.append("room_label = ?")
            args.append(room_part(a["room"]))
        if not truthy(a.get("all", "")):
            where.append("active = 1")
        if a.get("q"):
            like = "%" + a["q"].strip().lower() + "%"
            where.append("(lower(code) LIKE ? OR lower(name) LIKE ? OR lower(room_label) LIKE ? OR lower(kind) LIKE ?)")
            args += [like] * 4
        rows = db.execute("SELECT * FROM assets WHERE %s ORDER BY room_label, kind, code" % " AND ".join(where), args).fetchall()
        money_ok = g.user["role"] in ADMIN_ROLES
        stats = asset_stats(db)
        out = [asset_row(r, stats.get(r["asset_id"]), money_ok) for r in rows]
        if g.user["role"] == "reporter":
            out = [{k: r[k] for k in ("asset_id", "code", "name", "kind", "room_label")} for r in out]
        return jsonify({"assets": out, "kinds": ASSET_KINDS})

    def asset_fields(db, data, existing=None):
        name = text_field(data, "name", "Name", 2, 120, required=existing is None) or (existing["name"] if existing else None)
        kind = normalize_choice(data.get("kind"), ASSET_KINDS) if "kind" in data or existing is None else existing["kind"]
        if not kind:
            raise ApiError(400, "Choose the equipment type.", fields={"kind": "Required"})
        room = room_part(data.get("room_label")) if "room_label" in data or existing is None else existing["room_label"]
        if not room or len(room) > 120:
            raise ApiError(400, "Choose the room.", fields={"room_label": "Required"})
        pc = money(data.get("purchase_cost"), "purchase cost", allow_empty=True) if "purchase_cost" in data else (existing["purchase_cost"] if existing else None)
        inst = (data.get("installed_on") or "").strip() if "installed_on" in data else (existing["installed_on"] if existing else None)
        if inst and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", inst):
            raise ApiError(400, "Installed date must be YYYY-MM-DD", fields={"installed_on": "YYYY-MM-DD"})
        notes = (data.get("notes") or "").strip()[:500] if "notes" in data else (existing["notes"] if existing else None)
        return name, kind, room, pc, inst or None, notes or None

    @app.route("/assets", methods=["POST"])
    @auth_required(*ADMIN_ROLES)
    def create_asset():
        db = get_db()
        data = body()
        name, kind, room, pc, inst, notes = asset_fields(db, data)
        code = re.sub(r"[^A-Za-z0-9\-]", "", (data.get("code") or "").strip().upper())[:30]
        if not code:
            prefix = {"Projector": "PRJ", "Air conditioner": "AC", "Water cooler / purifier": "WC", "Computer": "PC", "Printer": "PRN",
                      "Fan": "FAN", "Light fitting": "LGT", "Lift": "LIFT", "Generator / UPS": "UPS"}.get(kind, "EQ")
            rcode = (ROOM_BY_LABEL.get(room) or {}).get("code") or re.sub(r"[^A-Z0-9]", "", room.upper())[:6] or "GEN"
            n = 1
            while db.execute("SELECT 1 FROM assets WHERE code = ?", ("%s-%s-%02d" % (prefix, rcode, n),)).fetchone():
                n += 1
            code = "%s-%s-%02d" % (prefix, rcode, n)
        ts = now_iso()
        with Tx() as tx:
            try:
                cur = tx.execute("INSERT INTO assets(code, name, kind, room_label, purchase_cost, installed_on, notes, created_by, created_at, updated_at)"
                                 " VALUES (?,?,?,?,?,?,?,?,?,?)", (code, name, kind, room, pc, inst, notes, g.user["user_id"], ts, ts))
            except sqlite3.IntegrityError:
                raise ApiError(409, "Equipment code %s is already used." % code, fields={"code": "Already used"})
        a = db.execute("SELECT * FROM assets WHERE asset_id = ?", (cur.lastrowid,)).fetchone()
        return jsonify({"asset": asset_row(a, None, True), "message": "Equipment %s added" % code}), 201

    @app.route("/assets/<int:aid>", methods=["PATCH"])
    @auth_required(*ADMIN_ROLES)
    def update_asset(aid):
        db = get_db()
        a = db.execute("SELECT * FROM assets WHERE asset_id = ?", (aid,)).fetchone()
        if not a:
            raise ApiError(404, "Equipment not found")
        data = body()
        name, kind, room, pc, inst, notes = asset_fields(db, data, a)
        active = (1 if truthy(data["active"]) else 0) if "active" in data else a["active"]
        with Tx() as tx:
            tx.execute("UPDATE assets SET name=?, kind=?, room_label=?, purchase_cost=?, installed_on=?, notes=?, active=?, updated_at=?"
                       " WHERE asset_id=?", (name, kind, room, pc, inst, notes, active, now_iso(), aid))
        a = db.execute("SELECT * FROM assets WHERE asset_id = ?", (aid,)).fetchone()
        return jsonify({"asset": asset_row(a, asset_stats(db).get(aid), True), "message": "Equipment updated"})

    @app.route("/assets/<int:aid>")
    @auth_required()
    def get_asset(aid):
        db = get_db()
        if g.user["role"] == "reporter":
            raise ApiError(403, "Equipment history is for staff only.")
        a = db.execute("SELECT * FROM assets WHERE asset_id = ?", (aid,)).fetchone()
        if not a:
            raise ApiError(404, "Equipment not found")
        money_ok = g.user["role"] in ADMIN_ROLES
        costs = approved_costs(db)
        tickets = []
        for t in db.execute(TICKET_SELECT + " WHERE t.asset_id = ? ORDER BY t.created_at DESC", (aid,)):
            b = brief(t)
            if money_ok:
                b["cost"] = costs[t["ticket_id"]]["total"] if t["ticket_id"] in costs else None
            tickets.append(b)
        return jsonify({"asset": asset_row(a, asset_stats(db).get(aid), money_ok), "tickets": tickets})

    # ======================================================================
    # Scheduled maintenance
    # ======================================================================
    def plan_fields(db, data, existing=None):
        def pick(k):
            return data[k] if k in data else (existing[k] if existing else None)
        title = (pick("title") or "").strip()
        if not (5 <= len(title) <= 120):
            raise ApiError(400, "Title must be 5-120 characters.", fields={"title": "5-120 characters"})
        desc = (pick("description") or "").strip() or title
        cat = normalize_choice(pick("category"), CATEGORIES)
        if not cat:
            raise ApiError(400, "Choose a category.", fields={"category": "Required"})
        pri = normalize_choice(pick("priority") or "Low", PRIORITIES)
        if not pri:
            raise ApiError(400, "Invalid priority.", fields={"priority": "Invalid"})
        loc = re.sub(r"\s+", " ", (pick("location") or "").strip())
        if not loc or len(loc) > 120:
            raise ApiError(400, "Choose the room.", fields={"location": "Required"})
        unit = (pick("unit") or "").strip().lower()
        if unit not in ("days", "weeks", "months"):
            raise ApiError(400, "Repeat unit must be days, weeks or months.", fields={"unit": "Invalid"})
        try:
            every = int(pick("every_n"))
        except (TypeError, ValueError):
            every = 0
        if not (1 <= every <= 365):
            raise ApiError(400, "Repeat every 1-365 %s." % unit, fields={"every_n": "1-365"})
        asset_id = check_asset(db, pick("asset_id"))
        tech_id = pick("technician_id")
        if tech_id in ("", None, 0, "0"):
            tech_id = None
        else:
            tech_id = get_technician(db, tech_id)["user_id"] if not existing or "technician_id" in data else existing["technician_id"]
        return title, desc, cat, pri, loc, asset_id, tech_id, every, unit

    def plan_row(db, p):
        d = dict(p)
        last = db.execute("SELECT ticket_id, status, created_at FROM tickets WHERE plan_id = ? ORDER BY ticket_id DESC LIMIT 1",
                          (p["plan_id"],)).fetchone()
        d["last_ticket"] = {"id": last["ticket_id"], "ticket_code": ticket_code(last["ticket_id"]), "status": last["status"],
                            "created_at": last["created_at"]} if last else None
        d["count"] = db.execute("SELECT COUNT(*) FROM tickets WHERE plan_id = ?", (p["plan_id"],)).fetchone()[0]
        tn = db.execute("SELECT name FROM users WHERE user_id = ?", (p["technician_id"],)).fetchone() if p["technician_id"] else None
        d["technician_name"] = tn[0] if tn else None
        an = db.execute("SELECT code, name FROM assets WHERE asset_id = ?", (p["asset_id"],)).fetchone() if p["asset_id"] else None
        d["asset_code"], d["asset_name"] = (an[0], an[1]) if an else (None, None)
        return d

    @app.route("/maintenance")
    @auth_required(*ADMIN_ROLES)
    def list_plans():
        db = get_db()
        return jsonify({"plans": [plan_row(db, p) for p in db.execute("SELECT * FROM maintenance_plans ORDER BY active DESC, next_due")],
                        "today": local_today().isoformat()})

    @app.route("/maintenance", methods=["POST"])
    @auth_required(*APPROVERS)
    def create_plan():
        db = get_db()
        data = body()
        title, desc, cat, pri, loc, asset_id, tech_id, every, unit = plan_fields(db, data)
        start = (data.get("start_date") or "").strip() or local_today().isoformat()
        try:
            start_d = date.fromisoformat(start)
        except ValueError:
            raise ApiError(400, "Start date must be YYYY-MM-DD", fields={"start_date": "YYYY-MM-DD"})
        if start_d < local_today():
            raise ApiError(400, "Start date cannot be in the past.", fields={"start_date": "Past date"})
        ts = now_iso()
        with Tx() as tx:
            cur = tx.execute("INSERT INTO maintenance_plans(title, description, category, priority, location, asset_id, technician_id,"
                             " every_n, unit, next_due, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (title, desc, cat, pri, loc, asset_id, tech_id, every, unit, start_d.isoformat(), g.user["user_id"], ts, ts))
        p = db.execute("SELECT * FROM maintenance_plans WHERE plan_id = ?", (cur.lastrowid,)).fetchone()
        return jsonify({"plan": plan_row(db, p), "message": "Maintenance schedule created"}), 201

    @app.route("/maintenance/<int:pid>", methods=["PATCH"])
    @auth_required(*APPROVERS)
    def update_plan(pid):
        db = get_db()
        p = db.execute("SELECT * FROM maintenance_plans WHERE plan_id = ?", (pid,)).fetchone()
        if not p:
            raise ApiError(404, "Schedule not found")
        data = body()
        title, desc, cat, pri, loc, asset_id, tech_id, every, unit = plan_fields(db, data, p)
        active = (1 if truthy(data["active"]) else 0) if "active" in data else p["active"]
        nxt = p["next_due"]
        if data.get("next_due"):
            try:
                nxt = date.fromisoformat(data["next_due"]).isoformat()
            except ValueError:
                raise ApiError(400, "Next date must be YYYY-MM-DD")
        with Tx() as tx:
            tx.execute("UPDATE maintenance_plans SET title=?, description=?, category=?, priority=?, location=?, asset_id=?, technician_id=?,"
                       " every_n=?, unit=?, active=?, next_due=?, updated_at=? WHERE plan_id=?",
                       (title, desc, cat, pri, loc, asset_id, tech_id, every, unit, active, nxt, now_iso(), pid))
        return jsonify({"plan": plan_row(db, db.execute("SELECT * FROM maintenance_plans WHERE plan_id = ?", (pid,)).fetchone()),
                        "message": "Schedule updated"})

    @app.route("/maintenance/<int:pid>/run", methods=["POST"])
    @auth_required(*APPROVERS)
    def run_plan_now(pid):
        db = get_db()
        p = db.execute("SELECT * FROM maintenance_plans WHERE plan_id = ?", (pid,)).fetchone()
        if not p:
            raise ApiError(404, "Schedule not found")
        if db.execute("SELECT 1 FROM tickets WHERE plan_id = ? AND status NOT IN ('Resolved','Cancelled','Duplicate')", (pid,)).fetchone():
            raise ApiError(409, "The last ticket from this schedule is still open.")
        now = utcnow()
        with Tx() as tx:
            tid = create_scheduled_ticket(tx, p, now)
            nxt = add_interval(local_today(now), p["every_n"], p["unit"])
            tx.execute("UPDATE maintenance_plans SET next_due = ?, last_run_at = ?, updated_at = ? WHERE plan_id = ?",
                       (nxt.isoformat(), iso(now), iso(now), pid))
        return jsonify({"message": "Created %s now. Next one on %s." % (ticket_code(tid), nxt.isoformat()), "id": tid,
                        "ticket_id": ticket_code(tid)}), 201

    # ======================================================================
    # Money: monthly spending report + budget
    # ======================================================================
    def month_range(month):
        if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
            raise ApiError(400, "month must be YYYY-MM")
        y, m = int(month[:4]), int(month[5:])
        if not 1 <= m <= 12:
            raise ApiError(400, "month must be YYYY-MM")
        start = datetime(y, m, 1, tzinfo=APP_TZ)
        end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=APP_TZ)
        return iso(start), iso(end)

    def get_budget(db):
        r = db.execute("SELECT value FROM settings WHERE key = 'monthly_budget'").fetchone()
        return float(r[0]) if r and r[0] else None

    def spending(db, month):
        start, end = month_range(month)
        rows = db.execute(
            "SELECT q.*, t.title, t.location, t.category, t.is_emergency, t.source, t.status AS ticket_status, t.asset_id"
            " FROM quotations q JOIN tickets t ON t.ticket_id = q.ticket_id"
            " WHERE q.status = 'approved' AND q.decided_at >= ? AND q.decided_at < ? ORDER BY q.total DESC", (start, end)).fetchall()
        by_cat = {c: 0.0 for c in CATEGORIES}
        by_block, by_source = {}, {"report": 0.0, "emergency": 0.0, "scheduled": 0.0}
        mat = lab = 0.0
        jobs = []
        for r in rows:
            by_cat[r["category"]] += r["total"]
            b = block_of(r["location"])
            by_block[b] = by_block.get(b, 0.0) + r["total"]
            src_key = "emergency" if r["is_emergency"] or r["source"] == "emergency" else r["source"]
            by_source[src_key] = by_source.get(src_key, 0.0) + r["total"]
            mat += r["material_total"]
            lab += r["labour_total"]
            jobs.append({"ticket_code": ticket_code(r["ticket_id"]), "id": r["ticket_id"], "title": r["title"], "location": r["location"],
                         "category": r["category"], "block": b, "total": r["total"], "material_total": r["material_total"],
                         "labour_total": r["labour_total"], "approved_at": r["decided_at"], "status": r["ticket_status"],
                         "emergency": bool(r["is_emergency"])})
        total = round(mat + lab, 2)
        return {"month": month, "total": total, "material_total": round(mat, 2), "labour_total": round(lab, 2), "jobs": jobs,
                "count": len(jobs), "by_category": {k: round(v, 2) for k, v in by_cat.items() if v},
                "by_block": dict(sorted(((k, round(v, 2)) for k, v in by_block.items()), key=lambda x: -x[1])),
                "by_source": {k: round(v, 2) for k, v in by_source.items()}}

    @app.route("/reports/spending")
    @auth_required(*ADMIN_ROLES)
    def spending_report():
        db = get_db()
        month = request.args.get("month") or local_today().strftime("%Y-%m")
        rep = spending(db, month)
        budget = get_budget(db)
        rep["budget"] = budget
        rep["remaining"] = round(budget - rep["total"], 2) if budget else None
        rep["used_pct"] = round(100.0 * rep["total"] / budget, 1) if budget else None
        y, m = int(month[:4]), int(month[5:])
        trend = []
        for k in range(5, -1, -1):
            mm, yy = m - k, y
            while mm < 1:
                mm, yy = mm + 12, yy - 1
            key = "%04d-%02d" % (yy, mm)
            trend.append({"month": key, "total": spending(db, key)["total"]})
        rep["trend"] = trend
        start, end = month_range(month)
        rep["pending_quotes_total"] = round(db.execute("SELECT COALESCE(SUM(total),0) FROM quotations WHERE status = 'pending'").fetchone()[0], 2)
        rep["awaiting_quotation"] = db.execute("SELECT COUNT(*) FROM tickets WHERE status = 'Awaiting Quotation'").fetchone()[0]
        return jsonify(rep)

    @app.route("/reports/spending.csv")
    @auth_required(*ADMIN_ROLES)
    def spending_csv():
        rep = spending(get_db(), request.args.get("month") or local_today().strftime("%Y-%m"))
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Month", rep["month"], "Total (INR)", rep["total"], "Materials", rep["material_total"], "Labour", rep["labour_total"]])
        w.writerow([])
        w.writerow(["Ticket", "Title", "Location", "Block", "Category", "Emergency", "Materials (INR)", "Labour (INR)", "Total (INR)", "Approved on", "Status"])
        for j in rep["jobs"]:
            w.writerow([j["ticket_code"], j["title"], j["location"], j["block"], j["category"], "Yes" if j["emergency"] else "",
                        j["material_total"], j["labour_total"], j["total"], j["approved_at"], j["status"]])
        resp = app.response_class("\ufeff" + out.getvalue(), mimetype="text/csv")
        resp.headers["Content-Disposition"] = "attachment; filename=rtc-spending-%s.csv" % rep["month"]
        return resp

    @app.route("/settings/budget", methods=["PUT"])
    @auth_required("superadmin", "management")
    def set_budget():
        v = money(body().get("monthly_budget"), "monthly budget", allow_empty=True)
        with Tx() as tx:
            tx.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('monthly_budget', ?)", ("" if v is None else str(v),))
        return jsonify({"monthly_budget": v, "message": "Monthly budget saved"})

    # ======================================================================
    # Dashboard
    # ======================================================================
    @app.route("/dashboard/metrics")
    @auth_required(*ADMIN_ROLES)
    def metrics():
        db = get_db()
        a = request.args
        where, args = [], []
        for p, col, allowed in (("department", "department", DEPARTMENTS), ("category", "category", CATEGORIES),
                                ("priority", "priority", PRIORITIES)):
            if a.get(p):
                v = normalize_choice(a[p], allowed)
                if not v:
                    raise ApiError(400, "Invalid %s filter" % p)
                where.append("t.%s = ?" % col)
                args.append(v)
        for p, op in (("date_from", ">="), ("date_to", "<=")):
            if a.get(p):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a[p]):
                    raise ApiError(400, "%s must be YYYY-MM-DD" % p)
                where.append("substr(t.created_at,1,10) %s ?" % op)
                args.append(a[p])
        w = (" WHERE " + " AND ".join(where)) if where else ""
        rows = [serialize(r) for r in db.execute(TICKET_SELECT + w, args)]
        status_counts = {s: 0 for s in STATUSES}
        by_cat = {c: 0 for c in CATEGORIES}
        by_pri = {p: 0 for p in PRIORITIES}
        by_dept, by_block = {}, {}
        open_by_cat = {c: 0 for c in CATEGORIES}
        res_hours, met, ratings = [], 0, []
        for t in rows:
            status_counts[t["status"]] += 1
            if t["status"] in (CANCELLED, DUPLICATE):
                continue
            by_cat[t["category"]] += 1
            by_pri[t["priority"]] += 1
            by_dept[t["department"] or "Unspecified"] = by_dept.get(t["department"] or "Unspecified", 0) + 1
            b = block_of(t["location"])
            by_block[b] = by_block.get(b, 0) + 1
            if t["status"] != RESOLVED:
                open_by_cat[t["category"]] += 1
            if t["resolution_hours"] is not None:
                res_hours.append(t["resolution_hours"])
                met += 1 if t["met_sla"] else 0
            if t["feedback_rating"]:
                ratings.append(t["feedback_rating"])
        unresolved = [t for t in rows if t["status"] not in CLOSED]
        overdue = sorted([t for t in unresolved if t["overdue"]], key=lambda t: t["effective_due_at"])
        avg = round(sum(res_hours) / len(res_hours), 2) if res_hours else None
        techs = []
        avail = {r["user_id"]: r["availability"] for r in db.execute("SELECT user_id, availability FROM users WHERE role='technician'")}
        for r in db.execute("SELECT user_id, name, active FROM users WHERE role='technician' ORDER BY name"):
            mine = [t for t in rows if t["technician_id"] == r["user_id"]]
            mres = [t["resolution_hours"] for t in mine if t["resolution_hours"] is not None]
            techs.append({
                "user_id": r["user_id"], "name": r["name"], "active": r["active"],
                "availability": avail.get(r["user_id"]), "availability_label": AVAILABILITY_LABELS.get(avail.get(r["user_id"]), ""),
                "assigned": sum(1 for t in mine if t["status"] == ASSIGNED),
                "waiting": sum(1 for t in mine if t["status"] in PAUSED),
                "approved": sum(1 for t in mine if t["status"] == APPROVED),
                "in_progress": sum(1 for t in mine if t["status"] == PROGRESS),
                "awaiting": sum(1 for t in mine if t["status"] == AV),
                "resolved": len(mres),
                "overdue": sum(1 for t in mine if t["overdue"]),
                "avg_resolution_hours": round(sum(mres) / len(mres), 2) if mres else None,
            })
        today = local_today()
        days = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
        created_per_day = {d: 0 for d in days}
        resolved_per_day = {d: 0 for d in days}
        for t in rows:
            c = parse_iso(t["created_at"]).astimezone(APP_TZ).date().isoformat()
            if c in created_per_day:
                created_per_day[c] += 1
            if t["resolved_at"]:
                r_ = parse_iso(t["resolved_at"]).astimezone(APP_TZ).date().isoformat()
                if r_ in resolved_per_day:
                    resolved_per_day[r_] += 1
        hot = {}
        for t in unresolved:
            hot[room_part(t["location"])] = hot.get(room_part(t["location"]), 0) + t["affected_count"]
        hotspots = sorted([{"location": k, "open": v} for k, v in hot.items() if v > 1], key=lambda x: -x["open"])[:6]
        month = today.strftime("%Y-%m")
        spend = spending(db, month)
        budget = get_budget(db)
        return jsonify({
            "total_tickets": len(rows) - status_counts[CANCELLED] - status_counts[DUPLICATE],
            "open_count": len(unresolved),
            "unassigned_count": status_counts[OPEN],
            "waiting_approval_count": status_counts[PENDING] + status_counts[QREVIEW],
            "awaiting_quotation_count": status_counts[AWAIT_Q],
            "awaiting_verification_count": status_counts[AV],
            "emergencies_open": sum(1 for t in unresolved if t["is_emergency"]),
            "status_counts": status_counts,
            "resolved_count": status_counts[RESOLVED],
            "overdue_count": len(overdue),
            "avg_resolution_hours": avg,
            "avg_resolution_time": fmt_duration(avg) if avg is not None else "\u2014",
            "sla_compliance_pct": round(100.0 * met / len(res_hours), 1) if res_hours else None,
            "avg_feedback_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
            "by_category": by_cat, "open_by_category": open_by_cat, "by_priority": by_pri,
            "by_department": dict(sorted(by_dept.items(), key=lambda x: -x[1])),
            "by_block": dict(sorted(by_block.items(), key=lambda x: -x[1])),
            "technician_workload": techs,
            "daily": [{"date": d, "created": created_per_day[d], "resolved": resolved_per_day[d]} for d in days],
            "overdue_tickets": [{"ticket_id": t["ticket_code"], "id": t["id"], "title": t["title"], "priority": t["priority"],
                                 "status": t["status"], "location": t["location"], "technician_name": t["technician_name"],
                                 "due_at": t["effective_due_at"]} for t in overdue[:8]],
            "hotspots": hotspots,
            "spend_month": month, "spend_month_total": spend["total"], "budget": budget,
            "definitions": {
                "open_count": "Tickets not yet closed (everything except Resolved, Cancelled and Duplicate).",
                "avg_resolution_hours": "Mean of (resolved_at - created_at) in hours over Resolved tickets.",
                "overdue": "Open ticket past its priority target (%s). The clock pauses while a ticket waits for approval or a quotation." %
                           ", ".join("%s %dh" % (k, v) for k, v in SLA_HOURS.items()),
            },
        })

    return app


# --------------------------------------------------------------------------
# Demo seed data
# --------------------------------------------------------------------------
DEMO_USERS = [
    ("Dr. Priya Raman", "admin@campus.edu", "superadmin", "Administration", 1),
    ("Suresh Babu", "manager@campus.edu", "manager", "Facilities", 1),
    ("Anitha Krishnan", "finance@campus.edu", "management", "Administration", 1),
    ("Ravi Kumar", "ravi.tech@campus.edu", "technician", "IT Services", 1),
    ("Meena Sundar", "meena.tech@campus.edu", "technician", "IT Services", 1),
    ("Arjun Prakash", "arjun.tech@campus.edu", "technician", "Facilities", 1),
    ("Old Technician", "old.tech@campus.edu", "technician", "IT Services", 0),
    ("Karthik S", "karthik@student.campus.edu", "reporter", "AI&DS", 1),
    ("Divya Lakshmi", "divya.staff@campus.edu", "reporter", "CSE", 1),
    ("Nisha R", "nisha@student.campus.edu", "reporter", "CSE (AI&ML)", 1),
]


def seed(conn, with_tickets=True):
    now = utcnow()
    ids = {}
    pw = generate_password_hash(DEMO_PASSWORD)
    for name, email, role, dept, active in DEMO_USERS:
        cur = conn.execute(
            "INSERT INTO users(name, email, password_hash, role, department, active, created_at) VALUES (?,?,?,?,?,?,?)",
            (name, email, pw, role, dept, active, iso(now - timedelta(days=30))))
        ids[email.split("@")[0]] = cur.lastrowid
    if not with_tickets:
        return
    admin, mgr, fin = ids["admin"], ids["manager"], ids["finance"]
    ravi, meena, arjun = ids["ravi.tech"], ids["meena.tech"], ids["arjun.tech"]
    karthik, divya, nisha = ids["karthik"], ids["divya.staff"], ids["nisha"]
    ts = lambda h: iso(now - timedelta(hours=h))

    def hist(tid, who, action, old, new, note, h):
        conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                     " VALUES (?,?,?,?,?,?,?)", (tid, who, action, old, new, note, ts(h)))

    def mk(title, desc, cat, pri, loc, dept, rep, h, status, tech=None, asset=None):
        cur = conn.execute(
            "INSERT INTO tickets(title, description, category, priority, location, location_key, room_key, department, reporter_id,"
            " technician_id, status, created_at, updated_at, due_at, stage_since, asset_id, reporter_lat, reporter_lng)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,10.9330,76.9786)",
            (title, desc, cat, pri, loc, location_key(loc), room_key(loc), dept, rep, tech, status, ts(h), ts(max(h - 1, 0)),
             iso(now - timedelta(hours=h) + timedelta(hours=SLA_HOURS[pri])), ts(max(h - 1, 0)), asset))
        tid = cur.lastrowid
        hist(tid, rep, "created", None, OPEN, "Ticket created", h)
        if tech:
            hist(tid, admin, "auto-assigned", OPEN, ASSIGNED, "Automatically assigned (demo)", h - 0.1)
        return tid

    def quote(tid, by, items, status, h, decided_by=None):
        mat = sum(q * c for k, d, q, c in items if k == "material")
        lab = sum(q * c for k, d, q, c in items if k == "labour")
        cur = conn.execute("INSERT INTO quotations(ticket_id, prepared_by, material_total, labour_total, total, note, status, created_at,"
                           " decided_by, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (tid, by, mat, lab, mat + lab, None, status, ts(h), decided_by, ts(h - 1) if decided_by else None))
        for k, d, q, c in items:
            conn.execute("INSERT INTO quotation_items(quotation_id, kind, description, qty, unit_cost, amount) VALUES (?,?,?,?,?,?)",
                         (cur.lastrowid, k, d, q, c, q * c))

    ts_now = iso(now)
    conn.execute("INSERT INTO assets(code, name, kind, room_label, purchase_cost, created_by, created_at, updated_at) VALUES"
                 " ('PRJ-A101-01','Epson projector','Projector','A101 - Seminar Hall',65000,?,?,?)", (admin, ts_now, ts_now))
    conn.execute("INSERT INTO assets(code, name, kind, room_label, purchase_cost, created_by, created_at, updated_at) VALUES"
                 " ('AC-A305-01','Split AC 2 ton','Air conditioner','A305 - Steve Jobs Computer Laboratory',48000,?,?,?)", (admin, ts_now, ts_now))
    mk("Fan not working near window", "Ceiling fan near the window does not start.", "Electrical", "Medium",
       "A214 - Stephen Hawkings Computer Laboratory", "IT", nisha, 3, OPEN)
    t2 = mk("Tap leaking continuously", "Wash basin tap leaks; water wasted all day.", "Plumbing", "Medium",
            "B004 - Wash Room", "CSE", divya, 6, PENDING, arjun)
    conn.execute("INSERT INTO reviews(ticket_id, technician_id, findings, materials, rough_cost, created_at) VALUES (?,?,?,?,?,?)",
                 (t2, arjun, "Washer worn out and spindle loose. Needs a new tap.", "1 pillar tap, teflon tape", 650, ts(5)))
    hist(t2, arjun, "inspected", ASSIGNED, PENDING, "Inspection: washer worn out; needs new tap", 5)
    conn.execute("UPDATE tickets SET sla_paused_at = ? WHERE ticket_id = ?", (ts(5), t2))
    t3 = mk("AC not cooling", "AC runs but blows warm air, lab is very hot.", "Air Conditioning", "High",
            "A305 - Steve Jobs Computer Laboratory", "AI&DS", karthik, 30, APPROVED, ravi, 2)
    quote(t3, fin, [("material", "Gas refill R32", 1, 2800), ("labour", "AC technician visit", 1, 900)], "approved", 20, mgr)
    hist(t3, mgr, "quotation approved", QREVIEW, APPROVED, "Quotation approved. Work can start.", 19)
    t4 = mk("Projector shows no signal", "Projector does not detect HDMI from laptops.", "IT / Computers", "High",
            "A101 - Seminar Hall", "Administration", divya, 50, RESOLVED, meena, 1)
    quote(t4, fin, [("material", "HDMI cable 15 m", 1, 1200), ("labour", "Installation", 1, 300)], "approved", 46, mgr)
    conn.execute("UPDATE tickets SET resolved_at = ?, fixed_at = ? WHERE ticket_id = ?", (ts(40), ts(41), t4))
    conn.execute("INSERT INTO resolutions(ticket_id, technician_id, resolution_note, resolved_at) VALUES (?,?,?,?)",
                 (t4, meena, "Replaced damaged HDMI cable and tested with two laptops.", ts(41)))
    hist(t4, karthik, "verified", AV, RESOLVED, "Reporter confirmed the fix", 40)


# --------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="RTC Smart Campus Service Desk")
    ap.add_argument("--demo", action="store_true", help="load sample users + tickets into an EMPTY database")
    ap.add_argument("--reset", action="store_true", help="DELETE all data (asks for confirmation)")
    ap.add_argument("--run-jobs", action="store_true", help="run scheduled maintenance + escalation checks once and exit")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--dev", action="store_true", help="use the Flask development server")
    args = ap.parse_args()
    app = create_app({"SEED_DEMO": args.demo, "SEED_USERS": args.demo})
    if args.reset:
        ok = input("This permanently deletes ALL users, tickets and photos. Type DELETE to confirm: ")
        if ok.strip() != "DELETE":
            sys.exit("Cancelled.")
        for f in (app.config["DATABASE"], app.config["DATABASE"] + "-wal", app.config["DATABASE"] + "-shm"):
            if os.path.exists(f):
                os.remove(f)
        for f in os.listdir(app.config["UPLOAD_DIR"]):
            os.remove(os.path.join(app.config["UPLOAD_DIR"], f))
        print("All data deleted.")
    app.init_db()
    if args.run_jobs:
        print(app.run_jobs())
        sys.exit(0)
    print("\n  RTC Service Desk running at http://127.0.0.1:%d" % args.port)
    print("  Data folder: %s\n" % os.path.dirname(os.path.abspath(app.config["DATABASE"])))
    try:
        if args.dev:
            raise ImportError
        from waitress import serve
        serve(app, host=args.host, port=args.port, threads=16)
    except ImportError:
        app.run(host=args.host, port=args.port, debug=False, threaded=True)
