"""Redis, in-memory, and no-op adapters for Cache-Aside and fixed-window Rate Limiting."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from redis import asyncio as aioredis
from redis.exceptions import RedisError

from src.domain.ports import RateLimitResult

logger = logging.getLogger(__name__)

# Atomic fixed-window counter in Redis: increments counter, sets TTL on first hit,
# and returns {current_count, remaining_ttl_seconds}.
_RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('TTL', KEYS[1])
if ttl < 0 then
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


class NoopCacheAdapter:
    """Disables caching (used when CACHE_ENABLED=false for comparison benchmarks)."""

    async def get(self, key: str) -> str | None:
        return None

    async def set(self, key: str, value: str, *, ttl_seconds: int) -> None:
        return None

    async def delete(self, *keys: str) -> None:
        return None


class InMemoryCacheAdapter:
    """TTL-aware in-memory cache for local runs and unit tests without Redis."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[float, str]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> str | None:
        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() >= expires_at:
                self._store.pop(key, None)
                return None
            return value

    async def set(self, key: str, value: str, *, ttl_seconds: int) -> None:
        async with self._lock:
            self._store[key] = (time.monotonic() + ttl_seconds, value)

    async def delete(self, *keys: str) -> None:
        async with self._lock:
            for key in keys:
                self._store.pop(key, None)


class RedisCacheAdapter:
    """Async Redis Cache-Aside adapter with fail-open degradation on Redis outages."""

    def __init__(self, redis_client: aioredis.Redis, *, owns_client: bool = False) -> None:
        self._client = redis_client
        self._owns_client = owns_client

    @classmethod
    def from_url(cls, redis_url: str) -> RedisCacheAdapter:
        client: aioredis.Redis = aioredis.from_url(
            redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        return cls(client, owns_client=True)

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except RedisError as error:
            logger.warning("Redis ping failed: %s", error)
            return False

    async def get(self, key: str) -> str | None:
        try:
            value = await self._client.get(key)
            return str(value) if value is not None else None
        except RedisError as error:
            logger.warning("Redis GET failed for %s: %s", key, error)
            return None

    async def set(self, key: str, value: str, *, ttl_seconds: int) -> None:
        try:
            await self._client.set(key, value, ex=ttl_seconds)
        except RedisError as error:
            logger.warning("Redis SET failed for %s: %s", key, error)

    async def delete(self, *keys: str) -> None:
        if not keys:
            return
        try:
            await self._client.delete(*keys)
        except RedisError as error:
            logger.warning("Redis DELETE failed for %s: %s", keys, error)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class NoopRateLimiter:
    """Allows all requests when RATE_LIMIT_ENABLED=false."""

    async def check(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        return RateLimitResult(allowed=True, limit=limit, remaining=limit, retry_after=0)


class InMemoryRateLimiter:
    """Fixed-window rate limiter for local development and unit tests without Redis."""

    def __init__(self) -> None:
        self._windows: dict[str, tuple[float, int]] = {}
        self._lock = asyncio.Lock()

    async def check(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        now = time.monotonic()
        async with self._lock:
            entry = self._windows.get(key)
            if entry is None or now >= entry[0]:
                expires_at = now + window_seconds
                count = 1
            else:
                expires_at, count = entry[0], entry[1] + 1
            self._windows[key] = (expires_at, count)
            retry_after = max(1, math.ceil(expires_at - now))
            allowed = count <= limit
            remaining = max(0, limit - count)
            return RateLimitResult(
                allowed=allowed,
                limit=limit,
                remaining=remaining,
                retry_after=0 if allowed else retry_after,
            )


class RedisRateLimiter:
    """Atomic Redis fixed-window rate limiter using a Lua script (fail-open on Redis error)."""

    def __init__(self, redis_client: aioredis.Redis, *, owns_client: bool = False) -> None:
        self._client = redis_client
        self._owns_client = owns_client

    @classmethod
    def from_url(cls, redis_url: str) -> RedisRateLimiter:
        client: aioredis.Redis = aioredis.from_url(
            redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        return cls(client, owns_client=True)

    async def check(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        namespaced = f"ratelimit:{key}"
        try:
            raw: Any = await self._client.eval(_RATE_LIMIT_LUA, 1, namespaced, window_seconds)
            count = int(raw[0])
            ttl = max(1, int(raw[1]))
        except RedisError as error:
            logger.warning("Redis rate-limit check failed for %s: %s", key, error)
            return RateLimitResult(allowed=True, limit=limit, remaining=limit, retry_after=0)
        allowed = count <= limit
        remaining = max(0, limit - count)
        return RateLimitResult(
            allowed=allowed,
            limit=limit,
            remaining=remaining,
            retry_after=0 if allowed else ttl,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
