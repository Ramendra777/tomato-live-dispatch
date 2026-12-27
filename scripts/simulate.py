"""Load simulator: 100 moving riders and 300 orders over 2 minutes (configurable).

Verifies zero double assignments and zero rider capacity breaches in Postgres.

Usage (in-process against local Postgres + Redis, runs its own parallel workers):
    python scripts/simulate.py --riders 100 --orders 300 --duration-seconds 120

Usage (against a running API + worker deployment):
    python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 300 --duration-seconds 120
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import sys
import time
import uuid

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

BASE_LAT = 12.9716
BASE_LNG = 77.5946


def _sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = int(time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


async def _check_invariants(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with session_factory() as db:
        double_assigned = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT order_id
                        FROM offers
                        WHERE status IN ('PENDING', 'ACCEPTED')
                        GROUP BY order_id
                        HAVING COUNT(*) > 1
                    ) t
                    """
                )
            )
        ).scalar_one()

        over_capacity = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(*) FROM riders
                    WHERE active_load > capacity OR active_load < 0
                    """
                )
            )
        ).scalar_one()

        total_orders = (await db.execute(select(func.count(text("id"))).select_from(text("orders")))).scalar_one()
        assigned_orders = (
            await db.execute(
                text("SELECT COUNT(*) FROM orders WHERE rider_id IS NOT NULL")
            )
        ).scalar_one()
        delivered_orders = (
            await db.execute(
                text("SELECT COUNT(*) FROM orders WHERE status = 'DELIVERED'")
            )
        ).scalar_one()
        expired_offers = (
            await db.execute(
                text("SELECT COUNT(*) FROM offers WHERE status = 'EXPIRED'")
            )
        ).scalar_one()

    return {
        "total_orders": int(total_orders),
        "assigned_orders": int(assigned_orders),
        "delivered_orders": int(delivered_orders),
        "expired_offers": int(expired_offers),
        "double_assigned_orders": int(double_assigned),
        "over_capacity_riders": int(over_capacity),
    }


async def run_simulation(args: argparse.Namespace) -> int:
    from app.core.config import get_settings
    from app.core.database import get_db
    from app.core.redis import get_redis
    from app.dispatch.worker import process_one_queued_order, run_sweep_once
    from app.main import create_app
    import redis.asyncio as redis

    database_url = args.database_url or os.environ.get(
        "DATABASE_URL",
        "postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato",
    )
    redis_url = args.redis_url or os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    webhook_secret = args.webhook_secret or os.environ.get(
        "PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"
    )

    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    redis_client = redis.from_url(redis_url, decode_responses=True)

    stop_workers = asyncio.Event()
    worker_tasks: list[asyncio.Task] = []
    client_cm: httpx.AsyncClient

    if args.base_url:
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
        client_cm = httpx.AsyncClient(
            base_url=args.base_url, timeout=30.0, limits=limits
        )
    else:
        os.environ["ENABLE_EVAL_ENDPOINTS"] = "true"
        os.environ["PAYMENT_WEBHOOK_SECRET"] = webhook_secret
        get_settings.cache_clear()
        app = create_app()

        async def _override_db():
            async with session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_redis] = lambda: redis_client
        client_cm = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://simulator",
            timeout=30.0,
        )

        # Run multiple parallel dispatch workers to stress-test concurrency.
        async def _worker_loop() -> None:
            last_sweep = time.monotonic()
            while not stop_workers.is_set():
                await process_one_queued_order(
                    session_factory, redis_client, timeout_seconds=1
                )
                if time.monotonic() - last_sweep >= 0.5:
                    await run_sweep_once(
                        session_factory, redis_client, include_orphan_scan=True
                    )
                    last_sweep = time.monotonic()

        for _ in range(args.workers):
            worker_tasks.append(asyncio.create_task(_worker_loop()))

    start = time.monotonic()
    try:
        async with client_cm as client:
            seed_resp = await client.post(
                "/api/eval/actors",
                json={
                    "riders": args.riders,
                    "restaurants": args.restaurants,
                    "customers": args.customers,
                    "near": {"lat": BASE_LAT, "lng": BASE_LNG},
                    "rider_capacity": args.rider_capacity,
                },
            )
            seed_resp.raise_for_status()
            actors = seed_resp.json()
            riders = actors["riders"]
            restaurants = actors["restaurants"]
            customers = actors["customers"]

            # Seed initial rider positions around the city center.
            sem = asyncio.Semaphore(40)

            async def _ping_rider(r: dict, lat: float, lng: float) -> None:
                async with sem:
                    resp = await client.post(
                        f"/api/riders/{r['id']}/location",
                        headers={"Authorization": f"Bearer {r['token']}"},
                        json={"lat": lat, "lng": lng},
                    )
                    resp.raise_for_status()

            await asyncio.gather(
                *[
                    _ping_rider(
                        r,
                        BASE_LAT + random.uniform(-0.02, 0.02),
                        BASE_LNG + random.uniform(-0.02, 0.02),
                    )
                    for r in riders
                ]
            )

            # Background loop keeps riders moving and accepting/delivering offers.
            async def _rider_agent(r: dict) -> None:
                lat = BASE_LAT + random.uniform(-0.02, 0.02)
                lng = BASE_LNG + random.uniform(-0.02, 0.02)
                headers = {"Authorization": f"Bearer {r['token']}"}
                while not stop_workers.is_set():
                    lat += random.uniform(-0.001, 0.001)
                    lng += random.uniform(-0.001, 0.001)
                    await _ping_rider(r, lat, lng)

                    offers_resp = await client.get(
                        f"/api/riders/{r['id']}/offers", headers=headers
                    )
                    if offers_resp.status_code == 200:
                        for offer in offers_resp.json()["offers"]:
                            acc = await client.post(
                                f"/api/riders/{r['id']}/offers/{offer['offer_id']}/accept",
                                headers=headers,
                            )
                            if acc.status_code == 200:
                                oid = offer["order_id"]
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    headers=headers,
                                    json={"status": "PICKED_UP"},
                                )
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    headers=headers,
                                    json={"status": "DELIVERED"},
                                )
                    await asyncio.sleep(args.rider_poll_seconds)

            rider_tasks = [asyncio.create_task(_rider_agent(r)) for r in riders]

            # Create orders spread over duration_seconds.
            delay_between = args.duration_seconds / max(args.orders, 1)

            async def _submit_order(idx: int) -> None:
                cust = customers[idx % len(customers)]
                rest = restaurants[idx % len(restaurants)]
                resp = await client.post(
                    "/api/orders",
                    headers={
                        "Authorization": f"Bearer {cust['token']}",
                        "Idempotency-Key": f"sim-{uuid.uuid4()}",
                    },
                    json={
                        "restaurant_id": rest["id"],
                        "items": [{"name": "Combo Meal", "qty": 1, "unit_price": 199.0}],
                        "delivery_lat": BASE_LAT + random.uniform(-0.02, 0.02),
                        "delivery_lng": BASE_LNG + random.uniform(-0.02, 0.02),
                    },
                )
                resp.raise_for_status()
                order = resp.json()
                oid = order["id"]

                raw = json.dumps(
                    {
                        "id": f"sim-evt-{uuid.uuid4()}",
                        "type": "payment.succeeded",
                        "data": {"order_id": oid, "amount": order["total"]},
                    }
                ).encode("utf-8")
                pay = await client.post(
                    "/api/payments/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Signature": _sign_webhook(raw, webhook_secret),
                    },
                )
                pay.raise_for_status()

                rest_headers = {"Authorization": f"Bearer {rest['token']}"}
                await client.post(
                    f"/api/orders/{oid}/status",
                    headers=rest_headers,
                    json={"status": "ACCEPTED"},
                )
                await client.post(
                    f"/api/orders/{oid}/status",
                    headers=rest_headers,
                    json={"status": "READY"},
                )

            order_tasks: list[asyncio.Task] = []
            for idx in range(args.orders):
                order_tasks.append(asyncio.create_task(_submit_order(idx)))
                if delay_between > 0:
                    await asyncio.sleep(delay_between)

            await asyncio.gather(*order_tasks)
            # Allow riders and dispatch workers to finish draining in-flight orders.
            drain_deadline = time.monotonic() + args.drain_seconds
            while time.monotonic() < drain_deadline:
                stats = await _check_invariants(session_factory)
                if stats["delivered_orders"] >= args.orders:
                    break
                await asyncio.sleep(0.5)

            stop_workers.set()
            await asyncio.gather(*rider_tasks, *worker_tasks, return_exceptions=True)
    finally:
        stop_workers.set()
        for t in worker_tasks:
            t.cancel()
        stats = await _check_invariants(session_factory)
        elapsed = time.monotonic() - start
        await redis_client.aclose()
        await engine.dispose()

    report = {**stats, "elapsed_seconds": round(elapsed, 2)}
    print(json.dumps(report, indent=2))

    if stats["double_assigned_orders"] > 0 or stats["over_capacity_riders"] > 0:
        print("FAIL: Concurrency invariant breached!", file=sys.stderr)
        return 1
    print("PASS: Zero double assignments and zero capacity breaches.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tomato Live load simulator")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=100)
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--rider-capacity", type=int, default=2)
    parser.add_argument("--duration-seconds", type=float, default=120.0)
    parser.add_argument("--drain-seconds", type=float, default=15.0)
    parser.add_argument("--rider-poll-seconds", type=float, default=1.0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--base-url", type=str, default=None)
    parser.add_argument("--database-url", type=str, default=None)
    parser.add_argument("--redis-url", type=str, default=None)
    parser.add_argument("--webhook-secret", type=str, default=None)
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_simulation(parse_args())))
