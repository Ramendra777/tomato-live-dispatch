from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import UserRole
from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import CurrentActor, require_roles
from app.dispatch.schemas import (
    AcceptOfferResponse,
    RiderOfferItem,
    RiderOffersResponse,
)
from app.dispatch.service import accept_offer, list_pending_offers_for_rider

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
) -> AcceptOfferResponse:
    if actor.actor_id != rider_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Riders can only accept their own offers",
        )

    offer = await accept_offer(db, rider_id=rider_id, offer_id=offer_id)
    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
        responded_at=offer.responded_at,
    )
