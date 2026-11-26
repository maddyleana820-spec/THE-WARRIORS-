# Deploying the RTC Service Desk

## 1. Accounts and e-mail (one time)
1. **Accounts:** edit `accounts.csv`. Replace the `@rtc-campus.in` addresses with each person's **real email** so password-reset mails reach them. Then run `py create_accounts.py`. Running it again is safe: existing accounts are skipped.
2. **E-mail:** copy `.env.example` to `.env` and fill in a Gmail address plus a Gmail **App Password** (instructions inside the file). Restart the app.
   - Without `.env`, "Forgot password" still works, but the reset link is printed in the server window instead of being emailed.
   - Admins can always reset any password from **Users & Technicians**.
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
7. Click **Reload**. Open your site and create the administrator account (first-run setup).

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
| `ALLOW_SIGNUP` | `1` | `0` = only admins can create accounts |
| `ALLOWED_EMAIL_DOMAIN` | *(none)* | e.g. `rathinam.in`. Only these emails can self-register. |

## Backups
Everything lives in `DATA_DIR`: `campus_tracker.db` plus the `uploads/` folder. Copy that folder to back up.
