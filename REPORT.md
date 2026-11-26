# REPORT — Smart Campus & Lab Resource Issue Tracker
**IT HAPPENS @ RAALE #15 · Rathinam Technical Campus · 26 Nov 2026**

Team: `<Member 1>` · `<Member 2>` · `<Member 3>`  *(fill in names)*

---

## 1. What we built
A central web application where students and staff report campus, IT and lab problems, admins assign technicians, technicians fix and record resolutions, and admins track service performance.

**Architecture:**

```
Browser (single-page HTML/CSS/JS, role-aware views)
        │  JSON over HTTP, Bearer token
        ▼
Flask API (app.py) ── authenticate user + check role on EVERY route
        │             validate fields / category / priority / photo (ext + MIME + magic bytes + size)
        │             detect similar open tickets at same location
        │             enforce status pipeline + permissions (conditional UPDATE + transaction)
        │             calculate dashboard metrics, SLA, notifications
        ▼
SQLite (campus_tracker.db, WAL mode) + local /uploads folder (access-controlled)
```

**Working features (all demonstrated in `evidence/` screenshots):**
- Login with role-based navigation (Reporter / Technician / Admin), one-click demo accounts.
- Ticket creation with title, description, category, priority, department, location (with suggestions) and an optional photo (drag & drop, preview, real upload progress bar).
- **Live duplicate warning** while typing the location. It shows matching open tickets with their IDs, status and reasons. Tickets are never merged silently.
- Status pipeline **Open → Assigned → In Progress → Resolved**, enforced on the server.
- Admin assign / reassign / return-to-Open (reason required), admin "start work" override.
- Technician queue, "Start work", progress notes, resolution with a mandatory note.
- Full **append-only history / audit log** per ticket. The database blocks UPDATE/DELETE on history with triggers.
- Admin dashboard: open count, avg resolution time, overdue count, SLA compliance, status donut, category/priority/department charts, 14-day volume, technician workload, overdue list, location hotspots. Can be filtered by department, priority, category and date.
- Filters on every list: status, priority, category, department, technician / unassigned, date range, overdue only, keyword / ticket-ID search, sort.

**Production features:** official Rathinam logo, email password reset (single-use 30-minute links, no account enumeration, rate-limited), first-run admin setup, self sign-up (reporter only, optional campus email domain), password change/reset, login lockout, persistent `DATA_DIR`, real-time screen updates, waitress/gunicorn production server, deployment guide (DEPLOY.md).

**Stretch goals implemented:** SLA countdown and overdue flag · technician workload view · search by ID/location/keyword · audit log · dashboard charts · reopen workflow · reporter rating and feedback · in-app notifications (bell) · QR deep link (`/?location=IT Lab 3 - PC-07` auto-fills location) · user management (add, activate/deactivate) · optimistic locking (`version`).

## 2. Roles and permissions (enforced server-side in `auth_required()` + per-transition checks)
| Capability | Reporter | Technician | Admin |
|---|---|---|---|
| Create ticket, attach photo | ✅ own | ✅ | ✅ |
| View tickets | own only | currently assigned to them (+ ones they reported) | all |
| Assign / reassign / return to Open | ❌ 403 | ❌ 403 | ✅ |
| Assigned → In Progress | ❌ | ✅ assigned tech only | ✅ override (logged) |
| In Progress → Resolved (note required) | ❌ | ✅ assigned tech only | ❌ |
| Reopen Resolved ticket | ✅ own | ❌ | ✅ |
| Add progress note | own ticket | assigned ticket | ✅ |
| Feedback / rating | own resolved ticket | ❌ | ❌ |
| Dashboard metrics, users, technicians | ❌ 403 | ❌ 403 | ✅ |
| Download a photo | only if they may view the ticket | same | ✅ |

Hiding buttons in the UI is only for convenience. Every rule is checked again by the API (see T6, X2).

## 3. Data model
| Entity | Key fields | Notes |
|---|---|---|
| **users** | user_id PK, name, email UNIQUE (case-insensitive), password_hash, role ∈ {reporter, technician, admin}, department, active | Inactive users cannot log in or receive tickets |
| **sessions** | token PK, user_id FK, expires_at | Random 256-bit bearer token, 12 h expiry |
| **tickets** | ticket_id PK (shown as `TKT-n`), title, description, category ∈ {Hardware, Software, Network, Facility}, priority ∈ {Low, Medium, High, Critical}, location, location_key, department, reporter_id FK, technician_id FK, status ∈ {Open, Assigned, In Progress, Resolved}, created_at, updated_at, due_at, resolved_at, version, feedback_rating/comment | CHECK constraints on category/priority/status |
| **attachments** | attachment_id, ticket_id FK, file_name, file_type, file_path (random UUID name), file_size, uploaded_by, uploaded_at | |
| **ticket_history** | history_id, ticket_id FK, changed_by FK, action, old_status, new_status, note, changed_at | **Append-only** (DB triggers) |
| **resolutions** | resolution_id, ticket_id FK, technician_id FK, resolution_note, resolved_at | Required when Resolved; kept after reopen |
| **notifications** | notification_id, user_id, ticket_id, message, is_read, created_at | In-app alerts |

