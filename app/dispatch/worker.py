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
    DISPATCH_QUEUE_KEY,
    enqueue_order_dispatch,
    expire_stale_offers,
    find_unassigned_ready_orders,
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
) -> dict[str, int]:
    """Expire overdue offers, release slots, and re-enqueue ready orders."""
    async with session_factory() as db:
        expired_order_ids = await expire_stale_offers(db)
        orphan_order_ids: list[uuid.UUID] = []
        if include_orphan_scan:
            orphan_order_ids = await find_unassigned_ready_orders(db)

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

    logger.info("Dispatch worker starting; recovering pending work...")
    async with AsyncSessionLocal() as db:
        stats = await recover_pending_work(db, redis_client)
        logger.info("Startup recovery complete: %s", stats)

    last_sweep = time.monotonic()
    last_recovery = time.monotonic()

    try:
        while not stop_event.is_set():
            try:
                await process_one_queued_order(
                    AsyncSessionLocal, redis_client, timeout_seconds=1
                )

                now = time.monotonic()
                if now - last_sweep >= settings.dispatch_sweep_interval_seconds:
                    include_orphans = (
                        now - last_recovery >= settings.dispatch_recovery_interval_seconds
                    )
                    await run_sweep_once(
                        AsyncSessionLocal,
                        redis_client,
                        include_orphan_scan=include_orphans,
                    )
                    last_sweep = now
                    if include_orphans:
                        last_recovery = now
            except Exception as exc:
                logger.exception("Dispatch worker iteration failed: %s", exc)
                await asyncio.sleep(0.5)
    finally:
        logger.info("Dispatch worker shutting down.")
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_worker())
