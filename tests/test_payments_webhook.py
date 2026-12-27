from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.payments.models import PaymentEvent
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


def _sign(raw_body: bytes, *, timestamp: int | None = None, secret: str | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    key = os.environ["PAYMENT_WEBHOOK_SECRET"] if secret is None else secret
    signed = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(key.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def _webhook_body(event_id: str, order_id: str, amount: float, event_type: str = "payment.succeeded") -> bytes:
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "data": {"order_id": order_id, "amount": amount},
        }
    ).encode("utf-8")


async def _create_order(client: AsyncClient, customer_token: str, restaurant_id: str, unit_price: float = 150.0) -> dict:
    resp = await client.post(
        "/api/orders",
        headers=auth_headers(customer_token, f"pay-key-{uuid.uuid4()}"),
        json=sample_order_body(restaurant_id, price=unit_price),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_webhook_rejects_forged_and_missing_signatures(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order = await _create_order(client, actors["customers"][0]["token"], actors["restaurants"][0]["id"])
    raw = _webhook_body("evt-forged-1", order["id"], order["total"])

    missing = await client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "INVALID_SIGNATURE"

    malformed = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": "bad-header"},
    )
    assert malformed.status_code == 401
    assert malformed.json()["error"]["code"] == "INVALID_SIGNATURE"

    forged = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Signature": _sign(raw, secret="wrong-secret"),
        },
    )
    assert forged.status_code == 401
    assert forged.json()["error"]["code"] == "INVALID_SIGNATURE"

    # Order stays unpaid and cannot be accepted.
    accept = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=auth_headers(actors["restaurants"][0]["token"]),
        json={"status": "ACCEPTED"},
    )
    assert accept.status_code == 409
    assert accept.json()["error"]["code"] == "ORDER_NOT_PAID"


async def test_webhook_rejects_stale_and_future_timestamps(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order = await _create_order(client, actors["customers"][0]["token"], actors["restaurants"][0]["id"])
    raw = _webhook_body("evt-stale-1", order["id"], order["total"])

    stale_ts = int(time.time()) - 600
    stale = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": _sign(raw, timestamp=stale_ts)},
    )
    assert stale.status_code == 401
    assert stale.json()["error"]["code"] == "STALE_SIGNATURE"

    future_ts = int(time.time()) + 600
    future = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": _sign(raw, timestamp=future_ts)},
    )
    assert future.status_code == 401
    assert future.json()["error"]["code"] == "STALE_SIGNATURE"


async def test_webhook_rejects_wrong_amount(client: AsyncClient, db_session: AsyncSession) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order = await _create_order(client, actors["customers"][0]["token"], actors["restaurants"][0]["id"], unit_price=150.0)
    raw = _webhook_body("evt-amount-1", order["id"], amount=10.0)

    resp = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": _sign(raw)},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "AMOUNT_MISMATCH"

    count = (await db_session.execute(select(func.count(PaymentEvent.id)))).scalar_one()
    assert count == 0

    accept = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=auth_headers(actors["restaurants"][0]["token"]),
        json={"status": "ACCEPTED"},
    )
    assert accept.status_code == 409
    assert accept.json()["error"]["code"] == "ORDER_NOT_PAID"


async def test_webhook_marks_order_paid_unlocks_accept_and_ignores_replay(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order = await _create_order(client, actors["customers"][0]["token"], actors["restaurants"][0]["id"], unit_price=125.5)
    raw = _webhook_body("evt-ok-1", order["id"], amount=order["total"])
    sig = _sign(raw)

    first = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "processed"
    assert first.json()["payment_status"] == "PAID"

    # Now accepting the order succeeds.
    accept = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=auth_headers(actors["restaurants"][0]["token"]),
        json={"status": "ACCEPTED"},
    )
    assert accept.status_code == 200
    assert accept.json()["status"] == "ACCEPTED"

    # Sequential replay changes nothing.
    replay = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "duplicate"
    assert replay.json()["payment_status"] == "PAID"

    count = (await db_session.execute(select(func.count(PaymentEvent.id)))).scalar_one()
    assert count == 1


async def test_webhook_parallel_duplicates_store_one_event(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order = await _create_order(client, actors["customers"][0]["token"], actors["restaurants"][0]["id"])
    raw = _webhook_body("evt-parallel-1", order["id"], amount=order["total"])
    headers = {"Content-Type": "application/json", "X-Signature": _sign(raw)}

    responses = await asyncio.gather(
        *[client.post("/api/payments/webhook", content=raw, headers=headers) for _ in range(10)]
    )

    assert all(r.status_code == 200 for r in responses)
    statuses = sorted(r.json()["status"] for r in responses)
    assert statuses == ["duplicate"] * 9 + ["processed"]

    count = (await db_session.execute(select(func.count(PaymentEvent.id)))).scalar_one()
    assert count == 1
