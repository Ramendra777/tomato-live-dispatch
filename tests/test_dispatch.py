from __future__ import annotations

import uuid

import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.dispatch.models import Offer, OfferStatus
from app.dispatch.service import (
    DISPATCH_QUEUE_KEY,
    expire_stale_offers,
    offer_order_to_next_rider,
    recover_pending_work,
)
from app.dispatch.worker import process_one_queued_order
from app.orders.models import Order, PaymentStatus
from app.riders.models import Rider
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors

RESTAURANT_LAT = 12.9716
RESTAURANT_LNG = 77.5946


async def _make_ready_order(
    client: AsyncClient,
    db: AsyncSession,
    customer_token: str,
    restaurant_id: str,
    restaurant_token: str,
) -> str:
    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer_token, f"disp-{uuid.uuid4()}"),
        json=sample_order_body(restaurant_id),
    )
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]

    await db.execute(
        update(Order)
        .where(Order.id == uuid.UUID(order_id))
        .values(payment_status=PaymentStatus.PAID.value)
    )
    await db.commit()

    assert (
        await client.post(
            f"/api/orders/{order_id}/status",
            headers=auth_headers(restaurant_token),
            json={"status": "ACCEPTED"},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/orders/{order_id}/status",
            headers=auth_headers(restaurant_token),
            json={"status": "READY"},
        )
    ).status_code == 200
    return order_id


async def _ping(client: AsyncClient, rider: dict, lat: float, lng: float) -> None:
    resp = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth_headers(rider["token"]),
        json={"lat": lat, "lng": lng},
    )
    assert resp.status_code == 200, resp.text


async def test_ready_enqueues_dispatch_and_worker_offers_nearest_rider(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=2, restaurants=1, customers=1, rider_capacity=2
    )
    near_rider, far_rider = actors["riders"]
    restaurant = actors["restaurants"][0]
    customer = actors["customers"][0]

    await _ping(client, near_rider, RESTAURANT_LAT + 0.001, RESTAURANT_LNG)
    await _ping(client, far_rider, RESTAURANT_LAT + 0.02, RESTAURANT_LNG)

    order_id = await _make_ready_order(
        client, db_session, customer["token"], restaurant["id"], restaurant["token"]
    )

    # HTTP READY does NOT create an offer synchronously; it enqueues work.
    assert await redis_client.llen(DISPATCH_QUEUE_KEY) == 1
    offers_before = await client.get(
        f"/api/riders/{near_rider['id']}/offers",
        headers=auth_headers(near_rider["token"]),
    )
    assert offers_before.status_code == 200
    assert offers_before.json() == {"offers": []}

    # Worker pops queue and offers to the nearest rider.
    processed = await process_one_queued_order(session_factory, redis_client, timeout_seconds=1)
    assert processed is True

    near_offers = await client.get(
        f"/api/riders/{near_rider['id']}/offers",
        headers=auth_headers(near_rider["token"]),
    )
    assert near_offers.status_code == 200
    payload = near_offers.json()
    assert len(payload["offers"]) == 1
    assert set(payload["offers"][0].keys()) == {"offer_id", "order_id"}
    assert payload["offers"][0]["order_id"] == order_id

    far_offers = await client.get(
        f"/api/riders/{far_rider['id']}/offers",
        headers=auth_headers(far_rider["token"]),
    )
    assert far_offers.json() == {"offers": []}

    # Wrong rider cannot read another rider's offers.
    denied = await client.get(
        f"/api/riders/{near_rider['id']}/offers",
        headers=auth_headers(far_rider["token"]),
    )
    assert denied.status_code == 403

    # Capacity slot was reserved atomically when offered.
    rider_row = await db_session.get(Rider, uuid.UUID(near_rider["id"]))
    await db_session.refresh(rider_row)
    assert rider_row.active_load == 1

    # Accepting assigns order.rider_id and keeps active_load at 1.
    offer_id = payload["offers"][0]["offer_id"]
    accept = await client.post(
        f"/api/riders/{near_rider['id']}/offers/{offer_id}/accept",
        headers=auth_headers(near_rider["token"]),
    )
    assert accept.status_code == 200, accept.text
    assert accept.json()["status"] == "ACCEPTED"

    order_resp = await client.get(
        f"/api/orders/{order_id}", headers=auth_headers(customer["token"])
    )
    assert order_resp.json()["rider_id"] == near_rider["id"]

    await db_session.refresh(rider_row)
    assert rider_row.active_load == 1

    # Delivery releases the rider capacity slot.
    assert (
        await client.post(
            f"/api/orders/{order_id}/status",
            headers=auth_headers(near_rider["token"]),
            json={"status": "PICKED_UP"},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/orders/{order_id}/status",
            headers=auth_headers(near_rider["token"]),
            json={"status": "DELIVERED"},
        )
    ).status_code == 200
    await db_session.refresh(rider_row)
    assert rider_row.active_load == 0


