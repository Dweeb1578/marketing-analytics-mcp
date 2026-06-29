"""Per-service circuit breaker (5 failures → open, 30s recovery)."""

import threading
import time
from enum import Enum


class State(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    def __init__(self, service: str):
        super().__init__(
            f"{service} circuit open — service temporarily unavailable, retry in ~30s"
        )
        self.service = service


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 5, recovery_timeout: float = 30.0):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._state = State.CLOSED
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> State:
        with self._lock:
            if self._state == State.OPEN and self._opened_at is not None:
                if time.monotonic() - self._opened_at >= self.recovery_timeout:
                    self._state = State.HALF_OPEN
            return self._state

    def call(self, fn, *args, **kwargs):
        state = self.state
        if state == State.OPEN:
            raise CircuitOpenError(self.name)
        try:
            result = fn(*args, **kwargs)
            with self._lock:
                self._failures = 0
                self._state = State.CLOSED
            return result
        except CircuitOpenError:
            raise
        except Exception:
            with self._lock:
                self._failures += 1
                if self._failures >= self.failure_threshold or self._state == State.HALF_OPEN:
                    self._state = State.OPEN
                    self._opened_at = time.monotonic()
            raise


_breakers: dict[str, CircuitBreaker] = {}
_breakers_lock = threading.Lock()


def get_breaker(name: str) -> CircuitBreaker:
    with _breakers_lock:
        if name not in _breakers:
            _breakers[name] = CircuitBreaker(name)
        return _breakers[name]
