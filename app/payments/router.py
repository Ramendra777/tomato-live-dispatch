from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import AppError
from app.payments.schemas import PaymentWebhookPayload, PaymentWebhookResponse
from app.payments.service import process_payment_webhook, verify_webhook_signature

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.post("/webhook", response_model=PaymentWebhookResponse)
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
) -> PaymentWebhookResponse:
    # Read exact raw bytes before JSON parsing so the HMAC matches the sender.
    raw_body = await request.body()
    settings = get_settings()

    verify_webhook_signature(
        raw_body=raw_body,
        signature_header=x_signature,
        secret=settings.payment_webhook_secret,
        max_age_seconds=settings.payment_webhook_max_age_seconds,
    )

    try:
        raw_json = json.loads(raw_body)
        payload = PaymentWebhookPayload.model_validate(raw_json)
    except json.JSONDecodeError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Invalid JSON payload",
        ) from exc
    except ValidationError as exc:
        details = [
            {
                "field": ".".join(str(part) for part in err.get("loc", [])),
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "value_error"),
            }
            for err in exc.errors()
        ]
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            details=details,
        ) from exc

    return await process_payment_webhook(db, payload=payload, raw_payload=raw_json)
