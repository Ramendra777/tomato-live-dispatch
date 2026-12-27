from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.orders.models import Order, OrderStatus, PaymentStatus


class OrderItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    qty: int = Field(gt=0, le=100)
    unit_price: Decimal = Field(gt=0)

    @field_validator("unit_price")
    @classmethod
    def quantize_price(cls, value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"))


class CreateOrderRequest(BaseModel):
    restaurant_id: uuid.UUID
    items: list[OrderItemIn] = Field(min_length=1, max_length=100)
    delivery_lat: float = Field(ge=-90, le=90)
    delivery_lng: float = Field(ge=-180, le=180)


class OrderItemOut(BaseModel):
    name: str
    qty: int
    unit_price: float


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus
    reason: str | None = Field(default=None, max_length=500)


class OrderResponse(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    restaurant_id: uuid.UUID
    rider_id: uuid.UUID | None
    status: OrderStatus
    payment_status: PaymentStatus
    total: float
    items: list[OrderItemOut]
    delivery_lat: float
    delivery_lng: float
    cancel_reason: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_order(cls, order: Order) -> OrderResponse:
        return cls(
            id=order.id,
            customer_id=order.customer_id,
            restaurant_id=order.restaurant_id,
            rider_id=order.rider_id,
            status=OrderStatus(order.status),
            payment_status=PaymentStatus(order.payment_status),
            total=float(order.total),
            items=[OrderItemOut(**item) for item in order.items],
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            cancel_reason=order.cancel_reason,
            created_at=order.created_at,
            updated_at=order.updated_at,
        )
