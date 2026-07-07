"""concrete tiktok adapter

mimics TikTok Events API event:
- event (the name)
- ISO event_time
- etc

deterministic:
- event_time is the conversion's own event_ts
- identity is event_id, the conversion's seeded-ULID (the dedupe key), passed through untouched
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, Self

from pydantic import BaseModel, Field

from ...messaging.adnetwork.schemas import Conversion
from .base import BaseAdapter, ConversionDTO


class TikTokContext(BaseModel):
    device_id: str


class TikTokEvent(ConversionDTO):
    event: str
    event_time: datetime
    context: TikTokContext
    value: Decimal | None = None
    currency: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_conversion(cls, conversion: Conversion) -> Self:
        return cls(
            event_id=conversion.event_id,
            event=conversion.conversion_type,
            event_time=conversion.event_ts,
            context=TikTokContext(device_id=conversion.device_id),
            value=conversion.revenue,
            currency=conversion.currency,
            properties=dict(conversion.properties),
        )


class TikTokAdapter(BaseAdapter[TikTokEvent]):
    network = "tiktok"