Relationships: a user reports many tickets. A technician is assigned many tickets. A ticket has many history rows, attachments and resolutions.
All timestamps are stored in UTC ISO-8601 (`2026-11-26T12:30:00Z`). The browser shows them in local time (IST).

## 4. Ticket workflow
1. **Create:** the server validates the reporter's token, the required fields, category and priority values (case-insensitive, normalised), department, and the photo. It sets `status=Open`, `created_at=now`, `due_at=now+SLA`, and saves the ticket, the history row and the attachment in **one transaction**. If any step fails, nothing is stored and the uploaded file is deleted.
2. **Duplicate warning:** while the user types, the form calls `GET /tickets/duplicate-check`. The location is normalised (`"cse ai lab pc 12"` = `"CSE AI Lab - PC-12"`) and compared against **unresolved** tickets.
   - Exact location match = strong warning. The same area (one location is a prefix of the other, e.g. `CSE AI Lab` vs `CSE AI Lab - PC-12`) = weaker warning.
   - The score increases for the same category and for similar title words.
   - The user can still submit. The response of `POST /tickets` also carries `duplicate_warning` and `matches`, and the history notes which duplicates were shown.
3. **Assign (Admin):** the selected user must exist, have role `technician` and be active, and the ticket must be `Open`. The update is a conditional `UPDATE … WHERE status='Open'` inside `BEGIN IMMEDIATE`. If two admins click at the same time, only one row update succeeds; the other gets **409** with no extra history (T14).
4. **Start work:** Assigned → In Progress, by the assigned technician (or an admin override, which is labelled in the history).
5. **Resolve:** In Progress → Resolved, by the assigned technician, with a **resolution note of at least 5 characters**. This sets `resolved_at` and inserts a `resolutions` row.
6. **Return / reassign (Admin):** Assigned or In Progress → Open (reason required, technician cleared), or an atomic reassign that writes two history rows: `returned` + `reassigned`.
7. **Reopen:** the reporter or an admin can move Resolved → Open with a reason; an admin must then assign it again.
Any other transition (e.g. Open → Resolved) returns **409**. An unknown status value returns **400**.

## 5. Dashboard metrics — exact definitions
- **Open-ticket count** = number of tickets whose status ≠ `Resolved` (Open + Assigned + In Progress). The breakdown is shown as well, with **Unassigned** = status `Open`.
- **Average resolution time** = mean of `(resolved_at − created_at)` in hours, over tickets that are **currently Resolved**. It is computed in Python from the stored UTC timestamps and shown as hours and as `Xd Yh Zm`.
- **Overdue** = unresolved ticket where `now > created_at + SLA(priority)`. SLA targets: Critical 4 h, High 24 h, Medium 72 h, Low 168 h.
- **SLA compliance** = % of resolved tickets with `resolved_at ≤ due_at`.
- All metrics respect the department / priority / category / date filters. T12 checks them against known data (2 h + 6 h ⇒ 4.0 h).

## 6. Methods and decisions
- **Stack:** Python 3 + Flask + SQLite. The only dependency is Flask: it starts in seconds, every team member can run it, and SQLite transactions are enough for T14.
- **Frontend:** a single `static/index.html` with vanilla JS and no CDN, so it works on campus Wi-Fi without internet. Charts are pure CSS (conic-gradient donut, bars).
- **Validation:** server-side first. The client checks only give faster feedback.
- **Photos:** validated by extension allow-list, declared MIME type, **magic bytes** (a renamed `.exe` → `.png` is rejected) and a 5 MB limit. There is also a 6 MB request cap (413). Files are stored under random UUID names and served only through an access-checked endpoint.
- **Concurrency:** `BEGIN IMMEDIATE` + conditional updates (`WHERE status = <expected>`) + optional `version` field for optimistic locking.
- **Rejected alternatives:**
  - FastAPI + React: more setup, and needs a build step plus internet for npm.
  - Auto-merging duplicates: the handout says warn, don't merge.
  - JWT: an opaque DB session token is easier to revoke (logout and deactivation take effect immediately).
  - Storing photos in the DB: it makes the DB large.

