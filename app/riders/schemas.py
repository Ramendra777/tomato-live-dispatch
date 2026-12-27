from __future__ import annotations

import uuid
from dataclasses import dataclass

from pydantic import BaseModel, Field


class LocationUpdateRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class LocationUpdateResponse(BaseModel):
    rider_id: uuid.UUID
    lat: float
    lng: float
    last_seen_at: float
    online: bool = True


@dataclass(frozen=True)
class NearbyRider:
    rider_id: uuid.UUID
    distance_km: float
    capacity: int
    active_load: int
