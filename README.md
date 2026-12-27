# Tomato Live Dispatch API

Backend for **Tomato Live** (order dispatch and live tracking), built with Python, FastAPI, PostgreSQL (Neon), Redis (Render Key Value), async SQLAlchemy, Alembic, pytest, and Docker.

## Live Deployment

- **Base URL:** `https://tomato-live-dispatch-knxh.onrender.com`
- **OpenAPI Docs:** `https://tomato-live-dispatch-knxh.onrender.com/docs`
- **Health (Redis only, Neon-sleep-safe):** `https://tomato-live-dispatch-knxh.onrender.com/health`
- **Health (with DB check):** `https://tomato-live-dispatch-knxh.onrender.com/health?check_db=true`
- **Architecture & Trade-offs:** see [ARCHITECTURE.md](ARCHITECTURE.md)

*Note: Render's free web service spins down after inactivity; the first request after idle may take ~30–60 seconds to wake.*

## Test Logins (Demo Accounts)

All demo accounts share password `TomatoDemoUser!2026` (demo-only accounts seeded on the live deployment for testing):

| Role | Email | Notes |
| :--- | :--- | :--- |
| `customer` | `demo-customer@tomatolive.dev` | Verified live (`register 201`, `login 200`, `/api/auth/me 200`) |
| `restaurant` | `demo-restaurant@tomatolive.dev` | Verified live (`register 201`, `login 200`, `/api/auth/me 200`) |
| `rider` | `demo-rider@tomatolive.dev` | Verified live (`register 201`, `login 200`, `/api/auth/me 200`) |
| `admin` | *(not self-registered)* | `POST /api/auth/register` intentionally blocks `role: "admin"` (`422`). Seed one directly in Postgres if needed (see below). |

To seed an `admin` account against your Postgres database:

```bash
python -c "
import asyncio, os
from app.auth.models import User, UserRole
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password

async def main():
    async with AsyncSessionLocal() as db:
        db.add(User(email='demo-admin@tomatolive.dev', password_hash=hash_password('TomatoDemoUser!2026'), role=UserRole.ADMIN.value, name='Demo Admin'))
        await db.commit()
asyncio.run(main())
"
```

Eval automated tests can also mint fresh actors and JWTs via `POST /api/eval/actors` (enabled on the deployment via `ENABLE_EVAL_ENDPOINTS=true`).

## Feature Status

| Area | Status | Notes |
| :--- | :--- | :--- |
| M1 Auth, roles, validation, unified error format | Done & verified live | JWT (`customer`, `restaurant`, `rider`, `admin`), single `{"error": {"code", "message", "details"}}` envelope |
| M2 Order state machine & idempotency | Done & verified live | `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` + cancellations; `Idempotency-Key` with DB unique constraint |
| M3 Rider locations (Redis GEO + ZSET) | Done & verified live | Pipelined `GEOADD` + `ZADD`; silent `> 60s` offline via `ZMSCORE` |
| M4 Async dispatch worker & offers API | Done & verified live | Queue-driven (`dispatch:queue`), 30s timeout via `dispatch:offer_expiries`, DB unique partial index + capacity `CHECK`, `409` late accept, startup recovery |
| M5 SSE live tracking & ETA | Done & verified live | `GET /api/orders/:id/track` streams `snapshot`, `status`, `rider_assigned`, `location`, updating Haversine ETA |
| M6 Signed payment webhook | Done & verified live | `HMAC-SHA256("<t>.<raw body>")`, constant-time compare, ±300s replay window, amount check, `provider_event_id` uniqueness |
| M7 AI support & delay classifier | Done (fallback live) | `POST /api/support/ask` with OpenAI-compatible tool calls + deterministic grounded fallback + ops `delay_reason`. **Runs in fallback mode on the live deployment unless `LLM_API_KEY` is set and tested with a real LLM.** |
| G1 Dispatch & accept race tests | Done & passing | 5 concurrent race tests against real Postgres + Redis |
| G2 Load simulator (`100` riders, `300` orders) | **Partial on free tier** | Local: `300/300` delivered, `0` doubles/breaches. Live Render free tier: `244/300` delivered (up from `110/300`), `0` doubles/breaches/5xx/429s; `56` orders still unassigned when drain ended under single-CPU free-tier load |
| Bonus: Rate limiting | Done & passing | Redis fixed window (`10000/min` default; `429 RATE_LIMITED` + `Retry-After`) |