## 7. Results — executed tests (`python -m pytest -v`, full log in `evidence/test_results.txt`)
**34 / 34 passed** (26 handout + security tests, 8 production tests P1–P8). None of the results below are claimed without being run.

| # | Test | Input | Expected | Observed | Result |
|---|---|---|---|---|---|
| T1 | Valid ticket | Reporter POST complete Hardware ticket | 201, unique `TKT-n`, Open, history row | 201 `TKT-1`, status Open, history `created`; second ticket gets a different ID | ✅ PASS |
| T2 | Missing fields | POST without title / category / location / description / priority (5 cases) | 400 + field message, nothing saved | 400, `fields.<name>` set, ticket count 0 | ✅ PASS |
| T3 | Invalid category | category="Plumbing", priority="Urgent!!" | 400, nothing saved | 400 "Invalid category 'Plumbing'…", count 0 | ✅ PASS |
| T4 | Photo validation | `.exe`; fake `.png` with text bytes; 5 MB+ PNG; 7 MB PNG | Rejected, no file stored | 400, 400 "not a valid image", 400 "too large", 413; uploads dir empty; a valid PNG is accepted and another reporter gets 403 on it | ✅ PASS |
| T5 | Duplicate warning | Second ticket at "cse ai lab pc 12" | Warning + matching IDs, not merged | `duplicate_warning: true`, `matches: ["TKT-1"]`, new ticket created separately; resolved tickets not flagged (T5b) | ✅ PASS |
| T6 | Role access | Reporter / Technician / no token call assign | 403 / 403 / 401, ticket unchanged | 403, 403, 401; status Open, 1 history row | ✅ PASS |
| T7 | Valid assignment | Admin assigns to Ravi (technician) | Assigned, technician linked, history | status Assigned, technician_name "Ravi Kumar", history Open→Assigned; other tech gets 403; re-assign gives 409 | ✅ PASS |
| T8 | Invalid technician | Assign to reporter; inactive tech; id 99999 | Rejected | 400 "role is 'reporter', not 'technician'", 400 inactive, 404 | ✅ PASS |
| T9 | Status transition | Assigned tech starts work | In Progress + history | 200; history Open→Assigned→In Progress; other tech / reporter get 403 | ✅ PASS |
| T10 | Invalid transition | Open→Resolved, Open→In Progress, →Assigned, "Closed" | Rejected | 409, 409, 409, 400; still Open, 1 history row | ✅ PASS |
| T11 | Resolution note | Resolve with no note / blank note | Rejected, stays In Progress | 400 ×2, resolved_at null; with a note → Resolved + resolution record | ✅ PASS |
| T12 | Metrics | 4 tickets, 2 resolved with durations 2 h and 6 h | open=2, avg=4.0 h | open_count 2, avg_resolution_hours 4.0, "4h"; non-admins get 403 | ✅ PASS |
| T13 | Unknown ID | GET/PATCH `TKT-99999`, `not-a-ticket` | Safe 404 | 404 JSON "not found", no crash | ✅ PASS |
| T14 | Concurrent update | 8 threads assign the same Open ticket at once | Exactly one commits | 1 × 200, 7 × 409, exactly 1 `assigned` history row | ✅ PASS |
| X1 | Login rules | wrong password, unknown user, empty, inactive user, forged token | 401/401/400/403/401 | as expected | ✅ PASS |
| X2 | Reporter privacy | Divya opens Karthik's ticket / adds note | 403 | 403; lists show own tickets only | ✅ PASS |
| X3 | Return & reassign | Return without reason; reassign Ravi→Meena | 400; history kept | 400; history `created, assigned, started, returned, reassigned, returned` | ✅ PASS |
| X4 | Append-only history | Direct SQL UPDATE/DELETE on history | DB refuses | trigger aborts both | ✅ PASS |
| X5 | Reopen & feedback | Rate 5★, tech tries reopen, reporter reopens | 201, 403, 200 | as expected; technician cleared | ✅ PASS |
| X6 | Filters | department, priority, multi-priority, search, bad filter, date range | correct counts | as expected; bad filter → 400 | ✅ PASS |
| X7 | Health | GET /health | ok | `{"status":"ok","database":"ok"}` | ✅ PASS |
| P1 | First-run setup | sign-up before setup; weak password; setup twice | 409; 400; 2nd setup 409 | as expected; admin can log in | ✅ PASS |
| P2 | Sign-up + persistence | register with role=admin; duplicate email; restart app | reporter only; 409; login works after restart | as expected | ✅ PASS |
| P3 | Email domain / sign-up off | gmail.com when domain is rathinam.in; sign-up disabled | 400; 403 | as expected | ✅ PASS |
| P4 | Passwords | wrong current pw; change; admin reset; technician tries reset | 400; 200; 200 + old sessions revoked; 403 | as expected | ✅ PASS |
| P5 | Brute-force lockout | 5 wrong passwords then the right one | 429 | 429 | ✅ PASS |
| P6 | Real-time feed | /sync before and after a new ticket | revision changes; 401 without login | as expected | ✅ PASS |
| P8 | Forgot / reset password | unknown email; real email; short pw; forged token; valid token twice | generic 200; link issued; 400; 400; 200 then 400 (single use) | as expected; login works with new password | ✅ PASS |
| P7 | Admin user management | create technician; missing password; promote; demote self | 201; 400; 200; 400 | as expected | ✅ PASS |

