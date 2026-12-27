from __future__ import annotations

import redis.asyncio as redis
from httpx import AsyncClient

from app.core.config import get_settings


async def test_rate_limit_blocks_excess_requests_with_429(
    client: AsyncClient,
    redis_client: redis.Redis,
    monkeypatch,
) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_REQUESTS_PER_MINUTE", "3")
    get_settings.cache_clear()
    try:
        for _ in range(3):
            resp = await client.get("/api/auth/me")
            assert resp.status_code == 401  # Not rate limited yet

        blocked = await client.get("/api/auth/me")
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "RATE_LIMITED"
        assert "Retry-After" in blocked.headers

        # Docs remain exempt from rate limiting.
        assert (await client.get("/docs")).status_code == 200
    finally:
        get_settings.cache_clear()