## Verified Simulator Numbers

**Live Render Free Tier (`https://tomato-live-dispatch-knxh.onrender.com`, 100 riders, 300 orders over 2 min, India → US-West):**

| Metric | Before (`1cac868`) | After (`800415f`) |
| :--- | :--- | :--- |
| 10-order burst dispatch probe | `4580ms` (`10/10` seen) | **`2338ms`** (`10/10` seen, ~2× faster) |
| Orders created / `READY` | `300 / 300` | `300 / 300` |
| Orders assigned / delivered | `110 / 300` (`36.7%`) | **`244 / 300` (`81.3%`)** |
| Max rider concurrent load (cap `2`) | `1` *(client loop serialized pickup/delivery)* | **`2`** *(exact cap, `0` breaches)* |
| Double-assigned orders / offers | `0 / 0` | **`0 / 0`** |
| Over-capacity riders | `0` | **`0`** |
| Total HTTP requests / errors | `3525` (`0` network errors, `0` 5xx/429) | `3798` (`0` network errors, `0` 5xx/429) |
| Latency (`p50` / `p95`) | `885.4ms` / `1607.0ms` | `2582.3ms` / `5499.7ms` |
| HTTP status counts | `200: 3124, 201: 300, 409: 101` | `200: 3279, 201: 300, 409: 219` |

*Root-cause analysis:* On the first run, the client semaphore (`sem=15`) + India→Oregon latency capped throughput at ~15.7 req/s while 100 riders polled every 1.5s, causing offers to expire (`409`) before acceptance, and the simulator loop delivered each order before accepting the next (masking `load=2`). After batching dispatch reads (`8 → 4` DB round-trips) and running `4` parallel consumer tasks (`800415f`), dispatch latency halved and delivered orders rose from `110` to `244`. Throughput on the free Render instance (`WEB_CONCURRENCY=1`, shared CPU) remains **partial** (`56` orders still unassigned when the 45s drain ended, with `219` valid `409` late-accepts and `0` double assignments or capacity breaches).

**Local live `uvicorn` + `worker` (100 riders, 300 orders, 20s burst):**
- `total_orders`: `300`, `assigned_orders`: `300`, `delivered_orders`: `300`, `expired_offers`: `0`
- `double_assigned_orders`: **`0`**, `over_capacity_riders`: **`0`**, `elapsed_seconds`: `22.71`

## Setup

### 1. Environment

```bash
cp .env.example .env
```

Key environment variables:
- `DATABASE_URL`: PostgreSQL URL (`postgres://` / `postgresql://` including Neon `?sslmode=require&channel_binding=require` are auto-normalized for `asyncpg`; `-pooler.` hosts automatically set `statement_cache_size=0`).
- `REDIS_URL`: Redis connection URL.
- `JWT_SECRET_KEY`: strong random secret in real deployments.
- `ENABLE_EVAL_ENDPOINTS`: mounts `POST /api/eval/actors` when `true` (`404` otherwise).
- `PAYMENT_WEBHOOK_SECRET`: secret for `POST /api/payments/webhook` HMAC verification (`whsec_aiopen_r2_test` for eval deployment).
- `PAYMENT_WEBHOOK_MAX_AGE_SECONDS`: webhook replay window (default `300`).
- `RIDER_OFFLINE_AFTER_SECONDS`: silence threshold before offline (default `60`).
- `HEALTH_CHECK_DB`: defaults to `false` so `/health` pings Redis only and doesn't wake Neon free tier.
- `DISPATCH_RADIUS_KM` / `DISPATCH_OFFER_TIMEOUT_SECONDS`: default `10.0` km / `30` s.
- `DISPATCH_RECOVERY_INTERVAL_SECONDS`: defaults to `0` (recovery runs once at startup; idle worker drives jobs and expiries strictly from Redis).
- `RATE_LIMIT_ENABLED` / `RATE_LIMIT_REQUESTS_PER_MINUTE`: Redis fixed window per client IP (default `true` / `10000`; `/health` and `/docs` exempt).
- `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`: optional OpenAI-compatible provider for `POST /api/support/ask` (uses grounded rule-based fallback when unset).

