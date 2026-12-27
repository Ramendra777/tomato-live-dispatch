from __future__ import annotations

import asyncio
import logging
import signal
import time
import uuid

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import models  # noqa: F401 - register ORM tables
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, engine
from app.core.redis import get_redis
from app.dispatch.service import (
    DISPATCH_OFFER_EXPIRIES_KEY,
    DISPATCH_QUEUE_KEY,
    enqueue_order_dispatch,
    expire_stale_offers,
    find_unassigned_ready_orders,
    get_due_offer_ids,
    offer_order_to_next_rider,
    recover_pending_work,
)

logger = logging.getLogger(__name__)


async def process_one_queued_order(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
    *,
    timeout_seconds: int = 1,
) -> bool:
    """Pop one order_id from the queue and try offering it to the next rider."""
    item = await redis_client.blpop(DISPATCH_QUEUE_KEY, timeout=timeout_seconds)
    if item is None:
        return False

    _, raw_order_id = item
    try:
        order_id = uuid.UUID(str(raw_order_id))
    except ValueError:
        logger.warning("Ignoring invalid order_id on dispatch queue: %s", raw_order_id)
        return False

    async with session_factory() as db:
        offer = await offer_order_to_next_rider(db, redis_client, order_id=order_id)
        if offer is not None:
            logger.info(
                "Offered order %s to rider %s (offer %s)",
                order_id,
                offer.rider_id,
                offer.id,
            )
    return True


async def run_sweep_once(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
    *,
    include_orphan_scan: bool = False,
    use_redis_schedule: bool = False,
) -> dict[str, int]:
    """Expire overdue offers, release slots, and re-enqueue ready orders.

    When use_redis_schedule=True and include_orphan_scan=False, Redis is checked
    first so an idle worker executes zero Postgres queries (lets Neon scale to zero).
    """
    due_offer_ids: list[str] = []
    if use_redis_schedule:
        due_offer_ids = await get_due_offer_ids(redis_client)
        if not due_offer_ids and not include_orphan_scan:
            return {"expired_orders": 0, "requeued_orders": 0}

    expired_order_ids: list[uuid.UUID] = []
    orphan_order_ids: list[uuid.UUID] = []
    async with session_factory() as db:
        if not use_redis_schedule or due_offer_ids:
            expired_order_ids = await expire_stale_offers(db)
        if include_orphan_scan:
            orphan_order_ids = await find_unassigned_ready_orders(db)

    if due_offer_ids:
        await redis_client.zrem(DISPATCH_OFFER_EXPIRIES_KEY, *due_offer_ids)

    seen: set[uuid.UUID] = set()
    requeued = 0
    for order_id in expired_order_ids + orphan_order_ids:
        if order_id not in seen:
            seen.add(order_id)
            await enqueue_order_dispatch(redis_client, order_id)
            requeued += 1

    return {"expired_orders": len(expired_order_ids), "requeued_orders": requeued}


async def run_worker() -> None:
    """Long-running async dispatch worker process."""
    settings = get_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    redis_client = get_redis()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Dispatch worker starting; recovering pending work from Postgres...")
    async with AsyncSessionLocal() as db:
        stats = await recover_pending_work(db, redis_client)
        logger.info("Startup recovery complete: %s", stats)

    concurrency = max(1, settings.dispatch_worker_concurrency)
    recovery_interval = settings.dispatch_recovery_interval_seconds
    logger.info("Dispatch worker running with %d consumer tasks.", concurrency)

    async def _consumer_loop(worker_idx: int) -> None:
        while not stop_event.is_set():
            try:
                await process_one_queued_order(
                    AsyncSessionLocal, redis_client, timeout_seconds=1
                )
            except Exception as exc:
                logger.exception("Dispatch consumer %d failed: %s", worker_idx, exc)
                await asyncio.sleep(0.5)

    async def _sweep_loop() -> None:
        last_recovery = time.monotonic()
        while not stop_event.is_set():
            try:
                now = time.monotonic()
                # Only scan Postgres for orphaned READY orders if explicitly enabled (> 0).
                include_orphans = (
                    recovery_interval > 0 and (now - last_recovery >= recovery_interval)
                )
                await run_sweep_once(
                    AsyncSessionLocal,
                    redis_client,
                    include_orphan_scan=include_orphans,
                    use_redis_schedule=True,
                )
                if include_orphans:
                    last_recovery = now
            except Exception as exc:
                logger.exception("Dispatch expiry sweep failed: %s", exc)
            await asyncio.sleep(settings.dispatch_sweep_interval_seconds)

    tasks = [
        asyncio.create_task(_consumer_loop(i)) for i in range(concurrency)
    ] + [asyncio.create_task(_sweep_loop())]

    try:
        await stop_event.wait()
    finally:
        logger.info("Dispatch worker shutting down.")
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_worker())
