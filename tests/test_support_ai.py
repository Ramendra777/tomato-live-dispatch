from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import redis.asyncio as redis
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.dispatch.models import Offer, OfferStatus
from app.orders.models import Order, OrderStatus, PaymentStatus
from app.support.schemas import DelayReason
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


async def test_support_ask_enforces_order_acl(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=2, restaurants=1, riders=0)
    c1, c2 = actors["customers"]
    rest = actors["restaurants"][0]

    created = await client.post(
        "/api/orders",
        headers=auth_headers(c1["token"], "sup-acl-1"),
        json=sample_order_body(rest["id"]),
    )
    order_id = created.json()["id"]

    assert (
        await client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Where is my order?"},
        )
    ).status_code == 401

    denied = await client.post(
        "/api/support/ask",
        headers=auth_headers(c2["token"]),
        json={"order_id": order_id, "question": "Where is my order?"},
    )
    assert denied.status_code == 403


async def test_support_ask_fallback_grounded_and_classifies_delays(
    client: AsyncClient,
    db_session: AsyncSession,
    redis_client: redis.Redis,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]

    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "sup-delay-1"),
        json=sample_order_body(restaurant["id"]),
    )
    order_id = created.json()["id"]
    order_uuid = uuid.UUID(order_id)

    # Case 1: Unpaid and stale -> PAYMENT_PENDING.
    old_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    await db_session.execute(
        update(Order).where(Order.id == order_uuid).values(updated_at=old_time)
    )
    await db_session.commit()

    r1 = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer["token"]),
        json={"order_id": order_id, "question": "Why is it late?"},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["mode"] == "fallback"
    assert b1["grounded"] is True
    assert b1["status"] == "PLACED"
    assert b1["delay_reason"] == DelayReason.PAYMENT_PENDING.value
    assert "PLACED" in b1["answer"]

    # Case 2: READY with expired offers -> OFFER_TIMEOUTS.
    await db_session.execute(
        update(Order)
        .where(Order.id == order_uuid)
        .values(payment_status=PaymentStatus.PAID.value, status=OrderStatus.READY.value)
    )
    db_session.add(
        Offer(
            order_id=order_uuid,
            rider_id=uuid.UUID(rider["id"]),
            status=OfferStatus.EXPIRED.value,
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=30),
        )
    )
    await db_session.commit()

    r2 = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer["token"]),
        json={"order_id": order_id, "question": "Where is my order?"},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["status"] == "READY"
    assert b2["delay_reason"] == DelayReason.OFFER_TIMEOUTS.value
    assert "READY" in b2["answer"]

    # Case 3: PICKED_UP with offline rider -> RIDER_OFFLINE.
    await db_session.execute(
        update(Order)
        .where(Order.id == order_uuid)
        .values(status=OrderStatus.PICKED_UP.value, rider_id=uuid.UUID(rider["id"]))
    )
    await db_session.commit()
    r3 = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer["token"]),
        json={"order_id": order_id, "question": "Why is it late?"},
    )
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["status"] == "PICKED_UP"
    assert b3["delay_reason"] == DelayReason.RIDER_OFFLINE.value


async def test_support_ask_llm_tool_call_loop(
    client: AsyncClient,
    monkeypatch,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    customer = actors["customers"][0]
    rest = actors["restaurants"][0]
    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "sup-llm-1"),
        json=sample_order_body(rest["id"]),
    )
    order_id = created.json()["id"]

    calls = {"n": 0}
    seen_tool_payload: dict = {}

    class FakeResponse:
        def __init__(self, data: dict) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self._data

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, headers=None, json=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "get_order_details",
                                                "arguments": "{}",
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                )
            seen_tool_payload["messages"] = json["messages"]
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": f"Your order {order_id} is PLACED and unpaid.",
                            }
                        }
                    ]
                }
            )

    monkeypatch.setenv("LLM_API_KEY", "fake-test-key")
    get_settings.cache_clear()
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    try:
        resp = await client.post(
            "/api/support/ask",
            headers=auth_headers(customer["token"]),
            json={"order_id": order_id, "question": "Where is my order?"},
        )
    finally:
        get_settings.cache_clear()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "llm"
    assert body["tool_calls"] == ["get_order_details"]
    assert body["status"] == "PLACED"
    assert "PLACED" in body["answer"]
    tool_msg = seen_tool_payload["messages"][-1]
    assert tool_msg["role"] == "tool"
    assert '"status": "PLACED"' in tool_msg["content"]
