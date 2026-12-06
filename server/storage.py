# -*- coding: utf-8 -*-
"""
Attachment storage.

- LOCAL:          files on disk under STORAGE_DIR (e.g. /home/user/storage/kanban),
                  one folder per task: <STORAGE_DIR>/<task_id>/<random>.<ext>
- BEACON_FRAMES:  the Beacon Frames service (used when STORAGE_DIR is not set,
                  and still readable for attachments uploaded before the switch)
- EXTERNAL_URL:   a link; nothing is stored

Files are served through /api/attachments/<id>/file?exp=..&sig=.. : a signed URL,
because <img src> cannot send the Authorization header.
"""

import hashlib
import hmac
import mimetypes
import os
import re
import shutil
import time
import uuid

from server.auth_api import ApiError
from server.beacon import get_attachment_bytes, upload_attachment

STORAGE_DIR = os.environ.get("STORAGE_DIR", "").strip()
MAX_UPLOAD_BYTES = int(float(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024)
_URL_TTL = 12 * 3600


def _secret():
    secret = os.environ.get("JWT_SECRET", "")
    if not secret:
        raise ApiError(500, "JWT_SECRET is not set in .env")
    return secret.encode("utf-8")


def _local_path(key):
    """Resolve a stored key to a path inside STORAGE_DIR, refusing anything outside it."""
    root = os.path.realpath(STORAGE_DIR)
    path = os.path.realpath(os.path.join(root, key))
    if not path.startswith(root + os.sep):
        raise ApiError(400, "Invalid attachment path")
    return path


def _safe_ext(filename, mime_type):
    ext = os.path.splitext(filename or "")[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext or ""):
        ext = mimetypes.guess_extension(mime_type or "") or ""
    return ext


def save(task_id, filename, data, mime_type):
    """Store an uploaded file. Returns (storage_type, url_or_key)."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ApiError(413, f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    if STORAGE_DIR:
        key = f"{int(task_id)}/{uuid.uuid4().hex}{_safe_ext(filename, mime_type)}"
        path = _local_path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return "LOCAL", key
    key = f"{task_id}_{uuid.uuid4().hex[:8]}_{filename}"
    if not upload_attachment(key, data, mime_type):
        raise ApiError(500, "Could not upload the file to Beacon Frames")
    return "BEACON_FRAMES", key


def read(att):
    """Return (bytes, mime_type) of a stored attachment."""
    if att["storage_type"] == "LOCAL":
        if not STORAGE_DIR:
            raise ApiError(500, "STORAGE_DIR is not set, cannot read local attachments")
        path = _local_path(att["url_or_key"])
        if not os.path.isfile(path):
            raise ApiError(404, "Attachment file is missing on disk")
        with open(path, "rb") as f:
            return f.read(), att.get("mime_type") or "application/octet-stream"
    return get_attachment_bytes(att["url_or_key"])


def delete(att):
    """Remove the stored file of an attachment (best effort; the DB row is handled by the caller)."""
    try:
        if att["storage_type"] == "LOCAL" and STORAGE_DIR:
            path = _local_path(att["url_or_key"])
            if os.path.isfile(path):
                os.remove(path)
            folder = os.path.dirname(path)
            if folder != os.path.realpath(STORAGE_DIR) and os.path.isdir(folder) and not os.listdir(folder):
                os.rmdir(folder)
        elif att["storage_type"] == "BEACON_FRAMES":
            # Beacon Frames has no delete endpoint we can call; the file stays there.
            print(f"[storage] Beacon file left in place (no delete API): {att['url_or_key']}")
    except Exception as e:
        print(f"[storage] could not delete {att.get('url_or_key')}: {e}")


def delete_task_folder(task_id):
    """Remove whatever is left in a task's local folder."""
    if not STORAGE_DIR:
        return
    try:
        path = _local_path(str(int(task_id)))
        if os.path.isdir(path):
            shutil.rmtree(path)
    except Exception as e:
        print(f"[storage] could not delete folder of task {task_id}: {e}")


# ----------------------------------------------------------------------------
# Signed file URLs
# ----------------------------------------------------------------------------
def _sig(att_id, exp):
    return hmac.new(_secret(), f"att:{att_id}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def file_url(att_id):
    # Expiry rounded to the hour so the URL (and the browser cache) stays the same for a while
    exp = (int(time.time()) // 3600) * 3600 + _URL_TTL
    return f"/api/attachments/{att_id}/file?exp={exp}&sig={_sig(att_id, exp)}"


def verify(att_id, exp, sig):
    try:
        exp = int(exp)
    except (TypeError, ValueError):
        return False
    return exp > time.time() and hmac.compare_digest(_sig(att_id, exp), sig or "")


def with_url(att):
    """Add file_url to an attachment row (links keep their own URL)."""
    if att and att.get("storage_type") != "EXTERNAL_URL":
        att["file_url"] = file_url(att["id"])
    return att
