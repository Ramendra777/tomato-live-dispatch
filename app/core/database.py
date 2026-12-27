from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


def normalize_database_url(raw_url: str) -> tuple[str, dict[str, Any]]:
    """Convert Postgres URLs (including Neon SSL params) for SQLAlchemy + asyncpg.

    - Rewrites postgres:// and postgresql:// to postgresql+asyncpg://.
    - Strips channel_binding (unsupported by asyncpg).
    - Maps sslmode=... into asyncpg connect_args['ssl'].
    """
    parts = urlsplit(raw_url)
    scheme = parts.scheme
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"

    connect_args: dict[str, Any] = {}
    filtered_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lower_key = key.lower()
        if lower_key == "sslmode":
            mode = value.lower()
            if mode == "disable":
                connect_args["ssl"] = False
            elif mode in ("require", "verify-ca", "verify-full", "prefer"):
                connect_args["ssl"] = "require"
        elif lower_key == "channel_binding":
            continue
        else:
            filtered_params.append((key, value))

    # Neon's -pooler endpoint uses PgBouncer transaction pooling, which
    # doesn't support asyncpg prepared-statement caching cleanly.
    if "-pooler." in parts.netloc.lower():
        connect_args["statement_cache_size"] = 0

    normalized_url = urlunsplit(
        (scheme, parts.netloc, parts.path, urlencode(filtered_params), parts.fragment)
    )
    return normalized_url, connect_args


settings = get_settings()
_db_url, _db_connect_args = normalize_database_url(settings.database_url)

engine: AsyncEngine = create_async_engine(
    _db_url,
    echo=False,
    pool_pre_ping=True,
    pool_size=20,
    max_overflow=30,
    connect_args=_db_connect_args,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield one async database session per request."""
    async with AsyncSessionLocal() as session:
        yield session
