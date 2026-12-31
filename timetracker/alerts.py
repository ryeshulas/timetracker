"""Alerts on your phone through Pushover (https://pushover.net).

The two keys come from environment variables (set them in the .env file next to
docker-compose.yml), never from the database:

  PUSHOVER_USER_KEY   your user key, shown on your Pushover home page
  PUSHOVER_API_TOKEN  the token of the application you create for this app in Pushover

add() saves an alert once per key in the `alerts` table; flush(), called from the
background loop, sends what hasn't gone out yet and tries again later if Pushover
can't be reached.
"""
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from . import backups, billpay, invoicing, timers
from .db import ex, q, settings
from .util import fmt_hm, long_date, money, parse_date, parse_dt, today

API_URL = "https://api.pushover.net/1/messages.json"
VALIDATE_URL = "https://api.pushover.net/1/users/validate.json"
MAX_MESSAGE = 1024  # Pushover's limits
MAX_TITLE = 250
REMIND_DAYS = 2     # how long before a monthly invoice the reminder goes out
DAY_START, DAY_END, EVENING_END = 8, 18, 22  # hours: all alerts in the day, only forgotten timers in the evening
TIMER_HOURS = 8     # a timer over this long was probably forgotten
KEEP_DAYS = 2       # an alert that couldn't be sent for this long is dropped (and made again if it still applies)

# No automatic sending before this time.monotonic() value. Pushover asks apps not to repeat a refused request.
_pause = {"until": 0.0}


class AlertError(RuntimeError):
    """Sending failed. retry_after is how many seconds to wait before trying again."""

    def __init__(self, text, retry_after):
        super().__init__(text)
        self.retry_after = retry_after


def config():
    return {"user": os.environ.get("PUSHOVER_USER_KEY", "").strip(),
            "token": os.environ.get("PUSHOVER_API_TOKEN", "").strip()}


def configured():
    c = config()
    return bool(c["user"] and c["token"])


def send(title, message):
    """Send one alert now and return Pushover's answer. Raises AlertError unless Pushover accepted it."""
    return _post(API_URL, {"title": title[:MAX_TITLE], "message": message[:MAX_MESSAGE]})


