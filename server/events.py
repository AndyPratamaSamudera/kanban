#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Live updates for browsers, inside this process: the API publishes an event to
a room ("board_<id>") and every browser streaming /api/events for that board
gets it (Server-Sent Events). No relay, no extra port, and the stream route
checks the board belongs to the signed-in account.
"""

import collections
import json
import threading

MAX_QUEUE = 200  # per browser; the oldest events go first when it is slow

_lock = threading.Lock()
_rooms = collections.defaultdict(set)


class Subscriber:
    def __init__(self, room_id):
        self.room_id = room_id
        self.queue = collections.deque(maxlen=MAX_QUEUE)
        self.ready = threading.Condition()

    def push(self, item):
        with self.ready:
            self.queue.append(item)
            self.ready.notify()

    def next(self, timeout):
        """The next event as an SSE frame (str), or None after timeout."""
        with self.ready:
            if not self.queue:
                self.ready.wait(timeout)
            if not self.queue:
                return None
            return self.queue.popleft()


def subscribe(room_id):
    sub = Subscriber(str(room_id))
    with _lock:
        _rooms[sub.room_id].add(sub)
    return sub


def unsubscribe(sub):
    with _lock:
        subs = _rooms.get(sub.room_id)
        if subs is not None:
            subs.discard(sub)
            if not subs:
                del _rooms[sub.room_id]


def publish(room_id, event_type, payload):
    """Send an event to every browser of room_id. Never raises."""
    try:
        data = json.dumps({"event": event_type, "data": payload}, default=str)
    except (TypeError, ValueError):
        return 0
    frame = f"event: {event_type}\ndata: {data}\n\n"
    with _lock:
        subs = list(_rooms.get(str(room_id), ()))
    for s in subs:
        s.push(frame)
    return len(subs)


def subscriber_count(room_id=None):
    with _lock:
        if room_id is None:
            return sum(len(s) for s in _rooms.values())
        return len(_rooms.get(str(room_id), ()))
