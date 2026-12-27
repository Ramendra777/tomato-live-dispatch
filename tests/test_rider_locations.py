from __future__ import annotations

import time
import uuid

import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.riders.models import Rider
from app.riders.service import (
    find_nearest_available_riders,
    is_rider_online,
    record_rider_location,
)
from tests.conftest import auth_headers, seed_eval_actors

# Reference restaurant point (Bengaluru center)
ORIGIN_LAT = 12.9716
ORIGIN_LNG = 77.5946


async def test_rider_can_update_own_location(
    client: AsyncClient,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(client, riders=1, restaurants=0, customers=0)
    rider = actors["riders"][0]

    resp = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth_headers(rider["token"]),
        json={"lat": ORIGIN_LAT, "lng": ORIGIN_LNG},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rider_id"] == rider["id"]
    assert body["online"] is True

    assert await is_rider_online(redis_client, rider_id=uuid.UUID(rider["id"])) is True


async def test_wrong_rider_and_other_roles_cannot_update_location(
    client: AsyncClient,
) -> None:
    actors = await seed_eval_actors(client, riders=2, restaurants=1, customers=1)
    rider1, rider2 = actors["riders"]
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]

    for other in (rider2, customer, restaurant):
        resp = await client.post(
            f"/api/riders/{rider1['id']}/location",
            headers=auth_headers(other["token"]),
            json={"lat": ORIGIN_LAT, "lng": ORIGIN_LNG},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "FORBIDDEN"


async def test_riders_silent_for_over_60_seconds_are_offline(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(client, riders=2, restaurants=0, customers=0)
    fresh_id = uuid.UUID(actors["riders"][0]["id"])
    stale_id = uuid.UUID(actors["riders"][1]["id"])
    now = time.time()

    await record_rider_location(
        redis_client, rider_id=fresh_id, lat=ORIGIN_LAT, lng=ORIGIN_LNG, timestamp=now - 10
    )
    await record_rider_location(
        redis_client, rider_id=stale_id, lat=ORIGIN_LAT, lng=ORIGIN_LNG, timestamp=now - 61
    )

    assert await is_rider_online(redis_client, rider_id=fresh_id, now=now) is True
    assert await is_rider_online(redis_client, rider_id=stale_id, now=now) is False

    nearby = await find_nearest_available_riders(
        db_session,
        redis_client,
        lat=ORIGIN_LAT,
        lng=ORIGIN_LNG,
        radius_km=5.0,
        now=now,
    )
    assert [r.rider_id for r in nearby] == [fresh_id]


async def test_nearest_available_riders_ordering_radius_and_capacity(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(
        client, riders=4, restaurants=0, customers=0, rider_capacity=2
    )
    closest_id = uuid.UUID(actors["riders"][0]["id"])
    middle_id = uuid.UUID(actors["riders"][1]["id"])
    full_id = uuid.UUID(actors["riders"][2]["id"])
    far_id = uuid.UUID(actors["riders"][3]["id"])
    now = time.time()

    # ~0.2 km away (closest, available)
    await record_rider_location(
        redis_client, rider_id=closest_id, lat=12.9734, lng=ORIGIN_LNG, timestamp=now
    )
    # ~1.1 km away (middle, available)
    await record_rider_location(
        redis_client, rider_id=middle_id, lat=12.9816, lng=ORIGIN_LNG, timestamp=now
    )
    # At the origin, but full capacity (must be excluded)
    await record_rider_location(
        redis_client, rider_id=full_id, lat=ORIGIN_LAT, lng=ORIGIN_LNG, timestamp=now
    )
    await db_session.execute(
        update(Rider).where(Rider.id == full_id).values(active_load=2)
    )
    await db_session.commit()

    # ~11 km away (outside 5 km radius, must be excluded)
    await record_rider_location(
        redis_client, rider_id=far_id, lat=13.0716, lng=ORIGIN_LNG, timestamp=now
    )

    nearby = await find_nearest_available_riders(
        db_session,
        redis_client,
        lat=ORIGIN_LAT,
        lng=ORIGIN_LNG,
        radius_km=5.0,
        now=now,
    )
    assert [r.rider_id for r in nearby] == [closest_id, middle_id]
    assert nearby[0].distance_km < nearby[1].distance_km