def _post(url, fields):
    """One request to Pushover, with the keys added. Returns its answer; raises AlertError if it wasn't accepted."""
    c = config()
    if not configured():
        raise AlertError("Phone alerts aren't set up. Add PUSHOVER_USER_KEY and PUSHOVER_API_TOKEN to the .env file "
                         "and run docker compose up -d.", math.inf)
    data = urllib.parse.urlencode({"token": c["token"], "user": c["user"], **fields}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            body = json.load(r)
        if body.get("status") != 1:
            raise AlertError("Pushover didn't accept the alert.", math.inf)
        return body
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise AlertError("Pushover's monthly message limit has been reached.", 6 * 3600) from e
        if 400 <= e.code < 500:
            try:
                reason = "; ".join(json.load(e)["errors"])
            except Exception:  # noqa: BLE001 - no readable reason in the reply
                reason = f"error {e.code}"
            raise AlertError(f"Pushover refused the alert ({reason}). Check PUSHOVER_USER_KEY and PUSHOVER_API_TOKEN "
                             "in the .env file, then run docker compose up -d.", math.inf) from e
        raise AlertError(f"Pushover is having a problem (error {e.code}).", 240) from e
    except (OSError, ValueError) as e:
        raise AlertError(f"Couldn't reach Pushover ({e}).", 240) from e


def _set_error(text):
    ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('pushover_last_error', ?)", (text,))


def send_test():
    """The Settings button. A test that works also lets waiting alerts go out again.

    Returns lines describing what Pushover answered. Pushover accepting a message doesn't mean a phone got it, so
    they hold what is needed to find out where it went. Keys are shown by their last 4 characters only.
    """
    c = config()
    answer = send("Time tracker test", "This is a test from your time tracker. Invoice alerts will arrive like this one.")
    _pause["until"] = 0.0
    _set_error("")
    lines = [f"Pushover's answer: {_plain(answer)}",
             f"Keys used: user key ending in {c['user'][-4:]}, API token ending in {c['token'][-4:]}"]
    try:
        lines.append(f"Account check: {_plain(_post(VALIDATE_URL, {}))}")
    except AlertError as e:
        lines.append(f"Account check failed: {e}")
    return lines


def _plain(answer):
    """Pushover's answer as text, without the keys should it ever repeat them."""
    text = json.dumps(answer)
    for name, key in config().items():
        text = text.replace(key, f"({name} key)")
    return text[:800]


def add(key, title, message):
    """Save an alert to be sent. The same key is only ever sent once."""
    if configured():
        ex("INSERT OR IGNORE INTO alerts(key, title, message, created_at) VALUES (?,?,?,?)",
           (key, title, message, datetime.now().isoformat(timespec="seconds")))


def run(now):
    """What the background loop does each round. Nothing goes out at night: invoices are made and backups run then,
    and they can wait for morning. A forgotten timer can't wait for the next working day, so it is also looked for
    in the evening."""
    if not configured():
        return 0
    if DAY_START <= now.hour < DAY_END:
        check_invoices()
        check_backup()
        check_billpay()
        check_timers(now)
        return flush()
    if DAY_END <= now.hour < EVENING_END:
        check_timers(now)
        return flush("timer:")
    return 0


def flush(prefix=""):
    """Send the alerts that are waiting, or only those whose key starts with prefix. Returns how many went out."""
    if not configured() or time.monotonic() < _pause["until"]:
        return 0
    sent = 0
    for a in q("SELECT * FROM alerts WHERE sent_at IS NULL AND substr(key, 1, ?) = ? ORDER BY id", (len(prefix), prefix)):
        try:
            send(a["title"], a["message"])
        except AlertError as e:
            _pause["until"] = time.monotonic() + e.retry_after
            _set_error(f"{datetime.now():%Y-%m-%d %H:%M}: {e}")
            break
        ex("UPDATE alerts SET sent_at = ? WHERE id = ?", (datetime.now().isoformat(timespec="seconds"), a["id"]))
        _set_error("")
        sent += 1
    return sent


def _with_entries(intro, entries):
    """The intro followed by as many of the entries as fit in one alert."""
    lines = [invoicing.entry_line(e) for e in entries]
    for n in range(len(lines), -1, -1):
        more = [f"And {len(lines) - n} more."] if n < len(lines) else []
        text = "\n".join([intro, *lines[:n], *more])
        if len(text) <= MAX_MESSAGE:
            return text
    return text


def _count(entries):
    return "1 time entry is" if len(entries) == 1 else f"{len(entries)} time entries are"


def check_invoices():
    """Save alerts for monthly invoices coming up, and for automatic invoices that are ready or stuck.
    Not for test projects."""
    ex("DELETE FROM alerts WHERE sent_at IS NULL AND created_at < ?",
       ((datetime.now() - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds"),))
    t = today()
    # hourly projects are invoiced every month too
    for p in q("""SELECT p.*, c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id = p.client_id
                  WHERE p.status IN ('open', 'paused') AND p.billing_cycle IN ('monthly', 'hourly')
                  AND COALESCE(p.is_test, 0) = 0 AND p.next_billing_date > ? AND p.next_billing_date <= ?""",
               (t.isoformat(), (t + timedelta(days=REMIND_DAYS)).isoformat())):
        cutoff = parse_date(p["next_billing_date"]).replace(day=1)
        day = long_date(p["next_billing_date"])
        text = (f"The monthly invoice for {p['name']}{' (' + p['client_name'] + ')' if p['client_name'] else ''} is due "
                f"to be created on {day}. It covers unbilled work before {long_date(cutoff)}.\n")
        bad = invoicing.incomplete_entries(project_id=p["id"], before=cutoff)
        if bad:
            text = _with_entries(text + f"{_count(bad)} missing details and would stop it:", bad)
        else:
            text += "No time entries would stop it right now."
        add(f"upcoming:{p['id']}:{p['next_billing_date']}", f"Invoice for {p['name']} on {day}", text)
    for i in invoicing.awaiting_review():
        if i["auto_generated"] and not i["is_test"]:
            # project and date rather than the id, which can be used again after an invoice is deleted
            add(f"ready:{i['project_id']}:{i['invoice_date']}", f"Invoice {i['number']} is ready to review",
                f"The automatic invoice for {i['project_name']}{' (' + i['client_name'] + ')' if i['client_name'] else ''} "
                f"has been created: {money(invoicing.totals(i['id'])['total'])}, due {long_date(i['due_date'])}. "
                "It won't go to the client until you open it in Time Tracker and send it.")
    for p in invoicing.on_hold(include_test=False):
        cutoff = parse_date(p["next_billing_date"]).replace(day=1)
        bad = invoicing.incomplete_entries(project_id=p["id"], before=cutoff)
        add(f"hold:{p['id']}:{p['next_billing_date']}", f"Invoice for {p['name']} is on hold",
            _with_entries(f"The automatic invoice due {long_date(p['next_billing_date'])} wasn't created because "
                          f"{_count(bad)} missing details:", bad))


def check_timers(now):
    """Save an alert for a running timer that was probably forgotten: over 8 hours, or running since before today."""
    for t in q("""SELECT t.*, k.name AS task_name, p.name AS project_name FROM timers t JOIN tasks k ON k.id = t.task_id
                  JOIN projects p ON p.id = k.project_id
                  WHERE t.run_started_at IS NOT NULL AND COALESCE(p.is_test, 0) = 0"""):
        since = parse_dt(t["run_started_at"])
        total = timers.elapsed(t, now)
        # someone who just resumed a long timer is at work, so give them an hour
        long = total > TIMER_HOURS * 3600 and now - since >= timedelta(hours=1)
        if long or since.date() < now.date():
            add(f"timer:{t['task_id']}:{t['run_started_at']}", f"Timer still running: {t['task_name']}",
                f"The timer for {t['task_name']} ({t['project_name']}) has been running since {since:%H:%M} on "
                f"{long_date(since.date())} and is at {fmt_hm(total)}. If you forgot it, stop it in Time Tracker and "
                "correct the time entry.")


def check_backup():
    """Save an alert when the nightly backup failed and none has worked since. One a day while it keeps failing.
    A backup you start yourself shows its result on the screen."""
    s = settings()
    error = s.get("backup_last_error") or ""
    if error and s.get("backup_failed_reason") == "nightly":
        when, _, reason = error.partition(": ")
        add(f"backup:{when[:10]}", "Nightly backup failed",
            f"{reason}\nLast good backup: {backups.status()['last_ok'] or 'none yet'}. "
            "The app tries again every 30 minutes today. See Settings, Nightly backup, in Time Tracker.")


def check_billpay():
    """Save an alert for each BILL email waiting on the dashboard because it couldn't be matched to an invoice."""
    for n in billpay.pending():
        about = [n["payer"] or "", money(n["amount"]) if n["amount"] is not None else ""]
        about = ", ".join(x for x in about if x)
        add(f"bill:{n['message_id']}", "BILL email needs you to confirm it",
            f"{n['subject']}{' (' + about + ')' if about else ''}\n{n['detail']}. "
            "Pick the invoice or dismiss the email on the Time Tracker dashboard.")