async def test_late_accept_returns_409_and_expiry_moves_to_next_rider(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=2, restaurants=1, customers=1, rider_capacity=1
    )
    rider1, rider2 = actors["riders"]
    restaurant = actors["restaurants"][0]
    customer = actors["customers"][0]

    await _ping(client, rider1, RESTAURANT_LAT + 0.001, RESTAURANT_LNG)
    await _ping(client, rider2, RESTAURANT_LAT + 0.01, RESTAURANT_LNG)

    order_id = await _make_ready_order(
        client, db_session, customer["token"], restaurant["id"], restaurant["token"]
    )
    offer1 = await offer_order_to_next_rider(
        db_session, redis_client, order_id=uuid.UUID(order_id)
    )
    assert offer1 is not None and offer1.rider_id == uuid.UUID(rider1["id"])

    # Force expiry in Postgres clock.
    await db_session.execute(
        text("UPDATE offers SET expires_at = now() - interval '1 second' WHERE id = :id"),
        {"id": offer1.id},
    )
    await db_session.commit()

    # Late accept must return 409 even before the expiry sweeper runs.
    late = await client.post(
        f"/api/riders/{rider1['id']}/offers/{offer1.id}/accept",
        headers=auth_headers(rider1["token"]),
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED_OR_UNAVAILABLE"

    # Expiry sweep releases rider1's slot and returns order_id for re-dispatch.
    expired_orders = await expire_stale_offers(db_session)
    assert expired_orders == [uuid.UUID(order_id)]

    r1_row = await db_session.get(Rider, uuid.UUID(rider1["id"]))
    await db_session.refresh(r1_row)
    assert r1_row.active_load == 0

    o1_row = await db_session.get(Offer, offer1.id)
    await db_session.refresh(o1_row)
    assert o1_row.status == OfferStatus.EXPIRED.value

    # Next dispatch offers to rider2 (skipping rider1 who already timed out).
    offer2 = await offer_order_to_next_rider(
        db_session, redis_client, order_id=uuid.UUID(order_id)
    )
    assert offer2 is not None and offer2.rider_id == uuid.UUID(rider2["id"])


async def test_recover_pending_work_after_restart(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=2, restaurants=1, customers=1, rider_capacity=1
    )
    rider1, rider2 = actors["riders"]
    restaurant = actors["restaurants"][0]
    customer = actors["customers"][0]

    await _ping(client, rider1, RESTAURANT_LAT + 0.001, RESTAURANT_LNG)
    await _ping(client, rider2, RESTAURANT_LAT + 0.01, RESTAURANT_LNG)

    # Order 1: queue message lost (simulates Redis/worker restart).
    order1_id = await _make_ready_order(
        client, db_session, customer["token"], restaurant["id"], restaurant["token"]
    )
    # Order 2: stuck PENDING offer that already expired.
    order2_id = await _make_ready_order(
        client, db_session, customer["token"], restaurant["id"], restaurant["token"]
    )
    await redis_client.delete(DISPATCH_QUEUE_KEY)

    expired_offer = await offer_order_to_next_rider(
        db_session, redis_client, order_id=uuid.UUID(order2_id)
    )
    assert expired_offer is not None
    await db_session.execute(
        text("UPDATE offers SET expires_at = now() - interval '5 seconds' WHERE id = :id"),
        {"id": expired_offer.id},
    )
    await db_session.commit()

    stats = await recover_pending_work(db_session, redis_client)
    assert stats["expired_offers"] == 1
    assert stats["requeued_orders"] == 2
    assert await redis_client.llen(DISPATCH_QUEUE_KEY) == 2

    queued = {
        await redis_client.lpop(DISPATCH_QUEUE_KEY),
        await redis_client.lpop(DISPATCH_QUEUE_KEY),
    }
    assert queued == {order1_id, order2_id}
