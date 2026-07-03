"""Ingest record schemas. One record per POST, discriminated on ``type``.

These are the shared wire DTOs: the ingest API validates them and publishes them,
the matcher consumes the same types off the queue.

The harness streams CSV-derived rows, so optional fields arrive as empty strings
and ``properties`` arrives as a JSON string. Normalize both here.
"""

import json
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator


class RecordType(StrEnum):
    CLICK = "click"
    INSTALL = "install"
    EVENT = "event"


def _blank_to_none(v: Any) -> Any:
    return None if v == "" or v is None else v


class ClickIn(BaseModel):
    type: Literal[RecordType.CLICK]
    click_id: str
    ts: datetime
    campaign_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None

    _blank = field_validator("campaign_id", "ip", "user_agent", mode="before")(_blank_to_none)


class InstallIn(BaseModel):
    type: Literal[RecordType.INSTALL]
    install_id: str
    device_id: str
    ts: datetime
    ip: str | None = None
    device_model: str | None = None
    os_version: str | None = None
    platform: str | None = None

    _blank = field_validator("ip", "device_model", "os_version", "platform", mode="before")(_blank_to_none)


class EventIn(BaseModel):
    type: Literal[RecordType.EVENT]
    event_id: str
    device_id: str
    event_name: str
    ts: datetime
    revenue: Decimal | None = None
    currency: str | None = None
    properties: dict[str, Any] | None = None

    _blank = field_validator("revenue", "currency", mode="before")(_blank_to_none)

    @field_validator("properties", mode="before")
    @classmethod
    def _parse_properties(cls, v: Any) -> Any:
        if v in ("", None):
            return None
        return json.loads(v) if isinstance(v, str) else v


Record = Annotated[ClickIn | InstallIn | EventIn, Field(discriminator="type")]
record_adapter: TypeAdapter[Record] = TypeAdapter(Record)
