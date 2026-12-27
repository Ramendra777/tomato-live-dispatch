from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import UserRole
from app.core.errors import AppError
from app.core.security import CurrentActor
from app.dispatch.service import release_rider_slots_for_order
from app.orders.models import IdempotencyKey, Order, OrderStatus, PaymentStatus, Restaurant
from app.orders.schemas import CreateOrderRequest, OrderResponse
from app.orders.state_machine import get_transition_rule

CREATE_ORDER_METHOD = "POST"
CREATE_ORDER_PATH = "/api/orders"


def compute_request_hash(payload: CreateOrderRequest) -> str:
    """Return a stable SHA-256 hex digest of the validated request body."""
    canonical = json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_total(payload: CreateOrderRequest) -> Decimal:
    total = sum(
        (item.unit_price * item.qty for item in payload.items),
        start=Decimal("0.00"),
    )
    return total.quantize(Decimal("0.01"))


def _can_view_order(order: Order, actor: CurrentActor) -> bool:
    if actor.role == UserRole.ADMIN:
        return True
    if actor.role == UserRole.CUSTOMER:
        return order.customer_id == actor.user_id
    if actor.role == UserRole.RESTAURANT:
        return order.restaurant_id == actor.actor_id
    if actor.role == UserRole.RIDER:
        return order.rider_id is not None and order.rider_id == actor.actor_id
    return False


async def _load_existing_idempotency_key(
    db: AsyncSession,
    *,
    actor_id: uuid.UUID,
    key: str,
) -> IdempotencyKey | None:
    result = await db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.actor_id == actor_id,
            IdempotencyKey.key == key,
            IdempotencyKey.method == CREATE_ORDER_METHOD,
            IdempotencyKey.path == CREATE_ORDER_PATH,
        )
    )
    return result.scalar_one_or_none()


def _resolve_replay(existing: IdempotencyKey, request_hash: str) -> dict[str, Any]:
    if existing.request_hash != request_hash:
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_KEY_REUSED",
            message="Idempotency-Key was already used with a different request body",
        )
    if existing.response_body is None:
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_IN_PROGRESS",
            message="A request with this Idempotency-Key is still being processed",
        )
    return existing.response_body


async def create_order_idempotent(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: CreateOrderRequest,
    idempotency_key: str,
) -> tuple[dict[str, Any], bool]:
    """Create an order once per (actor_id, idempotency_key).

    Returns (order_json_dict, created). When two parallel requests arrive with the
    same key, Postgres enforces the unique constraint on idempotency_keys: the
    second request waits until the first commits or rolls back, then catches the
    IntegrityError and replays the winning response (or returns 409 on mismatch).
    """
    request_hash = compute_request_hash(payload)

    idem = IdempotencyKey(
        actor_id=actor.user_id,
        key=idempotency_key,
        method=CREATE_ORDER_METHOD,
        path=CREATE_ORDER_PATH,
        request_hash=request_hash,
    )
    db.add(idem)

    try:
        # Acquires the unique index slot immediately inside this transaction.
        await db.flush()
    except IntegrityError:
        await db.rollback()
        existing = await _load_existing_idempotency_key(
            db, actor_id=actor.user_id, key=idempotency_key
        )
        if existing is None:
            raise AppError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message="Concurrent request conflict; please retry",
            )
        return _resolve_replay(existing, request_hash), False

    restaurant = await db.get(Restaurant, payload.restaurant_id)
    if restaurant is None:
        await db.rollback()
        raise AppError(
            status_code=404,
            code="RESTAURANT_NOT_FOUND",
            message="Restaurant not found",
        )

    items_json = [
        {
            "name": item.name,
            "qty": item.qty,
            "unit_price": float(item.unit_price),
        }
        for item in payload.items
    ]
    order = Order(
        customer_id=actor.user_id,
        restaurant_id=payload.restaurant_id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.UNPAID.value,
        total=_compute_total(payload),
        items=items_json,
        delivery_lat=payload.delivery_lat,
        delivery_lng=payload.delivery_lng,
    )
    db.add(order)
    await db.flush()
    await db.refresh(order)

    order_payload = OrderResponse.from_orm_order(order).model_dump(mode="json")
    idem.order_id = order.id
    idem.status_code = 201
    idem.response_body = order_payload

    await db.commit()
    return order_payload, True


async def get_order_for_actor(
    db: AsyncSession,
    *,
    order_id: uuid.UUID,
    actor: CurrentActor,
) -> Order:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if not _can_view_order(order, actor):
        raise AppError(403, "FORBIDDEN", "You do not have access to this order")
    return order


async def transition_order_status(
    db: AsyncSession,
    *,
    order_id: uuid.UUID,
    target_status: OrderStatus,
    actor: CurrentActor,
    reason: str | None = None,
) -> Order:
    """Move an order to target_status using a conditional UPDATE.

    Because the UPDATE filters on the expected current status (and PAID when
    moving to ACCEPTED), two concurrent requests cannot both win the transition.
    """
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    current_status = OrderStatus(order.status)
    rule = get_transition_rule(current_status, target_status)
    if rule is None:
        raise AppError(
            status_code=409,
            code="INVALID_STATUS_TRANSITION",
            message=f"Cannot transition order from {current_status.value} to {target_status.value}",
        )

    if actor.role not in rule.allowed_roles or not _can_view_order(order, actor):
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message=(
                f"Role '{actor.role.value}' is not allowed to transition this order "
                f"from {current_status.value} to {target_status.value}"
            ),
        )

    if rule.requires_paid and order.payment_status != PaymentStatus.PAID.value:
        raise AppError(
            status_code=409,
            code="ORDER_NOT_PAID",
            message="Order must be paid before it can move to ACCEPTED",
        )

    values: dict[str, Any] = {
        "status": target_status.value,
        "updated_at": func.now(),
    }
    if target_status == OrderStatus.CANCELLED:
        values["cancel_reason"] = reason
        values["cancelled_by"] = actor.user_id

    stmt = (
        update(Order)
        .where(Order.id == order_id, Order.status == current_status.value)
        .values(**values)
        .returning(Order)
    )
    if rule.requires_paid:
        stmt = stmt.where(Order.payment_status == PaymentStatus.PAID.value)

    result = await db.execute(stmt)
    updated_order = result.scalar_one_or_none()
    if updated_order is None:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="STATUS_CONFLICT",
            message="Order status changed concurrently; please refresh and retry",
        )

    if target_status == OrderStatus.DELIVERED:
        await release_rider_slots_for_order(
            db,
            order_id=updated_order.id,
            assigned_rider_id=updated_order.rider_id,
            expire_pending_offers=False,
        )
    elif target_status == OrderStatus.CANCELLED:
        await release_rider_slots_for_order(
            db,
            order_id=updated_order.id,
            assigned_rider_id=updated_order.rider_id,
            expire_pending_offers=True,
        )

    await db.commit()
    await db.refresh(updated_order)
    return updated_order
