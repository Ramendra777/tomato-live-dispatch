from __future__ import annotations

from httpx import AsyncClient


def assert_error_envelope(body: dict, expected_code: str | None = None) -> None:
    assert "error" in body
    err = body["error"]
    assert set(err.keys()) >= {"code", "message", "details"}
    if expected_code is not None:
        assert err["code"] == expected_code


async def test_register_login_and_me(client: AsyncClient) -> None:
    reg = await client.post(
        "/api/auth/register",
        json={
            "email": "alice@example.com",
            "password": "password123",
            "name": "Alice",
            "role": "customer",
        },
    )
    assert reg.status_code == 201, reg.text
    reg_body = reg.json()
    assert reg_body["role"] == "customer"
    assert reg_body["access_token"]

    login = await client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "password123"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]

    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["user_id"] == reg_body["user_id"]


async def test_missing_and_invalid_token_use_error_envelope(
    client: AsyncClient,
) -> None:
    missing = await client.get("/api/auth/me")
    assert missing.status_code == 401
    assert_error_envelope(missing.json(), "UNAUTHORIZED")

    invalid = await client.get(
        "/api/auth/me", headers={"Authorization": "Bearer not-a-real-jwt"}
    )
    assert invalid.status_code == 401
    assert_error_envelope(invalid.json(), "INVALID_TOKEN")


async def test_validation_error_uses_error_envelope(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/register",
        json={"email": "not-an-email", "password": "short", "name": ""},
    )
    assert resp.status_code == 422
    assert_error_envelope(resp.json(), "VALIDATION_ERROR")
    assert isinstance(resp.json()["error"]["details"], list)
    assert len(resp.json()["error"]["details"]) >= 1


async def test_cannot_self_register_as_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/register",
        json={
            "email": "boss@example.com",
            "password": "password123",
            "name": "Boss",
            "role": "admin",
        },
    )
    assert resp.status_code == 422
    assert_error_envelope(resp.json(), "VALIDATION_ERROR")


async def test_openapi_docs_available(client: AsyncClient) -> None:
    docs = await client.get("/docs")
    assert docs.status_code == 200
    schema = await client.get("/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert "/api/orders" in paths
    assert "/api/orders/{order_id}" in paths
    assert "/api/orders/{order_id}/status" in paths
