from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator

import pytest
import redis.asyncio as redis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# Set safe test defaults before importing the app.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato_test",
)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ.setdefault("JWT_SECRET_KEY", "test-only-jwt-secret-not-for-production")
os.environ.setdefault("PAYMENT_WEBHOOK_SECRET", "test-only-webhook-secret")
os.environ["ENABLE_EVAL_ENDPOINTS"] = "true"

from app.core.config import get_settings  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.redis import get_redis  # noqa: E402
from app.main import create_app  # noqa: E402

get_settings.cache_clear()

TRUNCATE_SQL = text(
    """
    TRUNCATE TABLE
        idempotency_keys,
        payment_events,
        offers,
        orders,
        restaurants,
        riders,
        users
    CASCADE
    """
)


@pytest.fixture(scope="session", autouse=True)
def run_migrations() -> None:
    """Apply Alembic migrations once to the real Postgres test database."""
    env = os.environ.copy()
    env["DATABASE_URL"] = TEST_DATABASE_URL
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=env,
    )


@pytest.fixture()
async def session_factory():
    # NullPool ensures concurrent requests use separate real Postgres connections.
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as session:
        await session.execute(TRUNCATE_SQL)
        await session.commit()

    yield factory

    async with factory() as session:
        await session.execute(TRUNCATE_SQL)
        await session.commit()
    await engine.dispose()


@pytest.fixture()
async def db_session(session_factory) -> AsyncGenerator[AsyncSession, None]:
    async with session_factory() as session:
        yield session


@pytest.fixture()
async def redis_client() -> AsyncGenerator[redis.Redis, None]:
    client = redis.from_url(TEST_REDIS_URL, decode_responses=True)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture()
async def app(session_factory, redis_client):
    get_settings.cache_clear()
    application = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    def _override_get_redis() -> redis.Redis:
        return redis_client

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_redis] = _override_get_redis
    yield application
    application.dependency_overrides.clear()


@pytest.fixture()
async def client(app) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def seed_eval_actors(
    client: AsyncClient,
    *,
    riders: int = 1,
    restaurants: int = 1,
    customers: int = 1,
    rider_capacity: int = 2,
) -> dict:
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": rider_capacity,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def auth_headers(token: str, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def sample_order_body(restaurant_id: str | uuid.UUID, price: float = 150.0) -> dict:
    return {
        "restaurant_id": str(restaurant_id),
        "items": [{"name": "Margherita Pizza", "qty": 2, "unit_price": price}],
        "delivery_lat": 12.975,
        "delivery_lng": 77.601,
    }
