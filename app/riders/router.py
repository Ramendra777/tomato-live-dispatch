from __future__ import annotations

import logging
import uuid

import redis.asyncio as redis
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import UserRole
from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import get_redis
from app.core.security import CurrentActor, require_roles
from app.riders.models import Rider
from app.riders.schemas import LocationUpdateRequest, LocationUpdateResponse
from app.riders.service import record_rider_location
from app.tracking.service import publish_rider_location_event

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.post("/{rider_id}/location", response_model=LocationUpdateResponse)
async def update_rider_location(
    rider_id: uuid.UUID,
    payload: LocationUpdateRequest,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis),
) -> LocationUpdateResponse:
    if actor.actor_id != rider_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Riders can only update their own location",
        )

    rider = await db.get(Rider, rider_id)
    if rider is None:
        raise AppError(status_code=404, code="RIDER_NOT_FOUND", message="Rider not found")

    last_seen_at = await record_rider_location(
        redis_client,
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
    )
    try:
        await publish_rider_location_event(
            redis_client,
            rider_id,
            lat=payload.lat,
            lng=payload.lng,
            timestamp=last_seen_at,
        )
    except Exception as exc:
        logger.warning("Failed to publish location event for %s: %s", rider_id, exc)
    return LocationUpdateResponse(
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
        last_seen_at=last_seen_at,
        online=True,
    )
