"""Per-IP sliding-window rate limiter. In-memory by default (single-process only - each
worker/instance would keep its own counters, multiplying the effective limit). Set
REDIS_URL to share the limit across every process/instance instead."""
from __future__ import annotations

import random
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

from .config import settings


def _client_ip(request: Request) -> str:
    # Only trust X-Forwarded-For if explicitly configured to - otherwise any client can
    # set this header themselves and get a fresh rate-limit bucket on every request.
    if settings.trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class InMemoryLimiter:
    """Sliding window per key, kept in a process-local dict."""

    def __init__(self):
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.time()
        q = self._hits[key]
        while q and q[0] <= now - window_seconds:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


class RedisLimiter:
    """Sliding window shared across every process/instance via a Redis sorted set."""

    def __init__(self, url: str):
        import redis  # lazy import - only needed when REDIS_URL is set
        self._r = redis.Redis.from_url(url, decode_responses=True)

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.time()
        rkey = f"lexa:rl:{key}"
        member = f"{now}:{random.random()}"  # unique even if two hits land on the same tick
        p = self._r.pipeline()
        p.zremrangebyscore(rkey, 0, now - window_seconds)
        p.zcard(rkey)
        p.zadd(rkey, {member: now})
        p.expire(rkey, window_seconds)
        _, count, _, _ = p.execute()
        return count < limit


_limiter: InMemoryLimiter | RedisLimiter | None = None


def get_limiter() -> InMemoryLimiter | RedisLimiter:
    global _limiter
    if _limiter is None:
        _limiter = RedisLimiter(settings.redis_url) if settings.redis_url else InMemoryLimiter()
    return _limiter


async def rate_limit(request: Request) -> None:
    ip = _client_ip(request)
    if not get_limiter().allow(ip, settings.rate_limit_requests, settings.rate_limit_window_seconds):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Rate limit exceeded. Slow down and try again shortly.")
