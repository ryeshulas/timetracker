# Time Tracker

A simple, single-user time tracking and invoicing web app for consulting work:
clients and contacts, projects with Kanban boards, task timers, a filterable time
listing, expenses with receipts, and invoices (automatic and on demand) that export
to Excel and PDF in the same layout as the original Excel invoice.

## Run it with Docker

```bash
docker compose up -d --build
```

Open `http://<your-server>:8000`. The first visit asks you to choose a password.
Then go to **Settings** and enter your name, address and phone for the invoice header.

Everything is stored under `./data` next to `docker-compose.yml`:

| Path | What it is |
|---|---|
| `data/timetracker.db` | The database (all clients, projects, time, invoices) |
| `data/backups/` | One automatic copy per day, the last 30 kept |
| `data/receipts/` | Uploaded expense receipts |

Back up the `data` folder with the rest of your server backups.

### Settings in `docker-compose.yml`

- `TZ` – your time zone. Timers, dates and billing dates use it.
- `TIMETRACKER_HTTPS` – set to `"1"` once the app is reached over https (through a
  reverse proxy such as Caddy, Traefik, Nginx Proxy Manager or a Cloudflare tunnel).
  This marks the login cookie secure. Leave `"0"` for plain http on a home network.
- `PUID` / `PGID` – the user and group the app runs as (default 1000). On start the
  container makes `./data` writable for that user. Set them to match your server's
  user if you want to edit the files in `data` directly.
- `TIMETRACKER_BEHIND_PROXY` – defaults to `1`, which trusts one proxy's
  `X-Forwarded-*` headers. Set `0` if the container is exposed directly.

If you put it on the internet, put it behind https. The app has a password login,
slows down repeated wrong passwords, and rejects cross-site form posts, but https
is what keeps the password private in transit.

### Updating

```bash
git pull            # or copy the new files over
docker compose up -d --build
```

The database is kept in `./data`, so updates don't touch your records.

## How billing works

- **Billing cycle** (per project): *Hourly* and *Monthly* create an invoice every month on
  the billing date, *Yearly* once a year, *Ad hoc* never automatically. An optional
  flat fee per cycle adds a fixed line (for retainers).
- **Billing date**: set on the project, or left blank to use the client's invoice day.
- **Automatic invoices** cover unbilled work from before the billing date's month
  (an invoice on December 4 covers November and anything older still unbilled). The
  app creates them by itself on the billing date, with status *Created*, and lists them on the
  dashboard for review. They only go to the client when you send them.
- **Lines**: one line per task, hours summed for the period. Tasks with the same name are
  merged into one line. Each task's hours are rounded up to the nearest 15 minutes
  (change in Settings; time entries always keep exact minutes).
- **Check before invoicing**: every time entry on an invoice must have a client, project, task, date,
  start time, end time and total time. If one doesn't, the invoice isn't created, and the screens that
  list time entries say in red what is missing. An automatic invoice waits, keeping its billing date,
  and is created once its entries are fixed. Time on non-billable tasks isn't checked.
- **Overlapping time**: if time entries add up to more time than there was on the clock, a yellow warning lists
  them so the same time isn't billed twice. It never stops an invoice. **These are right, keep them** dismisses it
  until one of those entries changes. Pausing one timer to work on another task doesn't count as an overlap.
- **Expenses** are billed at cost in their own section with a subtotal.
- **Invoice numbers** run in one sequence per client, zero-padded to 3 digits. A project's
  *starting invoice number* sets where the sequence starts.
- **Due date** = invoice date + the client's "due after" days. The client's payment terms
  text is printed at the bottom of each invoice.
- Cancelling or deleting an invoice returns its time and expenses to unbilled. Removing a
  task line while editing does the same for that task's time.
- Entries on a sent or paid invoice need an extra confirmation to edit.

## Time detail report

At the bottom of an invoice's page, under its time entries, **Time detail report** downloads a PDF or Excel file with
the date, start, end and total of every entry behind that invoice, by task, with your notes if you tick the box. It is
for when a client asks about the hours. The app never attaches it to an invoice email.

## Nightly backups (e.g. to a NAS share)

Every night (2 AM by default) the app writes `timetracker-backup-YYYY-MM-DD-HHMM.zip` with the database and all
uploaded files, and keeps the newest 30. It runs inside the app, so nobody needs to have it open.

To back up to a NAS share that is already mounted on the server:

1. In `.env`, set `BACKUP_DIR` to the share's path on the server, e.g. `BACKUP_DIR=/mnt/nas/timetracker`.
2. Run `docker compose up -d`. The share appears inside the app as `/backups`.
3. In **Settings > Nightly backup**, choose `/backups` (or a sub-folder), the time and how many to keep, and save.
   Saving checks that the app can write there. **Back up now** makes one immediately.

The share must be writable by user id 1000 (or the `PUID` you set). If a backup fails (for example the share
is unmounted), the dashboard shows a warning and the app retries every 30 minutes.

To restore: stop the app, unzip a backup into the `data` folder (`timetracker.db`, `attachments/`, `receipts/`),
and start it again.

## Sending invoices by email (Google Workspace)

The app sends invoices from your own mailbox, so they come from your address and show up in your Gmail Sent folder.

1. Turn on 2-Step Verification for your Google account, then create an app password at
   https://myaccount.google.com/apppasswords.
2. Copy `.env.example` to `.env` (next to `docker-compose.yml`) and fill in `SMTP_USER`, `SMTP_PASSWORD`
   and `SMTP_FROM_NAME`. The password stays in that file and is never stored in the database or backups.
3. Run `docker compose up -d`, then use **Send test email** in Settings.

