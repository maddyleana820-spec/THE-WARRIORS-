"""
Smart Campus & Lab Resource Issue Tracker
IT HAPPENS @ RAALE #15 - Rathinam Technical Campus

Single-file Flask + SQLite backend. All business rules (roles, status
transitions, validation, duplicate detection, metrics) are enforced here,
on the server, never only in the UI.

Run:   pip install -r requirements.txt
       python app.py                  -> http://127.0.0.1:5000  (first visit: create the admin account)
       python app.py --demo           -> load sample users + tickets into an EMPTY database (local demo only)

Configuration (environment variables):
       DATA_DIR              folder for the database + uploaded photos (default: ./data) - keep it persistent!
       PORT                  port to listen on (default 5000)
       ALLOW_SIGNUP          "1" (default) lets students/staff create their own reporter account, "0" = admin creates all accounts
       ALLOWED_EMAIL_DOMAIN  optional, e.g. "rathinam.in" - only emails from this domain may sign up
"""
import os
import re
import sys
import time
import threading
import uuid
import sqlite3
import secrets
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import Flask, request, jsonify, g, send_file, send_from_directory
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.security import generate_password_hash, check_password_hash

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
CATEGORIES = ["Hardware", "Software", "Network", "Facility"]
PRIORITIES = ["Low", "Medium", "High", "Critical"]
STATUSES = ["Open", "Assigned", "In Progress", "Resolved"]
ROLES = ["reporter", "technician", "admin"]
# SLA target (hours from creation to resolution) per priority
SLA_HOURS = {"Critical": 4, "High": 24, "Medium": 72, "Low": 168}
DEPARTMENTS = [
    "AI&DS", "CSE", "CSE (AI&ML)", "IT", "ECE", "EEE", "MECH", "CIVIL",
    "MBA", "Library", "Hostel", "Administration", "IT Services", "Facilities",
]
# Suggestions shown in the location box; every location used in a ticket is added automatically.
KNOWN_LOCATIONS = []
# Allowed photo uploads: extension -> MIME type
ALLOWED_PHOTO_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp",
}
MAX_PHOTO_BYTES = 5 * 1024 * 1024          # 5 MB per photo
MAX_ATTACHMENTS_PER_TICKET = 5
SESSION_HOURS = 12
DEMO_PASSWORD = "demo123"          # only used by --demo sample data and tests
MIN_PASSWORD = 8
LOGIN_MAX_FAILS = 5                # per email, per 10 minutes

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('reporter','technician','admin')),
    department    TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(user_id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    description      TEXT NOT NULL,
    category         TEXT NOT NULL CHECK (category IN ('Hardware','Software','Network','Facility')),
    priority         TEXT NOT NULL CHECK (priority IN ('Low','Medium','High','Critical')),
    location         TEXT NOT NULL,
    location_key     TEXT NOT NULL,
    department       TEXT,
    reporter_id      INTEGER NOT NULL REFERENCES users(user_id),
    technician_id    INTEGER REFERENCES users(user_id),
    status           TEXT NOT NULL CHECK (status IN ('Open','Assigned','In Progress','Resolved')),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    due_at           TEXT NOT NULL,
    resolved_at      TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    feedback_rating  INTEGER,
    feedback_comment TEXT
);
CREATE INDEX IF NOT EXISTS idx_tickets_loc ON tickets(location_key, status);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
CREATE TABLE IF NOT EXISTS attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL REFERENCES tickets(ticket_id),
    file_name     TEXT NOT NULL,
    file_type     TEXT NOT NULL,
    file_path     TEXT NOT NULL,
    file_size     INTEGER NOT NULL,
    uploaded_by   INTEGER NOT NULL REFERENCES users(user_id),
    uploaded_at   TEXT NOT NULL
);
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
CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id),
    ticket_id       INTEGER REFERENCES tickets(ticket_id),
    message         TEXT NOT NULL,
    is_read         INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
