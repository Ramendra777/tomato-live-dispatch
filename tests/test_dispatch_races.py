from __future__ import annotations

import asyncio
import uuid

import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.dispatch.models import Offer, OfferStatus
from app.dispatch.service import expire_stale_offers, offer_order_to_next_rider
from app.orders.models import Order, PaymentStatus
from app.riders.models import Rider
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors

REST_LAT = 12.9716
REST_LNG = 77.5946


async def _make_ready_order(
    client: AsyncClient,
    db: AsyncSession,
    customer_token: str,
    restaurant_id: str,
    restaurant_token: str,
) -> uuid.UUID:
    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer_token, f"race-{uuid.uuid4()}"),
        json=sample_order_body(restaurant_id),
    )
    assert created.status_code == 201, created.text
    order_uuid = uuid.UUID(created.json()["id"])

    await db.execute(
        update(Order).where(Order.id == order_uuid).values(payment_status=PaymentStatus.PAID.value)
    )
    await db.commit()

    assert (
        await client.post(
            f"/api/orders/{order_uuid}/status",
            headers=auth_headers(restaurant_token),
            json={"status": "ACCEPTED"},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/orders/{order_uuid}/status",
            headers=auth_headers(restaurant_token),
            json={"status": "READY"},
        )
    ).status_code == 200
    return order_uuid


async def _ping(client: AsyncClient, rider: dict, lat: float, lng: float) -> None:
    resp = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth_headers(rider["token"]),
        json={"lat": lat, "lng": lng},
    )
    assert resp.status_code == 200, resp.text


async def test_parallel_dispatch_same_order_creates_one_offer_and_reserves_one_slot(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=5, restaurants=1, customers=1, rider_capacity=2
    )
    for idx, rider in enumerate(actors["riders"]):
        await _ping(client, rider, REST_LAT + 0.001 * (idx + 1), REST_LNG)

    order_id = await _make_ready_order(
        client,
        db_session,
        actors["customers"][0]["token"],
        actors["restaurants"][0]["id"],
        actors["restaurants"][0]["token"],
    )

    async def _attempt():
        async with session_factory() as session:
            return await offer_order_to_next_rider(
                session, redis_client, order_id=order_id
            )

    results = await asyncio.gather(*[_attempt() for _ in range(10)])
    created_offers = [r for r in results if r is not None]
    assert len(created_offers) == 1

    active_count = (
        await db_session.execute(
            select(func.count(Offer.id)).where(
                Offer.order_id == order_id,
                Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value]),
            )
        )
    ).scalar_one()
    assert active_count == 1

    total_load = (
        await db_session.execute(select(func.coalesce(func.sum(Rider.active_load), 0)))
    ).scalar_one()
    assert total_load == 1


async def test_parallel_dispatch_never_exceeds_rider_capacity(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=1, restaurants=1, customers=1, rider_capacity=2
    )
    rider = actors["riders"][0]
    await _ping(client, rider, REST_LAT + 0.001, REST_LNG)

    order_ids = [
        await _make_ready_order(
            client,
            db_session,
            actors["customers"][0]["token"],
            actors["restaurants"][0]["id"],
            actors["restaurants"][0]["token"],
        )
        for _ in range(10)
    ]

    async def _attempt(oid: uuid.UUID):
        async with session_factory() as session:
            return await offer_order_to_next_rider(
                session, redis_client, order_id=oid
            )

    results = await asyncio.gather(*[_attempt(oid) for oid in order_ids])
    created_offers = [r for r in results if r is not None]
    assert len(created_offers) == 2

    rider_row = await db_session.get(Rider, uuid.UUID(rider["id"]))
    await db_session.refresh(rider_row)
    assert rider_row.active_load == 2


async def test_concurrent_accept_only_one_wins(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=1, restaurants=1, customers=1, rider_capacity=2
    )
    rider = actors["riders"][0]
    await _ping(client, rider, REST_LAT + 0.001, REST_LNG)
    order_id = await _make_ready_order(
        client,
        db_session,
        actors["customers"][0]["token"],
        actors["restaurants"][0]["id"],
        actors["restaurants"][0]["token"],
    )

    offer = await offer_order_to_next_rider(
        db_session, redis_client, order_id=order_id
    )
    assert offer is not None

    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
                headers=auth_headers(rider["token"]),
            )
            for _ in range(5)
        ]
    )
    assert sorted(r.status_code for r in responses) == [200] + [409] * 4

    order_row = await db_session.get(Order, order_id)
    await db_session.refresh(order_row)
    assert order_row.rider_id == uuid.UUID(rider["id"])


async def test_concurrent_expiry_sweepers_release_slot_once(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=1, restaurants=1, customers=1, rider_capacity=2
    )
    rider = actors["riders"][0]
    await _ping(client, rider, REST_LAT + 0.001, REST_LNG)
    order_id = await _make_ready_order(
        client,
        db_session,
        actors["customers"][0]["token"],
        actors["restaurants"][0]["id"],
        actors["restaurants"][0]["token"],
    )

    offer = await offer_order_to_next_rider(
        db_session, redis_client, order_id=order_id
    )
    assert offer is not None
    await db_session.execute(
        text("UPDATE offers SET expires_at = now() - interval '1 second' WHERE id = :id"),
        {"id": offer.id},
    )
    await db_session.commit()

    async def _sweep():
        async with session_factory() as session:
            return await expire_stale_offers(session)

    results = await asyncio.gather(*[_sweep() for _ in range(5)])
    non_empty = [r for r in results if r]
    assert len(non_empty) == 1
    assert non_empty[0] == [order_id]

    rider_row = await db_session.get(Rider, uuid.UUID(rider["id"]))
    await db_session.refresh(rider_row)
    assert rider_row.active_load == 0


async def test_accept_vs_expiry_race_stays_consistent(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=1, restaurants=1, customers=1, rider_capacity=1
    )
    rider = actors["riders"][0]
    await _ping(client, rider, REST_LAT + 0.001, REST_LNG)
    order_id = await _make_ready_order(
        client,
        db_session,
        actors["customers"][0]["token"],
        actors["restaurants"][0]["id"],
        actors["restaurants"][0]["token"],
    )

    offer = await offer_order_to_next_rider(
        db_session, redis_client, order_id=order_id
    )
    assert offer is not None

    async def _sweep():
        async with session_factory() as session:
            return await expire_stale_offers(session)

    await db_session.execute(
        text("UPDATE offers SET expires_at = now() - interval '1 millisecond' WHERE id = :id"),
        {"id": offer.id},
    )
    await db_session.commit()

    accept_resp, _ = await asyncio.gather(
        client.post(
            f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
            headers=auth_headers(rider["token"]),
        ),
        _sweep(),
    )

    offer_row = await db_session.get(Offer, offer.id)
    order_row = await db_session.get(Order, order_id)
    rider_row = await db_session.get(Rider, uuid.UUID(rider["id"]))
    await db_session.refresh(offer_row)
    await db_session.refresh(order_row)
    await db_session.refresh(rider_row)

    # Either accept won cleanly or expiry won cleanly—never split state.
    if accept_resp.status_code == 200:
        assert offer_row.status == OfferStatus.ACCEPTED.value
        assert order_row.rider_id == uuid.UUID(rider["id"])
        assert rider_row.active_load == 1
    else:
        assert accept_resp.status_code == 409
        assert offer_row.status == OfferStatus.EXPIRED.value
        assert order_row.rider_id is None
        assert rider_row.active_load == 0
