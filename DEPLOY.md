# Deploying the RTC Service Desk

## Upgrading your live site to version 2 (December 2026)
Your users, tickets and photos are kept. On the first start, v2 **saves a backup copy** of the database next to it (`campus_tracker.before-v2-<date>.db`) and then upgrades it:
- The old **admin** becomes the **Super Admin**.
- Categories are mapped: Hardware and Software become IT / Computers, Network becomes Network / Wi-Fi, and Facility becomes Other.
- **Critical** priority becomes **High**.
- Open tickets keep their current status.

Steps on PythonAnywhere:
1. Upload the new code. If you used GitHub: commit and push on your laptop, then in the PythonAnywhere **Bash** console run `cd rtc-service-desk && git pull`. Otherwise upload the changed files with the **Files** tab.
2. In the same console: `pip3 install --user cryptography` (it is usually already installed; this just makes sure).
3. Upload the new `accounts.csv`, then run `python3 create_accounts.py`. Existing accounts are skipped, and the **Service Manager** and **Management Team** logins are added. You can also create them on the **Users & Roles** page.
4. **Web** tab, then **Reload**.
5. **Scheduled task (recommended):** on the **Tasks** tab, add a daily task at 06:00: `cd /home/<username>/rtc-service-desk && python3 app.py --run-jobs`.
   - The app also runs these checks by itself every minute while someone has it open.
   - The task makes sure scheduled maintenance and escalations happen even when nobody is online.

**Phone app:** open the site on a phone in Chrome, then choose **⋮ → Install app** (on iPhone: **Share → Add to Home Screen**). Inside the app, use **Phone app → Turn on phone alerts**.
- Push notifications on Android/Chrome go through Google's push service, which free PythonAnywhere accounts can normally reach.
- If alerts never arrive on a free account, the in-app alarm and the e-mails still work.

## 1. Accounts and e-mail (one time)
1. **Accounts:** edit `accounts.csv`. Replace the `@rtc-campus.in` addresses with each person's **real email** so password-reset mails reach them. Then run `py create_accounts.py`. Running it again is safe: existing accounts are skipped.
2. **E-mail:** copy `.env.example` to `.env` and fill in a Gmail address plus a Gmail **App Password** (instructions inside the file). Restart the app.
   - Without `.env`, "Forgot password" still works, but the reset link is printed in the server window instead of being emailed.
   - The Super Admin can always reset any password from **Users & Roles**.
3. **Logo:** the official logo is at `static/logo.png`.

`accounts.csv` and `.env` contain passwords. Both are in `.gitignore`, so they are never pushed to GitHub.

## 2. Push to GitHub
```bash
cd campus-tracker
git init
git add .
git commit -m "RTC Smart Campus Service Desk"
git branch -M main
git remote add origin https://github.com/<your-username>/rtc-service-desk.git
git push -u origin main
```
`.gitignore` already excludes the `data/` folder (database + uploaded photos), so student data never goes to GitHub.

## 3a. Host on PythonAnywhere (free, keeps your data)
1. Create a free **Beginner** account at pythonanywhere.com. Your site will be `https://<username>.pythonanywhere.com`.
2. **Consoles → Bash**, then run:
   ```bash
   git clone https://github.com/<your-username>/rtc-service-desk.git
   cd rtc-service-desk
   pip3 install --user flask
   python3 create_accounts.py     # after uploading accounts.csv via the Files tab
   ```
3. **Web → Add a new web app → Manual configuration → Python 3.10+**.
4. In the **Code** section, set Source code to `/home/<username>/rtc-service-desk`.
5. Open the **WSGI configuration file** link, delete everything in it, and paste:
   ```python
   import sys, os
   path = '/home/<username>/rtc-service-desk'
   if path not in sys.path:
       sys.path.insert(0, path)
   os.environ['DATA_DIR'] = path + '/data'
   # os.environ['ALLOWED_EMAIL_DOMAIN'] = 'yourcollege.edu'   # optional: only campus emails can sign up
   # E-mail: upload your .env file into the project folder (Files tab); it is read automatically.
   # Set APP_BASE_URL=https://<username>.pythonanywhere.com in it so reset links point to the live site.
   from wsgi import app as application
   ```
6. **Static files:** URL `/static/`, Directory `/home/<username>/rtc-service-desk/static`.
7. Click **Reload**. Open your site and create the Super Admin account (first-run setup).

To update after new commits: open the Bash console, run `cd rtc-service-desk && git pull`, then click **Reload**. Your data in `data/` is kept.
Free web apps must be renewed by clicking "Run until 1 month from today" on the Web tab.

## 3b. Host on Render / Railway / any Linux server
- Start command: `gunicorn wsgi:app --workers 2 --threads 8 --bind 0.0.0.0:$PORT` (already in `Procfile`).
- **Attach a persistent disk/volume** and set `DATA_DIR` to its mount path (e.g. `/var/data`). Without a persistent disk these platforms wipe files on every redeploy, which would delete your users and tickets.

## Environment variables
| Variable | Default | Meaning |
|---|---|---|
| `DATA_DIR` | `./data` | Where the database and photos are stored. Must be persistent. |
| `PORT` | `5000` | Port (local / Render / Railway) |
| `ALLOW_SIGNUP` | `1` | `0` = only the Super Admin can create accounts |
| `ALLOWED_EMAIL_DOMAIN` | *(none)* | e.g. `rathinam.in`. Only these emails can self-register. |
| `ESCALATE_HOURS` | `12` | Hours a ticket can wait for the Service Manager before the Super Admin is alerted |
| `TZ_OFFSET_MINUTES` | `330` | Time zone for "today", schedules and monthly reports (India = 330) |

## Backups
Everything lives in `DATA_DIR`: `campus_tracker.db` plus the `uploads/` folder. Copy that folder to back up.
