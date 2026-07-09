"""Postgres-backed ConversionStore.

structurally satisfies the ConversionStore protocol (store.py). shares the pooled Database with the
matcher, each method is its own short transaction. the scheduled insert is idempotent on the natural
key and the reads are pure lookups, so redelivery is safe.

the reads deliberately hit the raw ingest tables (raw_installs, raw_events): device_id is what ties an
event to its install and it lives only on the raw rows, not on the fingerprints. events come from
raw_events regardless, so denormalizing device_id onto the fingerprint would buy nothing.
"""

from dataclasses import asdict
from datetime import datetime, timedelta

from sqlalchemy import Row, Select, and_, or_, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..config import settings
from ..db import Database
from ..matcher.models import InstallAttribution, Verdict
from ..models import RawEvent, RawInstall
from .build import InAppEvent, ScheduledSend
from .models import ScheduledConversion, ScheduledSendEvent, SendState
from .store import DeviceAttribution


class PgConversionStore:
    """ConversionStore backed by the SQLAlchemy async engine owned by ``Database``."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        # the install's latest verdict decision (append-only log, newest id wins), correlated per install.
        # hits ix_install_attr_latest (install_id, id) backward, one row.
        latest = (
            select(InstallAttribution.verdict, InstallAttribution.winning_click_id)
            .where(InstallAttribution.install_id == RawInstall.install_id)
            .order_by(InstallAttribution.id.desc())
            .limit(1)
            .lateral("latest")
        )
        # the device's current install (most recent, a reinstall supersedes an older) plus its verdict,
        # in one round trip. left join so an install with no decision yet still comes back, as PENDING.
        async with self._db.session() as s:
            row = (
                await s.execute(
                    select(RawInstall.install_id, RawInstall.ts, latest.c.verdict, latest.c.winning_click_id)
                    .outerjoin(latest, true())
                    .where(RawInstall.device_id == device_id)
                    .order_by(RawInstall.ts.desc())
                    .limit(1)
                )
            ).first()
        return _to_device_attribution(row) if row is not None else None

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        async with self._db.session() as s:
            install = (
                await s.execute(select(RawInstall.device_id, RawInstall.ts).where(RawInstall.install_id == install_id))
            ).first()
            if install is None:
                return []
            # upper bound from the install ts (not now()) so the fetch is deterministic / replay-safe.
            window_end = install.ts + timedelta(days=settings.matcher.forward_window_days)
            windowed = (
                select(RawEvent)
                .where(
                    RawEvent.device_id == install.device_id,
                    RawEvent.ts >= install.ts,
                    RawEvent.ts <= window_end,
                )
                .order_by(RawEvent.ts)
            )
            rows = (await s.execute(windowed)).scalars().all()
        return [_to_in_app_event(r) for r in rows]

    async def schedule_send(self, send: ScheduledSend) -> None:
        # ScheduledSend fields map one to one onto the columns, so asdict fills the insert.
        # created_at is left to its server default.
        stmt = (
            pg_insert(ScheduledConversion)
            .values(**asdict(send))
            .on_conflict_do_nothing(
                index_elements=[ScheduledConversion.source_event_id, ScheduledConversion.conversion_type]
            )
        )
        async with self._db.session() as s:
            await s.execute(stmt)
            await s.commit()

    async def check_ready(self) -> None:
        # touch both tables the sweep needs. a missing schema (the migrations have not run yet) raises,
        # which the startup gate treats as not-ready-yet.
        async with self._db.session() as s:
            await s.execute(select(ScheduledConversion.source_event_id).limit(1))
            await s.execute(select(ScheduledSendEvent.id).limit(1))

    async def claim_due(self, worker: str, now: datetime, batch: int) -> list[ScheduledSend]:
        lease_cutoff = now - timedelta(seconds=settings.scheduler.claim_lease_seconds)
        due = _claimable_due_query(now, batch, lease_cutoff)
        async with self._db.session() as s:
            rows = (await s.execute(due)).scalars().all()
            claimed = [_to_send(r) for r in rows]
            for r in rows:
                # append the claim in the same transaction the lock is held, so a racing sweep
                # sees CLAIMED the moment it can read the row
                s.add(
                    ScheduledSendEvent(
                        source_event_id=r.source_event_id,
                        conversion_type=r.conversion_type,
                        state=SendState.CLAIMED,
                        worker=worker,
                    )
                )
            await s.commit()
        return claimed

    async def mark_delivered(self, send: ScheduledSend, worker: str) -> None:
        await self._append_send_event(send, SendState.DELIVERED, worker, None)

    async def mark_failed(self, send: ScheduledSend, worker: str, detail: str) -> None:
        await self._append_send_event(send, SendState.FAILED, worker, detail)

    async def _append_send_event(self, send: ScheduledSend, state: SendState, worker: str, detail: str | None) -> None:
        async with self._db.session() as s:
            s.add(
                ScheduledSendEvent(
                    source_event_id=send.source_event_id,
                    conversion_type=send.conversion_type,
                    state=state,
                    worker=worker,
                    detail=detail,
                )
            )
            await s.commit()


def _claimable_due_query(now: datetime, batch: int, lease_cutoff: datetime) -> Select[tuple[ScheduledConversion]]:
    """the up-to-batch due sends a sweep may claim, locked FOR UPDATE SKIP LOCKED.

    due = due_at <= now. claimable = the latest lifecycle state is absent (never touched), failed, or a
    stale CLAIMED past its lease. delivered and cancelled are terminal, so the absence of their branches
    drops them. the lock is on the fact rows only, the lateral stays unlocked."""
    # the latest lifecycle row for each candidate fact, correlated per row (newest id wins).
    latest = (
        select(ScheduledSendEvent.state, ScheduledSendEvent.at)
        .where(
            ScheduledSendEvent.source_event_id == ScheduledConversion.source_event_id,
            ScheduledSendEvent.conversion_type == ScheduledConversion.conversion_type,
        )
        .order_by(ScheduledSendEvent.id.desc())
        .limit(1)
        .lateral("latest")
    )
    return (
        select(ScheduledConversion)
        .outerjoin(latest, true())
        .where(
            ScheduledConversion.due_at <= now,
            or_(
                latest.c.state.is_(None),
                latest.c.state == SendState.FAILED,
                and_(latest.c.state == SendState.CLAIMED, latest.c.at <= lease_cutoff),
            ),
        )
        .order_by(ScheduledConversion.due_at)
        .limit(batch)
        .with_for_update(skip_locked=True, of=ScheduledConversion)
    )


# the (install_id, ts, verdict, winning_click_id) row device_attribution's query yields.
type _DeviceAttributionRow = Row[tuple[str, datetime, Verdict | None, str | None]]


def _to_device_attribution(row: _DeviceAttributionRow) -> DeviceAttribution:
    """a device's current install joined to its verdict, as a DeviceAttribution.
    verdict is non-null on the row, so None means the left join found no decision yet, which is PENDING."""
    install_id, install_ts, verdict, winning_click_id = row
    return DeviceAttribution(
        install_id=install_id,
        install_ts=install_ts,
        verdict=verdict if verdict is not None else Verdict.PENDING,
        winning_click_id=winning_click_id,
    )


def _to_in_app_event(row: RawEvent) -> InAppEvent:
    """a raw event row as the InAppEvent the build step consumes."""
    return InAppEvent(
        event_id=row.event_id,
        device_id=row.device_id,
        event_name=row.event_name,
        ts=row.ts,
        revenue=row.revenue,
        currency=row.currency,
        properties=row.properties or {},
    )


def _to_send(row: ScheduledConversion) -> ScheduledSend:
    """a locked fact row as the ScheduledSend the scheduler fires. same shape schedule_send stored."""
    return ScheduledSend(
        source_event_id=row.source_event_id,
        device_id=row.device_id,
        conversion_type=row.conversion_type,
        event_ts=row.event_ts,
        due_at=row.due_at,
        revenue=row.revenue,
        currency=row.currency,
        properties=row.properties or {},
    )


def build_conversion_store(db: Database) -> PgConversionStore:
    return PgConversionStore(db)
