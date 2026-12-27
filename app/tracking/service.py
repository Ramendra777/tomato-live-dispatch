from __future__ import annotations

import json
import math
import uuid
from typing import Any

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.orders.models import Order, OrderStatus, Restaurant
from app.riders.service import RIDERS_GEO_KEY

AVERAGE_SPEED_KMH = 25.0
TERMINAL_STATUSES = {OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value}


def order_events_channel(order_id: uuid.UUID) -> str:
    return f"order:{order_id}:events"


def rider_location_channel(rider_id: uuid.UUID) -> str:
    return f"rider:{rider_id}:location"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two coordinates in kilometers."""
    earth_radius_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_km * c


def estimate_eta(
    *,
    status: str,
    rider_lat: float | None,
    rider_lng: float | None,
    restaurant_lat: float,
    restaurant_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    speed_kmh: float = AVERAGE_SPEED_KMH,
) -> tuple[float | None, int | None]:
    """Return (remaining_distance_km, eta_minutes) for an order."""
    if status in TERMINAL_STATUSES:
        return 0.0, 0

    if rider_lat is None or rider_lng is None:
        return None, None

    if status == OrderStatus.PICKED_UP.value:
        distance_km = haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng)
    else:
        to_restaurant = haversine_km(
            rider_lat, rider_lng, restaurant_lat, restaurant_lng
        )
        to_customer = haversine_km(
            restaurant_lat, restaurant_lng, delivery_lat, delivery_lng
        )
        distance_km = to_restaurant + to_customer

    raw_minutes = (distance_km / max(speed_kmh, 1.0)) * 60.0
    eta_minutes = max(1, math.ceil(raw_minutes))
    return round(distance_km, 3), eta_minutes


async def get_rider_coordinates(
    redis_client: redis.Redis,
    rider_id: uuid.UUID,
) -> tuple[float, float] | None:
    """Return (lat, lng) from Redis GEO, or None if not available."""
    pos = await redis_client.geopos(RIDERS_GEO_KEY, str(rider_id))
    if not pos or pos[0] is None:
        return None
    lng, lat = pos[0]
    return float(lat), float(lng)


async def publish_order_event(
    redis_client: redis.Redis,
    order_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    await redis_client.publish(order_events_channel(order_id), json.dumps(payload))


async def publish_rider_location_event(
    redis_client: redis.Redis,
    rider_id: uuid.UUID,
    *,
    lat: float,
    lng: float,
    timestamp: float,
) -> None:
    payload = {
        "event": "location",
        "rider_id": str(rider_id),
        "lat": lat,
        "lng": lng,
        "timestamp": timestamp,
    }
    await redis_client.publish(rider_location_channel(rider_id), json.dumps(payload))


def format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def build_tracking_snapshot(
    db: AsyncSession,
    redis_client: redis.Redis,
    order: Order,
) -> dict[str, Any]:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    rest_lat = restaurant.lat if restaurant is not None else order.delivery_lat
    rest_lng = restaurant.lng if restaurant is not None else order.delivery_lng

    rider_lat: float | None = None
    rider_lng: float | None = None
    if order.rider_id is not None:
        coords = await get_rider_coordinates(redis_client, order.rider_id)
        if coords is not None:
            rider_lat, rider_lng = coords

    distance_km, eta_minutes = estimate_eta(
        status=order.status,
        rider_lat=rider_lat,
        rider_lng=rider_lng,
        restaurant_lat=rest_lat,
        restaurant_lng=rest_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
    )
    return {
        "order_id": str(order.id),
        "status": order.status,
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "rider_location": (
            {"lat": rider_lat, "lng": rider_lng}
            if rider_lat is not None and rider_lng is not None
            else None
        ),
        "distance_km": distance_km,
        "eta_minutes": eta_minutes,
    }
