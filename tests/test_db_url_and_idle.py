from __future__ import annotations

import uuid

import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import normalize_database_url
from app.dispatch.service import (
    DISPATCH_OFFER_EXPIRIES_KEY,
    DISPATCH_QUEUE_KEY,
    offer_order_to_next_rider,
    recover_pending_work,
)
from app.dispatch.worker import run_sweep_once
from app.orders.models import Order, PaymentStatus
from sqlalchemy import update
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


def test_normalize_database_url_for_neon_and_postgres() -> None:
    neon_url = (
        "postgresql://user:pass@ep-cool-host.us-east-2.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    url, connect_args = normalize_database_url(neon_url)
    assert url == "postgresql+asyncpg://user:pass@ep-cool-host.us-east-2.aws.neon.tech/neondb"
    assert connect_args == {"ssl": "require"}

    neon_pooler_url = (
        "postgresql://user:pass@ep-cool-host-pooler.c-5.us-west-2.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    url_p, connect_args_p = normalize_database_url(neon_pooler_url)
    assert url_p == "postgresql+asyncpg://user:pass@ep-cool-host-pooler.c-5.us-west-2.aws.neon.tech/neondb"
    assert connect_args_p == {"ssl": "require", "statement_cache_size": 0}

    legacy_url = "postgres://user:pass@host:5432/db?sslmode=verify-full"
    url2, connect_args2 = normalize_database_url(legacy_url)
    assert url2 == "postgresql+asyncpg://user:pass@host:5432/db"
    assert connect_args2 == {"ssl": "require"}

    local_url = "postgresql+asyncpg://tomato:pw@localhost:5432/tomato"
    url3, connect_args3 = normalize_database_url(local_url)
    assert url3 == local_url
    assert connect_args3 == {}


async def test_health_skips_db_by_default_and_checks_when_requested(
    client: AsyncClient,
) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "redis": "ok", "db": "skipped"}

    resp_db = await client.get("/health?check_db=true")
    assert resp_db.status_code == 200
    assert resp_db.json() == {"status": "ok", "redis": "ok", "db": "ok"}


async def test_idle_worker_sweep_skips_postgres_when_redis_has_no_due_offers(
    redis_client: redis.Redis,
) -> None:
    called = False

    def exploding_session_factory():
        nonlocal called
        called = True
        raise AssertionError("Idle worker must not open a Postgres session!")

    stats = await run_sweep_once(
        exploding_session_factory,  # type: ignore[arg-type]
        redis_client,
        include_orphan_scan=False,
        use_redis_schedule=True,
    )
    assert called is False
    assert stats == {"expired_orders": 0, "requeued_orders": 0}


async def test_recover_reseeds_redis_expiries_and_redis_schedule_expires_offer(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=2, restaurants=1, customers=1, rider_capacity=1
    )
    rider1, rider2 = actors["riders"]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    await client.post(
        f"/api/riders/{rider1['id']}/location",
        headers=auth_headers(rider1["token"]),
        json={"lat": 12.972, "lng": 77.5946},
    )
    await client.post(
        f"/api/riders/{rider2['id']}/location",
        headers=auth_headers(rider2["token"]),
        json={"lat": 12.982, "lng": 77.5946},
    )

    created = await client.post(
        "/api/orders",
        headers=auth_headers(cust["token"], "idle-sched-1"),
        json=sample_order_body(rest["id"]),
    )
    order_id = uuid.UUID(created.json()["id"])
    await db_session.execute(
        update(Order).where(Order.id == order_id).values(payment_status=PaymentStatus.PAID.value)
    )
    await db_session.commit()
    await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(rest["token"]),
        json={"status": "ACCEPTED"},
    )
    await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(rest["token"]),
        json={"status": "READY"},
    )
    await redis_client.delete(DISPATCH_QUEUE_KEY)

    offer = await offer_order_to_next_rider(
        db_session, redis_client, order_id=order_id
    )
    assert offer is not None
    offer_id = offer.id
    # Offer is scheduled in Redis sorted set automatically.
    assert await redis_client.zscore(DISPATCH_OFFER_EXPIRIES_KEY, str(offer_id)) is not None

    # Simulate free Redis losing all keys on restart -> recover re-seeds from Postgres!
    await redis_client.delete(DISPATCH_OFFER_EXPIRIES_KEY)
    stats = await recover_pending_work(db_session, redis_client)
    assert stats["scheduled_offers"] == 1
    assert await redis_client.zscore(DISPATCH_OFFER_EXPIRIES_KEY, str(offer_id)) is not None

    # Fast-forward expiry in BOTH Postgres & Redis -> Redis-scheduled sweep fires!
    await db_session.execute(
        text("UPDATE offers SET expires_at = now() - interval '2 seconds' WHERE id = :id"),
        {"id": offer_id},
    )
    await db_session.commit()
    await redis_client.zadd(DISPATCH_OFFER_EXPIRIES_KEY, {str(offer_id): 1.0})

    sweep = await run_sweep_once(
        session_factory,
        redis_client,
        include_orphan_scan=False,
        use_redis_schedule=True,
    )
    assert sweep == {"expired_orders": 1, "requeued_orders": 1}
    assert await redis_client.zscore(DISPATCH_OFFER_EXPIRIES_KEY, str(offer_id)) is None
    assert await redis_client.lpop(DISPATCH_QUEUE_KEY) == str(order_id)
