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
from app.dispatch.schemas import (
    AcceptOfferResponse,
    RiderOfferItem,
    RiderOffersResponse,
)
from app.dispatch.service import (
    accept_offer,
    clear_offer_expiry,
    list_pending_offers_for_rider,
)
from app.tracking.service import publish_order_event

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/riders", tags=["dispatch"])


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def get_rider_offers(
    rider_id: uuid.UUID,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
) -> RiderOffersResponse:
    if actor.actor_id != rider_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Riders can only view their own offers",
        )

    offers = await list_pending_offers_for_rider(db, rider_id=rider_id)
    return RiderOffersResponse(
        offers=[
            RiderOfferItem(offer_id=offer.id, order_id=offer.order_id)
            for offer in offers
        ]
    )


@router.post(
    "/{rider_id}/offers/{offer_id}/accept",
    response_model=AcceptOfferResponse,
)
async def accept_rider_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis),
) -> AcceptOfferResponse:
    if actor.actor_id != rider_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Riders can only accept their own offers",
        )

    offer = await accept_offer(db, rider_id=rider_id, offer_id=offer_id)
    try:
        await clear_offer_expiry(redis_client, offer.id)
    except Exception as exc:
        logger.warning("Failed to clear expiry schedule for %s: %s", offer.id, exc)
    try:
        await publish_order_event(
            redis_client,
            offer.order_id,
            {"event": "rider_assigned", "rider_id": str(offer.rider_id)},
        )
    except Exception as exc:
        logger.warning("Failed to publish assignment event for %s: %s", offer.order_id, exc)
    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
        responded_at=offer.responded_at,
    )
