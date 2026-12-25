# Rathinam Technical Campus — RTC Service Desk (v2)
Report, inspect, approve, cost, repair and verify every electrical, plumbing, carpentry, AC, IT and network problem on campus.
Built by **THE WARRIORS** (Levin E, S Leana Gowri Shankar, Kishothdaman C) for IT HAPPENS @ RAALE #15.

## Run on your computer
```bash
pip install -r requirements.txt
python app.py          # Windows: py app.py   (or double-click run.bat)
```
Open **http://127.0.0.1:5000**.

- **Accounts:** run `py create_accounts.py` once. It loads the 27 accounts in `accounts.csv`:
  - 1 Super Admin, 1 Service Manager, 1 Management Team account
  - 5 technicians and 19 students
  - With no accounts at all, the first visit asks you to create the Super Admin instead.
- **E-mail:** copy `.env.example` to `.env` and fill in a Gmail App Password (see DEPLOY.md).
- **Data:** everything is kept in the `data/` folder across restarts.
- **Upgrading from v1:** just start v2. The database is upgraded automatically and a backup copy is saved first.

| Command | What it does |
|---|---|
| `python -m pytest -v` | Runs the 58 automated tests (on a temporary database; your data is untouched) |
| `python app.py --demo` | Sample users and tickets in an **empty** database, for practice. Password: `demo123` |
| `python app.py --run-jobs` | Runs scheduled maintenance, escalation and overdue checks once (for a daily scheduled task) |
| `python app.py --reset` | Permanently deletes all data (asks you to type DELETE) |

## Who does what
| Role | Can do |
|---|---|
| **Student / Staff** | Report issues (photo + GPS required), join an existing ticket with **Me too**, edit or cancel own ticket before the inspection, confirm the fix |
| **Technician** | Inspect and send an inspection report, start work after approval, upload a fix photo, switch Available / Off shift / On leave. Never sees prices |
| **Service Manager** | Assign and reassign, approve inspections and quotations, edit, cancel, merge and undo merges, mark false emergencies, schedule maintenance, manage equipment |
| **Management Team** | Prepare quotations (materials + labour), set the monthly budget, see the spending report and equipment repair costs |
| **Super Admin** | Everything above, plus accounts and roles, and permanently deleting spam or test tickets |

## Workflow
**Open → Assigned → Pending Approval → Awaiting Quotation → Quote Review → Approved → In Progress → Fixed (Awaiting Verification) → Resolved**

1. The student reports the problem. It is auto-assigned to the nearest **available** technician.
2. The technician visits and sends an **inspection report**: findings, materials needed, optional photo and an optional rough cost.
3. The **Service Manager** approves it, or sends it back to the technician.
4. The **Management Team** prepares a line-by-line **quotation** for materials and labour.
5. The **Service Manager** approves the cost, or sends it back.
6. The technician starts the work, fixes it and uploads a proof photo.
7. Only the person who reported it can confirm the fix and close the ticket.

**Response-time targets:** High 8 h, Medium 24 h, Low 72 h. The clock **pauses** while a ticket waits for approvals or a quotation.

## Features
- **Trade categories:** Electrical, Plumbing, Carpentry, Civil / Masonry, Painting, Air Conditioning, IT / Computers, Network / Wi-Fi, Housekeeping / Cleaning, Other.
- **Emergency button:**
  - Before sending, the reporter must read the terms (scrolling to the end), tick to accept them, then type `EMERGENCY` to confirm.
  - Sending skips all approvals. It immediately alerts the Super Admin, Service Manager, Management Team and the nearest technician by red alarm banner with sound, e-mail and phone push.
  - The ticket shows who has seen the alert.
  - Each person can raise one emergency per hour.
  - The Service Manager can mark a report as "not an emergency". That is recorded on the reporter's account.
- **Duplicates:**
  - If an open ticket exists for the same room and category, the student is asked "Is this your problem?". **Me too (+1)** joins that ticket instead of creating a new one.
  - At 3 affected people the priority goes up one level, and again at 6.
  - The Service Manager, or the technician on the ticket, can **merge** duplicates (photos, reporters and description move to the original) and **undo** a merge.
- **Edit, cancel, delete:**
  - Every edit is logged with what changed and why.
  - Cancelled tickets can be restored.
  - Only the Super Admin can permanently delete a ticket, by typing DELETE. A deleted-tickets log is kept.
- **Equipment history:**
  - Register projectors, ACs, water coolers and other equipment by room.
  - Each item shows its repair count and approved repair cost.
  - The app suggests **"Consider replacing"** after 4 repairs in 6 months, or when repairs reach 50% of the purchase price.
- **Scheduled maintenance:**
  - Recurring jobs (for example AC servicing every 3 months) create tickets automatically.
  - These tickets are pre-approved by the Service Manager and go straight to the chosen technician.
  - No duplicate is made while the previous one is still open.
- **Technician availability:** Off shift and On leave technicians are skipped by auto-assign. Off-shift technicians are called in only for emergencies.
- **Escalation:** a ticket waiting more than 12 h for the Service Manager alerts the Super Admin. Overdue tickets alert the Service Manager.
- **Spending report:**
  - Approved costs by month, category and block, with a materials/labour split and a 6-month trend.
  - Compares against the monthly budget.
  - Exports to CSV or prints as PDF.
- **Installable phone app (PWA):** home-screen icon, full-screen app, offline start screen, and push notifications even when the app is closed.
- **Kept from v1:**
  - Official campus room list (172 rooms) and room QR links (`/?location=A305`)
  - Google Maps directions to the problem
  - Ticket chat and live updates every 4 seconds
  - CSV export, printable report and e-mail alerts
  - Forgot password, login lockout, append-only history, and photo checks on file type, content and size

## Deploy
See **DEPLOY.md**, including the **"Upgrading your live site to version 2"** section.
