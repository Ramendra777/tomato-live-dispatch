from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel


class RiderOfferItem(BaseModel):
    offer_id: uuid.UUID
    order_id: uuid.UUID


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferItem]


class AcceptOfferResponse(BaseModel):
    offer_id: uuid.UUID
    order_id: uuid.UUID
    rider_id: uuid.UUID
    status: str
    responded_at: datetime | None = None
