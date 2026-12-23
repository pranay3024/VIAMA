"""Tiny in-process cache for slow remote calls.

The dashboards ask RoadVision for its file inventories on every page load.
Each of those calls can wait up to its full timeout when the server is slow or
down, and the dashboard waited for several of them one after another. Keeping
the last answer for a short time means a page load only pays for the remote
call once per window.

Successes and failures are both remembered, so while the remote host is down a
page load fails fast instead of waiting out the timeout again. Failures are
remembered for a shorter time so recovery is picked up quickly.

This lives in the process only. On Vercel each warm instance has its own copy,
which is fine: the cache is a speed-up, never the source of truth.
"""

import threading
import time

_lock = threading.Lock()
_store = {}


def cached_call(key, fetch, ok_ttl=60, fail_ttl=30):
    """Return ``fetch()``, reusing the previous outcome for ``key`` while fresh.

    An exception raised by ``fetch`` is stored and re-raised on later calls
    within ``fail_ttl`` seconds.
    """
    now = time.monotonic()
    with _lock:
        entry = _store.get(key)
    if entry is not None and now < entry[0]:
        _, ok, value = entry
        if ok:
            return value
        raise value

    try:
        value = fetch()
    except Exception as exc:
        with _lock:
            _store[key] = (time.monotonic() + fail_ttl, False, exc)
        raise

    with _lock:
        _store[key] = (time.monotonic() + ok_ttl, True, value)
    return value


def clear(key=None):
    """Forget one key, or everything. Used by tests and manual refreshes."""
    with _lock:
        if key is None:
            _store.clear()
        else:
            _store.pop(key, None)