### 2. Run Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

alembic upgrade head
uvicorn app.main:app --reload
# In a second terminal:
python -m app.dispatch.worker
```

### 3. Run with Docker Compose

```bash
docker compose up --build
```

Starts `postgres`, `redis`, `api` (runs `alembic upgrade head` on boot), and `worker`.

### 4. Run Tests & Simulator

```bash
export TEST_DATABASE_URL="postgresql+asyncpg://tomato:change-me-local-only@localhost:5432/tomato_test"
export TEST_REDIS_URL="redis://localhost:6379/15"
pytest -v

python scripts/simulate.py --riders 100 --orders 300 --duration-seconds 120
```

Latest test suite: **`46 passed`**.

## API Summary

All errors—including validation errors and `401`/`403`/`404`/`409`/`429`—use `{"error": {"code", "message", "details"}}`.

| Endpoint | Auth | Notes |
| :--- | :--- | :--- |
| `GET /health` | Public | Redis ping only (`?check_db=true` to also run `SELECT 1`) |
| `GET /docs` | Public | OpenAPI Swagger UI |
| `POST /api/auth/register` | Public | Registers `customer`, `restaurant` (`lat`/`lng`), or `rider` |
| `POST /api/auth/login` | Public | Returns JWT (`sub`, `actor_id`, `role`) |
| `GET /api/auth/me` | Any JWT | Current actor claims |
| `POST /api/eval/actors` | Public (env-gated) | Exact eval hook contract |
| `POST /api/orders` | `customer` | Requires `Idempotency-Key` |
| `GET /api/orders/:id` | Owning actor / `admin` | Includes `id`, `status`, `total` |
| `POST /api/orders/:id/status` | Per-transition role | Conditional `UPDATE`; `READY` enqueues dispatch; `DELIVERED`/`CANCELLED` release slot |
| `POST /api/payments/webhook` | `X-Signature` HMAC | Verified over exact raw bytes; idempotent by `provider_event_id` |
| `POST /api/riders/:id/location` | Owning `rider` | Pipelined `GEOADD` + `ZADD` + Pub/Sub |
| `GET /api/riders/:id/offers` | Owning `rider` | Returns `{"offers": [{"offer_id", "order_id"}]}` |
| `POST /api/riders/:id/offers/:offerId/accept` | Owning `rider` | Conditional `UPDATE` (`expires_at > now()`); `409` on late/invalid accept |
| `GET /api/orders/:id/track` | Owning actor / `admin` | SSE stream with live ETA |
| `POST /api/support/ask` | Owning actor / `admin` | Tool-calling answers + `delay_reason` + fallback |

## AI Usage Log

This project was built iteratively with AI pair-programming assistance (Google Antigravity / Gemini):
- **Generated & refined:** FastAPI module layout, SQLAlchemy models & Alembic migration, HMAC webhook verification, Redis GEO location service, queue-driven dispatch worker, SSE tracking gateway, AI support tool-call loop + fallback, race tests, simulator script, Docker/Render deployment config, and docs.
- **Bugs caught via live testing & audits:**
  - `pytest-asyncio` fixture vs test loop scope mismatch causing teardown hangs.
  - Async SQLAlchemy `MissingGreenlet` when reading ORM attributes after `db.rollback()`.
  - `tests/__init__.py` / `pythonpath` import error during test collection.
  - Default rate limit (`600/min`) causing HTTP `429` under single-IP 100-rider/300-order simulation (raised to `10000/min`).
  - `httpx` mistakenly placed in `[project.optional-dependencies].dev`, crashing the first Render Docker deploy (moved to `[project].dependencies` and verified in a prod-only venv).
  - Neon `-pooler` compatibility (`statement_cache_size=0`, `sslmode=require` mapping) and Redis-scheduled offer expiry so the idle worker doesn't wake Neon free compute.
  - Dispatch worker bottleneck (`8 → 4` DB round-trips per offer + `4` parallel consumer tasks, `800415f`), cutting 10-order burst latency from `4580ms` to `2338ms` and lifting live Render simulator completion from `110/300` to `244/300`.
