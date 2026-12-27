# Architecture — Tomato Live Dispatch

## System Overview

Tomato Live runs as **one deployable Docker image** containing two supervised processes (`scripts/start.sh`):
- **API (`uvicorn app.main:app`):** handles auth, orders, payment webhooks, rider location pings, offer queries/accepts, SSE live tracking, and AI support.
- **Dispatch Worker (`python -m app.dispatch.worker`):** consumes ready orders from a Redis queue, reserves rider slots atomically in PostgreSQL, manages 30-second offer timeouts via a Redis sorted set, and recovers pending work from PostgreSQL on startup.

```mermaid
flowchart LR
    C["Customer"] --> API["FastAPI API"]
    R["Restaurant"] --> API
    D["Rider"] --> API
    P["Payment Provider"] -->|"HMAC-SHA256 Webhook"| API

    API -->|"Orders, Offers, Payments, Capacity"| PG[("PostgreSQL (Neon)")]
    API -->|"RPUSH dispatch:queue"| REDIS[("Redis (Render KV)")]
    API -->|"GEOADD / ZADD / ZMSCORE"| REDIS
    API -->|"PUBLISH order/rider events"| REDIS
    API -->|"SUBSCRIBE SSE"| REDIS
    API -->|"Rate Limit INCR"| REDIS

    W["Dispatch Worker"] -->|"BLPOP dispatch:queue"| REDIS
    W -->|"ZRANGEBYSCORE dispatch:offer_expiries"| REDIS
    W -->|"GEOSEARCH / ZMSCORE"| REDIS
    W -->|"Atomic Reserve, Offer, Expire, Recover"| PG

    API -.->|"Optional tool-calling LLM"| LLM["OpenAI-compatible LLM"]
```

## Data Model (PostgreSQL)

| Table | Purpose | Key Constraints & Indexes |
| :--- | :--- | :--- |
| `users` | Auth identities across all roles (`customer`, `restaurant`, `rider`, `admin`) | `UNIQUE(email)`, `CHECK(role IN (...))` |
| `riders` | Delivery partners with carry limit and live slot count | `UNIQUE(user_id)`, `CHECK(capacity > 0)`, `CHECK(active_load >= 0 AND active_load <= capacity)` |
| `restaurants` | Restaurant profiles and coordinates | `UNIQUE(user_id)` |
| `orders` | Order lifecycle, payment state, items, delivery coords | `CHECK(status IN (...))`, `CHECK(payment_status IN (...))`, `CHECK(total >= 0)`, indexes on `customer_id`, `restaurant_id`, `rider_id`, `status` |
| `offers` | Time-bounded dispatch offers sent to riders | **`UNIQUE(order_id) WHERE status IN ('PENDING', 'ACCEPTED')`**, index on `(rider_id, status, expires_at)` |
| `payment_events` | Verified payment webhook log | `UNIQUE(provider_event_id)` for idempotent webhook processing |
| `idempotency_keys` | Saved request hash and JSON response for order creation | `UNIQUE(actor_id, key, method, path)` |

## Redis Data Structures

| Key | Type | Purpose |
| :--- | :--- | :--- |
| `riders:geo` | GEO Set | Latest `(lng, lat)` per rider (`O(log N)` writes & `GEOSEARCH`) |
| `riders:last_seen` | Sorted Set | Unix timestamp of last ping (`ZMSCORE` offline detection `> 60s`) |
| `dispatch:queue` | List | Ready `order_id`s pushed by API and popped via `BLPOP` by worker |
| `dispatch:offer_expiries` | Sorted Set | `offer_id → expires_at` timestamp so idle worker never polls Postgres |
| `order:{id}:events` | Pub/Sub | `status` and `rider_assigned` notifications for SSE subscribers |
| `rider:{id}:location` | Pub/Sub | Real-time `(lat, lng)` pings streamed to tracking customers |
| `ratelimit:{ip}:{min}` | String | Fixed-window request counter with 65s TTL |

## Correctness & Concurrency Guarantees

1. **Idempotent Order Creation:** `idempotency_keys` inserts inside the same transaction as `orders`. Parallel duplicate requests block on `UNIQUE(actor_id, key, method, path)`; losers catch `IntegrityError`, reload the winning row, replay `200` on matching body hash, or return `409` on mismatch.
2. **Payment Security & Replay Safety:** Webhook verifies `HMAC-SHA256(secret, "<t>.<raw body>")` in constant time (`hmac.compare_digest`) over exact raw bytes before JSON parsing, rejects timestamps outside ±300s, checks quantized `Decimal` `amount == order.total`, deduplicates `provider_event_id`, and conditionally updates `WHERE payment_status = 'UNPAID'`.
3. **Never Two Riders Per Order:** Partial unique index `uq_offers_one_active_per_order` forbids two simultaneous `PENDING`/`ACCEPTED` offers for the same `order_id` in PostgreSQL. On `IntegrityError`, the transaction rolls back and automatically undoes the rider slot reservation.
4. **Never Over Rider Capacity:** Dispatch atomically executes `UPDATE riders SET active_load = active_load + 1 WHERE id = :id AND active_load < capacity RETURNING id`. Slots release on expiry, cancellation, or delivery, backstopped by the `CHECK` constraint.
5. **Late Accept Protection:** Acceptance runs in one conditional `UPDATE offers SET status = 'ACCEPTED', responded_at = now() WHERE id = :offer_id AND rider_id = :rider_id AND status = 'PENDING' AND expires_at > now() RETURNING *` using **PostgreSQL's clock**. Zero rows returns `409`.
6. **Restart Recovery & Zero Idle DB Cost:** At startup, `recover_pending_work()` expires overdue offers, re-seeds `dispatch:offer_expiries` from Postgres `PENDING` offers, and re-enqueues unassigned `READY` orders—surviving ephemeral free Redis resets. While idle, `/health` checks Redis only and the worker checks `dispatch:offer_expiries` in Redis only, allowing scale-to-zero Postgres (Neon) to sleep.

## Key Trade-offs & Limitations

- **Single container for API + worker (free tier):** Simplifies free deployment on Render with `scripts/start.sh` supervising both processes and exiting if either dies. In production, the worker would run as a separately scaled deployment.
- **Redis Pub/Sub for SSE:** Simple, zero-storage fanout with low latency, but at-most-once while connected. Reconnecting clients receive a fresh DB + Redis `snapshot`.
- **Haversine ETA:** Uses great-circle distance and a constant `25 km/h` average speed rather than live road routing/traffic APIs.
- **Per-IP rate limiting:** High default (`10,000 req/min`) avoids throttling single-IP eval simulators; production multi-tenant traffic should layer per-actor/token buckets behind a trusted proxy.
- **Neon `-pooler` compatibility:** `normalize_database_url()` automatically disables asyncpg prepared statement caching (`statement_cache_size=0`) on `-pooler.` hosts and translates `sslmode=require` into `connect_args={"ssl": "require"}`.
- **AI Support grounding:** Calls OpenAI-compatible tools strictly scoped to the caller's authorized `order_id`; when no `LLM_API_KEY` is set or the provider fails, a deterministic fallback executes the exact same live tools so statuses are never invented.
