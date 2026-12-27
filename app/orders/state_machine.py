from __future__ import annotations

from dataclasses import dataclass

from app.auth.models import UserRole
from app.orders.models import OrderStatus


@dataclass(frozen=True)
class TransitionRule:
    allowed_roles: frozenset[UserRole]
    requires_paid: bool = False


# Explicit table of every legal (current_status, target_status) transition.
# Any pair not listed here is rejected with 409 INVALID_STATUS_TRANSITION.
TRANSITIONS: dict[tuple[OrderStatus, OrderStatus], TransitionRule] = {
    (OrderStatus.PLACED, OrderStatus.ACCEPTED): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT, UserRole.ADMIN}),
        requires_paid=True,
    ),
    (OrderStatus.ACCEPTED, OrderStatus.READY): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT, UserRole.ADMIN}),
    ),
    (OrderStatus.READY, OrderStatus.PICKED_UP): TransitionRule(
        allowed_roles=frozenset({UserRole.RIDER, UserRole.ADMIN}),
    ),
    (OrderStatus.PICKED_UP, OrderStatus.DELIVERED): TransitionRule(
        allowed_roles=frozenset({UserRole.RIDER, UserRole.ADMIN}),
    ),
    # Cancellation rules
    (OrderStatus.PLACED, OrderStatus.CANCELLED): TransitionRule(
        allowed_roles=frozenset(
            {UserRole.CUSTOMER, UserRole.RESTAURANT, UserRole.ADMIN}
        ),
    ),
    (OrderStatus.ACCEPTED, OrderStatus.CANCELLED): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT, UserRole.ADMIN}),
    ),
    (OrderStatus.READY, OrderStatus.CANCELLED): TransitionRule(
        allowed_roles=frozenset({UserRole.ADMIN}),
    ),
}


def get_transition_rule(
    current: OrderStatus, target: OrderStatus
) -> TransitionRule | None:
    return TRANSITIONS.get((current, target))
