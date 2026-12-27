# Tomato Live Dispatch API

Backend foundation for Tomato Live (order dispatch and live tracking), built with Python, FastAPI, PostgreSQL, Redis, async SQLAlchemy, Alembic, pytest, and Docker Compose.

This repo currently covers **Session 1 + Payments Webhook + Rider Locations**: project skeleton, database schema & migrations, JWT auth & roles, unified error format, env-gated eval actor seeding, idempotent order creation, the order status state machine, `POST /api/payments/webhook`, and `POST /api/riders/:id/location` (with a nearest-available-rider helper for dispatch). Dispatch, live tracking, and AI support are intentionally **not implemented yet**.

## Module Structure

One deployable FastAPI service with clear modules:

```text
app/
├── main.py          # App factory, routers, exception handlers, /health, /docs
├── core/            # Config, async SQLAlchemy DB, Redis client, JWT/RBAC, errors
├── auth/            # User model, /api/auth/*, env-gated /api/eval/actors
├── orders/          # Restaurant, Order, IdempotencyKey models, state machine, /api/orders/*
├── riders/          # Rider model, POST /api/riders/:id/location, Redis GEO + nearest helper
├── dispatch/        # Offer model (partial unique index); worker in Session 2+
├── tracking/        # Placeholder (SSE/WebSocket tracking + ETA in Session 3+)
├── payments/        # PaymentEvent model, signed POST /api/payments/webhook
└── support/         # Placeholder (AI support in Session 4+)
```

## Setup

### 1. Environment

```bash
cp .env.example .env
```

Fill in strong values for `JWT_SECRET_KEY` and `POSTGRES_PASSWORD`. Keep `.env` out of git.

- `ENABLE_EVAL_ENDPOINTS`: defaults to `false` in app config and `docker-compose.yml`. Set to `true` only on test/eval environments to expose `POST /api/eval/actors`.
- `PAYMENT_WEBHOOK_SECRET`: secret used to verify `POST /api/payments/webhook` HMAC-SHA256 signatures. Set the real secret only in your deployment environment (never commit it).
- `PAYMENT_WEBHOOK_MAX_AGE_SECONDS`: replay window for webhook timestamps (default: `300` seconds).
- `RIDER_OFFLINE_AFTER_SECONDS`: seconds without a location ping before a rider is treated as offline (default: `60`).

### 2. Run with Docker Compose

```bash
docker compose up --build
```

Services:
- API: `http://localhost:8000`
- OpenAPI docs: `http://localhost:8000/docs`
- Health check: `http://localhost:8000/health`
- PostgreSQL 16: `localhost:5432`
- Redis 7: `localhost:6379`

The API container runs `alembic upgrade head` automatically before starting Uvicorn.

### 3. Run Locally (without API container)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

alembic upgrade head
uvicorn app.main:app --reload
```

### 4. Run Tests (against real PostgreSQL)

Ensure PostgreSQL is running and a test database exists (e.g., `tomato_test`), then:

```bash
export TEST_DATABASE_URL="postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato_test"
pytest -v
```

`tests/conftest.py` applies `alembic upgrade head` once per session, truncates all tables between tests, and uses `NullPool` so concurrent requests open separate real Postgres connections.

## Session 1 API Summary

All errors—including Pydantic validation errors and `401`/`403`/`404`/`409`—use one envelope:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed",
    "details": []
  }
}
```

| Endpoint | Auth | Notes |
| :--- | :--- | :--- |
| `GET /health` | Public | Checks Postgres (`SELECT 1`) and Redis (`PING`). Returns `503` if either is down. |
| `GET /docs` | Public | Interactive OpenAPI documentation. |
| `POST /api/auth/register` | Public | Registers `customer`, `restaurant` (requires `lat`, `lng`), or `rider`. Admin self-registration is disallowed. |
| `POST /api/auth/login` | Public | Returns Bearer JWT with `sub` (`user_id`), `actor_id`, and `role`. |
| `GET /api/auth/me` | Any JWT | Returns current actor claims. |
| `POST /api/eval/actors` | Public (env-gated) | Mounted only when `ENABLE_EVAL_ENDPOINTS=true`; returns `404` otherwise. Matches the exact brief contract. |
| `POST /api/orders` | `customer` | Requires `Idempotency-Key` header. `201` on create, `200` on replay with matching body, `409` if same key is reused with a different body. |
| `GET /api/orders/:id` | Owning actor / `admin` | Owning customer, owning restaurant, assigned rider, or admin. |
| `POST /api/orders/:id/status` | Per-transition role | Explicit state machine with conditional SQL `UPDATE`. Unpaid orders cannot move to `ACCEPTED`. |
| `POST /api/payments/webhook` | `X-Signature` HMAC | Verifies `HMAC-SHA256(secret, "<t>.<raw body>")` in constant time, rejects stale timestamps, checks `amount == order.total`, deduplicates `provider_event_id`, and marks `UNPAID` orders `PAID`. |
| `POST /api/riders/:id/location` | Owning `rider` | Stores `(lng, lat)` in Redis GEO (`riders:geo`) and ping time in a sorted set (`riders:last_seen`). Riders can only update their own location. |

### Order State Machine

| Transition | Allowed Roles | Extra Guard |
| :--- | :--- | :--- |
| `PLACED → ACCEPTED` | owning `restaurant`, `admin` | `payment_status == 'PAID'` |
| `ACCEPTED → READY` | owning `restaurant`, `admin` | — |
| `READY → PICKED_UP` | assigned `rider`, `admin` | — |
| `PICKED_UP → DELIVERED` | assigned `rider`, `admin` | — |
| `PLACED → CANCELLED` | owning `customer`, owning `restaurant`, `admin` | — |
| `ACCEPTED → CANCELLED` | owning `restaurant`, `admin` | — |
| `READY → CANCELLED` | `admin` | — |

