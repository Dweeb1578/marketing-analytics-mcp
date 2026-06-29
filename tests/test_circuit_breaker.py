import time
import pytest
from mcp_server.circuit_breaker import CircuitBreaker, CircuitOpenError, get_breaker, _breakers


def setup_function():
    _breakers.clear()


def test_closed_by_default():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    assert cb.state.value == "closed"


def test_successful_call_passes_through():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    result = cb.call(lambda: 42)
    assert result == 42


def test_failure_increments_count():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    for _ in range(4):
        with pytest.raises(ValueError):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    assert cb.state.value == "closed"


def test_opens_after_threshold():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    for _ in range(5):
        with pytest.raises(Exception):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    assert cb.state.value == "open"


def test_open_raises_circuit_open_error():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    for _ in range(5):
        with pytest.raises(Exception):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    with pytest.raises(CircuitOpenError):
        cb.call(lambda: 42)


def test_half_open_after_recovery_timeout():
    cb = CircuitBreaker("svc", failure_threshold=2, recovery_timeout=0.05)
    for _ in range(2):
        with pytest.raises(Exception):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    time.sleep(0.1)
    assert cb.state.value == "half_open"


def test_half_open_success_closes_breaker():
    cb = CircuitBreaker("svc", failure_threshold=2, recovery_timeout=0.05)
    for _ in range(2):
        with pytest.raises(Exception):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    time.sleep(0.1)
    cb.call(lambda: "ok")
    assert cb.state.value == "closed"


def test_success_resets_failure_count():
    cb = CircuitBreaker("svc", failure_threshold=5, recovery_timeout=30)
    for _ in range(4):
        with pytest.raises(Exception):
            cb.call(lambda: (_ for _ in ()).throw(ValueError("err")))
    cb.call(lambda: "ok")
    assert cb.state.value == "closed"


def test_get_breaker_returns_singleton():
    b1 = get_breaker("gsc")
    b2 = get_breaker("gsc")
    assert b1 is b2


def test_circuit_open_error_message_includes_service():
    ex = CircuitOpenError("gsc")
    assert "gsc" in str(ex)
