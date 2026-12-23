"""Import all ORM models so SQLAlchemy metadata and Alembic discover every table."""

from app.auth.models import User, UserRole
from app.dispatch.models import Offer, OfferStatus
from app.orders.models import IdempotencyKey, Order, OrderStatus, PaymentStatus, Restaurant
from app.payments.models import PaymentEvent
from app.riders.models import Rider

__all__ = [
    "IdempotencyKey",
    "Offer",
    "OfferStatus",
    "Order",
    "OrderStatus",
    "PaymentEvent",
    "PaymentStatus",
    "Restaurant",
    "Rider",
    "User",
    "UserRole",
]
