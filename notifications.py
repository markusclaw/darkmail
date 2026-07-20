"""Tiny in-process notification queue.

The background sync (in the server thread) enqueues events; the menu-bar
process drains them on the main thread and posts native macOS notifications.
Both live in the same process and import this same module, so the queue is
shared. Safe no-op if imported anywhere else.
"""

import threading

_LOCK = threading.Lock()
_QUEUE = []
enabled = True          # user can toggle from the menu bar
_MAX = 50               # don't let the queue grow unbounded if nothing drains


def notify(title, subtitle="", message=""):
    """Enqueue a notification (title, subtitle, message)."""
    if not enabled:
        return
    with _LOCK:
        _QUEUE.append({"title": title, "subtitle": subtitle, "message": message})
        if len(_QUEUE) > _MAX:
            del _QUEUE[:-_MAX]


def drain():
    """Return and clear all queued notifications (called on the main thread)."""
    with _LOCK:
        items = _QUEUE[:]
        _QUEUE.clear()
    return items


def set_enabled(val):
    global enabled
    enabled = bool(val)
    if not enabled:
        with _LOCK:
            _QUEUE.clear()
