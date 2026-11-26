# Rathinam Technical Campus — Smart Campus Service Desk
Report, assign, fix and track every IT, lab, network and facility issue on campus.

## Run on your computer
```bash
pip install -r requirements.txt
python app.py          # Windows: py app.py   (or double-click run.bat)
```
Open **http://127.0.0.1:5000**.
Hosted link  **https://lunarwanderer.pythonanywhere.com/

- **Accounts:** run `py create_accounts.py` once to load the 25 accounts from `accounts.csv` (1 admin, 5 staff technicians, 19 students). With no accounts at all, the first visit asks you to create the administrator.
- **Forgot password:** emails a reset link. Set this up by copying `.env.example` to `.env` (see DEPLOY.md).
- **Then:**
  - Students and staff click **Create account** to sign up.
  - The admin adds technicians under **Users & Technicians**.
- **Data:** stored in the `data/` folder and kept across restarts.
- **Official logo:** save the file as `static/logo.png`.

| Command | What it does |
|---|---|
| `python -m pytest -v` | Runs all automated tests (uses a temporary database; your data is untouched) |
| `python app.py --demo` | Loads sample users and tickets into an **empty** database, for practice only. Sample password: `demo123` |
| `python app.py --reset` | Permanently deletes all data (asks you to type DELETE) |

## Features
- **Accounts:** first-run admin setup, self sign-up for students and staff (reporters), admin-created technicians and admins, change and reset password, login lockout after 5 failed attempts.
- **Ticket workflow:** tickets with category, priority, location and photo evidence; live duplicate warning; Open → Assigned → In Progress → Resolved enforced on the server; reassign, return and reopen with a recorded reason.
- **Real time:** every open screen updates within about 4 seconds when anyone creates or changes a ticket. Notification bell included.
- **Admin dashboard:** open count, average resolution time, SLA and overdue tracking, charts, technician workload.

## Deploy
See **DEPLOY.md** for GitHub, PythonAnywhere (free, persistent) and Render/Railway steps. Full report: **REPORT.md**.