**UI evidence (headless Chrome run of the judges' demo script, `evidence/*.png`):**
reporter form with duplicate warning (2) → ticket created (3) → admin dashboard (5) → admin assigns (7) → technician queue (8) → start + resolve with note (9) → reporter's view (10) → dashboard updated (11) → QR auto-fill (13). Forbidden action from the browser: reporter `PATCH /tickets/1/assign` → `403 {"error":"Forbidden: this action requires role admin (you are reporter)."}`.

## 8. Team work *(edit to match your team)*
| Member | Owned component |
|---|---|
| Member 1 | Backend API, data model, status rules, concurrency |
| Member 2 | Frontend views (reporter form, technician queue, admin dashboard) |
| Member 3 | Tests T1–T14, evidence, REPORT.md, demo script |

Planned vs actual: the skeleton, CRUD and assignment were done on plan. The dashboard and stretch goals were added only after the core workflow tests passed.
**Dead end:** we first tried checking duplicates with an exact string compare on location. "CSE AI Lab PC-12" and "cse ai lab - pc 12" were treated as different places, so we switched to a normalised `location_key` (lowercase, alphanumerics only) plus a same-area prefix match.

## 9. Limitations and next steps
- Passwords are hashed, but there is no password reset and no rate-limiting on login → add lockout after N failures and an email reset.
- SQLite with a single writer is fine for a campus pilot. For many concurrent users → PostgreSQL with `SELECT … FOR UPDATE`.
- Duplicate detection is rule-based (location + category + word overlap) → use TF-IDF / embeddings for better semantic matching.
- Real-time updates use 4-second polling of `/sync`, which is simple and works on any host → WebSockets/SSE for instant push at scale.
- Notifications are in-app only → add email / push through a queue (SMTP or FCM).
- QR support is a deep link. We don't yet generate printable QR sheets → add a `qrcode` export per lab.
- Date-range filters use UTC calendar days → convert to IST boundaries.
- No pagination beyond 1000 rows → add cursor pagination.

## 10. How to run
Requirements: Python 3.8+.
```bash
pip install -r requirements.txt        # flask (+ pytest for tests)
python app.py                          # http://127.0.0.1:5000  (data kept in ./data)
python app.py --demo                   # optional sample data in an EMPTY database
python -m pytest -v                    # run all tests (uses a temporary DB)
```
Windows: double-click `run.bat`. Linux/macOS: `./run.sh`.

The first visit asks you to create the administrator account. Students and staff sign up from the login page; the admin creates technicians. `python app.py --demo` loads the sample accounts below into an empty database (password `demo123`), for practice only:
| Role | Email |
|---|---|
| Admin | admin@campus.edu |
| Technician | ravi.tech@campus.edu, meena.tech@campus.edu, arjun.tech@campus.edu |
| Technician (inactive) | old.tech@campus.edu |
| Reporter (student) | karthik@student.campus.edu, nisha@student.campus.edu |
| Reporter (staff) | divya.staff@campus.edu |

**API routes (actual):** `POST /auth/login`, `POST /auth/logout`, `GET /auth/me`, `POST /tickets`, `GET /tickets`, `GET /tickets/{id}`, `PATCH /tickets/{id}/assign`, `PATCH /tickets/{id}/reassign`, `PATCH /tickets/{id}/status`, `POST /tickets/{id}/notes`, `POST /tickets/{id}/attachments`, `POST /tickets/{id}/feedback`, `GET /attachments/{id}`, `GET /tickets/duplicate-check`, `GET /dashboard/metrics`, `GET /users`, `POST /users`, `PATCH /users/{id}`, `GET /technicians`, `GET /notifications`, `POST /notifications/read`, `GET /meta`, `GET /health`.
`{id}` accepts `TKT-12` or `12`. Status codes: 201 create, 200 OK, 400 invalid input, 401 unauthenticated, 403 forbidden, 404 missing, 409 conflicting/invalid transition, 413 upload too large.
