from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator

import redis.asyncio as redis
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.core.security import CurrentActor, get_current_actor
from app.orders.models import Order, Restaurant
from app.orders.service import get_order_for_actor
from app.tracking.service import (
    TERMINAL_STATUSES,
    build_tracking_snapshot,
    estimate_eta,
    format_sse,
    order_events_channel,
    rider_location_channel,
)

router = APIRouter(prefix="/api/orders", tags=["tracking"])


@router.get("/{order_id}/track")
async def track_order(
    order_id: uuid.UUID,
    request: Request,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis),
) -> StreamingResponse:
    """Stream live status, rider location, and updating ETA over SSE."""
    order = await get_order_for_actor(db, order_id=order_id, actor=actor)
    restaurant = await db.get(Restaurant, order.restaurant_id)
    rest_lat = restaurant.lat if restaurant is not None else order.delivery_lat
    rest_lng = restaurant.lng if restaurant is not None else order.delivery_lng
    delivery_lat = order.delivery_lat
    delivery_lng = order.delivery_lng
    initial_snapshot = await build_tracking_snapshot(db, redis_client, order)

    async def event_stream() -> AsyncGenerator[str, None]:
        current_status = initial_snapshot["status"]
        current_rider_id = (
            uuid.UUID(initial_snapshot["rider_id"])
            if initial_snapshot["rider_id"]
            else None
        )
        rider_lat = (
            initial_snapshot["rider_location"]["lat"]
            if initial_snapshot["rider_location"]
            else None
        )
        rider_lng = (
            initial_snapshot["rider_location"]["lng"]
            if initial_snapshot["rider_location"]
            else None
        )

        # Subscribe BEFORE sending snapshot so no event between them is missed.
        pubsub = redis_client.pubsub()
        channels = [order_events_channel(order_id)]
        if current_rider_id is not None:
            channels.append(rider_location_channel(current_rider_id))
        await pubsub.subscribe(*channels)

        try:
            yield format_sse("snapshot", initial_snapshot)
            if current_status in TERMINAL_STATUSES:
                return

            idle_ticks = 0
            while True:
                if await request.is_disconnected():
                    break

                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=0.5
                )
                if message is None:
                    idle_ticks += 1
                    if idle_ticks >= 30:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
                    await asyncio.sleep(0.05)
                    continue
                idle_ticks = 0

                raw_data = message.get("data")
                if not isinstance(raw_data, str):
                    continue
                try:
                    event = json.loads(raw_data)
                except json.JSONDecodeError:
                    continue

                event_type = event.get("event", "update")
                if event_type == "location":
                    rider_lat = float(event["lat"])
                    rider_lng = float(event["lng"])
                elif event_type == "rider_assigned":
                    new_rider_id = uuid.UUID(event["rider_id"])
                    if new_rider_id != current_rider_id:
                        if current_rider_id is not None:
                            await pubsub.unsubscribe(
                                rider_location_channel(current_rider_id)
                            )
                        current_rider_id = new_rider_id
                        await pubsub.subscribe(rider_location_channel(current_rider_id))
                elif event_type == "status":
                    current_status = event.get("status", current_status)

                distance_km, eta_minutes = estimate_eta(
                    status=current_status,
                    rider_lat=rider_lat,
                    rider_lng=rider_lng,
                    restaurant_lat=rest_lat,
                    restaurant_lng=rest_lng,
                    delivery_lat=delivery_lat,
                    delivery_lng=delivery_lng,
                )
                out = {
                    "order_id": str(order_id),
                    "status": current_status,
                    "rider_id": str(current_rider_id) if current_rider_id else None,
                    "rider_location": (
                        {"lat": rider_lat, "lng": rider_lng}
                        if rider_lat is not None and rider_lng is not None
                        else None
                    ),
                    "distance_km": distance_km,
                    "eta_minutes": eta_minutes,
                }
                yield format_sse(event_type, out)

                if current_status in TERMINAL_STATUSES:
                    return
        finally:
            await pubsub.unsubscribe()
            await pubsub.aclose()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
