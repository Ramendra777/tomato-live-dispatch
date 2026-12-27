from __future__ import annotations

import logging
import time
import uuid

import redis.asyncio as redis
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.dispatch.models import Offer, OfferStatus
from app.orders.models import Order, OrderStatus, Restaurant
from app.riders.models import Rider
from app.riders.service import find_nearest_available_riders

logger = logging.getLogger(__name__)

DISPATCH_QUEUE_KEY = "dispatch:queue"
DISPATCH_OFFER_EXPIRIES_KEY = "dispatch:offer_expiries"


async def enqueue_order_dispatch(
    redis_client: redis.Redis,
    order_id: uuid.UUID,
) -> None:
    """Push an order ID onto the Redis dispatch queue (never blocks HTTP)."""
    await redis_client.rpush(DISPATCH_QUEUE_KEY, str(order_id))


async def schedule_offer_expiry(
    redis_client: redis.Redis,
    offer_id: uuid.UUID,
    expires_at_ts: float,
) -> None:
    """Track offer deadline in Redis so the idle worker never polls Postgres."""
    await redis_client.zadd(DISPATCH_OFFER_EXPIRIES_KEY, {str(offer_id): expires_at_ts})


async def clear_offer_expiry(
    redis_client: redis.Redis,
    offer_id: uuid.UUID,
) -> None:
    await redis_client.zrem(DISPATCH_OFFER_EXPIRIES_KEY, str(offer_id))


async def get_due_offer_ids(
    redis_client: redis.Redis,
    *,
    now: float | None = None,
) -> list[str]:
    current_ts = time.time() if now is None else now
    members = await redis_client.zrangebyscore(
        DISPATCH_OFFER_EXPIRIES_KEY, "-inf", current_ts
    )
    return [str(m) for m in members]


async def list_pending_offers_for_rider(
    db: AsyncSession,
    *,
    rider_id: uuid.UUID,
) -> list[Offer]:
    """Return active (PENDING and non-expired) offers for one rider."""
    result = await db.execute(
        select(Offer)
        .where(
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING.value,
            Offer.expires_at > func.now(),
        )
        .order_by(Offer.created_at.asc())
    )
    return list(result.scalars().all())


