from __future__ import annotations

import asyncio

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.orders.models import Order
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


async def test_create_order_and_idempotent_replay(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    body = sample_order_body(restaurant["id"], price=125.5)

    first = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "order-key-1"),
        json=body,
    )
    assert first.status_code == 201, first.text
    order = first.json()
    assert order["status"] == "PLACED"
    assert order["payment_status"] == "UNPAID"
    assert order["total"] == 251.0

    # Same key + same body replays the original order.
    replay = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "order-key-1"),
        json=body,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == order["id"]

    # Same key + different body is rejected.
    mismatch = await client.post(
        "/api/orders",
        headers=auth_headers(customer["token"], "order-key-1"),
        json=sample_order_body(restaurant["id"], price=999.0),
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_missing_idempotency_key_rejected(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    resp = await client.post(
        "/api/orders",
        headers=auth_headers(actors["customers"][0]["token"]),
        json=sample_order_body(actors["restaurants"][0]["id"]),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"


async def test_non_customer_cannot_create_order(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=0, restaurants=1, riders=1)
    for role_actor in (actors["restaurants"][0], actors["riders"][0]):
        resp = await client.post(
            "/api/orders",
            headers=auth_headers(role_actor["token"], "non-customer-key"),
            json=sample_order_body(actors["restaurants"][0]["id"]),
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "FORBIDDEN"


async def test_concurrent_duplicate_order_creation_creates_exactly_one(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    body = sample_order_body(restaurant["id"], price=200.0)
    headers = auth_headers(customer["token"], "concurrent-key-1")

    responses = await asyncio.gather(
        *[client.post("/api/orders", headers=headers, json=body) for _ in range(10)]
    )

    status_codes = sorted(r.status_code for r in responses)
    assert status_codes == [200] * 9 + [201]

    order_ids = {r.json()["id"] for r in responses}
    assert len(order_ids) == 1

    count = (await db_session.execute(select(func.count(Order.id)))).scalar_one()
    assert count == 1


async def test_get_order_access_control(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=2, restaurants=2, riders=1)
    customer1, customer2 = actors["customers"]
    restaurant1, restaurant2 = actors["restaurants"]
    rider = actors["riders"][0]

    created = await client.post(
        "/api/orders",
        headers=auth_headers(customer1["token"], "acl-key-1"),
        json=sample_order_body(restaurant1["id"]),
    )
    assert created.status_code == 201
    order_id = created.json()["id"]

    assert (
        await client.get(
            f"/api/orders/{order_id}", headers=auth_headers(customer1["token"])
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/orders/{order_id}", headers=auth_headers(restaurant1["token"])
        )
    ).status_code == 200

    # Other customer, other restaurant, and unassigned rider cannot view it.
    for other in (customer2, restaurant2, rider):
        denied = await client.get(
            f"/api/orders/{order_id}", headers=auth_headers(other["token"])
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"
