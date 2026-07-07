"""concrete meta adapter

mimics meta Conversions API (CAPI):
- event_name
- integer event_time (epoch)
- etc

deterministic:
- event_time is the conversion's own event_ts
- identity is event_id, the conversion's seeded-ULID (the dedupe key), passed through untouched
"""

from decimal import Decimal
from typing import Any, Self

from pydantic import BaseModel, Field

from ...messaging.adnetwork.schemas import Conversion
from .base import BaseAdapter, ConversionDTO


class MetaUserData(BaseModel):
    device_id: str


class MetaEvent(ConversionDTO):
    event_name: str
    event_time: int  # epoch seconds
    action_source: str = "app"
    user_data: MetaUserData
    value: Decimal | None = None
    currency: str | None = None
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_conversion(cls, conversion: Conversion) -> Self:
        return cls(
            event_id=conversion.event_id,
            event_name=conversion.conversion_type,
            event_time=int(conversion.event_ts.timestamp()),
            user_data=MetaUserData(device_id=conversion.device_id),
            value=conversion.revenue,
            currency=conversion.currency,
            custom_data=dict(conversion.properties),
        )


class MetaAdapter(BaseAdapter[MetaEvent]):
    network = "meta"