-- Ticket history is APPEND-ONLY: the database itself refuses edits/deletes.
CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON ticket_history
BEGIN SELECT RAISE(ABORT, 'ticket_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON ticket_history
BEGIN SELECT RAISE(ABORT, 'ticket_history is append-only'); END;
"""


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
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def now_iso():
    return iso(utcnow())


def ticket_code(tid):
    return "TKT-%d" % tid


def parse_ticket_id(raw):
    m = re.fullmatch(r"(?i)(?:TKT-)?(\d+)", str(raw).strip())
    if not m:
        raise ApiError(404, "Ticket %s not found" % raw)
    return int(m.group(1))


def location_key(loc):
    return re.sub(r"[^a-z0-9]+", "", (loc or "").lower())


STOPWORDS = {"the", "and", "not", "for", "with", "is", "in", "on", "of", "a", "an", "to",
             "lab", "pc", "room", "issue", "problem", "working", "does", "doesnt", "isnt"}


def tokens(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in STOPWORDS}


def normalize_choice(value, allowed):
    if value is None:
        return None
    v = str(value).strip().lower()
    for a in allowed:
        if a.lower() == v:
            return a
    return None


def fmt_duration(hours):
    if hours is None:
        return "—"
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


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------
def create_app(config=None):
    app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"), static_url_path="/static")
    data_dir = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
    app.config.update(
        DATABASE=os.path.join(data_dir, "campus_tracker.db"),
        UPLOAD_DIR=os.path.join(data_dir, "uploads"),
        MAX_CONTENT_LENGTH=MAX_PHOTO_BYTES + 1024 * 1024,  # hard cap on request body
        SEED_DEMO=False,      # sample tickets (python app.py --demo)
        SEED_USERS=False,     # sample users only (tests)
        ALLOW_SIGNUP=os.environ.get("ALLOW_SIGNUP", "1") != "0",
        ALLOWED_EMAIL_DOMAIN=(os.environ.get("ALLOWED_EMAIL_DOMAIN") or "").strip().lower().lstrip("@"),
        JSON_SORT_KEYS=False,
        # e-mail (password reset). Gmail: SMTP_HOST=smtp.gmail.com SMTP_PORT=587 + an App Password
        SMTP_HOST=os.environ.get("SMTP_HOST", ""),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "587") or 587),
        SMTP_USER=os.environ.get("SMTP_USER", ""),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD", ""),
        SMTP_FROM=os.environ.get("SMTP_FROM", "") or os.environ.get("SMTP_USER", ""),
        APP_BASE_URL=os.environ.get("APP_BASE_URL", "").rstrip("/"),
        RESET_MINUTES=30,
    )
    try:
        app.json.sort_keys = False   # keep Low/Medium/High/Critical order in responses
    except AttributeError:
        pass
    if config:
        app.config.update(config)
    os.makedirs(os.path.dirname(os.path.abspath(app.config["DATABASE"])), exist_ok=True)
    os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
    login_fails = {}
    login_lock = threading.Lock()

    # ---------------- database ----------------
    def connect():
        conn = sqlite3.connect(app.config["DATABASE"], timeout=20, isolation_level=None,
                               check_same_thread=False)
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
        """BEGIN IMMEDIATE ... COMMIT / ROLLBACK. Every multi-step change
        (status + history + resolution + notifications) commits together or not at all."""

        def __enter__(self):
            self.db = get_db()
            self.db.execute("BEGIN IMMEDIATE")
            return self.db

        def __exit__(self, et, ev, tb):
            if et is None:
                self.db.execute("COMMIT")
            else:
                self.db.execute("ROLLBACK")
            return False

    def init_db():
        conn = connect()
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if n == 0 and (app.config["SEED_DEMO"] or app.config["SEED_USERS"]):
            seed(conn, with_tickets=app.config["SEED_DEMO"])
        conn.close()

    app.init_db = init_db
    app.connect_db = connect

    # ---------------- error handling ----------------
    @app.errorhandler(ApiError)
    def handle_api_error(e):
        body = {"error": e.message}
        body.update(e.extra)
        return jsonify(body), e.status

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
        token = h[7:].strip()
        row = get_db().execute(
            "SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.user_id = s.user_id WHERE s.token = ?",
            (token,)).fetchone()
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
                    raise ApiError(403, "Forbidden: this action requires role %s (you are %s)."
                                   % (" or ".join(roles), user["role"]))
                return f(*a, **kw)
            return wrapper
        return deco

    def public_user(u):
        d = {k: u[k] for k in ("user_id", "name", "email", "role", "department", "active")}
        d["created_at"] = u["created_at"] if "created_at" in u.keys() else None
        return d

    # ---------------- shared ticket helpers ----------------
    TICKET_SELECT = """
        SELECT t.*, r.name AS reporter_name, r.email AS reporter_email,
               tech.name AS technician_name
        FROM tickets t
        JOIN users r ON r.user_id = t.reporter_id
        LEFT JOIN users tech ON tech.user_id = t.technician_id
    """

    def serialize(t):
        d = dict(t)
        d.pop("location_key", None)
        d["id"] = d["ticket_id"]
        d["ticket_code"] = ticket_code(d["ticket_id"])
        now = utcnow()
        due = parse_iso(d["due_at"])
        created = parse_iso(d["created_at"])
        if d["status"] == "Resolved" and d["resolved_at"]:
            res = parse_iso(d["resolved_at"])
            hrs = (res - created).total_seconds() / 3600.0
            d["resolution_hours"] = round(hrs, 2)
            d["resolution_time"] = fmt_duration(hrs)
            d["overdue"] = False
            d["met_sla"] = res <= due
            d["sla_seconds_remaining"] = None
        else:
            d["resolution_hours"] = None
            d["resolution_time"] = None
            d["overdue"] = now > due
            d["met_sla"] = None
            d["sla_seconds_remaining"] = int((due - now).total_seconds())
        d["age_hours"] = round((now - created).total_seconds() / 3600.0, 2)
        return d

    def load_ticket(db, tid):
        row = db.execute(TICKET_SELECT + " WHERE t.ticket_id = ?", (tid,)).fetchone()
        if not row:
            raise ApiError(404, "Ticket %s not found" % ticket_code(tid))
        return row

    def can_view(user, t):
        return (user["role"] == "admin" or t["reporter_id"] == user["user_id"]
                or (t["technician_id"] is not None and t["technician_id"] == user["user_id"]))

    def load_visible(db, raw_id):
        tid = parse_ticket_id(raw_id)
        t = load_ticket(db, tid)
        if not can_view(g.user, t):
            raise ApiError(403, "Forbidden: you do not have access to %s" % ticket_code(tid))
        return t

    def add_history(db, tid, user_id, action, old, new, note=None, at=None):
        db.execute(
            "INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
            " VALUES (?,?,?,?,?,?,?)", (tid, user_id, action, old, new, note, at or now_iso()))

    def notify(db, user_ids, tid, message):
        ts = now_iso()
        for uid in {u for u in user_ids if u and u != g.user["user_id"]}:
            db.execute("INSERT INTO notifications(user_id, ticket_id, message, created_at) VALUES (?,?,?,?)",
                       (uid, tid, message, ts))

    def admin_ids(db):
        return [r[0] for r in db.execute("SELECT user_id FROM users WHERE role='admin' AND active=1")]

    def body():
        if request.is_json:
            return request.get_json(silent=True) or {}
        return request.form.to_dict()

    def require_version(t, data):
        """Optional optimistic locking: if the client sends the version it saw, it must still match."""
        v = data.get("version")
        if v not in (None, "") and int(v) != t["version"]:
            raise ApiError(409, "Ticket was changed by someone else. Refresh and try again.",
                           current_version=t["version"], current_status=t["status"])

    # ---------------- photo validation ----------------
    def validate_photo(fs):
        """Returns (bytes, ext, mime) or raises ApiError(400). Checks extension,
        declared MIME type, real content (magic bytes) and size - server-side."""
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

    def store_photo(db, tid, fs_name, data, ext, mime):
        stored = "%s.%s" % (uuid.uuid4().hex, ext)
        path = os.path.join(app.config["UPLOAD_DIR"], stored)
        with open(path, "wb") as f:
            f.write(data)
        cur = db.execute(
            "INSERT INTO attachments(ticket_id, file_name, file_type, file_path, file_size, uploaded_by, uploaded_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (tid, os.path.basename(fs_name)[:120], mime, stored, len(data), g.user["user_id"], now_iso()))
        return cur.lastrowid, path

    # ---------------- duplicate detection ----------------
    def find_similar(db, location, title="", category=None, exclude_id=None):
        key = location_key(location)
        if not key:
            return []
        rows = db.execute(
            "SELECT ticket_id, title, description, category, priority, status, location, location_key, created_at"
            " FROM tickets WHERE status != 'Resolved' AND (location_key = ? OR location_key LIKE ? OR ? LIKE location_key || '%')",
            (key, key + "%", key)).fetchall()
        want = tokens(title)
        out = []
        for r in rows:
            if exclude_id and r["ticket_id"] == exclude_id:
                continue
            exact = r["location_key"] == key
            score = 0.6 if exact else 0.3
            reasons = ["same location" if exact else "same area (%s)" % r["location"]]
            if category and r["category"] == category:
                score += 0.2
                reasons.append("same category")
            if want:
                have = tokens(r["title"] + " " + r["description"])
                inter = len(want & have)
                if inter:
                    sim = inter / float(len(want | tokens(r["title"])) or 1)
                    score += min(0.2, 0.2 * sim * 2)
                    reasons.append("similar wording")
            out.append({
                "ticket_id": ticket_code(r["ticket_id"]), "id": r["ticket_id"], "title": r["title"],
                "status": r["status"], "category": r["category"], "priority": r["priority"],
                "location": r["location"], "created_at": r["created_at"],
                "similarity": round(min(score, 1.0), 2), "match_type": "exact" if exact else "nearby",
                "reasons": reasons,
            })
        out.sort(key=lambda m: (-m["similarity"], m["id"]))
        return out

    def duplicate_payload(matches):
        if not matches:
            return {"duplicate_warning": False, "message": "No similar open tickets found.", "matches": [], "details": []}
        exact = [m for m in matches if m["match_type"] == "exact"]
        msg = ("A similar open ticket exists at this location." if exact
               else "Open tickets exist in the same area.")
        return {"duplicate_warning": True, "message": msg,
                "matches": [m["ticket_id"] for m in matches], "details": matches}

    # ======================================================================
    # Routes
    # ======================================================================
    @app.after_request
    def no_cache_html(resp):
        if request.path == "/" or request.path.endswith(".html"):
            resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

    @app.route("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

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
        role = normalize_choice(data.get("role"), ROLES) if need_role else "reporter"
        if len(name) < 2:
            errors["name"] = "Full name is required"
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            errors["email"] = "Enter a valid email address"
        if not role:
            errors["role"] = "Role must be one of: %s" % ", ".join(ROLES)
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

    import hashlib
    import smtplib
    from email.message import EmailMessage

    def mail_configured():
        return bool(app.config["SMTP_HOST"] and app.config["SMTP_FROM"])

    def send_email(to, subject, text, html=None):
        """Send via SMTP (STARTTLS on 587, SSL on 465). Returns True on success."""
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, "RTC Service Desk <%s>" % app.config["SMTP_FROM"], to
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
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
        except Exception as e:  # never leak SMTP errors to the browser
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
                return jsonify(generic)          # quietly rate-limit: max 3 mails / 15 min
            login_fails[key] = recent + [time.time()]
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE email = ? AND active = 1", (email,)).fetchone()
        if not u:
            return jsonify(generic)              # same answer -> no account enumeration
        token = secrets.token_urlsafe(32)
        now = utcnow()
        with Tx() as tx:
            tx.execute("INSERT INTO password_resets(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                       (hash_token(token), u["user_id"], iso(now), iso(now + timedelta(minutes=app.config["RESET_MINUTES"]))))
        base = app.config["APP_BASE_URL"] or request.host_url.rstrip("/")
        link = "%s/?reset=%s" % (base, token)
        app.last_reset_link = link               # used by automated tests only
        text = ("Hello %s,\n\nWe received a request to reset your RTC Service Desk password.\n"
                "Open this link within %d minutes to choose a new password:\n\n%s\n\n"
                "If you did not request this, you can ignore this email.\n\nRathinam Technical Campus - Service Desk"
                % (u["name"], app.config["RESET_MINUTES"], link))
        html = ("<div style='font-family:Segoe UI,Arial,sans-serif;max-width:520px'><h2 style='color:#0a1d37'>Reset your password</h2>"
                "<p>Hello %s,</p><p>We received a request to reset your <b>RTC Service Desk</b> password. This link is valid for %d minutes.</p>"
                "<p><a href='%s' style='display:inline-block;background:#1b4f9c;color:#fff;padding:11px 18px;border-radius:8px;text-decoration:none;font-weight:600'>Choose a new password</a></p>"
                "<p style='color:#667085;font-size:13px'>If you did not request this, ignore this email.<br>Rathinam Technical Campus &middot; Service Desk</p></div>"
                % (u["name"], app.config["RESET_MINUTES"], link))
        if mail_configured():
            threading.Thread(target=send_email, args=(u["email"], "Reset your RTC Service Desk password", text, html), daemon=True).start()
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
        """First run only: create the first administrator account."""
        name, email, password, _, dept = validate_account(body(), need_role=False)
        with Tx() as tx:
            if tx.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                raise ApiError(409, "Setup is already complete. Please sign in.")
            uid = insert_user(tx, name, email, password, "admin", dept or "Administration")
            token = issue_token(tx, uid)
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"token": token, "role": "admin", "user": public_user(u)}), 201

    @app.route("/auth/register", methods=["POST"])
    def register():
        """Self-service sign-up for students/staff. Always creates a REPORTER account."""
        if not app.config["ALLOW_SIGNUP"]:
            raise ApiError(403, "Self sign-up is disabled. Ask the administrator to create your account.")
        data = body()
        name, email, password, _, dept = validate_account(data, need_role=False)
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

    @app.route("/sync")
    @auth_required()
    def sync():
        """Cheap change-feed for real-time UI: clients poll this every few seconds."""
        db = get_db()
        rev = db.execute("SELECT COALESCE(MAX(history_id),0) FROM ticket_history").fetchone()[0]
        urev = db.execute("SELECT COUNT(*) || '-' || COALESCE(MAX(user_id),0) || '-' || COALESCE(SUM(active),0) FROM users").fetchone()[0]
        unread = db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (g.user["user_id"],)).fetchone()[0]
        return jsonify({"rev": "%s:%s" % (rev, urev), "unread": unread, "time": now_iso()})

    @app.route("/health")
    def health():
        try:
            get_db().execute("SELECT 1").fetchone()
            db_ok = "ok"
        except Exception:
            db_ok = "error"
        return jsonify({"status": "ok" if db_ok == "ok" else "degraded", "database": db_ok, "time": now_iso()})

    @app.route("/meta")
    def meta():
        db = get_db()
        locs = [r[0] for r in db.execute("SELECT DISTINCT location FROM tickets ORDER BY location")]
        return jsonify({
            "categories": CATEGORIES, "priorities": PRIORITIES, "statuses": STATUSES, "roles": ROLES,
            "departments": DEPARTMENTS, "sla_hours": SLA_HOURS,
            "locations": sorted(set(KNOWN_LOCATIONS + locs)),
            "photo": {"allowed": sorted(ALLOWED_PHOTO_TYPES), "max_bytes": MAX_PHOTO_BYTES},
        })

    # ---------------- auth ----------------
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
            raise ApiError(403, "This account is deactivated. Contact the administrator.")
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

    # ---------------- users (admin) ----------------
    @app.route("/users", methods=["GET"])
    @auth_required("admin")
    def list_users():
        db = get_db()
        role = request.args.get("role")
        q = "SELECT * FROM users"
        args = []
        if role:
            q += " WHERE role = ?"
            args.append(role)
        q += " ORDER BY role, name"
        return jsonify({"users": [public_user(r) for r in db.execute(q, args)]})

    @app.route("/users", methods=["POST"])
    @auth_required("admin")
    def create_user():
        name, email, password, role, dept = validate_account(body())
        with Tx() as tx:
            uid = insert_user(tx, name, email, password, role, dept)
        u = get_db().execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return jsonify({"user": public_user(u), "message": "User created"}), 201

    @app.route("/users/<int:uid>", methods=["PATCH"])
    @auth_required("admin")
    def update_user(uid):
        data = body()
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if not u:
            raise ApiError(404, "User not found")
        fields = {}
        if "active" in data:
            active = 1 if str(data["active"]).lower() in ("1", "true", "yes") else 0
            if uid == g.user["user_id"] and not active:
                raise ApiError(400, "You cannot deactivate your own account.")
            fields["active"] = active
        if "department" in data:
            dept = normalize_choice(data["department"], DEPARTMENTS)
            if not dept:
                raise ApiError(400, "Unknown department")
            fields["department"] = dept
        if "role" in data:
            role = normalize_choice(data["role"], ROLES)
            if not role:
                raise ApiError(400, "Role must be one of: %s" % ", ".join(ROLES))
            if uid == g.user["user_id"] and role != "admin":
                raise ApiError(400, "You cannot remove your own admin role.")
            if role != "technician" and u["role"] == "technician" and db.execute(
                    "SELECT COUNT(*) FROM tickets WHERE technician_id=? AND status IN ('Assigned','In Progress')", (uid,)).fetchone()[0]:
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

    @app.route("/technicians")
    @auth_required("admin")
    def technicians():
        db = get_db()
        rows = db.execute("""
            SELECT u.user_id, u.name, u.email, u.department, u.active,
              SUM(CASE WHEN t.status='Assigned' THEN 1 ELSE 0 END) AS assigned,
              SUM(CASE WHEN t.status='In Progress' THEN 1 ELSE 0 END) AS in_progress
            FROM users u LEFT JOIN tickets t ON t.technician_id = u.user_id
            WHERE u.role = 'technician' GROUP BY u.user_id ORDER BY u.active DESC, u.name""").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["assigned"] = d["assigned"] or 0
            d["in_progress"] = d["in_progress"] or 0
            d["active_load"] = d["assigned"] + d["in_progress"]
            out.append(d)
        return jsonify({"technicians": out})

    # ---------------- tickets ----------------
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

    @app.route("/tickets", methods=["POST"])
    @auth_required()
    def create_ticket():
        data = body()
        errors = {}
        title = (data.get("title") or "").strip()
        description = (data.get("description") or "").strip()
        location = re.sub(r"\s+", " ", (data.get("location") or "").strip())
        raw_cat, raw_pri = data.get("category"), data.get("priority")
        category = normalize_choice(raw_cat, CATEGORIES)
        priority = normalize_choice(raw_pri, PRIORITIES)
        dept_raw = (data.get("department") or "").strip()
        department = normalize_choice(dept_raw, DEPARTMENTS) if dept_raw else (g.user.get("department") or None)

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
        if dept_raw and not department:
            errors["department"] = "Unknown department '%s'" % dept_raw
        if errors:
            raise ApiError(400, "Validation failed: " + "; ".join(errors.values()), fields=errors)

        photo = request.files.get("photo")
        photo_data = None
        if photo is not None and photo.filename:
            photo_data = validate_photo(photo)  # rejects BEFORE anything is stored

        db = get_db()
        matches = find_similar(db, location, title, category)
        now = utcnow()
        saved_path = None
        try:
            with Tx() as tx:
                cur = tx.execute(
                    "INSERT INTO tickets(title, description, category, priority, location, location_key, department,"
                    " reporter_id, technician_id, status, created_at, updated_at, due_at)"
                    " VALUES (?,?,?,?,?,?,?,?,NULL,'Open',?,?,?)",
                    (title, description, category, priority, location, location_key(location), department,
                     g.user["user_id"], iso(now), iso(now), iso(now + timedelta(hours=SLA_HOURS[priority]))))
                tid = cur.lastrowid
                note = "Ticket created"
                if matches:
                    note += " (duplicate warning shown: %s)" % ", ".join(m["ticket_id"] for m in matches)
                add_history(tx, tid, g.user["user_id"], "created", None, "Open", note, iso(now))
                if photo_data:
                    _, saved_path = store_photo(tx, tid, photo.filename, *photo_data)
                    add_history(tx, tid, g.user["user_id"], "attachment", "Open", "Open",
                                "Photo attached: %s" % os.path.basename(photo.filename))
                notify(tx, admin_ids(tx), tid, "New %s ticket %s at %s: %s" % (priority, ticket_code(tid), location, title))
        except Exception:
            if saved_path and os.path.exists(saved_path):
                os.remove(saved_path)
            raise
        t = serialize(load_ticket(db, tid))
        resp = {"ticket_id": ticket_code(tid), "id": tid, "status": "Open",
                "message": "Ticket created successfully", "ticket": t}
        resp.update({k: v for k, v in duplicate_payload(matches).items() if k != "message"})
        if matches:
            resp["duplicate_message"] = duplicate_payload(matches)["message"]
        return jsonify(resp), 201

    @app.route("/tickets", methods=["GET"])
    @auth_required()
    def list_tickets():
        db = get_db()
        a = request.args
        where, args = [], []
        u = g.user
        # Row-level access control: what each role may see
        if u["role"] == "reporter":
            where.append("t.reporter_id = ?")
            args.append(u["user_id"])
        elif u["role"] == "technician":
            if a.get("scope") == "reported":
                where.append("t.reporter_id = ?")
            else:
                where.append("t.technician_id = ?")
            args.append(u["user_id"])
        elif a.get("scope") == "mine":
            where.append("t.reporter_id = ?")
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
        if a.get("technician_id"):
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
            "priority": "CASE t.priority WHEN 'Critical' THEN 0 WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, t.created_at",
            "due": "t.due_at ASC",
            "updated": "t.updated_at DESC",
        }.get(sort, "t.created_at DESC")
        rows = [serialize(r) for r in db.execute(sql + " ORDER BY " + order + " LIMIT 1000", args)]
        if a.get("overdue") in ("1", "true"):
            rows = [r for r in rows if r["overdue"]]
        return jsonify({"count": len(rows), "tickets": rows})

    @app.route("/tickets/<tid>", methods=["GET"])
    @auth_required()
    def get_ticket(tid):
        db = get_db()
        t = load_visible(db, tid)
        history = [dict(h) for h in db.execute(
            "SELECT h.*, u.name AS changed_by_name, u.role AS changed_by_role FROM ticket_history h"
            " JOIN users u ON u.user_id = h.changed_by WHERE h.ticket_id = ? ORDER BY h.history_id",
            (t["ticket_id"],))]
        atts = [dict(r) for r in db.execute(
            "SELECT attachment_id, file_name, file_type, file_size, uploaded_at FROM attachments WHERE ticket_id = ?",
            (t["ticket_id"],))]
        for a_ in atts:
            a_["url"] = "/attachments/%d" % a_["attachment_id"]
        res = [dict(r) for r in db.execute(
            "SELECT r.*, u.name AS technician_name FROM resolutions r JOIN users u ON u.user_id = r.technician_id"
            " WHERE r.ticket_id = ? ORDER BY r.resolution_id", (t["ticket_id"],))]
        d = serialize(t)
        d.update({"history": history, "attachments": atts, "resolutions": res,
                  "resolution": res[-1] if (res and t["status"] == "Resolved") else None})
        return jsonify(d)

    @app.route("/tickets/<tid>/assign", methods=["PATCH"])
    @auth_required("admin")
    def assign_ticket(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        tech_raw = data.get("technician_id")
        if tech_raw in (None, ""):
            raise ApiError(400, "technician_id is required", fields={"technician_id": "Required"})
        try:
            tech_id = int(tech_raw)
        except (TypeError, ValueError):
            raise ApiError(400, "technician_id must be a number")
        tech = db.execute("SELECT * FROM users WHERE user_id = ?", (tech_id,)).fetchone()
        if not tech:
            raise ApiError(404, "User %s not found" % tech_id)
        if tech["role"] != "technician":
            raise ApiError(400, "Cannot assign to %s: selected user's role is '%s', not 'technician'."
                           % (tech["name"], tech["role"]), fields={"technician_id": "Must be a Technician"})
        if not tech["active"]:
            raise ApiError(400, "Technician %s is inactive and cannot receive tickets." % tech["name"])
        if t["status"] != "Open":
            raise ApiError(409, "Only Open tickets can be assigned. %s is '%s'. Use reassign for active tickets."
                           % (ticket_code(t["ticket_id"]), t["status"]), current_status=t["status"])
        require_version(t, data)
        note = (data.get("note") or "").strip() or None
        with Tx() as tx:
            # Conditional update = only ONE concurrent assignment can win.
            cur = tx.execute(
                "UPDATE tickets SET technician_id = ?, status = 'Assigned', updated_at = ?, version = version + 1"
                " WHERE ticket_id = ? AND status = 'Open'", (tech_id, now_iso(), t["ticket_id"]))
            if cur.rowcount != 1:
                raise ApiError(409, "Ticket was assigned by someone else just now. Refresh and try again.")
            add_history(tx, t["ticket_id"], g.user["user_id"], "assigned", "Open", "Assigned",
                        "Assigned to %s" % tech["name"] + (" — %s" % note if note else ""))
            notify(tx, [tech_id], t["ticket_id"], "%s assigned to you: %s" % (ticket_code(t["ticket_id"]), t["title"]))
            notify(tx, [t["reporter_id"]], t["ticket_id"], "%s assigned to technician %s" % (ticket_code(t["ticket_id"]), tech["name"]))
        return jsonify({"message": "Ticket assigned to %s" % tech["name"],
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))})

    @app.route("/tickets/<tid>/reassign", methods=["PATCH"])
    @auth_required("admin")
    def reassign_ticket(tid):
        data = body()
        db = get_db()
        t = load_visible(db, tid)
        reason = (data.get("reason") or "").strip()
        if len(reason) < 3:
            raise ApiError(400, "A reason is required to reassign a ticket.", fields={"reason": "Required"})
        try:
            tech_id = int(data.get("technician_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "technician_id is required")
        tech = db.execute("SELECT * FROM users WHERE user_id = ?", (tech_id,)).fetchone()
        if not tech:
            raise ApiError(404, "User %s not found" % tech_id)
        if tech["role"] != "technician" or not tech["active"]:
            raise ApiError(400, "Selected user must be an active Technician.")
        if t["status"] not in ("Assigned", "In Progress"):
            raise ApiError(409, "Only Assigned / In Progress tickets can be reassigned (ticket is %s)." % t["status"])
        if t["technician_id"] == tech_id:
            raise ApiError(400, "Ticket is already assigned to %s." % tech["name"])
        require_version(t, data)
        old_tech = t["technician_id"]
        with Tx() as tx:
            cur = tx.execute(
                "UPDATE tickets SET technician_id = ?, status = 'Assigned', updated_at = ?, version = version + 1"
                " WHERE ticket_id = ? AND status = ? AND technician_id IS ?",
                (tech_id, now_iso(), t["ticket_id"], t["status"], old_tech))
            if cur.rowcount != 1:
                raise ApiError(409, "Ticket changed while reassigning. Refresh and try again.")
            add_history(tx, t["ticket_id"], g.user["user_id"], "returned", t["status"], "Open",
                        "Returned from %s. Reason: %s" % (t["technician_name"], reason))
            add_history(tx, t["ticket_id"], g.user["user_id"], "reassigned", "Open", "Assigned",
                        "Reassigned to %s" % tech["name"])
            notify(tx, [tech_id], t["ticket_id"], "%s reassigned to you: %s" % (ticket_code(t["ticket_id"]), t["title"]))
            notify(tx, [old_tech], t["ticket_id"], "%s was reassigned away from you. Reason: %s" % (ticket_code(t["ticket_id"]), reason))
        return jsonify({"message": "Ticket reassigned to %s" % tech["name"],
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))})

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
        is_admin = u["role"] == "admin"
        is_assigned_tech = u["role"] == "technician" and t["technician_id"] == u["user_id"]
        is_owner = t["reporter_id"] == u["user_id"]
        code = ticket_code(t["ticket_id"])

        if new == old:
            raise ApiError(409, "%s is already %s." % (code, old), current_status=old)
        if new == "Assigned":
            raise ApiError(409, "Use the assign endpoint (Admin) to move a ticket to Assigned.", current_status=old)

        if new == "In Progress":
            if old != "Assigned":
                raise ApiError(409, "Invalid transition %s → In Progress. Only Assigned tickets can be started." % old,
                               current_status=old)
            if not (is_assigned_tech or is_admin):
                raise ApiError(403, "Only the assigned technician (or an Admin override) can start work.")
            action = "started" if is_assigned_tech else "started (admin override)"
            hist_note = note or ("Work started" if is_assigned_tech else "Admin override: work started")
            extra_sql, extra_args = "", []
        elif new == "Resolved":
            if old != "In Progress":
                raise ApiError(409, "Invalid transition %s → Resolved. A ticket must be In Progress before it can be resolved." % old,
                               current_status=old)
            if not is_assigned_tech:
                raise ApiError(403, "Only the assigned technician can resolve this ticket.")
            if len(note) < 5:
                raise ApiError(400, "A resolution note (at least 5 characters) is required to resolve a ticket.",
                               fields={"note": "Resolution note required"})
            action, hist_note = "resolved", note
            extra_sql, extra_args = ", resolved_at = ?", [None]  # filled below
        elif new == "Open":
            if old in ("Assigned", "In Progress"):
                if not is_admin:
                    raise ApiError(403, "Only an Admin can return an active ticket to Open.")
                action = "returned"
            else:  # Resolved -> Open = reopen workflow
                if not (is_owner or is_admin):
                    raise ApiError(403, "Only the reporter or an Admin can reopen a resolved ticket.")
                action = "reopened"
            if len(note) < 3:
                raise ApiError(400, "A reason is required to %s a ticket." % ("return" if action == "returned" else "reopen"),
                               fields={"note": "Reason required"})
            hist_note = ("Returned to Open from %s. Reason: %s" % (t["technician_name"], note)
                         if action == "returned" else "Reopened — issue persists: %s" % note)
            extra_sql, extra_args = ", technician_id = NULL, resolved_at = NULL", []
        else:
            raise ApiError(409, "Invalid transition %s → %s." % (old, new), current_status=old)

        require_version(t, data)
        ts = now_iso()
        if new == "Resolved":
            extra_args = [ts]
        with Tx() as tx:
            cur = tx.execute(
                "UPDATE tickets SET status = ?, updated_at = ?, version = version + 1" + extra_sql +
                " WHERE ticket_id = ? AND status = ?",
                [new, ts] + extra_args + [t["ticket_id"], old])
            if cur.rowcount != 1:
                raise ApiError(409, "Ticket changed while updating. Refresh and try again.")
            add_history(tx, t["ticket_id"], u["user_id"], action, old, new, hist_note, ts)
            if new == "Resolved":
                tx.execute("INSERT INTO resolutions(ticket_id, technician_id, resolution_note, resolved_at) VALUES (?,?,?,?)",
                           (t["ticket_id"], u["user_id"], note, ts))
            msg = "%s is now %s" % (code, new) + (": %s" % note if new == "Resolved" else "")
            notify(tx, [t["reporter_id"], t["technician_id"]] + (admin_ids(tx) if action == "reopened" else []),
                   t["ticket_id"], msg)
        return jsonify({"message": "%s moved %s → %s" % (code, old, new),
                        "ticket": serialize(load_ticket(db, t["ticket_id"]))})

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
            notify(tx, [t["reporter_id"], t["technician_id"]], t["ticket_id"],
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
        if t["status"] != "Resolved":
            raise ApiError(409, "Feedback can only be given on Resolved tickets.")
        try:
            rating = int(data.get("rating"))
        except (TypeError, ValueError):
            rating = 0
        if rating < 1 or rating > 5:
            raise ApiError(400, "Rating must be 1-5")
        comment = (data.get("comment") or "").strip()[:500]
        with Tx() as tx:
            tx.execute("UPDATE tickets SET feedback_rating = ?, feedback_comment = ? WHERE ticket_id = ?",
                       (rating, comment, t["ticket_id"]))
            add_history(tx, t["ticket_id"], g.user["user_id"], "feedback", "Resolved", "Resolved",
                        "Rated %d/5" % rating + (": %s" % comment if comment else ""))
            notify(tx, [t["technician_id"]], t["ticket_id"], "%s feedback: %d/5" % (ticket_code(t["ticket_id"]), rating))
        return jsonify({"message": "Thanks for your feedback"}), 201

    @app.route("/tickets/<tid>/attachments", methods=["POST"])
    @auth_required()
    def upload_attachment(tid):
        db = get_db()
        t = load_visible(db, tid)
        fs = request.files.get("photo") or request.files.get("file")
        if fs is None or not fs.filename:
            raise ApiError(400, "No file uploaded. Send multipart field 'photo'.")
        n = db.execute("SELECT COUNT(*) FROM attachments WHERE ticket_id = ?", (t["ticket_id"],)).fetchone()[0]
        if n >= MAX_ATTACHMENTS_PER_TICKET:
            raise ApiError(400, "Maximum %d attachments per ticket." % MAX_ATTACHMENTS_PER_TICKET)
        data, ext, mime = validate_photo(fs)
        path = None
        try:
            with Tx() as tx:
                aid, path = store_photo(tx, t["ticket_id"], fs.filename, data, ext, mime)
                add_history(tx, t["ticket_id"], g.user["user_id"], "attachment", t["status"], t["status"],
                            "Photo attached: %s" % os.path.basename(fs.filename))
        except Exception:
            if path and os.path.exists(path):
                os.remove(path)
            raise
        return jsonify({"attachment_id": aid, "file_type": mime, "file_size": len(data),
                        "url": "/attachments/%d" % aid, "message": "Photo uploaded"}), 201

    @app.route("/attachments/<int:aid>")
    @auth_required()
    def get_attachment(aid):
        db = get_db()
        a = db.execute("SELECT * FROM attachments WHERE attachment_id = ?", (aid,)).fetchone()
        if not a:
            raise ApiError(404, "Attachment not found")
        load_visible(db, a["ticket_id"])  # access control on files too
        path = os.path.join(app.config["UPLOAD_DIR"], os.path.basename(a["file_path"]))
        if not os.path.exists(path):
            raise ApiError(404, "Attachment file missing")
        return send_file(path, mimetype=a["file_type"], download_name=a["file_name"])

    # ---------------- notifications ----------------
    @app.route("/notifications")
    @auth_required()
    def notifications():
        db = get_db()
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM notifications WHERE user_id = ? ORDER BY notification_id DESC LIMIT 30",
            (g.user["user_id"],))]
        unread = db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
                            (g.user["user_id"],)).fetchone()[0]
        for r in rows:
            r["ticket_code"] = ticket_code(r["ticket_id"]) if r["ticket_id"] else None
        return jsonify({"unread": unread, "notifications": rows})

    @app.route("/notifications/read", methods=["POST"])
    @auth_required()
    def notifications_read():
        with Tx() as tx:
            tx.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (g.user["user_id"],))
        return jsonify({"message": "ok"})

    # ---------------- dashboard ----------------
    @app.route("/dashboard/metrics")
    @auth_required("admin")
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
        by_dept = {}
        open_by_cat = {c: 0 for c in CATEGORIES}
        res_hours, met = [], 0
        ratings = []
        for t in rows:
            status_counts[t["status"]] += 1
            by_cat[t["category"]] += 1
            by_pri[t["priority"]] += 1
            by_dept[t["department"] or "Unspecified"] = by_dept.get(t["department"] or "Unspecified", 0) + 1
            if t["status"] != "Resolved":
                open_by_cat[t["category"]] += 1
            if t["resolution_hours"] is not None:
                res_hours.append(t["resolution_hours"])
                met += 1 if t["met_sla"] else 0
            if t["feedback_rating"]:
                ratings.append(t["feedback_rating"])
        unresolved = [t for t in rows if t["status"] != "Resolved"]
        overdue = sorted([t for t in unresolved if t["overdue"]], key=lambda t: t["due_at"])
        avg = round(sum(res_hours) / len(res_hours), 2) if res_hours else None

        # technician workload
        techs = []
        for r in db.execute("SELECT user_id, name, active FROM users WHERE role='technician' ORDER BY name"):
            mine = [t for t in rows if t["technician_id"] == r["user_id"]]
            mres = [t["resolution_hours"] for t in mine if t["resolution_hours"] is not None]
            techs.append({
                "user_id": r["user_id"], "name": r["name"], "active": r["active"],
                "assigned": sum(1 for t in mine if t["status"] == "Assigned"),
                "in_progress": sum(1 for t in mine if t["status"] == "In Progress"),
                "resolved": len(mres),
                "overdue": sum(1 for t in mine if t["overdue"]),
                "avg_resolution_hours": round(sum(mres) / len(mres), 2) if mres else None,
            })
        # daily volume, last 14 days
        today = utcnow().date()
        days = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
        created_per_day = {d: 0 for d in days}
        resolved_per_day = {d: 0 for d in days}
        for t in rows:
            if t["created_at"][:10] in created_per_day:
                created_per_day[t["created_at"][:10]] += 1
            if t["resolved_at"] and t["resolved_at"][:10] in resolved_per_day:
                resolved_per_day[t["resolved_at"][:10]] += 1
        # hot spots: locations with most unresolved tickets
        hot = {}
        for t in unresolved:
            hot[t["location"]] = hot.get(t["location"], 0) + 1
        hotspots = sorted([{"location": k, "open": v} for k, v in hot.items() if v > 1], key=lambda x: -x["open"])[:5]

        return jsonify({
            "total_tickets": len(rows),
            "open_count": len(unresolved),
            "unassigned_count": status_counts["Open"],
            "status_counts": status_counts,
            "resolved_count": status_counts["Resolved"],
            "overdue_count": len(overdue),
            "avg_resolution_hours": avg,
            "avg_resolution_time": fmt_duration(avg) if avg is not None else "—",
            "sla_compliance_pct": round(100.0 * met / len(res_hours), 1) if res_hours else None,
            "avg_feedback_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
            "by_category": by_cat, "open_by_category": open_by_cat,
            "by_priority": by_pri, "by_department": dict(sorted(by_dept.items(), key=lambda x: -x[1])),
            "technician_workload": techs,
            "daily": [{"date": d, "created": created_per_day[d], "resolved": resolved_per_day[d]} for d in days],
            "overdue_tickets": [{"ticket_id": t["ticket_code"], "id": t["id"], "title": t["title"],
                                 "priority": t["priority"], "status": t["status"], "location": t["location"],
                                 "technician_name": t["technician_name"], "due_at": t["due_at"]} for t in overdue[:8]],
            "hotspots": hotspots,
            "definitions": {
                "open_count": "Tickets not yet Resolved (status Open + Assigned + In Progress).",
                "avg_resolution_hours": "Mean of (resolved_at - created_at) in hours over tickets currently Resolved.",
                "overdue": "Unresolved ticket whose age exceeds its priority SLA (%s)." %
                           ", ".join("%s %dh" % (k, v) for k, v in SLA_HOURS.items()),
            },
        })

    return app


# --------------------------------------------------------------------------
# Demo seed data
# --------------------------------------------------------------------------
DEMO_USERS = [
    ("Dr. Priya Raman", "admin@campus.edu", "admin", "Administration", 1),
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
    admin, ravi, meena, arjun = ids["admin"], ids["ravi.tech"], ids["meena.tech"], ids["arjun.tech"]
    karthik, divya, nisha = ids["karthik"], ids["divya.staff"], ids["nisha"]

    def mk(title, desc, cat, pri, loc, dept, rep, created_h_ago, steps):
        created = now - timedelta(hours=created_h_ago)
        cur = conn.execute(
            "INSERT INTO tickets(title, description, category, priority, location, location_key, department, reporter_id,"
            " technician_id, status, created_at, updated_at, due_at) VALUES (?,?,?,?,?,?,?,?,NULL,'Open',?,?,?)",
            (title, desc, cat, pri, loc, location_key(loc), dept, rep, iso(created), iso(created),
             iso(created + timedelta(hours=SLA_HOURS[pri]))))
        tid = cur.lastrowid
        conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                     " VALUES (?,?,?,?,?,?,?)", (tid, rep, "created", None, "Open", "Ticket created", iso(created)))
        status, tech, last = "Open", None, created
        for kind, h_after, who, note in steps:
            at = created + timedelta(hours=h_after)
            last = at
            if kind == "assign":
                tech = who
                tname = conn.execute("SELECT name FROM users WHERE user_id=?", (who,)).fetchone()[0]
                conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                             " VALUES (?,?,?,?,?,?,?)", (tid, admin, "assigned", status, "Assigned", "Assigned to %s" % tname, iso(at)))
                status = "Assigned"
            elif kind == "start":
                conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                             " VALUES (?,?,?,?,?,?,?)", (tid, tech, "started", status, "In Progress", note or "Work started", iso(at)))
                status = "In Progress"
            elif kind == "note":
                conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                             " VALUES (?,?,?,?,?,?,?)", (tid, tech, "note", status, status, note, iso(at)))
            elif kind == "resolve":
                conn.execute("INSERT INTO ticket_history(ticket_id, changed_by, action, old_status, new_status, note, changed_at)"
                             " VALUES (?,?,?,?,?,?,?)", (tid, tech, "resolved", status, "Resolved", note, iso(at)))
                conn.execute("INSERT INTO resolutions(ticket_id, technician_id, resolution_note, resolved_at) VALUES (?,?,?,?)",
                             (tid, tech, note, iso(at)))
                status = "Resolved"
                conn.execute("UPDATE tickets SET resolved_at=? WHERE ticket_id=?", (iso(at), tid))
        conn.execute("UPDATE tickets SET status=?, technician_id=?, updated_at=? WHERE ticket_id=?",
                     (status, tech, iso(last), tid))
        return tid

    mk("Monitor flickering continuously", "The monitor at PC-12 flickers and goes black every few minutes.",
       "Hardware", "Medium", "CSE AI Lab - PC-12", "CSE (AI&ML)", nisha, 5, [])
    mk("Wi-Fi drops every 10 minutes", "Hostel B Wi-Fi disconnects repeatedly, cannot attend online classes.",
       "Network", "Critical", "Hostel Block B - Wi-Fi", "Hostel", karthik, 9, [])
    mk("Projector not detecting HDMI", "Seminar Hall A projector shows 'No signal' with laptops.",
       "Hardware", "High", "Seminar Hall A", "Administration", divya, 6,
       [("assign", 0.5, ravi, None)])
    mk("Python/Anaconda licence error", "Anaconda Navigator fails to launch with licence error on all lab PCs.",
       "Software", "High", "AI&DS Lab 1 - PC-05", "AI&DS", karthik, 20,
       [("assign", 1, meena, None), ("start", 2, None, "Checking installer image"),
        ("note", 4, None, "Reinstall scheduled after lab hours")])
    mk("Leaking AC unit", "Water dripping from the AC above Bench 4, near equipment.",
       "Facility", "High", "ECE Electronics Lab - Bench 4", "ECE", divya, 50,
       [("assign", 2, arjun, None), ("start", 5, None, None),
        ("resolve", 18, None, "Drain pipe was blocked; cleaned and re-sealed. Tested for 1 hour, no leak.")])
    mk("Keyboard keys not working", "Several keys (E, R, T) are dead on PC-20.",
       "Hardware", "Low", "IT Lab 3 - PC-20", "IT", nisha, 70,
       [("assign", 3, ravi, None), ("start", 20, None, None),
        ("resolve", 26, None, "Replaced keyboard with spare unit from store.")])
    mk("Server rack switch down", "Core switch in AI&DS Lab 2 rack unreachable, whole lab offline.",
       "Network", "Critical", "AI&DS Lab 2 - Server Rack", "AI&DS", karthik, 30,
       [("assign", 0.25, meena, None), ("start", 0.5, None, None),
        ("resolve", 3, None, "Faulty PSU in switch replaced; uplink restored and verified.")])
    mk("Library printer paper jam", "Printer on 1st floor jams on every page.",
       "Hardware", "Medium", "Library - 1st Floor", "Library", divya, 100,
       [("assign", 4, ravi, None), ("start", 30, None, None)])


# --------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="RTC Smart Campus Service Desk")
    ap.add_argument("--demo", action="store_true", help="load sample users + tickets into an EMPTY database")
    ap.add_argument("--reset", action="store_true", help="DELETE all data (asks for confirmation)")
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
    print("\n  RTC Service Desk running at http://127.0.0.1:%d" % args.port)
    print("  Data folder: %s\n" % os.path.dirname(os.path.abspath(app.config["DATABASE"])))
    try:
        if args.dev:
            raise ImportError
        from waitress import serve
        serve(app, host=args.host, port=args.port, threads=16)
    except ImportError:
        app.run(host=args.host, port=args.port, debug=False, threaded=True)
