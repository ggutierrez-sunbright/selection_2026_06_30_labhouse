"""Integration tests for the Postgres ConversionStore (the fan-out trigger's persistence).

Require a live Postgres:  DATABASE_URL=... uv run pytest -m integration

Covers the device_id -> install -> verdict join, the 30-day forward window on events, and the
idempotent schedule insert.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from attribution_engine.config import settings
from attribution_engine.conversions.build import ScheduledSend
from attribution_engine.conversions.store_pg import PgConversionStore
from attribution_engine.db import Database
from attribution_engine.matcher.models import Verdict
from attribution_engine.matcher.scoring import Attribution
from attribution_engine.matcher.store_pg import PgMatchStore
from attribution_engine.models import RawEvent, RawInstall

pytestmark = pytest.mark.integration

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)


@pytest.fixture
def store(database: Database) -> PgConversionStore:
    return PgConversionStore(database)


@pytest.fixture
def matcher(database: Database) -> PgMatchStore:
    return PgMatchStore(database)


async def _seed_install(db: Database, install_id: str, device_id: str, ts: datetime) -> None:
    async with db.session() as s:
        s.add(RawInstall(install_id=install_id, device_id=device_id, ts=ts, raw={}))
        await s.commit()


async def _seed_event(db: Database, event_id: str, device_id: str, name: str, ts: datetime) -> None:
    async with db.session() as s:
        s.add(RawEvent(event_id=event_id, device_id=device_id, event_name=name, ts=ts, raw={}))
        await s.commit()


async def test_device_attribution_none_without_install(store: PgConversionStore) -> None:
    assert await store.device_attribution(f"dev-{uuid.uuid4()}") is None


async def test_device_attribution_pending_without_decision(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    await _seed_install(database, f"i-{tag}", f"dev-{tag}", T0)
    got = await store.device_attribution(f"dev-{tag}")
    assert got is not None
    assert got.verdict is Verdict.PENDING
    assert got.install_ts == T0


async def test_device_attribution_returns_latest_verdict(
    database: Database, store: PgConversionStore, matcher: PgMatchStore
) -> None:
    tag = uuid.uuid4()
    install_id, device_id = f"i-{tag}", f"dev-{tag}"
    await _seed_install(database, install_id, device_id, T0)
    # append organic then web: the latest decision wins (edges omitted; they FK to raw_clicks).
    await matcher.save_attribution(install_id, Attribution(Verdict.ORGANIC, None, ()))
    await matcher.save_attribution(install_id, Attribution(Verdict.WEB, None, ()))

    got = await store.device_attribution(device_id)
    assert got is not None
    assert got.verdict is Verdict.WEB


async def test_device_attribution_prefers_most_recent_install(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    device_id = f"dev-{tag}"
    await _seed_install(database, f"i-old-{tag}", device_id, T0)
    await _seed_install(database, f"i-new-{tag}", device_id, T0 + timedelta(days=10))

    got = await store.device_attribution(device_id)
    assert got is not None
    assert got.install_id == f"i-new-{tag}"
    assert got.install_ts == T0 + timedelta(days=10)


async def test_events_for_install_window_bounds(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    install_id, device_id = f"i-{tag}", f"dev-{tag}"
    window = timedelta(days=settings.matcher.forward_window_days)
    await _seed_install(database, install_id, device_id, T0)  # window anchored on this install's ts
    await _seed_event(database, f"e-before-{tag}", device_id, "trial_started", T0 - timedelta(hours=1))
    await _seed_event(database, f"e-at-{tag}", device_id, "trial_started", T0)
    await _seed_event(database, f"e-mid-{tag}", device_id, "initial_purchase", T0 + timedelta(days=5))
    await _seed_event(database, f"e-after-{tag}", device_id, "renewal", T0 + window + timedelta(hours=1))

    events = await store.events_for_install(install_id)
    ids = [e.event_id for e in events]
    # only events inside [install_ts, install_ts + 30d], ordered by ts; before/after excluded.
    assert ids == [f"e-at-{tag}", f"e-mid-{tag}"]


async def test_events_for_install_unknown_install(store: PgConversionStore) -> None:
    assert await store.events_for_install(f"i-{uuid.uuid4()}") == []


async def test_schedule_send_is_idempotent(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    send = ScheduledSend(
        source_event_id=f"src-{tag}",
        device_id=f"dev-{tag}",
        conversion_type="trial_qualified",
        event_ts=T0,
        due_at=T0 + timedelta(hours=3),
        revenue=Decimal("9.99"),
        currency="USD",
    )
    # redelivered trial_started schedules the same row twice: the second is a no-op.
    await store.schedule_send(send)
    await store.schedule_send(send)

    from sqlalchemy import func, select

    from attribution_engine.matcher.models import ScheduledConversion

    async with database.session() as s:
        count = (
            await s.execute(
                select(func.count())
                .select_from(ScheduledConversion)
                .where(ScheduledConversion.source_event_id == f"src-{tag}")
            )
        ).scalar_one()
    assert count == 1
