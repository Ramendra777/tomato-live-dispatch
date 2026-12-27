from __future__ import annotations

import asyncio
import json
import uuid

import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.orders.models import Order, OrderStatus, PaymentStatus
from app.tracking.service import (
    estimate_eta,
    order_events_channel,
    publish_order_event,
    publish_rider_location_event,
)
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


def test_estimate_eta_decreases_as_rider_approaches() -> None:
    far_dist, far_eta = estimate_eta(
        status=OrderStatus.PICKED_UP.value,
        rider_lat=12.90,
        rider_lng=77.59,
        restaurant_lat=12.97,
        restaurant_lng=77.59,
        delivery_lat=12.98,
        delivery_lng=77.60,
    )
    near_dist, near_eta = estimate_eta(
        status=OrderStatus.PICKED_UP.value,
        rider_lat=12.975,
        rider_lng=77.598,
        restaurant_lat=12.97,
        restaurant_lng=77.59,
        delivery_lat=12.98,
        delivery_lng=77.60,
    )
    assert far_dist is not None and near_dist is not None
    assert far_eta is not None and near_eta is not None
    assert near_dist < far_dist
    assert near_eta < far_eta

    done_dist, done_eta = estimate_eta(
        status=OrderStatus.DELIVERED.value,
        rider_lat=12.98,
        rider_lng=77.60,
        restaurant_lat=12.97,
        restaurant_lng=77.59,
        delivery_lat=12.98,
        delivery_lng=77.60,
    )
    assert done_dist == 0.0
    assert done_eta == 0


async def test_track_order_enforces_auth(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=2, restaurants=1, riders=0)
    c1, c2 = actors["customers"]
    rest = actors["restaurants"][0]

    created = await client.post(
        "/api/orders",
        headers=auth_headers(c1["token"], "sse-acl-1"),
        json=sample_order_body(rest["id"]),
    )
    order_id = created.json()["id"]

    assert (await client.get(f"/api/orders/{order_id}/track")).status_code == 401
    denied = await client.get(
        f"/api/orders/{order_id}/track", headers=auth_headers(c2["token"])
    )
    assert denied.status_code == 403


async def test_track_order_streams_snapshot_location_eta_and_terminal_status(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]

    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "sse-live-1"),
        json={
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Biryani", "qty": 1, "unit_price": 250.0}],
            "delivery_lat": 13.02,
            "delivery_lng": 77.5946,
        },
    )
    order_id = created.json()["id"]
    rider_uuid = uuid.UUID(rider["id"])
    order_uuid = uuid.UUID(order_id)

    # Put order in PICKED_UP with assigned rider and initial ping.
    await db_session.execute(
        update(Order)
        .where(Order.id == order_uuid)
        .values(
            payment_status=PaymentStatus.PAID.value,
            status=OrderStatus.PICKED_UP.value,
            rider_id=rider_uuid,
        )
    )
    await db_session.commit()
    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth_headers(rider["token"]),
        json={"lat": 12.9716, "lng": 77.5946},
    )

    received: list[tuple[str, dict]] = []

    async def publish_updates() -> None:
        # Wait until SSE subscriber is connected.
        for _ in range(40):
            subs = await redis_client.pubsub_numsub(order_events_channel(order_uuid))
            if subs and subs[0][1] >= 1:
                break
            await asyncio.sleep(0.05)

        await publish_rider_location_event(
            redis_client,
            rider_uuid,
            lat=13.01,
            lng=77.5946,
            timestamp=1700000005.0,
        )
        await asyncio.sleep(0.05)
        await publish_order_event(
            redis_client,
            order_uuid,
            {"event": "status", "status": OrderStatus.DELIVERED.value},
        )

    pub_task = asyncio.create_task(publish_updates())
    async with client.stream(
        "GET",
        f"/api/orders/{order_id}/track",
        headers=auth_headers(customer["token"]),
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]

        current_event = ""
        async for line in resp.aiter_lines():
            if line.startswith("event: "):
                current_event = line.removeprefix("event: ").strip()
            elif line.startswith("data: "):
                payload = json.loads(line.removeprefix("data: ").strip())
                received.append((current_event, payload))

    await pub_task

    events = [name for name, _ in received]
    assert events == ["snapshot", "location", "status"]

    snapshot = received[0][1]
    loc_update = received[1][1]
    final_status = received[2][1]

    assert snapshot["status"] == "PICKED_UP"
    assert loc_update["distance_km"] < snapshot["distance_km"]
    assert loc_update["eta_minutes"] < snapshot["eta_minutes"]
    assert final_status["status"] == "DELIVERED"
    assert final_status["eta_minutes"] == 0
