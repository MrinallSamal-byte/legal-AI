"""Rate limiter tests: sliding window behavior and the X-Forwarded-For trust boundary."""
from __future__ import annotations

from app.ratelimit import InMemoryLimiter, _client_ip
from app.config import settings


def test_in_memory_limiter_allows_then_blocks():
    lim = InMemoryLimiter()
    for _ in range(5):
        assert lim.allow("1.2.3.4", limit=5, window_seconds=60)
    assert not lim.allow("1.2.3.4", limit=5, window_seconds=60)


def test_in_memory_limiter_keys_are_independent():
    lim = InMemoryLimiter()
    for _ in range(5):
        assert lim.allow("1.1.1.1", limit=5, window_seconds=60)
    # A different key has its own bucket, unaffected by the first IP being exhausted.
    assert lim.allow("2.2.2.2", limit=5, window_seconds=60)


def test_in_memory_limiter_window_expires(monkeypatch):
    import app.ratelimit as m
    t = [1000.0]
    monkeypatch.setattr(m.time, "time", lambda: t[0])
    lim = InMemoryLimiter()
    for _ in range(3):
        assert lim.allow("5.5.5.5", limit=3, window_seconds=10)
    assert not lim.allow("5.5.5.5", limit=3, window_seconds=10)
    t[0] += 11  # advance past the window
    assert lim.allow("5.5.5.5", limit=3, window_seconds=10)


class _FakeRequest:
    def __init__(self, headers, client_host):
        self.headers = headers
        self.client = type("C", (), {"host": client_host})() if client_host else None


def test_client_ip_ignores_forwarded_for_by_default(monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9"}, "10.0.0.1")
    assert _client_ip(req) == "10.0.0.1"  # spoofed header must not be trusted


def test_client_ip_honors_forwarded_for_when_trusted(monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9, 10.0.0.1"}, "10.0.0.1")
    assert _client_ip(req) == "9.9.9.9"
