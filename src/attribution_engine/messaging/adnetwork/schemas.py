"""Canonical conversion message: one network-agnostic shape on the delivery queues.

Frozen once minted; each network's adapter renders its own payload at the last second, so
no network detail leaks in here. A network is identified by its ``Network`` name and is the
routing target (one queue per network), never a field on the message. The set of networks is
config-driven, not a closed enum, so networks are added or disabled in settings without a
code change. See DESIGN_NOTES section 4.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# A network is identified by its name; the configured set is open (see AdNetworkSettings).
# Alias, not an enum, so adding or disabling a network never touches the code shape.
Network = str


class Conversion(BaseModel):
    model_config = ConfigDict(frozen=True)  # immutable from the moment it is minted

    event_id: str  # stable seeded-ULID; the dedupe key
    conversion_type: str  # ip_ts / trial_qualified / initial_purchase_weekly / ...
    device_id: str
    event_ts: datetime  # from the source event's ts, never now()
    revenue: Decimal | None = None
    currency: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
