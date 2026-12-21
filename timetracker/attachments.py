"""Files attached to projects, tasks and invoices. Stored under <data>/attachments."""
import os
import secrets

from werkzeug.utils import secure_filename

from .db import data_dir, ex, q

INLINE_TYPES = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt"}


def folder():
    f = data_dir() / "attachments"
    f.mkdir(parents=True, exist_ok=True)
    return f


def save(fileobj, filename, project_id=None, task_id=None, invoice_id=None):
    name = os.path.basename(filename or "file").strip() or "file"
    ext = os.path.splitext(name)[1].lower()[:10]
    stored = f"{secrets.token_hex(8)}-{secure_filename(name)[:80] or 'file'}"
    if not stored.lower().endswith(ext):
        stored += ext
    path = folder() / stored
    if hasattr(fileobj, "save"):
        fileobj.save(path)
    else:
        path.write_bytes(fileobj)
    return ex("""INSERT INTO attachments(project_id, task_id, invoice_id, filename, stored, size)
                 VALUES (?,?,?,?,?,?)""", (project_id, task_id, invoice_id, name, stored, path.stat().st_size))


def for_(column, value):
    return q(f"SELECT * FROM attachments WHERE {column} = ? ORDER BY uploaded_at DESC, id DESC", (value,))


def delete(att_id):
    a = q("SELECT * FROM attachments WHERE id = ?", (att_id,), one=True)
    if not a:
        return None
    p = folder() / a["stored"]
    if p.exists():
        p.unlink()
    ex("DELETE FROM attachments WHERE id = ?", (att_id,))
    return a
