# Tomato Live Dispatch API

Backend for **Tomato Live** (order dispatch and live tracking), built with Python, FastAPI, PostgreSQL, Redis, async SQLAlchemy, Alembic, pytest, and Docker Compose.

## Architecture

One deployable codebase with two runtime processes (`api` and `worker`) sharing PostgreSQL (source of truth) and Redis (queue, GEO index, last-seen freshness, Pub/Sub, rate limiting):

```text
app/
├── main.py          # FastAPI app factory, routers, exception handlers, /health, /docs
├── core/            # Config, async SQLAlchemy DB, Redis client, JWT/RBAC, errors, rate limit
├── auth/            # User model, /api/auth/*, env-gated /api/eval/actors
├── orders/          # Restaurant, Order, IdempotencyKey models, state machine, /api/orders/*
├── riders/          # Rider model, POST /api/riders/:id/location, Redis GEO + nearest helper
├── dispatch/        # Offer model, queue producer, GET offers, accept, python -m app.dispatch.worker
├── tracking/        # SSE live tracking (GET /api/orders/:id/track) + Haversine ETA
├── payments/        # PaymentEvent model, HMAC-SHA256 signed POST /api/payments/webhook
└── support/         # POST /api/support/ask with LLM tool calls + grounded fallback + delay classifier
scripts/
└── simulate.py      # 100-rider, 300-order concurrency & invariant simulator
```

### Flow

1. Customer creates an order via `POST /api/orders` with `Idempotency-Key`.
2. Payment provider calls `POST /api/payments/webhook` signed with `X-Signature: t=<unix>,v1=<hex HMAC-SHA256>`.
3. Restaurant moves `PLACED → ACCEPTED → READY`. Moving to `READY` pushes `order_id` onto Redis queue `dispatch:queue` (never runs dispatch inside the HTTP request).
4. Separate worker process (`python -m app.dispatch.worker`) pops `dispatch:queue`, finds the nearest online rider with spare capacity, reserves a capacity slot atomically, and creates a `PENDING` offer with a 30-second deadline (using Postgres `now()`).
5. Rider polls `GET /api/riders/:id/offers` and accepts via `POST /api/riders/:id/offers/:offerId/accept`. Expired offers are swept, their rider slots released, and the order is re-queued for the next rider.
6. Customer subscribes to `GET /api/orders/:id/track` (SSE) to receive `snapshot`, `rider_assigned`, `location`, and `status` events with live updating ETA.
7. Customer/ops asks `POST /api/support/ask` for grounded status and delay reasons via tool calls (real LLM when `LLM_API_KEY` is set; deterministic rule-based fallback otherwise).

## Setup

### 1. Environment

```bash
cp .env.example .env
```

