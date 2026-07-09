"""Integration tests for the Postgres ConversionStore (the fan-out trigger's persistence).

Require a live Postgres:  DATABASE_URL=... uv run pytest -m integration

Covers the device_id -> install -> verdict join, the 30-day forward window on events, and the
idempotent schedule insert.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from attribution_engine.config import settings
from attribution_engine.conversions.build import ScheduledSend
from attribution_engine.conversions.models import ScheduledSendEvent, SendState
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


async def _schedule(store: PgConversionStore, source_event_id: str, due_at: datetime) -> ScheduledSend:
    send = ScheduledSend(
        source_event_id=source_event_id,
        device_id=f"dev-{source_event_id}",
        conversion_type="trial_qualified",
        event_ts=due_at - timedelta(hours=3),
        due_at=due_at,
    )
    await store.schedule_send(send)
    return send


async def test_claim_due_returns_due_and_appends_claimed(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    now = T0 + timedelta(hours=4)
    await _schedule(store, f"src-{tag}", due_at=T0 + timedelta(hours=3))  # due
    await _schedule(store, f"future-{tag}", due_at=now + timedelta(hours=1))  # not due yet

    claimed = await store.claim_due(f"w-{tag}", now, batch=100)
    ids = {s.source_event_id for s in claimed}
    assert f"src-{tag}" in ids  # the due one
    assert f"future-{tag}" not in ids  # the not-yet-due one stays untouched

    # a claim leaves a CLAIMED lifecycle row behind for the fact.
    async with database.session() as s:
        state = (
            await s.execute(select(ScheduledSendEvent.state).where(ScheduledSendEvent.source_event_id == f"src-{tag}"))
        ).scalar_one()
    assert state is SendState.CLAIMED


async def test_claim_due_skips_a_fresh_claim(store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    now = T0 + timedelta(hours=4)
    await _schedule(store, f"src-{tag}", due_at=T0 + timedelta(hours=3))

    first = await store.claim_due(f"w-{tag}", now, batch=100)
    second = await store.claim_due(f"w-{tag}", now, batch=100)
    # the first claim is fresh (within the lease), so the second sweep must not re-take it.
    assert any(s.source_event_id == f"src-{tag}" for s in first)
    assert all(s.source_event_id != f"src-{tag}" for s in second)


async def test_claim_due_skips_delivered(store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    now = T0 + timedelta(hours=4)
    send = await _schedule(store, f"src-{tag}", due_at=T0 + timedelta(hours=3))

    await store.claim_due(f"w-{tag}", now, batch=100)
    await store.mark_delivered(send, f"w-{tag}")
    # delivered is terminal, so no later sweep reclaims it.
    again = await store.claim_due(f"w-{tag}", now, batch=100)
    assert all(s.source_event_id != f"src-{tag}" for s in again)


async def test_claim_due_reclaims_after_a_failure(store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    now = T0 + timedelta(hours=4)
    send = await _schedule(store, f"src-{tag}", due_at=T0 + timedelta(hours=3))

    await store.claim_due(f"w-{tag}", now, batch=100)
    await store.mark_failed(send, f"w-{tag}", "network down")
    # failed is not terminal, so the next sweep takes it again.
    again = await store.claim_due(f"w-{tag}", now, batch=100)
    assert any(s.source_event_id == f"src-{tag}" for s in again)


async def test_claim_due_reclaims_a_stale_claim(database: Database, store: PgConversionStore) -> None:
    tag = uuid.uuid4()
    now = T0 + timedelta(hours=4)
    await _schedule(store, f"src-{tag}", due_at=T0 + timedelta(hours=3))

    # simulate a worker that claimed then died: a CLAIMED row older than the lease, never resolved.
    stale_at = now - timedelta(seconds=settings.scheduler.claim_lease_seconds + 60)
    async with database.session() as s:
        s.add(
            ScheduledSendEvent(
                source_event_id=f"src-{tag}",
                conversion_type="trial_qualified",
                state=SendState.CLAIMED,
                worker="dead",
                at=stale_at,
            )
        )
        await s.commit()

    again = await store.claim_due(f"w-{tag}", now, batch=100)
    assert any(s.source_event_id == f"src-{tag}" for s in again)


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

    from sqlalchemy import func

    from attribution_engine.conversions.models import ScheduledConversion

    async with database.session() as s:
        count = (
            await s.execute(
                select(func.count())
                .select_from(ScheduledConversion)
                .where(ScheduledConversion.source_event_id == f"src-{tag}")
            )
        ).scalar_one()
    assert count == 1
