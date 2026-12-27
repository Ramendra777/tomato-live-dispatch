from __future__ import annotations

import uuid
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class DelayReason(str, Enum):
    NONE = "NONE"
    PAYMENT_PENDING = "PAYMENT_PENDING"
    RESTAURANT_CONFIRMATION_DELAY = "RESTAURANT_CONFIRMATION_DELAY"
    RESTAURANT_PREP_DELAY = "RESTAURANT_PREP_DELAY"
    NO_RIDER_ASSIGNED = "NO_RIDER_ASSIGNED"
    OFFER_TIMEOUTS = "OFFER_TIMEOUTS"
    RIDER_OFFLINE = "RIDER_OFFLINE"
    LONG_DELIVERY_DISTANCE = "LONG_DELIVERY_DISTANCE"
    DELIVERY_IN_PROGRESS = "DELIVERY_IN_PROGRESS"
    ORDER_CANCELLED = "ORDER_CANCELLED"


class SupportAskRequest(BaseModel):
    order_id: uuid.UUID
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: uuid.UUID
    status: str
    answer: str
    delay_reason: DelayReason
    eta_minutes: int | None = None
    distance_km: float | None = None
    grounded: bool = True
    mode: Literal["llm", "fallback"]
    tool_calls: list[str]
