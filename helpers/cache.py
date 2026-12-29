"""Small bounded in-process TTL caches used by the bot."""
import os
import time


class TTLCache:
    def __init__(self, ttl=30, maxsize=512):
        self.ttl = ttl
        self.maxsize = maxsize
        self.data = {}
        self.generation = 0

    def get(self, key):
        item = self.data.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self.data.pop(key, None)
            return None
        return item[1]

    def set(self, key, value):
        if len(self.data) >= self.maxsize:
            self.data.pop(next(iter(self.data)))
        self.data[key] = (time.monotonic() + self.ttl, value)

    def invalidate(self, key=None):
        self.generation += 1
        if key is None:
            self.data.clear()
        else:
            self.data.pop(key, None)


search_cache = TTLCache(
    ttl=max(1, int(os.getenv("SEARCH_CACHE_TTL_SECONDS", "45"))),
    maxsize=max(16, int(os.getenv("SEARCH_CACHE_MAXSIZE", "512"))),
)
