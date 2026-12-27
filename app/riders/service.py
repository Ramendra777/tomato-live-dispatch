from __future__ import annotations

import time
import uuid

import redis.asyncio as redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.riders.models import Rider
from app.riders.schemas import NearbyRider

RIDERS_GEO_KEY = "riders:geo"
RIDERS_LAST_SEEN_KEY = "riders:last_seen"


async def record_rider_location(
    redis_client: redis.Redis,
    *,
    rider_id: uuid.UUID,
    lat: float,
    lng: float,
    timestamp: float | None = None,
) -> float:
    """Store rider coordinates in Redis GEO and ping time in a sorted set.

    Both writes run in one pipeline (one network round-trip) with no Postgres
    write on every 5-second ping.
    """
    ts = time.time() if timestamp is None else timestamp
    member = str(rider_id)

    async with redis_client.pipeline(transaction=True) as pipe:
        # Redis GEO expects (longitude, latitude, member).
        pipe.geoadd(RIDERS_GEO_KEY, (lng, lat, member))
        pipe.zadd(RIDERS_LAST_SEEN_KEY, {member: ts})
        await pipe.execute()

    return ts


async def is_rider_online(
    redis_client: redis.Redis,
    *,
    rider_id: uuid.UUID,
    offline_after_seconds: int = 60,
    now: float | None = None,
) -> bool:
    """Return True if the rider pinged within offline_after_seconds."""
    current_ts = time.time() if now is None else now
    last_seen = await redis_client.zscore(RIDERS_LAST_SEEN_KEY, str(rider_id))
    if last_seen is None:
        return False
    return (current_ts - float(last_seen)) <= offline_after_seconds


async def find_nearest_available_riders(
    db: AsyncSession,
    redis_client: redis.Redis,
    *,
    lat: float,
    lng: float,
    radius_km: float = 5.0,
    limit: int = 10,
    offline_after_seconds: int = 60,
    now: float | None = None,
) -> list[NearbyRider]:
    """Return online riders with spare capacity within radius_km, closest first.

    Dispatch will call this helper in a later session.
    """
    current_ts = time.time() if now is None else now
    matches = await redis_client.geosearch(
        RIDERS_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        withdist=True,
    )
    if not matches:
        return []

    candidate_ids = [str(member) for member, _ in matches]
    last_seen_scores = await redis_client.zmscore(RIDERS_LAST_SEEN_KEY, candidate_ids)

    online_distances: list[tuple[uuid.UUID, float]] = []
    for (member, distance), score in zip(matches, last_seen_scores):
        if score is None:
            continue
        if (current_ts - float(score)) > offline_after_seconds:
            continue
        online_distances.append((uuid.UUID(str(member)), float(distance)))

    if not online_distances:
        return []

    online_uuids = [rider_id for rider_id, _ in online_distances]
    result = await db.execute(
        select(Rider.id, Rider.capacity, Rider.active_load).where(
            Rider.id.in_(online_uuids),
            Rider.active_load < Rider.capacity,
        )
    )
    available_by_id = {
        row.id: (row.capacity, row.active_load) for row in result.all()
    }

    nearby: list[NearbyRider] = []
    for rider_id, distance_km in online_distances:
        slot_info = available_by_id.get(rider_id)
        if slot_info is None:
            continue
        capacity, active_load = slot_info
        nearby.append(
            NearbyRider(
                rider_id=rider_id,
                distance_km=distance_km,
                capacity=capacity,
                active_load=active_load,
            )
        )
        if len(nearby) >= limit:
            break

    return nearby
