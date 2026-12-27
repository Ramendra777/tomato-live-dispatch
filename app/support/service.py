from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
import redis.asyncio as redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.dispatch.models import Offer, OfferStatus
from app.orders.models import Order, OrderStatus, PaymentStatus, Restaurant
from app.riders.service import is_rider_online
from app.support.schemas import DelayReason, SupportAskResponse
from app.tracking.service import estimate_eta, get_rider_coordinates

logger = logging.getLogger(__name__)

# Thresholds used by the ops delay classifier.
PAYMENT_DELAY_SECONDS = 120
CONFIRMATION_DELAY_SECONDS = 180
PREP_DELAY_SECONDS = 900
DISPATCH_DELAY_SECONDS = 120
LONG_DISTANCE_KM = 6.0

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_order_details",
            "description": "Fetch the real status, payment status, timestamps, and total for the order.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_status",
            "description": "Fetch assigned rider online state, offer expiry count, distance, and ETA.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_delay_reason",
            "description": "Classify the operational delay reason for this order based on live data.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
]


def _age_seconds(dt: datetime, now: datetime) -> float:
    ts = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now - ts).total_seconds())


async def _tool_get_order_details(order: Order) -> dict[str, Any]:
    return {
        "order_id": str(order.id),
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "cancel_reason": order.cancel_reason,
        "created_at": order.created_at.isoformat(),
        "updated_at": order.updated_at.isoformat(),
    }


async def _tool_get_rider_status(
    db: AsyncSession,
    redis_client: redis.Redis,
    order: Order,
) -> dict[str, Any]:
    settings = get_settings()
    expired_count = (
        await db.execute(
            select(func.count(Offer.id)).where(
                Offer.order_id == order.id,
                Offer.status == OfferStatus.EXPIRED.value,
            )
        )
    ).scalar_one()
    pending_count = (
        await db.execute(
            select(func.count(Offer.id)).where(
                Offer.order_id == order.id,
                Offer.status == OfferStatus.PENDING.value,
                Offer.expires_at > func.now(),
            )
        )
    ).scalar_one()

    rider_online: bool | None = None
    rider_lat: float | None = None
    rider_lng: float | None = None
    if order.rider_id is not None:
        rider_online = await is_rider_online(
            redis_client,
            rider_id=order.rider_id,
            offline_after_seconds=settings.rider_offline_after_seconds,
        )
        coords = await get_rider_coordinates(redis_client, order.rider_id)
        if coords is not None:
            rider_lat, rider_lng = coords

    restaurant = await db.get(Restaurant, order.restaurant_id)
    rest_lat = restaurant.lat if restaurant is not None else order.delivery_lat
    rest_lng = restaurant.lng if restaurant is not None else order.delivery_lng

    distance_km, eta_minutes = estimate_eta(
        status=order.status,
        rider_lat=rider_lat,
        rider_lng=rider_lng,
        restaurant_lat=rest_lat,
        restaurant_lng=rest_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
    )
    return {
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "rider_online": rider_online,
        "rider_location": (
            {"lat": rider_lat, "lng": rider_lng}
            if rider_lat is not None and rider_lng is not None
            else None
        ),
        "distance_km": distance_km,
        "eta_minutes": eta_minutes,
        "expired_offers": int(expired_count),
        "pending_offers": int(pending_count),
    }


def classify_delay_reason(
    order: Order,
    rider_info: dict[str, Any],
    *,
    now: datetime | None = None,
) -> DelayReason:
    """Deterministically classify the operational delay reason from real facts."""
    current = datetime.now(timezone.utc) if now is None else now
    status = order.status
    stage_age = _age_seconds(order.updated_at, current)

    if status == OrderStatus.CANCELLED.value:
        return DelayReason.ORDER_CANCELLED
    if status == OrderStatus.DELIVERED.value:
        return DelayReason.NONE

    if status == OrderStatus.PLACED.value:
        if order.payment_status != PaymentStatus.PAID.value:
            if stage_age >= PAYMENT_DELAY_SECONDS:
                return DelayReason.PAYMENT_PENDING
            return DelayReason.NONE
        if stage_age >= CONFIRMATION_DELAY_SECONDS:
            return DelayReason.RESTAURANT_CONFIRMATION_DELAY
        return DelayReason.NONE

    if status == OrderStatus.ACCEPTED.value:
        if stage_age >= PREP_DELAY_SECONDS:
            return DelayReason.RESTAURANT_PREP_DELAY
        return DelayReason.NONE

    if status == OrderStatus.READY.value:
        if order.rider_id is None:
            if rider_info.get("expired_offers", 0) > 0:
                return DelayReason.OFFER_TIMEOUTS
            if stage_age >= DISPATCH_DELAY_SECONDS:
                return DelayReason.NO_RIDER_ASSIGNED
            return DelayReason.NO_RIDER_ASSIGNED
        if rider_info.get("rider_online") is False:
            return DelayReason.RIDER_OFFLINE
        return DelayReason.DELIVERY_IN_PROGRESS

    if status == OrderStatus.PICKED_UP.value:
        if rider_info.get("rider_online") is False:
            return DelayReason.RIDER_OFFLINE
        distance_km = rider_info.get("distance_km")
        if distance_km is not None and distance_km >= LONG_DISTANCE_KM:
            return DelayReason.LONG_DELIVERY_DISTANCE
        return DelayReason.DELIVERY_IN_PROGRESS

    return DelayReason.NONE


