"""concrete google adapter

mimics google ads api:
- conversion_action
- ISO conversion_date_time
- revenue as conversion_value + currency_code
- etc

deterministic:
- conversion_date_time is the conversion's own event_ts
- identity is event_id, the conversion's seeded-ULID (the dedupe key), passed through untouched
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, Self

from ...messaging.adnetwork.schemas import Conversion
from .base import BaseAdapter, ConversionDTO


class GoogleConversion(ConversionDTO):
    conversion_action: str
    conversion_date_time: datetime
    device_id: str
    conversion_value: Decimal | None = None
    currency_code: str | None = None
    custom_variables: dict[str, Any] | None = None  # None (not {}) so exclude_none drops it when empty

    @classmethod
    def from_conversion(cls, conversion: Conversion) -> Self:
        return cls(
            event_id=conversion.event_id,
            conversion_action=conversion.conversion_type,
            conversion_date_time=conversion.event_ts,
            device_id=conversion.device_id,
            conversion_value=conversion.revenue,
            currency_code=conversion.currency,
            custom_variables=dict(conversion.properties) or None,
        )


class GoogleAdapter(BaseAdapter[GoogleConversion]):
    network = "google"
