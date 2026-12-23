from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import bcrypt
import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth.models import UserRole
from app.core.config import get_settings
from app.core.errors import AppError

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentActor:
    """Identity extracted from a verified JWT."""

    user_id: uuid.UUID
    actor_id: uuid.UUID
    role: UserRole


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(
        plain_password.encode("utf-8"), password_hash.encode("utf-8")
    )


def create_access_token(
    *,
    user_id: uuid.UUID,
    role: UserRole | str,
    actor_id: uuid.UUID | None = None,
    expires_minutes: int | None = None,
) -> str:
    settings = get_settings()
    role_value = role.value if isinstance(role, UserRole) else role
    now = datetime.now(timezone.utc)
    ttl = expires_minutes if expires_minutes is not None else settings.jwt_expire_minutes
    payload = {
        "sub": str(user_id),
        "actor_id": str(actor_id or user_id),
        "role": role_value,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    return jwt.encode(
        payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm
    )


def decode_access_token(token: str) -> CurrentActor:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
        )
        user_id = uuid.UUID(payload["sub"])
        actor_id = uuid.UUID(payload.get("actor_id", payload["sub"]))
        role = UserRole(payload["role"])
    except jwt.ExpiredSignatureError as exc:
        raise AppError(401, "TOKEN_EXPIRED", "Access token has expired") from exc
    except (jwt.InvalidTokenError, KeyError, ValueError) as exc:
        raise AppError(401, "INVALID_TOKEN", "Invalid access token") from exc

    return CurrentActor(user_id=user_id, actor_id=actor_id, role=role)


async def get_current_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CurrentActor:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AppError(401, "UNAUTHORIZED", "Missing Bearer authorization token")
    return decode_access_token(credentials.credentials)


def require_roles(*allowed_roles: UserRole) -> Callable:
    async def _check_role(
        actor: CurrentActor = Depends(get_current_actor),
    ) -> CurrentActor:
        if actor.role not in allowed_roles:
            allowed = ", ".join(r.value for r in allowed_roles)
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message=f"Role '{actor.role.value}' is not allowed; expected one of: {allowed}",
            )
        return actor

    return _check_role
