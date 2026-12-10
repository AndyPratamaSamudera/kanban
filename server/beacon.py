#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Beacon Integration Client.
Frames upload & retrieval (port 9002, app_name: kanban). Live updates for
browsers are built into the Kanban server (server/events.py); broadcast_event
stays here so existing callers keep working.
"""

import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

BEACON_FRAMES_URL = os.environ.get("BEACON_FRAMES_URL", "http://localhost:9002")
BEACON_FRAMES_KEY = os.environ.get("BEACON_FRAMES_INTERNAL_KEY", "")
BEACON_APP_NAME = os.environ.get("BEACON_APP_NAME", "kanban")


def broadcast_event(room_id, event_type, payload):
    """Live update for the browsers of room_id (see server/events.py). Never fails."""
    from server import events

    return events.publish(room_id, event_type, payload)


def upload_attachment(filename, file_bytes, mime_type="application/octet-stream"):
    """Upload a file to Beacon Frames API."""
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    body = bytearray()
    body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"name\"\r\n\r\n{filename}\r\n".encode())
    body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\nContent-Type: {mime_type}\r\n\r\n".encode())
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        f"{BEACON_FRAMES_URL}/upload",
        data=bytes(body),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Frames-Internal-Key": BEACON_FRAMES_KEY,
            "X-App-Name": BEACON_APP_NAME,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status == 200


def get_attachment_bytes(filename):
    """Retrieve file bytes from Beacon Frames API."""
    req = urllib.request.Request(
        f"{BEACON_FRAMES_URL}/show?name={urllib.parse.quote(filename)}",
        headers={
            "X-Frames-Internal-Key": BEACON_FRAMES_KEY,
            "X-App-Name": BEACON_APP_NAME,
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read(), resp.headers.get("Content-Type", "application/octet-stream")