def _build_fallback_answer(
    order: Order,
    rider_info: dict[str, Any],
    delay_reason: DelayReason,
) -> str:
    eta = rider_info.get("eta_minutes")
    distance = rider_info.get("distance_km")
    eta_text = f" Estimated arrival: {eta} min" + (f" ({distance} km)." if distance is not None else ".") if eta is not None else ""

    reason_text = {
        DelayReason.NONE: "There is no delay recorded right now.",
        DelayReason.PAYMENT_PENDING: "The order is waiting for payment confirmation.",
        DelayReason.RESTAURANT_CONFIRMATION_DELAY: "The restaurant has not accepted the paid order yet.",
        DelayReason.RESTAURANT_PREP_DELAY: "The restaurant is still preparing the food longer than usual.",
        DelayReason.NO_RIDER_ASSIGNED: "We are looking for an available nearby rider.",
        DelayReason.OFFER_TIMEOUTS: f"Earlier rider offers expired ({rider_info.get('expired_offers', 0)}); we are offering it to the next rider.",
        DelayReason.RIDER_OFFLINE: "The assigned rider has not sent a recent location update (offline > 60s).",
        DelayReason.LONG_DELIVERY_DISTANCE: f"The rider is still {distance} km away.",
        DelayReason.DELIVERY_IN_PROGRESS: "Delivery is in progress.",
        DelayReason.ORDER_CANCELLED: (
            f"The order was cancelled"
            + (f": {order.cancel_reason}." if order.cancel_reason else ".")
        ),
    }[delay_reason]

    return f"Order {order.id} is currently {order.status}. {reason_text}{eta_text}".strip()


async def _run_tool(
    name: str,
    *,
    db: AsyncSession,
    redis_client: redis.Redis,
    order: Order,
    cached_rider_info: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if name == "get_order_details":
        return await _tool_get_order_details(order), cached_rider_info
    if name == "get_rider_status":
        info = await _tool_get_rider_status(db, redis_client, order)
        return info, info
    if name == "classify_delay_reason":
        info = cached_rider_info or await _tool_get_rider_status(db, redis_client, order)
        reason = classify_delay_reason(order, info)
        return {"delay_reason": reason.value}, info
    return {"error": f"Unknown tool: {name}"}, cached_rider_info


async def _run_llm_tool_loop(
    *,
    db: AsyncSession,
    redis_client: redis.Redis,
    order: Order,
    question: str,
    api_key: str,
    base_url: str,
    model: str,
    timeout_seconds: float,
) -> tuple[str, list[str], dict[str, Any] | None]:
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are Tomato Live order support. Always call the provided tools "
                "before answering. Never invent an order status, ETA, or rider detail "
                "that was not returned by a tool. Keep answers brief and factual."
            ),
        },
        {"role": "user", "content": question},
    ]
    called_tools: list[str] = []
    cached_rider_info: dict[str, Any] | None = None
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"}

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        for _ in range(4):
            resp = await client.post(
                endpoint,
                headers=headers,
                json={
                    "model": model,
                    "messages": messages,
                    "tools": TOOL_DEFINITIONS,
                    "tool_choice": "auto",
                },
            )
            resp.raise_for_status()
            message = resp.json()["choices"][0]["message"]
            tool_calls = message.get("tool_calls") or []

            if not tool_calls:
                content = (message.get("content") or "").strip()
                if not called_tools:
                    raise ValueError("LLM answered without calling any grounding tools")
                return content, called_tools, cached_rider_info

            messages.append(message)
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                called_tools.append(fn_name)
                result, cached_rider_info = await _run_tool(
                    fn_name,
                    db=db,
                    redis_client=redis_client,
                    order=order,
                    cached_rider_info=cached_rider_info,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(result),
                    }
                )

    raise ValueError("LLM tool loop exceeded maximum iterations")


async def answer_support_question(
    db: AsyncSession,
    redis_client: redis.Redis,
    *,
    order: Order,
    question: str,
) -> SupportAskResponse:
    """Answer a support question grounded in real order/rider tool data."""
    settings = get_settings()
    mode = "fallback"
    tool_calls: list[str] = []
    answer = ""
    rider_info: dict[str, Any] | None = None

    if settings.llm_api_key:
        try:
            answer, tool_calls, rider_info = await _run_llm_tool_loop(
                db=db,
                redis_client=redis_client,
                order=order,
                question=question,
                api_key=settings.llm_api_key,
                base_url=settings.llm_base_url,
                model=settings.llm_model,
                timeout_seconds=settings.llm_timeout_seconds,
            )
            mode = "llm"
        except Exception as exc:
            logger.warning("LLM support failed; using grounded fallback: %s", exc)

    if rider_info is None:
        rider_info = await _tool_get_rider_status(db, redis_client, order)
    delay_reason = classify_delay_reason(order, rider_info)

    if mode == "fallback" or not answer:
        mode = "fallback"
        tool_calls = ["get_order_details", "get_rider_status", "classify_delay_reason"]
        answer = _build_fallback_answer(order, rider_info, delay_reason)

    return SupportAskResponse(
        order_id=order.id,
        status=order.status,
        answer=answer,
        delay_reason=delay_reason,
        eta_minutes=rider_info.get("eta_minutes"),
        distance_km=rider_info.get("distance_km"),
        grounded=True,
        mode=mode,
        tool_calls=tool_calls,
    )
