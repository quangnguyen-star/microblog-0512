from collections import OrderedDict
import threading
import time


class TTLCache:
    """A small thread-safe cache whose entries expire after `ttl` seconds.

    It holds at most `max_entries` entries and drops the oldest one when a new
    entry would pass that. An expired entry is kept until it is evicted or
    overwritten, so get_stale can still serve it when an upstream is down.
    """

    def __init__(self, ttl, clock=time.monotonic, max_entries=500):
        self.ttl = ttl
        self.clock = clock
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return default
            value, expires_at = entry
            if self.clock() >= expires_at:
                return default
            return value

    def get_stale(self, key, default=None):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return default
            return entry[0]

    def set(self, key, value, ttl=None):
        if ttl is None:
            ttl = self.ttl
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (value, self.clock() + ttl)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self):
        with self._lock:
            self._entries.clear()
