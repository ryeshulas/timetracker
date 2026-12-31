"""Nightly backups: one zip per night with the database and every uploaded file.

The folder is chosen in Settings. In Docker, a NAS share mounted on the server is
passed into the container as /backups (see BACKUP_DIR in docker-compose.yml), so
Settings offers /backups and its sub-folders.
"""
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from .db import data_dir, ex, get_db, settings

NAS_ROOT = Path(os.environ.get("TIMETRACKER_BACKUP_ROOT", "/backups"))
PREFIX = "timetracker-backup-"


def default_folder():
    return data_dir() / "backups"


def folder():
    s = (settings().get("backup_dir") or "").strip()
    return Path(s) if s else default_folder()


def candidates():
    """Folders to offer in Settings: the NAS share passed to the container, its sub-folders, and the default."""
    out = []
    if NAS_ROOT.is_dir():
        out.append(str(NAS_ROOT))
        try:
            out += sorted(str(p) for p in NAS_ROOT.iterdir() if p.is_dir() and not p.name.startswith("."))[:50]
        except OSError:
            pass
    out.append(str(default_folder()))
    current = str(folder())
    if current not in out:
        out.insert(0, current)
    return out


def check(path):
    """Can we write to this folder? Returns None if yes, otherwise the reason."""
    p = Path(path)
    if not p.is_dir():
        return f"{p} doesn't exist (or isn't a folder) inside the app's container."
    probe = p / ".timetracker-write-test"
    try:
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        return f"Can't write to {p}: {e.strerror or e}. Check the share's permissions for user id {os.getuid()}."
    return None


def _set(key, value):
    ex("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))


def run(reason="nightly"):
    """Make one backup zip in the chosen folder and prune old ones. Returns the file path; raises on failure."""
    now = datetime.now()
    _set("backup_last_attempt", now.strftime("%Y-%m-%d %H:%M"))
    target_dir = folder()
    try:
        if target_dir == default_folder():
            target_dir.mkdir(parents=True, exist_ok=True)
        problem = check(target_dir)
        if problem:
            raise RuntimeError(problem)
        name = f"{PREFIX}{now.strftime('%Y-%m-%d-%H%M')}.zip"
        n = 2
        while (target_dir / name).exists():  # never overwrite an earlier backup from the same minute
            name = f"{PREFIX}{now.strftime('%Y-%m-%d-%H%M')}-{n}.zip"
            n += 1
        final = target_dir / name
        tmp_zip = target_dir / (name + ".part")
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "timetracker.db"
            dst = sqlite3.connect(snap)
            get_db().backup(dst)  # consistent copy even while the app is in use
            dst.close()
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(snap, "timetracker.db")
                for sub in ("attachments", "receipts"):
                    base = data_dir() / sub
                    if base.is_dir():
                        for f in base.rglob("*"):
                            if f.is_file():
                                z.write(f, f"{sub}/{f.relative_to(base)}")
                z.writestr("README.txt", "Time Tracker backup made " + now.strftime("%Y-%m-%d %H:%M") + f" ({reason}).\n"
                           "To restore: stop the app, put timetracker.db, attachments/ and receipts/ in the data folder, start it.\n")
        os.replace(tmp_zip, final)
        prune(target_dir)
        _set("backup_last_ok", now.strftime("%Y-%m-%d %H:%M"))
        _set("backup_last_file", str(final))
        _set("backup_last_error", "")
        return final
    except Exception as e:
        _set("backup_failed_reason", reason)
        _set("backup_last_error", f"{now.strftime('%Y-%m-%d %H:%M')}: {e}")
        try:
            for part in target_dir.glob(f"{PREFIX}*.zip.part"):
                part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def keep():
    try:
        return max(1, int(settings().get("backup_keep") or 30))
    except ValueError:
        return 30


def existing(target_dir=None):
    d = Path(target_dir or folder())
    try:
        return sorted(d.glob(f"{PREFIX}*.zip"), key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
    except OSError:
        return []


def prune(target_dir):
    for old in existing(target_dir)[keep():]:
        try:
            old.unlink()
        except OSError:
            pass


def due(now=None):
    """Is tonight's backup due? (past the chosen hour and none made today)"""
    now = now or datetime.now()
    s = settings()
    try:
        hour = int(s.get("backup_hour") or 2)
    except ValueError:
        hour = 2
    if now.hour < hour:
        return False
    if (s.get("backup_last_ok") or "")[:10] == now.strftime("%Y-%m-%d"):
        return False
    last_try = s.get("backup_last_attempt") or ""
    # after a failure, retry every 30 minutes
    if last_try[:10] == now.strftime("%Y-%m-%d") and (s.get("backup_last_error") or ""):
        try:
            if (now - datetime.strptime(last_try, "%Y-%m-%d %H:%M")).total_seconds() < 1800:
                return False
        except ValueError:
            pass
    return True


def status():
    s = settings()
    last_ok = s.get("backup_last_ok") or ""
    stale = True
    if last_ok:
        try:
            stale = (datetime.now() - datetime.strptime(last_ok, "%Y-%m-%d %H:%M")).total_seconds() > 36 * 3600
        except ValueError:
            pass
    return {"last_ok": last_ok, "file": s.get("backup_last_file") or "", "error": s.get("backup_last_error") or "",
            "stale": stale}


def restore(zip_source, label="backup"):
    """Replace the current data with a backup zip (path or file-like). A safety backup of the current data is made
    first. Returns the path of that safety backup."""
    try:
        z = zipfile.ZipFile(zip_source)
    except zipfile.BadZipFile as e:
        raise RuntimeError("That file isn't a Time Tracker backup (not a zip file).") from e
    with z:
        if "timetracker.db" not in z.namelist():
            raise RuntimeError("That zip doesn't contain timetracker.db, so it isn't a Time Tracker backup.")
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "restore.db"
            db_file.write_bytes(z.read("timetracker.db"))
            src = sqlite3.connect(db_file)
            try:
                tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            except sqlite3.DatabaseError as e:
                src.close()
                raise RuntimeError("The database in that backup is damaged.") from e
            if not {"projects", "time_entries", "invoices"} <= tables:
                src.close()
                raise RuntimeError("The database in that backup doesn't look like Time Tracker data.")
            # safety copy of what's there now, in the normal backup folder (or the data folder if that fails)
            try:
                safety = run(f"before restoring {label}")
            except Exception:  # noqa: BLE001
                d = default_folder()
                d.mkdir(parents=True, exist_ok=True)
                safety = d / f"{PREFIX}before-restore-{datetime.now().strftime('%Y-%m-%d-%H%M%S')}.db"
                dst = sqlite3.connect(safety)
                get_db().backup(dst)
                dst.close()
            live = get_db()
            live.commit()
            src.backup(live)  # copies the backup's pages over the live database in one step
            src.close()
        base = data_dir().resolve()
        for name in z.namelist():
            top = name.split("/", 1)[0]
            if top not in ("attachments", "receipts") or name.endswith("/"):
                continue
            target = (base / name).resolve()
            if base not in target.parents:  # ignore anything trying to escape the data folder
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(name))
    from .db import init_db
    init_db()  # bring an older backup up to the current version
    return safety
