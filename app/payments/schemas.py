from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.orders.models import PaymentStatus


class PaymentWebhookData(BaseModel):
    order_id: uuid.UUID
    amount: Decimal = Field(gt=0)

    @field_validator("amount")
    @classmethod
    def quantize_amount(cls, value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"))


class PaymentWebhookPayload(BaseModel):
    id: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=100)
    data: PaymentWebhookData


class PaymentWebhookResponse(BaseModel):
    status: Literal["processed", "duplicate", "ignored"]
    event_id: str
    order_id: uuid.UUID
    payment_status: PaymentStatus | None = None
