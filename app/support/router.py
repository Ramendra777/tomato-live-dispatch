from __future__ import annotations

import redis.asyncio as redis
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.core.security import CurrentActor, get_current_actor
from app.orders.service import get_order_for_actor
from app.support.schemas import SupportAskRequest, SupportAskResponse
from app.support.service import answer_support_question

router = APIRouter(prefix="/api/support", tags=["support"])


@router.post("/ask", response_model=SupportAskResponse)
async def ask_support(
    payload: SupportAskRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis),
) -> SupportAskResponse:
    """Answer order status and delay questions using grounded tool calls."""
    # Reuses order ACL: caller can only query orders they are allowed to see.
    order = await get_order_for_actor(db, order_id=payload.order_id, actor=actor)
    return await answer_support_question(
        db,
        redis_client,
        order=order,
        question=payload.question,
    )