`PICKED_UP`, `DELIVERED`, and `CANCELLED` are terminal states.

## Concurrency & Correctness Design

### Implemented So Far

- **Idempotent order creation:** `idempotency_keys` has `UNIQUE(actor_id, key, method, path)`. Inside one transaction, the API inserts the `idempotency_keys` row first, then creates the `orders` row and stores `response_body`. Under parallel duplicate requests, Postgres blocks the second insert until the first commits or rolls back; on `IntegrityError`, the loser rolls back, reads the winning row, and either replays the original order (`200`) if `request_hash` matches or returns `409 IDEMPOTENCY_KEY_REUSED` if the body differs.
- **Race-safe status transitions:** `POST /api/orders/:id/status` executes a single conditional `UPDATE orders SET ... WHERE id = :id AND status = :current_status [AND payment_status = 'PAID'] RETURNING *`. Two concurrent requests cannot both win; the loser gets `409`.
- **Signed, idempotent payment webhook:** `POST /api/payments/webhook` reads raw request bytes before JSON parsing, validates `X-Signature: t=<unix>,v1=<hex>` with `hmac.compare_digest` and a configurable timestamp window (`PAYMENT_WEBHOOK_MAX_AGE_SECONDS`), verifies `amount == order.total` using quantized `Decimal`s, and inserts `payment_events` with `UNIQUE(provider_event_id)`. Replays and parallel duplicates catch `IntegrityError` and return `200 {"status": "duplicate"}` without altering the order; only `UNPAID` orders transition to `PAID` (never regressing `REFUNDED`).
- **High-frequency rider location store:** `POST /api/riders/:id/location` writes both `GEOADD riders:geo lng lat rider_id` and `ZADD riders:last_seen ts rider_id` in one Redis pipeline (no Postgres write on every 5-second ping). `is_rider_online` and `find_nearest_available_riders` exclude riders silent for more than 60 seconds via `ZMSCORE`, then do a single Postgres query to keep only riders with `active_load < capacity`, preserving Redis ascending distance order.

### Designed Now for Later Sessions (Schema Only)

1. **Never two riders per order:** The `offers` table has a PostgreSQL partial unique index:
   ```sql
   CREATE UNIQUE INDEX uq_offers_one_active_per_order
   ON offers (order_id)
   WHERE status IN ('PENDING', 'ACCEPTED');
   ```
   Even if two dispatch workers run in parallel for the same order, Postgres rejects the second active offer.

2. **Never over capacity:** `riders` tracks `active_load` alongside `capacity` with:
   ```sql
   CHECK (active_load >= 0 AND active_load <= capacity)
   ```
   When offering an order, dispatch will reserve a slot atomically:
   ```sql
   UPDATE riders
   SET active_load = active_load + 1
   WHERE id = :rider_id AND active_load < capacity
   RETURNING id;
   ```
   The slot is released (`active_load = active_load - 1`) on offer expiry, rejection, cancellation, or delivery.

3. **Late accept protection:** When a rider calls `POST /api/riders/:id/offers/:offerId/accept`, acceptance runs in one conditional update:
   ```sql
   UPDATE offers
   SET status = 'ACCEPTED', responded_at = now()
   WHERE id = :offer_id
     AND rider_id = :rider_id
     AND status = 'PENDING'
     AND expires_at > now()
   RETURNING *;
   ```
   If 0 rows are returned (already accepted, rejected, expired, or wrong rider), the API returns `409 Conflict`.

## Assumptions

- **Money representation:** Order `total`, item `unit_price`, and payment `amount` use `NUMERIC(10, 2)` in PostgreSQL and JSON numbers on API responses. Server computes `total` from `sum(qty * unit_price)`.
- **Actor IDs vs. user IDs:** `POST /api/eval/actors` returns `riders.id` for riders, `restaurants.id` for restaurants, and `users.id` for customers. JWTs include both `sub` (`users.id`) and `actor_id` (matching the returned ID).
- **Eval seeding location:** Restaurants created by `/api/eval/actors` receive the `near` coordinates. Riders start offline (`last_seen_at = NULL`) until location ingestion is built in a later session.
- **Idempotency scoping & status codes:** Scoped per `(actor_id, key, method, path)`. Missing/blank `Idempotency-Key` returns `400`; same key with same body returns `200`; same key with different body returns `409`.
- **Admin transitions:** `admin` bypasses role/ownership checks, but still obeys the state machine and the `PAID` requirement for `ACCEPTED`.
- **Cancellation refunds:** Cancelling a paid order records `cancel_reason` and `cancelled_by` for now; automatic refund handling is deferred to the payments session.

## Next Steps

1. **Async dispatch worker & offers API:** Queue-driven dispatch when orders become `READY`, atomic capacity reservation, 30-second expiry sweep, `GET /api/riders/:id/offers`, and `POST /api/riders/:id/offers/:offerId/accept`.
2. **Live tracking & ETA (`GET /api/orders/:id/track`):** SSE/WebSocket streaming of rider location, status updates, and rolling ETA.
3. **AI support (`POST /api/support/ask`):** Tool-calling queries grounded strictly in real order data + delay reason classification.
4. **Load simulator & race tests:** 100 riders, 300 orders in 2 minutes, verifying zero double assignments and zero over-capacity riders.