On an invoice, **Send invoice** shows the To list (client group email plus contacts flagged to receive invoices),
subject and message for you to check. Sending attaches the PDF, marks a Created invoice as Sent and logs the email
on the invoice. The default subject, message and signature are set in Settings. Another mail provider works too:
set `SMTP_HOST` and `SMTP_PORT`.

## Phone alerts (Pushover)

The app can send alerts to your phone through [Pushover](https://pushover.net). It is off until both keys are set:

1. Copy **Your User Key** from https://pushover.net after signing in.
2. Create an application at https://pushover.net/apps/build (name it Time Tracker) and copy its **API Token/Key**.
3. Put them in `.env` as `PUSHOVER_USER_KEY` and `PUSHOVER_API_TOKEN`, then run `docker compose up -d`.
4. Use **Send test alert** in Settings › Phone alerts.

You get one alert for each of these:

- 2 days before a monthly invoice is due to be created (Monthly and Hourly projects), listing any time entries that
  would stop it.
- An automatic invoice is ready for you to review and send.
- An automatic invoice on hold because time entries are missing details, or one that failed with an error.
- An automatic payment reminder that couldn't be emailed, or has no address to go to.
- A timer that has been running for over 8 hours, or since the day before.
- The nightly backup failed and none has worked since (once a day while it keeps failing).
- A BILL email that couldn't be matched to an invoice and waits on the dashboard for you to confirm.

The app looks for these every 5 minutes between 8 AM and 6 PM, and for forgotten timers until 10 PM. Problems you see on screen as they happen, such as an
invoice you create or send yourself, don't also go to your phone. Test projects never send alerts. The keys stay in `.env` and are
never stored in the database or backups; project, client and task names, backup errors and BILL email subjects in an alert do pass through Pushover.

## BILL (bill.com) invoices and payments

If clients pay you through BILL, turn on **Settings > BILL invoices and payments**. Every 2 hours the app reads
BILL's emails from your Gmail inbox over IMAP, using the same `SMTP_USER` / `SMTP_PASSWORD` app password. Emails
are only read (never changed or marked read).

| BILL's email | Invoice status |
| --- | --- |
| "... received your invoice #010" | Received |
| "... sent you a payment arriving Dec 30" | Payment Initiated |
| "Your payment from ... will be deposited today" | Paid (date = email date, method = BILL) |

- The status is set when the email contains the invoice's number **and** its total. A status only moves forward: a
  late email never undoes a later status.
- Anything less certain shows on the dashboard under "BILL emails to confirm".
- You can also set any status by hand. A *Received* invoice can become overdue like a *Sent* one; once a payment is
  initiated the invoice still counts as unpaid but is no longer listed as overdue and gets no reminders.
- **Check now** in Settings runs it immediately. IMAP must be enabled in Gmail. `IMAP_HOST` and `BILLPAY_FROM`
  can be overridden in `.env` for other providers.

## Project cards on a home dashboard

`GET /api/summary` returns the dashboard's project cards as JSON (read-only), for a dashboard such as Homepage.
It is off until you set `TIMETRACKER_API_KEY` (16+ characters, e.g. from `openssl rand -hex 32`) in `.env` and run
`docker compose up -d`. Send the key as `Authorization: Bearer <key>`. Add `?project=<number>` for one project; the
number is in the project page's address (`/projects/3`).

## Files

Projects (Files tab), tasks and invoices each have a Files section for uploads (up to 100 MB each).
They are stored in `data/attachments/` next to the database, so back up the whole `data` folder.
Imported old invoices keep their original Excel file there.

## Importing from another time tracker

**Settings → Import from another app** takes CSV exports. Import tasks first (into a
project you pick), then time entries. Each import shows a preview before saving, and
re-importing the same file skips entries already imported.

Entries marked paid in the other app are stored as *paid elsewhere* and are never put on
an invoice here. Unpaid ones can stay unbilled (so you can invoice them here and compare)
or be marked *billed elsewhere*. On the Time page you can tick entries and change this
in bulk later.

### Old Excel invoices

Section 3 of the import page takes invoices made with the old Excel template (several at
once). Each is saved with its number, dates, lines and total, as *paid* (on its due date)
or *sent*. With "Attach that month's time entries" ticked, the time entries from the month
the invoice covers are linked to it, so they show as paid on that invoice and the year
summary counts the money once. The month comes from the file name ("Invoice - May.xlsx").

## Running without Docker (for development)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
python run.py          # http://127.0.0.1:5000, data in ~/TimeTracker/
python -m pytest -q    # tests
```

Set `TIMETRACKER_DB=/path/to/file.db` to keep the data elsewhere.

## Payment reminders

When a Sent invoice is past its due date, its page (and the dashboard's Overdue list) has a **Send reminder** button. It opens the same send screen with the reminder text from Settings › Payment reminders; the invoice status doesn't change. Turn on automatic reminders in Settings to have them go out by themselves between 8 AM and 6 PM: the first one a set number of days after the due date, then every N days, up to a maximum count. Test projects never get automatic reminders.

## Restoring a backup

Settings › Nightly backup lists the backups in the backup folder, each with a **Restore** button, and also lets you upload a backup zip. Restoring replaces all data (including the sign-in password and uploaded files) with the backup's. A backup of the current data is always made first, so a restore can be undone by restoring that one.

## Rate changes

On a project's Settings tab, **Rate changes** lets you set a new hourly rate that starts on a date. Time worked before that date keeps the old rate on invoices; if one invoice spans both, the task shows on two lines, one per rate.

## Tax summary

Reports › **Tax summary** shows income received in a year (by paid date) by client, and expenses by category, with a CSV download. Categorize project expenses on the project's Expenses tab, and untick **Billable** on any you won't pass on to the client (they never go on an invoice but count as your own costs); costs not tied to a project go on Reports › **Business expenses**.
