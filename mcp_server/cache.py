"""In-memory TTL cache with optional circuit-breaker integration."""

import functools
import hashlib
import json
import threading
import time
from typing import Any

# Sentinel returned by TTLCache.get on a cache miss, so that a cached value of
# None is distinguishable from "not in cache".
_MISSING = object()


class TTLCache:
    def __init__(self):
        self._store: dict[str, tuple[Any, float]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return _MISSING
            value, expiry = entry
            if time.monotonic() > expiry:
                del self._store[key]
                return _MISSING
            return value

    def set(self, key: str, value: Any, ttl: int) -> None:
        with self._lock:
            self._store[key] = (value, time.monotonic() + ttl)

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_cache = TTLCache()


def _make_key(namespace: str, fn_name: str, args: tuple, kwargs: dict) -> str:
    payload = {
        "fn": fn_name,
        "args": [repr(a) for a in args],
        "kwargs": {k: repr(v) for k, v in sorted(kwargs.items())},
    }
    digest = hashlib.md5(json.dumps(payload).encode()).hexdigest()
    return f"{namespace}:{digest}"


def cached(namespace: str, ttl: int):
    """Cache a function's return value by its arguments. No circuit breaker."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = _make_key(namespace, fn.__name__, args, kwargs)
            hit = _cache.get(key)
            if hit is not _MISSING:
                return hit
            result = fn(*args, **kwargs)
            _cache.set(key, result, ttl)
            return result
        return wrapper
    return decorator


def cached_breaker(namespace: str, service: str, ttl: int):
    """Cache a function's return value. On cache miss, route through the named circuit breaker."""
    from mcp_server.circuit_breaker import get_breaker

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = _make_key(namespace, fn.__name__, args, kwargs)
            hit = _cache.get(key)
            if hit is not _MISSING:
                return hit
            result = get_breaker(service).call(fn, *args, **kwargs)
            _cache.set(key, result, ttl)
            return result
        return wrapper
    return decorator
