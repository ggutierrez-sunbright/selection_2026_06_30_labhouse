"""Postgres-backed ConversionStore:

structurally satisfies the ConversionStore protocol (store.py)
Shares the pooled Database with the matcher
each method is its own short transaction
the scheduled insert is idempotent on the natural key, and the reads are pure lookups, so redelivery is safe
"""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..config import settings
from ..db import Database
from ..matcher.models import InstallAttribution, ScheduledConversion, Verdict
from ..models import RawEvent, RawInstall
from .build import InAppEvent, ScheduledSend
from .store import DeviceAttribution


class PgConversionStore:
    """ConversionStore backed by the SQLAlchemy async engine owned by ``Database``."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        async with self._db.session() as s:
            # the device's current install: the most recent one (a reinstall supersedes an older).
            install = (
                await s.execute(
                    select(RawInstall.install_id, RawInstall.ts)
                    .where(RawInstall.device_id == device_id)
                    .order_by(RawInstall.ts.desc())
                    .limit(1)
                )
            ).first()
            if install is None:
                return None

            # its latest verdict decision (append-only log, newest id wins); none yet -> PENDING.
            decision = (
                await s.execute(
                    select(InstallAttribution.verdict, InstallAttribution.winning_click_id)
                    .where(InstallAttribution.install_id == install.install_id)
                    .order_by(InstallAttribution.id.desc())
                    .limit(1)
                )
            ).first()

        return DeviceAttribution(
            install_id=install.install_id,
            install_ts=install.ts,
            verdict=decision.verdict if decision is not None else Verdict.PENDING,
            winning_click_id=decision.winning_click_id if decision is not None else None,
        )

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        async with self._db.session() as s:
            install = (
                await s.execute(select(RawInstall.device_id, RawInstall.ts).where(RawInstall.install_id == install_id))
            ).first()
            if install is None:
                return []
            # upper bound from the install ts (not now()) so the fetch is deterministic / replay-safe.
            window_end = install.ts + timedelta(days=settings.matcher.forward_window_days)
            rows = (
                await s.execute(
                    select(RawEvent)
                    .where(
                        RawEvent.device_id == install.device_id,
                        RawEvent.ts >= install.ts,
                        RawEvent.ts <= window_end,
                    )
                    .order_by(RawEvent.ts)
                )
            ).scalars().all()
        return [
            InAppEvent(
                event_id=r.event_id,
                device_id=r.device_id,
                event_name=r.event_name,
                ts=r.ts,
                revenue=r.revenue,
                currency=r.currency,
                properties=r.properties or {},
            )
            for r in rows
        ]

    async def schedule_send(self, send: ScheduledSend) -> None:
        stmt = (
            pg_insert(ScheduledConversion)
            .values(
                source_event_id=send.source_event_id,
                conversion_type=send.conversion_type,
                device_id=send.device_id,
                event_ts=send.event_ts,
                due_at=send.due_at,
                revenue=send.revenue,
                currency=send.currency,
                properties=send.properties,
            )
            .on_conflict_do_nothing(
                index_elements=[ScheduledConversion.source_event_id, ScheduledConversion.conversion_type]
            )
        )
        async with self._db.session() as s:
            await s.execute(stmt)
            await s.commit()


def build_conversion_store(db: Database) -> PgConversionStore:
    return PgConversionStore(db)