async def offer_order_to_next_rider(
    db: AsyncSession,
    redis_client: redis.Redis,
    *,
    order_id: uuid.UUID,
    radius_km: float | None = None,
    offer_timeout_seconds: int | None = None,
    offline_after_seconds: int | None = None,
) -> Offer | None:
    """Offer a READY, unassigned order to the nearest available rider.

    Concurrency guarantees (enforced in Postgres, safe across parallel workers):
    1. Atomic slot reservation: UPDATE riders SET active_load = active_load + 1
       WHERE id = :rider_id AND active_load < capacity.
    2. Unique active offer: partial unique index uq_offers_one_active_per_order
       rejects a second PENDING/ACCEPTED offer for the same order. On
       IntegrityError, the transaction rolls back and automatically releases
       the reserved rider slot.
    """
    settings = get_settings()
    search_radius = settings.dispatch_radius_km if radius_km is None else radius_km
    timeout_s = (
        settings.dispatch_offer_timeout_seconds
        if offer_timeout_seconds is None
        else offer_timeout_seconds
    )
    offline_s = (
        settings.rider_offline_after_seconds
        if offline_after_seconds is None
        else offline_after_seconds
    )

    # Round-trip 1: load order + restaurant coordinates together.
    order_row = (
        await db.execute(
            select(
                Order.status,
                Order.rider_id,
                Restaurant.lat,
                Restaurant.lng,
            )
            .join(Restaurant, Restaurant.id == Order.restaurant_id)
            .where(Order.id == order_id)
        )
    ).one_or_none()
    if (
        order_row is None
        or order_row.status != OrderStatus.READY.value
        or order_row.rider_id is not None
    ):
        return None

    # Round-trip 2: check active offer AND gather previously tried riders in one query.
    prev_rows = (
        await db.execute(
            select(Offer.rider_id, Offer.status).where(Offer.order_id == order_id)
        )
    ).all()
    tried_rider_ids: set[uuid.UUID] = set()
    for prev_rider_id, prev_status in prev_rows:
        if prev_status in (OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value):
            return None
        tried_rider_ids.add(prev_rider_id)

    # Round-trip 3: Redis GEOSEARCH + ZMSCORE + one Postgres capacity query.
    candidates = await find_nearest_available_riders(
        db,
        redis_client,
        lat=order_row.lat,
        lng=order_row.lng,
        radius_km=search_radius,
        limit=100,
        offline_after_seconds=offline_s,
    )
    # Close the read transaction before starting atomic offer attempts.
    await db.rollback()

    for candidate in candidates:
        if candidate.rider_id in tried_rider_ids:
            continue

        # Step 1: Reserve one capacity slot atomically.
        reserve_result = await db.execute(
            update(Rider)
            .where(
                Rider.id == candidate.rider_id,
                Rider.active_load < Rider.capacity,
            )
            .values(active_load=Rider.active_load + 1)
            .returning(Rider.id)
        )
        if reserve_result.scalar_one_or_none() is None:
            await db.rollback()
            continue

        # Step 2: Insert PENDING offer using Postgres clock for expires_at.
        offer_id = uuid.uuid4()
        try:
            insert_result = await db.execute(
                text(
                    """
                    INSERT INTO offers (id, order_id, rider_id, status, expires_at)
                    VALUES (
                        :id,
                        :order_id,
                        :rider_id,
                        'PENDING',
                        now() + make_interval(secs => :timeout_seconds)
                    )
                    RETURNING id, expires_at, EXTRACT(EPOCH FROM expires_at) AS expires_epoch
                    """
                ),
                {
                    "id": offer_id,
                    "order_id": order_id,
                    "rider_id": candidate.rider_id,
                    "timeout_seconds": timeout_s,
                },
            )
            row = insert_result.one()
            created_id = row.id
            expires_at = row.expires_at
            expires_epoch = float(row.expires_epoch)
            await db.commit()
        except IntegrityError:
            # Another parallel worker won this order (or order vanished).
            # Rollback also undoes the active_load + 1 reservation above.
            await db.rollback()
            return None

        try:
            await schedule_offer_expiry(redis_client, created_id, expires_epoch)
        except Exception as exc:
            # Startup recovery re-seeds Redis expiries from Postgres if Redis blips.
            logger.warning("Failed to schedule expiry in Redis for %s: %s", created_id, exc)

        # Build the detached Offer without an extra round-trip SELECT.
        return Offer(
            id=created_id,
            order_id=order_id,
            rider_id=candidate.rider_id,
            status=OfferStatus.PENDING.value,
            expires_at=expires_at,
        )

    return None


async def accept_offer(
    db: AsyncSession,
    *,
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
) -> Offer:
    """Accept an offer atomically only if it is PENDING and not expired.

    Uses a single conditional UPDATE against Postgres now(), so late accepts
    and double-accept races always return 409.
    """
    result = await db.execute(
        update(Offer)
        .where(
            Offer.id == offer_id,
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING.value,
            Offer.expires_at > func.now(),
        )
        .values(status=OfferStatus.ACCEPTED.value, responded_at=func.now())
        .returning(Offer)
    )
    accepted_offer = result.scalar_one_or_none()

    if accepted_offer is None:
        await db.rollback()
        existing = await db.get(Offer, offer_id)
        if existing is None:
            raise AppError(404, "OFFER_NOT_FOUND", "Offer not found")
        if existing.rider_id != rider_id:
            raise AppError(403, "FORBIDDEN", "This offer belongs to another rider")
        raise AppError(
            status_code=409,
            code="OFFER_EXPIRED_OR_UNAVAILABLE",
            message="Offer is no longer pending or has expired",
        )

    order_id = accepted_offer.order_id
    assign_result = await db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.status == OrderStatus.READY.value,
            Order.rider_id.is_(None),
        )
        .values(rider_id=rider_id, updated_at=func.now())
        .returning(Order.id)
    )
    if assign_result.scalar_one_or_none() is None:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_NOT_ASSIGNABLE",
            message="Order is no longer available for assignment",
        )

    await db.commit()
    await db.refresh(accepted_offer)
    return accepted_offer