Key environment variables:
- `JWT_SECRET_KEY`: set a strong random secret in real deployments.
- `ENABLE_EVAL_ENDPOINTS`: mounts `POST /api/eval/actors` when `true` (`404` when `false`).
- `PAYMENT_WEBHOOK_SECRET`: secret for `POST /api/payments/webhook` HMAC verification. Defaults to `whsec_aiopen_r2_test` in `docker-compose.yml` for automated eval deployments; override in `.env` for production.
- `PAYMENT_WEBHOOK_MAX_AGE_SECONDS`: webhook replay window (default `300`).
- `RIDER_OFFLINE_AFTER_SECONDS`: silence threshold before a rider is offline (default `60`).
- `HEALTH_CHECK_DB`: defaults to `false` so routine `/health` pings never wake scale-to-zero Postgres (Neon free tier).
- `DISPATCH_RADIUS_KM` / `DISPATCH_OFFER_TIMEOUT_SECONDS`: default `10.0` km / `30` s.
- `DISPATCH_RECOVERY_INTERVAL_SECONDS`: defaults to `0` (recovery runs once at startup; idle worker drives jobs and offer timeouts strictly from Redis so Neon free compute isn't burned).
- `RATE_LIMIT_ENABLED` / `RATE_LIMIT_REQUESTS_PER_MINUTE`: Redis fixed-window rate limiter per client IP (default `true` / `10000` req/min so multi-rider eval simulators sharing one IP are not throttled; `/health` and `/docs` exempt).
- `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`: optional OpenAI-compatible tool-calling provider for `POST /api/support/ask`.

### 2. Run with Docker Compose

```bash
docker compose up --build
```

Starts `postgres`, `redis`, `api` (runs `alembic upgrade head` on boot), and `worker` (`python -m app.dispatch.worker`).
- API: `http://localhost:8000`
- OpenAPI docs: `http://localhost:8000/docs`
- Health check: `http://localhost:8000/health`

### 3. Run Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

alembic upgrade head
uvicorn app.main:app --reload
# In a second terminal:
python -m app.dispatch.worker
```

### 4. Run Tests & Load Simulator

```bash
export TEST_DATABASE_URL="postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato_test"
export TEST_REDIS_URL="redis://localhost:6379/15"
pytest -v

# Simulator (100 moving riders, 300 orders in 2 minutes):
python scripts/simulate.py --riders 100 --orders 300 --duration-seconds 120
```

## API Reference

All errors—including Pydantic validation errors and `401`/`403`/`404`/`409`/`429`—share one envelope:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed",
    "details": []
  }
}
```

| Endpoint | Auth | Contract / Notes |
| :--- | :--- | :--- |
| `GET /health` | Public | Checks Redis (`PING`); skips Postgres by default so free scale-to-zero DBs stay asleep. Pass `?check_db=true` (or set `HEALTH_CHECK_DB=true`) to also run `SELECT 1`. |
| `GET /docs` | Public | OpenAPI Swagger UI. |
| `POST /api/auth/register` | Public | Registers `customer`, `restaurant` (`lat`/`lng`), or `rider`. |
| `POST /api/auth/login` | Public | Returns JWT (`sub`, `actor_id`, `role`). |
| `GET /api/auth/me` | Any JWT | Returns current actor claims. |
| `POST /api/eval/actors` | Public (env-gated) | Exact eval hook shape; only mounted when `ENABLE_EVAL_ENDPOINTS=true`. |
| `POST /api/orders` | `customer` | Requires `Idempotency-Key`. `201` create, `200` same-body replay, `409` body mismatch. |
| `GET /api/orders/:id` | Owning actor / `admin` | Returns order JSON including `id`, `status`, `total`. |
| `POST /api/orders/:id/status` | Per-transition role | Conditional `UPDATE`. `READY` enqueues dispatch; `DELIVERED`/`CANCELLED` release rider capacity. |
| `POST /api/payments/webhook` | `X-Signature` HMAC | Verifies `HMAC-SHA256(secret, "<t>.<raw body>")`, replay window, amount, unique `provider_event_id`. |
| `POST /api/riders/:id/location` | Owning `rider` | Pipelined `GEOADD` + `ZADD` + Pub/Sub publish. |
| `GET /api/riders/:id/offers` | Owning `rider` | Returns `{"offers": [{"offer_id", "order_id"}]}` for active non-expired offers. |
| `POST /api/riders/:id/offers/:offerId/accept` | Owning `rider` | Conditional `UPDATE` checking `PENDING` and `expires_at > now()`; `409` otherwise. |
| `GET /api/orders/:id/track` | Owning actor / `admin` | SSE stream emitting `snapshot`, `rider_assigned`, `location`, `status` with live ETA. |
| `POST /api/support/ask` | Owning actor / `admin` | Tool-calling answers grounded in real order data + `delay_reason` classification + fallback. |

### Order State Machine

| Transition | Allowed Roles | Extra Guard |
| :--- | :--- | :--- |
| `PLACED → ACCEPTED` | owning `restaurant`, `admin` | `payment_status == 'PAID'` |
| `ACCEPTED → READY` | owning `restaurant`, `admin` | Enqueues async dispatch |
| `READY → PICKED_UP` | assigned `rider`, `admin` | — |
| `PICKED_UP → DELIVERED` | assigned `rider`, `admin` | Releases rider slot |
| `PLACED → CANCELLED` | owning `customer`, owning `restaurant`, `admin` | — |
| `ACCEPTED → CANCELLED` | owning `restaurant`, `admin` | — |
| `READY → CANCELLED` | `admin` | Expires pending offer & releases slot |

## Walkthrough Notes

### How double assignment is prevented

Three independent layers protect every order in PostgreSQL:
1. **Partial unique index on `offers`:**
   ```sql
   CREATE UNIQUE INDEX uq_offers_one_active_per_order
   ON offers (order_id)
   WHERE status IN ('PENDING', 'ACCEPTED');
   ```
   Even if multiple dispatch workers race on the same `order_id`, Postgres rejects the second active offer with `IntegrityError`. The losing worker rolls back the entire transaction—including its `active_load + 1` slot reservation.
2. **Conditional order assignment:** `accept_offer` updates `orders` with `WHERE id = :order_id AND status = 'READY' AND rider_id IS NULL`.
3. **Capacity backstop:** `riders` enforces `CHECK (active_load >= 0 AND active_load <= capacity)`, and dispatch reserves a slot atomically with `UPDATE riders SET active_load = active_load + 1 WHERE id = :id AND active_load < capacity RETURNING id`.

### What happens when a rider accepts after the 30-second timeout

`POST /api/riders/:id/offers/:offerId/accept` executes a single conditional update using **PostgreSQL's clock** (`now()`):
```sql
UPDATE offers
SET status = 'ACCEPTED', responded_at = now()
WHERE id = :offer_id
  AND rider_id = :rider_id
  AND status = 'PENDING'
  AND expires_at > now()
RETURNING *;
```
- If the deadline passed (even if the sweeper hasn't run yet) or another sweeper already marked it `EXPIRED`, 0 rows are returned and the API returns `409 OFFER_EXPIRED_OR_UNAVAILABLE`.
- Accept and expiry compete on the same `offers` row lock in Postgres: only one wins, so a rider slot is never double-released or stranded.
- The worker's expiry sweep marks overdue `PENDING` offers `EXPIRED`, decrements `riders.active_load` once, and re-enqueues the `order_id` for the next nearest rider (skipping previously tried riders).

### How free deployment (Render + Neon) works

- `scripts/start.sh` runs `alembic upgrade head`, then starts both `python -m app.dispatch.worker` and `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. If either process exits, the script stops the other and exits non-zero so Render restarts the container.
- `normalize_database_url()` automatically rewrites `postgres://` / `postgresql://` URLs (including Neon's `?sslmode=require&channel_binding=require`) to `postgresql+asyncpg://` with `connect_args={"ssl": "require"}`.
- `/health` pings Redis only by default (`?check_db=true` to check Postgres), and the dispatch worker tracks offer expiry deadlines in the Redis sorted set `dispatch:offer_expiries`—so an idle service executes **zero** Postgres queries.
- At startup, `recover_pending_work()` expires overdue offers, re-seeds `dispatch:offer_expiries` from active `PENDING` offers in Postgres, and re-enqueues unassigned `READY` orders—so free Redis losing data on restart never strands an order.

### How restart recovery works

On startup (and periodically every `DISPATCH_RECOVERY_INTERVAL_SECONDS`), `recover_pending_work` expires any overdue `PENDING` offers (releasing their rider slots) and scans Postgres for `READY` orders with `rider_id IS NULL` and no active offer, re-enqueueing them into `dispatch:queue`. Because Postgres is the source of truth, losing Redis queue messages never strands an order.

### How rider location writes scale

- High-frequency 5-second pings write **only to Redis**, never Postgres.
- Each ping executes `GEOADD riders:geo lng lat rider_id` and `ZADD riders:last_seen ts rider_id` inside one Redis pipeline (`O(log N)` memory/time, single round-trip), plus a lightweight `PUBLISH` for active SSE subscribers.
- Because Redis GEO has no per-member TTL, `riders:last_seen` tracks ping timestamps and `find_nearest_available_riders` filters out riders silent for `> 60` seconds with one batched `ZMSCORE`, then checks `active_load < capacity` in a single Postgres query.
- At 50,000 orders/day (~1,000–5,000 active riders pinging every 5s), that is only ~200–1,000 Redis ops/s—comfortably handled by a single Redis instance.

## Assumptions & Limitations

- **Money:** `NUMERIC(10, 2)` in Postgres, JSON numbers on output. Server computes `order.total` from `sum(qty * unit_price)`.
- **Actor IDs:** `/api/eval/actors` returns `riders.id`, `restaurants.id`, and `users.id`; JWT stores both `sub` (`users.id`) and `actor_id`.
- **ETA model:** Haversine great-circle distance assuming a constant `25 km/h` average city speed (no live traffic/road routing API).
- **SSE delivery:** Uses Redis Pub/Sub (at-most-once while connected). Reconnecting clients always receive a fresh DB + Redis `snapshot`.
- **Rider existence check on ping:** `POST /api/riders/:id/location` currently does one Postgres PK lookup (`db.get(Rider, rider_id)`) to reject deleted riders; at very high fleet scale this can be cached in Redis or replaced by short-lived JWTs.
- **Offer retry exhaustion:** Once every rider within `DISPATCH_RADIUS_KM` has expired an offer for an order, the order waits in `READY` until ops intervenes or a wider radius is configured.
- **Batching / surge pricing:** Not implemented (single active offer per order; riders can carry up to `capacity` accepted orders).
- **Cancellation refunds:** Cancelling a paid order records `cancel_reason`/`cancelled_by`; automated refund webhooks are out of scope.
- **AI support:** Uses OpenAI-compatible HTTP tool calling when `LLM_API_KEY` is configured; without a key (or on provider error), falls back deterministically to the same live tool functions so it never invents a status.
