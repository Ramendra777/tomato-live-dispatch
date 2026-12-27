from __future__ import annotations

import logging
import uuid

import redis.asyncio as redis
from fastapi import APIRouter, Depends, Header, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import UserRole
from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import get_redis
from app.core.security import CurrentActor, get_current_actor, require_roles
from app.dispatch.service import enqueue_order_dispatch
from app.orders.models import OrderStatus
from app.orders.schemas import (
    CreateOrderRequest,
    OrderResponse,
    UpdateOrderStatusRequest,
)
from app.orders.service import (
    create_order_idempotent,
    get_order_for_actor,
    transition_order_status,
)
from app.tracking.service import publish_order_event

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": OrderResponse, "description": "Idempotent replay"}},
)
async def create_order(
    payload: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentActor = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    key = (idempotency_key or "").strip()
    if not key:
        raise AppError(
            status_code=400,
            code="MISSING_IDEMPOTENCY_KEY",
            message="Idempotency-Key header is required",
        )
    if len(key) > 255:
        raise AppError(
            status_code=400,
            code="INVALID_IDEMPOTENCY_KEY",
            message="Idempotency-Key must be 255 characters or fewer",
        )

    order_data, created = await create_order_idempotent(
        db,
        actor=actor,
        payload=payload,
        idempotency_key=key,
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content=order_data,
    )


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: uuid.UUID,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    order = await get_order_for_actor(db, order_id=order_id, actor=actor)
    return OrderResponse.from_orm_order(order)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: uuid.UUID,
    payload: UpdateOrderStatusRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis),
) -> OrderResponse:
    order = await transition_order_status(
        db,
        order_id=order_id,
        target_status=payload.status,
        actor=actor,
        reason=payload.reason,
    )
    if order.status == OrderStatus.READY.value:
        try:
            await enqueue_order_dispatch(redis_client, order.id)
        except Exception as exc:
            # Worker recovery sweep picks up unassigned READY orders if Redis blips.
            logger.warning("Failed to enqueue dispatch for %s: %s", order.id, exc)
    try:
        await publish_order_event(
            redis_client,
            order.id,
            {"event": "status", "status": order.status},
        )
    except Exception as exc:
        logger.warning("Failed to publish tracking event for %s: %s", order.id, exc)
    return OrderResponse.from_orm_order(order)
