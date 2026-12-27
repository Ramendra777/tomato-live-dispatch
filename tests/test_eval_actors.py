from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.main import create_app


async def test_eval_actors_contract(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 3,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 3,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert len(body["riders"]) == 2
    assert len(body["restaurants"]) == 1
    assert len(body["customers"]) == 3

    for rider in body["riders"]:
        assert set(rider.keys()) == {"id", "token", "capacity"}
        assert rider["capacity"] == 3
    for restaurant in body["restaurants"]:
        assert set(restaurant.keys()) == {"id", "token"}
    for customer in body["customers"]:
        assert set(customer.keys()) == {"id", "token"}

    # Returned tokens are valid Bearer JWTs.
    me = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {body['riders'][0]['token']}"},
    )
    assert me.status_code == 200
    assert me.json()["role"] == "rider"
    assert me.json()["actor_id"] == body["riders"][0]["id"]


async def test_eval_actors_disabled_returns_404(monkeypatch) -> None:
    monkeypatch.setenv("ENABLE_EVAL_ENDPOINTS", "false")
    get_settings.cache_clear()
    try:
        disabled_app = create_app()
        transport = ASGITransport(app=disabled_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.post(
                "/api/eval/actors",
                json={
                    "riders": 1,
                    "restaurants": 1,
                    "customers": 1,
                    "near": {"lat": 12.9, "lng": 77.6},
                    "rider_capacity": 2,
                },
            )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "NOT_FOUND"
    finally:
        get_settings.cache_clear()
