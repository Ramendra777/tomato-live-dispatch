from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User, UserRole
from app.auth.schemas import AuthResponse, LoginRequest, MeResponse, RegisterRequest
from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import (
    CurrentActor,
    create_access_token,
    get_current_actor,
    hash_password,
    verify_password,
)
from app.orders.models import Restaurant
from app.riders.models import Rider

router = APIRouter(prefix="/api/auth", tags=["auth"])


async def _resolve_actor_id(db: AsyncSession, user: User) -> uuid.UUID:
    """Return the role-specific profile ID for riders/restaurants, else user.id."""
    if user.role == UserRole.RIDER.value:
        result = await db.execute(select(Rider.id).where(Rider.user_id == user.id))
        rider_id = result.scalar_one_or_none()
        return rider_id or user.id
    if user.role == UserRole.RESTAURANT.value:
        result = await db.execute(
            select(Restaurant.id).where(Restaurant.user_id == user.id)
        )
        restaurant_id = result.scalar_one_or_none()
        return restaurant_id or user.id
    return user.id


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    if payload.role == UserRole.RESTAURANT.value and (
        payload.lat is None or payload.lng is None
    ):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Restaurant registration requires lat and lng",
            details=[{"field": "lat,lng", "message": "Required for restaurant role"}],
        )

    user = User(
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        name=payload.name,
    )
    db.add(user)

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="EMAIL_ALREADY_EXISTS",
            message="An account with this email already exists",
        ) from exc

    actor_id = user.id
    if payload.role == UserRole.RIDER.value:
        rider = Rider(user_id=user.id, capacity=payload.capacity)
        db.add(rider)
        await db.flush()
        actor_id = rider.id
    elif payload.role == UserRole.RESTAURANT.value:
        restaurant = Restaurant(
            user_id=user.id,
            name=payload.name,
            lat=payload.lat,
            lng=payload.lng,
        )
        db.add(restaurant)
        await db.flush()
        actor_id = restaurant.id

    await db.commit()

    token = create_access_token(user_id=user.id, role=user.role, actor_id=actor_id)
    return AuthResponse(
        access_token=token,
        user_id=user.id,
        actor_id=actor_id,
        role=UserRole(user.role),
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    result = await db.execute(
        select(User).where(User.email == payload.email.lower(), User.is_active.is_(True))
    )
    user = result.scalar_one_or_none()
    if user is None or not user.password_hash:
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")

    if not verify_password(payload.password, user.password_hash):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")

    actor_id = await _resolve_actor_id(db, user)
    token = create_access_token(user_id=user.id, role=user.role, actor_id=actor_id)
    return AuthResponse(
        access_token=token,
        user_id=user.id,
        actor_id=actor_id,
        role=UserRole(user.role),
    )


@router.get("/me", response_model=MeResponse)
async def me(actor: CurrentActor = Depends(get_current_actor)) -> MeResponse:
    return MeResponse(
        user_id=actor.user_id,
        actor_id=actor.actor_id,
        role=actor.role,
    )
