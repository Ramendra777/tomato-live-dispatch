from __future__ import annotations

import logging
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.config import get_settings
from app.core.errors import error_response
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

EXEMPT_PATHS = {"/health", "/docs", "/redoc", "/openapi.json"}


def register_rate_limiter(app: FastAPI) -> None:
    """Simple Redis-backed fixed-window rate limiter per client IP."""

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        settings = get_settings()
        if not settings.rate_limit_enabled or request.url.path in EXEMPT_PATHS:
            return await call_next(request)

        # Allow dependency_overrides[get_redis] in tests to supply the test client.
        redis_provider = app.dependency_overrides.get(get_redis, get_redis)
        redis_client = redis_provider()

        client_ip = request.client.host if request.client else "unknown"
        now = int(time.time())
        window = now // 60
        key = f"ratelimit:{client_ip}:{window}"
        limit = settings.rate_limit_requests_per_minute

        try:
            async with redis_client.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, 65)
                count, _ = await pipe.execute()
        except Exception as exc:
            # Fail open on Redis hiccup so traffic isn't blocked by rate-limiter errors.
            logger.warning("Rate limiter skipped due to Redis error: %s", exc)
            return await call_next(request)

        if int(count) > limit:
            retry_after = max(1, 60 - (now % 60))
            response: JSONResponse = error_response(
                status_code=429,
                code="RATE_LIMITED",
                message="Too many requests; please slow down",
                details={"limit_per_minute": limit, "retry_after_seconds": retry_after},
            )
            response.headers["Retry-After"] = str(retry_after)
            return response

        return await call_next(request)
