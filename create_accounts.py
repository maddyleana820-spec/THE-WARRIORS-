"""Create the campus accounts listed in accounts.csv (safe to run again: existing emails are skipped).

    py create_accounts.py            (Windows)   /   python3 create_accounts.py

Columns: name,email,role,department,password
role = superadmin | manager | management | technician | reporter
       ("admin", "Service Manager", "Management Team", "student" are accepted too)
Put REAL email addresses in the file so "Forgot password" e-mails reach people.
accounts.csv contains passwords -> it is in .gitignore and must never be pushed to GitHub.
"""
import csv
import os
import sys

from werkzeug.security import generate_password_hash

import app as tracker

path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(tracker.BASE_DIR, "accounts.csv")
a = tracker.create_app()
a.init_db()
db = a.connect_db()
made = skipped = 0
with open(path, newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        email = row["email"].strip().lower()
        if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            skipped += 1
            continue
        role = tracker.normalize_role(row["role"])
        if not role or len(row["password"]) < tracker.MIN_PASSWORD:
            sys.exit("Bad row for %s (role must be one of %s; password >= 8 characters)"
                     % (email, ", ".join(tracker.ROLES)))
        db.execute("INSERT INTO users(name, email, password_hash, role, department, active, created_at) VALUES (?,?,?,?,?,1,?)",
                   (row["name"].strip(), email, generate_password_hash(row["password"]), role,
                    row["department"].strip() or None, tracker.now_iso()))
        made += 1
db.close()
print("Created %d account(s), skipped %d existing. Database: %s" % (made, skipped, a.config["DATABASE"]))