async def expire_stale_offers(db: AsyncSession) -> list[uuid.UUID]:
    """Expire PENDING offers past expires_at, release rider slots, return order IDs.

    The conditional UPDATE ensures concurrent sweepers never release the same
    rider slot twice.
    """
    result = await db.execute(
        update(Offer)
        .where(
            Offer.status == OfferStatus.PENDING.value,
            Offer.expires_at <= func.now(),
        )
        .values(status=OfferStatus.EXPIRED.value, responded_at=func.now())
        .returning(Offer.order_id, Offer.rider_id)
    )
    expired_rows = result.all()
    if not expired_rows:
        await db.rollback()
        return []

    order_ids: list[uuid.UUID] = []
    seen_orders: set[uuid.UUID] = set()
    for order_id, rider_id in expired_rows:
        await db.execute(
            update(Rider)
            .where(Rider.id == rider_id, Rider.active_load > 0)
            .values(active_load=Rider.active_load - 1)
        )
        if order_id not in seen_orders:
            seen_orders.add(order_id)
            order_ids.append(order_id)

    await db.commit()
    return order_ids


async def find_unassigned_ready_orders(db: AsyncSession) -> list[uuid.UUID]:
    """Find READY orders with no rider and no active offer (restart recovery)."""
    active_offer_exists = (
        select(Offer.id)
        .where(
            Offer.order_id == Order.id,
            Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value]),
        )
        .exists()
    )
    result = await db.execute(
        select(Order.id)
        .where(
            Order.status == OrderStatus.READY.value,
            Order.rider_id.is_(None),
            ~active_offer_exists,
        )
        .order_by(Order.updated_at.asc())
    )
    return list(result.scalars().all())


async def sync_active_offer_expiries(
    db: AsyncSession,
    redis_client: redis.Redis,
) -> int:
    """Re-seed Redis offer expiry schedule from Postgres active PENDING offers.

    Protects against data loss on free-tier ephemeral Redis restarts.
    """
    result = await db.execute(
        text(
            """
            SELECT id, EXTRACT(EPOCH FROM expires_at) AS expires_epoch
            FROM offers
            WHERE status = 'PENDING' AND expires_at > now()
            """
        )
    )
    rows = result.all()
    if rows:
        mapping = {str(row.id): float(row.expires_epoch) for row in rows}
        await redis_client.zadd(DISPATCH_OFFER_EXPIRIES_KEY, mapping)
    return len(rows)


async def recover_pending_work(
    db: AsyncSession,
    redis_client: redis.Redis,
) -> dict[str, int]:
    """Expire overdue offers, re-seed Redis expiries, and re-enqueue READY orders."""
    expired_order_ids = await expire_stale_offers(db)
    scheduled_offers = await sync_active_offer_expiries(db, redis_client)
    ready_order_ids = await find_unassigned_ready_orders(db)

    to_enqueue: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for order_id in expired_order_ids + ready_order_ids:
        if order_id not in seen:
            seen.add(order_id)
            to_enqueue.append(order_id)

    for order_id in to_enqueue:
        await enqueue_order_dispatch(redis_client, order_id)

    return {
        "expired_offers": len(expired_order_ids),
        "scheduled_offers": scheduled_offers,
        "requeued_orders": len(to_enqueue),
    }


async def release_rider_slots_for_order(
    db: AsyncSession,
    *,
    order_id: uuid.UUID,
    assigned_rider_id: uuid.UUID | None,
    expire_pending_offers: bool,
) -> None:
    """Release reserved rider capacity inside an active DB transaction."""
    released_riders: set[uuid.UUID] = set()

    if expire_pending_offers:
        expired = await db.execute(
            update(Offer)
            .where(
                Offer.order_id == order_id,
                Offer.status == OfferStatus.PENDING.value,
            )
            .values(status=OfferStatus.EXPIRED.value, responded_at=func.now())
            .returning(Offer.rider_id)
        )
        for rider_id in expired.scalars().all():
            released_riders.add(rider_id)

    if assigned_rider_id is not None:
        released_riders.add(assigned_rider_id)

    for rider_id in released_riders:
        await db.execute(
            update(Rider)
            .where(Rider.id == rider_id, Rider.active_load > 0)
            .values(active_load=Rider.active_load - 1)
        )
