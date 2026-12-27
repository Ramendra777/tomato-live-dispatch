from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User, UserRole
from app.core.database import get_db
from app.core.security import create_access_token
from app.orders.models import Restaurant
from app.riders.models import Rider

router = APIRouter(prefix="/api/eval", tags=["eval"])


class GeoPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=500)
    customers: int = Field(default=0, ge=0, le=500)
    near: GeoPoint
    rider_capacity: int = Field(default=2, ge=1, le=20)


class EvalRiderOut(BaseModel):
    id: uuid.UUID
    token: str
    capacity: int


class EvalActorOut(BaseModel):
    id: uuid.UUID
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderOut]
    restaurants: list[EvalActorOut]
    customers: list[EvalActorOut]


@router.post("/actors", response_model=EvalActorsResponse)
async def create_eval_actors(
    payload: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
) -> EvalActorsResponse:
    """Create seeded riders, restaurants, and customers with JWTs for automated tests.

    Only mounted when ENABLE_EVAL_ENDPOINTS=true.
    """
    riders_out: list[EvalRiderOut] = []
    restaurants_out: list[EvalActorOut] = []
    customers_out: list[EvalActorOut] = []

    for i in range(payload.riders):
        user = User(role=UserRole.RIDER.value, name=f"Eval Rider {i + 1}")
        db.add(user)
        await db.flush()

        rider = Rider(user_id=user.id, capacity=payload.rider_capacity)
        db.add(rider)
        await db.flush()

        token = create_access_token(
            user_id=user.id, role=UserRole.RIDER, actor_id=rider.id
        )
        riders_out.append(
            EvalRiderOut(id=rider.id, token=token, capacity=rider.capacity)
        )

    for i in range(payload.restaurants):
        user = User(role=UserRole.RESTAURANT.value, name=f"Eval Restaurant {i + 1}")
        db.add(user)
        await db.flush()

        restaurant = Restaurant(
            user_id=user.id,
            name=f"Eval Restaurant {i + 1}",
            lat=payload.near.lat,
            lng=payload.near.lng,
        )
        db.add(restaurant)
        await db.flush()

        token = create_access_token(
            user_id=user.id, role=UserRole.RESTAURANT, actor_id=restaurant.id
        )
        restaurants_out.append(EvalActorOut(id=restaurant.id, token=token))

    for i in range(payload.customers):
        user = User(role=UserRole.CUSTOMER.value, name=f"Eval Customer {i + 1}")
        db.add(user)
        await db.flush()

        token = create_access_token(
            user_id=user.id, role=UserRole.CUSTOMER, actor_id=user.id
        )
        customers_out.append(EvalActorOut(id=user.id, token=token))

    await db.commit()

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
    )
