#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Beacon Integration Client.
Provides:
1. WebSocket event broadcasting (port 9001, app_name: kanban)
2. Frames upload & proxy retrieval (port 9002, app_name: kanban)
"""

import base64
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid

BEACON_WS_URL = os.environ.get("BEACON_WS_URL", "ws://localhost:9001")
BEACON_FRAMES_URL = os.environ.get("BEACON_FRAMES_URL", "http://localhost:9002")
BEACON_FRAMES_KEY = os.environ.get("BEACON_FRAMES_INTERNAL_KEY", "")
BEACON_APP_NAME = os.environ.get("BEACON_APP_NAME", "kanban")


def parse_host_port(url, default_port):
    clean = url.replace("ws://", "").replace("http://", "").replace("https://", "").replace("wss://", "")
    if ":" in clean:
        parts = clean.split(":")
        return parts[0], int(parts[1].split("/")[0])
    return clean.split("/")[0], default_port


def broadcast_event(room_id, event_type, payload):
    """
    Broadcast an event to Beacon WebSocket relay.
    Fails gracefully if Beacon is temporarily unreachable so API requests never fail.
    """
    try:
        host, port = parse_host_port(BEACON_WS_URL, 9001)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect((host, port))

        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        s.sendall(handshake.encode())
        _ = s.recv(512)

        msg = {
            "app_name": BEACON_APP_NAME,
            "data": {
                "room_id": str(room_id),
                "category": "group_communication",
                "key": "kanban_relay",
                "role": "relay",
                "from_id": "server",
                "to_id": 0,
                "payload": {
                    "event": event_type,
                    "data": payload,
                },
            },
        }
        raw_payload = json.dumps(msg).encode("utf-8")

        # Encode WebSocket text frame
        header = bytearray([0x81])
        length = len(raw_payload)
        mask = os.urandom(4)
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 65535:
            header.append(0x80 | 126)
            header.extend(length.to_bytes(2, "big"))
        else:
            header.append(0x80 | 127)
            header.extend(length.to_bytes(8, "big"))
        header.extend(mask)

        masked = bytearray(b ^ mask[i % 4] for i, b in enumerate(raw_payload))
        s.sendall(header + masked)
        s.close()
        return True
    except Exception as e:
        # Non-blocking error
        return False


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
