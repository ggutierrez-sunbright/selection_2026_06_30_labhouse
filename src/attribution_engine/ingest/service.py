"""Ingest logic: validate a record, store it idempotently, publish it to the queue.

Durable capture at the door. At-least-once input from the harness collapses to one
row via ON CONFLICT DO NOTHING on the natural id. We publish on every call (including
duplicates): if a prior call stored the row but failed to publish, the caller retries
and the publish lands the second time. Downstream consumers dedupe on the record id.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from ..messaging.client import MessagingClient
from ..messaging.ingest.queues import INGEST_QUEUES
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType, record_adapter
from ..models import Base, RawClick, RawEvent, RawInstall


class IngestOutcome(StrEnum):
    ACCEPTED = "accepted"  # row created
    DUPLICATE = "duplicate"  # natural id already present, no-op


@dataclass(frozen=True, slots=True)
class IngestResult:
    outcome: IngestOutcome
    record_type: RecordType
    record_id: str


# record class -> (table, natural-id column)
_ROUTING: dict[type, tuple[type[Base], InstrumentedAttribute[str]]] = {
    ClickIn: (RawClick, RawClick.click_id),
    InstallIn: (RawInstall, RawInstall.install_id),
    EventIn: (RawEvent, RawEvent.event_id),
}


async def store_record(session: AsyncSession, client: MessagingClient, payload: dict[str, Any]) -> IngestResult:
    """Validate and persist one raw record. Raises ``ValidationError`` on bad input."""
    rec = record_adapter.validate_python(payload)
    model, pk = _ROUTING[type(rec)]

    values = rec.model_dump(exclude={"type"})
    values["received_at"] = datetime.now(UTC)
    values["raw"] = payload

    stmt = pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=[pk]).returning(pk)
    result = await session.execute(stmt)
    await session.commit()

    # Publish the validated record after the row is durable. The matcher consumes the
    # same DTO off the queue. A broker failure raises here -> 5xx -> caller retries ->
    # the store dedupes and the publish runs again.
    await client.publish(rec, queue=INGEST_QUEUES[rec.type])

    # RETURNING yields the id on insert, nothing on conflict.
    outcome = IngestOutcome.ACCEPTED if result.first() is not None else IngestOutcome.DUPLICATE
    return IngestResult(outcome=outcome, record_type=rec.type, record_id=values[pk.key])
