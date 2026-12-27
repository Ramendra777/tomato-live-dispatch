from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User, UserRole
from app.core.security import create_access_token
from app.dispatch.models import Offer, OfferStatus
from app.orders.models import Order, PaymentStatus
from app.riders.models import Rider
from tests.conftest import auth_headers, sample_order_body, seed_eval_actors


async def _create_order(client: AsyncClient, customer_token: str, restaurant_id: str) -> str:
    resp = await client.post(
        "/api/orders",
        headers=auth_headers(customer_token, f"key-{uuid.uuid4()}"),
        json=sample_order_body(restaurant_id),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _mark_paid(db: AsyncSession, order_id: str) -> None:
    await db.execute(
        update(Order)
        .where(Order.id == uuid.UUID(order_id))
        .values(payment_status=PaymentStatus.PAID.value)
    )
    await db.commit()


async def _assign_rider(db: AsyncSession, order_id: str, rider_id: str) -> None:
    await db.execute(
        update(Order)
        .where(Order.id == uuid.UUID(order_id))
        .values(rider_id=uuid.UUID(rider_id))
    )
    await db.commit()


async def _create_admin_token(db: AsyncSession) -> str:
    admin = User(role=UserRole.ADMIN.value, name="Admin")
    db.add(admin)
    await db.commit()
    return create_access_token(user_id=admin.id, role=UserRole.ADMIN, actor_id=admin.id)


async def test_unpaid_order_cannot_move_to_accepted(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order_id = await _create_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["id"]
    )

    resp = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(actors["restaurants"][0]["token"]),
        json={"status": "ACCEPTED"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ORDER_NOT_PAID"


async def test_full_legal_lifecycle_with_role_checks(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]

    order_id = await _create_order(client, customer["token"], restaurant["id"])
    await _mark_paid(db_session, order_id)

    # Customer cannot ACCEPT.
    denied = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(customer["token"]),
        json={"status": "ACCEPTED"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"

    # Restaurant ACCEPT -> READY.
    r1 = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "ACCEPTED"},
    )
    assert r1.status_code == 200 and r1.json()["status"] == "ACCEPTED"

    r2 = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "READY"},
    )
    assert r2.status_code == 200 and r2.json()["status"] == "READY"

    # Restaurant cannot mark PICKED_UP.
    wrong_role = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "PICKED_UP"},
    )
    assert wrong_role.status_code == 403

    # Unassigned rider cannot mark PICKED_UP.
    unassigned = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(rider["token"]),
        json={"status": "PICKED_UP"},
    )
    assert unassigned.status_code == 403

    # Assign rider -> PICKED_UP -> DELIVERED.
    await _assign_rider(db_session, order_id, rider["id"])
    r3 = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(rider["token"]),
        json={"status": "PICKED_UP"},
    )
    assert r3.status_code == 200 and r3.json()["status"] == "PICKED_UP"

    r4 = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(rider["token"]),
        json={"status": "DELIVERED"},
    )
    assert r4.status_code == 200 and r4.json()["status"] == "DELIVERED"

    # Cannot cancel or transition out of DELIVERED.
    illegal = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "CANCELLED"},
    )
    assert illegal.status_code == 409
    assert illegal.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"


async def test_illegal_transition_rejected(client: AsyncClient) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    order_id = await _create_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["id"]
    )
    resp = await client.post(
        f"/api/orders/{order_id}/status",
        headers=auth_headers(actors["restaurants"][0]["token"]),
        json={"status": "DELIVERED"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"


async def test_cancellation_rules(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    admin_token = await _create_admin_token(db_session)

    # Customer can cancel from PLACED.
    o1 = await _create_order(client, customer["token"], restaurant["id"])
    c1 = await client.post(
        f"/api/orders/{o1}/status",
        headers=auth_headers(customer["token"]),
        json={"status": "CANCELLED", "reason": "Changed my mind"},
    )
    assert c1.status_code == 200
    assert c1.json()["status"] == "CANCELLED"
    assert c1.json()["cancel_reason"] == "Changed my mind"

    # Customer cannot cancel once ACCEPTED; restaurant can.
    o2 = await _create_order(client, customer["token"], restaurant["id"])
    await _mark_paid(db_session, o2)
    await client.post(
        f"/api/orders/{o2}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "ACCEPTED"},
    )
    cust_cancel = await client.post(
        f"/api/orders/{o2}/status",
        headers=auth_headers(customer["token"]),
        json={"status": "CANCELLED"},
    )
    assert cust_cancel.status_code == 403

    rest_cancel = await client.post(
        f"/api/orders/{o2}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "CANCELLED", "reason": "Out of stock"},
    )
    assert rest_cancel.status_code == 200

    # Only admin can cancel from READY.
    o3 = await _create_order(client, customer["token"], restaurant["id"])
    await _mark_paid(db_session, o3)
    await client.post(
        f"/api/orders/{o3}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "ACCEPTED"},
    )
    await client.post(
        f"/api/orders/{o3}/status",
        headers=auth_headers(restaurant["token"]),
        json={"status": "READY"},
    )
    assert (
        await client.post(
            f"/api/orders/{o3}/status",
            headers=auth_headers(restaurant["token"]),
            json={"status": "CANCELLED"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/orders/{o3}/status",
            headers=auth_headers(admin_token),
            json={"status": "CANCELLED", "reason": "Ops override"},
        )
    ).status_code == 200


async def test_concurrent_status_transition_only_one_wins(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(client, customers=1, restaurants=1, riders=0)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    order_id = await _create_order(client, customer["token"], restaurant["id"])
    await _mark_paid(db_session, order_id)

    results = await asyncio.gather(
        *[
            client.post(
                f"/api/orders/{order_id}/status",
                headers=auth_headers(restaurant["token"]),
                json={"status": "ACCEPTED"},
            )
            for _ in range(5)
        ]
    )

    codes = sorted(r.status_code for r in results)
    assert codes == [200] + [409] * 4


async def test_db_constraints_prevent_two_active_offers_and_over_capacity(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    actors = await seed_eval_actors(
        client, customers=1, restaurants=1, riders=2, rider_capacity=1
    )
    order_id = uuid.UUID(
        await _create_order(
            client, actors["customers"][0]["token"], actors["restaurants"][0]["id"]
        )
    )
    rider1_id = uuid.UUID(actors["riders"][0]["id"])
    rider2_id = uuid.UUID(actors["riders"][1]["id"])
    expires = datetime.now(timezone.utc) + timedelta(seconds=30)

    db_session.add(
        Offer(
            order_id=order_id,
            rider_id=rider1_id,
            status=OfferStatus.PENDING.value,
            expires_at=expires,
        )
    )
    await db_session.commit()

    db_session.add(
        Offer(
            order_id=order_id,
            rider_id=rider2_id,
            status=OfferStatus.PENDING.value,
            expires_at=expires,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            update(Rider).where(Rider.id == rider1_id).values(active_load=2)
        )
        await db_session.commit()
    await db_session.rollback()
