import time
import pytest
from mcp_server.cache import TTLCache, cached, _cache, _MISSING


def setup_function():
    _cache.clear()


def test_cache_miss_returns_missing():
    c = TTLCache()
    assert c.get("missing") is _MISSING


def test_cache_set_and_get():
    c = TTLCache()
    c.set("k", {"data": 42}, ttl=60)
    assert c.get("k") == {"data": 42}


def test_cache_expires_after_ttl():
    c = TTLCache()
    c.set("k", "v", ttl=0)  # expires immediately
    time.sleep(0.01)
    assert c.get("k") is _MISSING


def test_cache_invalidate():
    c = TTLCache()
    c.set("k", "v", ttl=60)
    c.invalidate("k")
    assert c.get("k") is _MISSING


def test_cache_clear():
    c = TTLCache()
    c.set("a", 1, ttl=60)
    c.set("b", 2, ttl=60)
    c.clear()
    assert c.get("a") is _MISSING
    assert c.get("b") is _MISSING


def test_cached_decorator_returns_value():
    call_count = 0

    @cached("test", ttl=60)
    def expensive(x: int) -> int:
        nonlocal call_count
        call_count += 1
        return x * 2

    assert expensive(3) == 6
    assert expensive(3) == 6
    assert call_count == 1  # called only once


def test_cached_decorator_different_args_not_shared():
    @cached("test2", ttl=60)
    def fn(x: int) -> int:
        return x + 1

    assert fn(1) == 2
    assert fn(2) == 3


def test_cached_decorator_propagates_exceptions():
    @cached("test3", ttl=60)
    def broken():
        raise ValueError("fail")

    with pytest.raises(ValueError, match="fail"):
        broken()


def test_cached_decorator_caches_none_return():
    """A function that returns None should be cached — not re-called every time."""
    call_count = 0

    @cached("test_none", ttl=60)
    def returns_none(x: int):
        nonlocal call_count
        call_count += 1
        return None

    assert returns_none(1) is None
    assert returns_none(1) is None
    assert call_count == 1  # second call must hit cache, not re-invoke the function


def test_cached_decorator_namespace_isolation():
    """Two functions with the same name but different namespaces must not share cache entries."""
    call_log = []

    def make_fn(label, offset):
        def fn(x):
            call_log.append(label)
            return x + offset
        fn.__name__ = "shared_name"  # same function name, different namespace
        return fn

    fn_a = cached("ns_isolation_a", ttl=60)(make_fn("a", 10))
    fn_b = cached("ns_isolation_b", ttl=60)(make_fn("b", 20))

    assert fn_a(5) == 15   # a's result
    assert fn_b(5) == 25   # b's result — different despite same fn name + args
    assert len(call_log) == 2  # both were called; no cross-namespace cache hit
