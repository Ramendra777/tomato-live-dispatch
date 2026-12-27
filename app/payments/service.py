from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.orders.models import Order, PaymentStatus
from app.payments.models import PaymentEvent
from app.payments.schemas import PaymentWebhookPayload, PaymentWebhookResponse


def parse_signature_header(header: str | None) -> tuple[int, str]:
    """Parse X-Signature header shaped as: t=<unix seconds>,v1=<hex digest>."""
    if not header:
        raise AppError(401, "INVALID_SIGNATURE", "Missing X-Signature header")

    parts: dict[str, str] = {}
    for item in header.split(","):
        key, sep, value = item.strip().partition("=")
        if sep and key and value:
            parts[key.strip()] = value.strip()

    raw_ts = parts.get("t")
    signature = parts.get("v1")
    if not raw_ts or not signature:
        raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")

    try:
        timestamp = int(raw_ts)
    except ValueError as exc:
        raise AppError(
            401, "INVALID_SIGNATURE", "Invalid timestamp in X-Signature header"
        ) from exc

    return timestamp, signature


def verify_webhook_signature(
    *,
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    max_age_seconds: int,
    now: int | None = None,
) -> None:
    """Verify HMAC-SHA256('<t>.<raw_body>') using constant-time compare."""
    if not secret:
        raise AppError(
            500,
            "WEBHOOK_SECRET_MISSING",
            "Payment webhook secret is not configured",
        )

    timestamp, provided_sig = parse_signature_header(signature_header)
    current_ts = int(time.time()) if now is None else now
    if abs(current_ts - timestamp) > max_age_seconds:
        raise AppError(
            401,
            "STALE_SIGNATURE",
            "Webhook timestamp is outside the allowed replay window",
        )

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        secret.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(provided_sig.lower(), expected_sig.lower()):
        raise AppError(401, "INVALID_SIGNATURE", "Invalid webhook signature")


async def _load_payment_status(db: AsyncSession, order_id) -> PaymentStatus | None:
    result = await db.execute(
        select(Order.payment_status).where(Order.id == order_id)
    )
    value = result.scalar_one_or_none()
    return PaymentStatus(value) if value is not None else None


async def process_payment_webhook(
    db: AsyncSession,
    *,
    payload: PaymentWebhookPayload,
    raw_payload: dict[str, Any],
) -> PaymentWebhookResponse:
    """Process a verified payment webhook idempotently.

    Unique constraint on payment_events.provider_event_id guarantees replays and
    parallel duplicates never apply twice. Only payment.succeeded events whose
    amount exactly equals order.total move an UNPAID order to PAID.
    """
    if payload.type != "payment.succeeded":
        return PaymentWebhookResponse(
            status="ignored",
            event_id=payload.id,
            order_id=payload.data.order_id,
            payment_status=None,
        )

    order = await db.get(Order, payload.data.order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    order_id = order.id
    order_total = order.total
    order_payment_status = order.payment_status

    # Fast path for sequential replays of an already-processed event ID.
    existing = await db.execute(
        select(PaymentEvent.id).where(PaymentEvent.provider_event_id == payload.id)
    )
    if existing.scalar_one_or_none() is not None:
        return PaymentWebhookResponse(
            status="duplicate",
            event_id=payload.id,
            order_id=order_id,
            payment_status=PaymentStatus(order_payment_status),
        )

    if payload.data.amount != order_total:
        raise AppError(
            status_code=400,
            code="AMOUNT_MISMATCH",
            message="Payment amount does not match order total",
            details={
                "expected": float(order_total),
                "received": float(payload.data.amount),
            },
        )

    event = PaymentEvent(
        provider_event_id=payload.id,
        order_id=order_id,
        event_type=payload.type,
        amount=payload.data.amount,
        payload=raw_payload,
    )
    db.add(event)

    try:
        # Enforces uniqueness under parallel duplicate deliveries.
        await db.flush()
    except IntegrityError:
        await db.rollback()
        current_status = await _load_payment_status(db, order_id)
        return PaymentWebhookResponse(
            status="duplicate",
            event_id=payload.id,
            order_id=order_id,
            payment_status=current_status,
        )

    # Conditional update avoids regressing already-refunded orders.
    await db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.payment_status == PaymentStatus.UNPAID.value,
        )
        .values(payment_status=PaymentStatus.PAID.value, updated_at=func.now())
    )
    await db.commit()

    current_status = await _load_payment_status(db, order_id)
    return PaymentWebhookResponse(
        status="processed",
        event_id=payload.id,
        order_id=order_id,
        payment_status=current_status,
    )
