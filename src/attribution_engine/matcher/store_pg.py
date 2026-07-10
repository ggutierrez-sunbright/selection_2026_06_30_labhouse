"""Postgres-backed MatchStore

satisfies the MatchStore protocol (store.py)
Each method is its own short transaction on a session from the shared Database pool
the consumer re-runs the whole handler on failure and every write is idempotent, so per-method commits are safe

The two fingerprint tables are symmetric (click_fingerprints / install_fingerprints),
so the two lookups are mirror queries: bound by platform + an event_ts window
os_major is in the index but deliberately NOT an equality filter (the OS can change between
click and install, and OsVersionScorer already handles a major mismatch)
bots are excluded from candidate clicks (stored for audit, never matched)
"""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import Row, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import Database
from .fingerprint import Fingerprint
from .models import (
    AttributionEdge,
    ClickClaim,
    ClickFingerprint,
    InstallAttribution,
    InstallFingerprint,
    Verdict,
)
from .scoring import Attribution
from .store import SettledInstall


def _click_fp(row: ClickFingerprint) -> Fingerprint:
    return Fingerprint(
        id=row.click_id,
        event_ts=row.event_ts,
        platform=row.platform,
        os_family=row.os_family,
        os_version=row.os_version,
        os_major=row.os_major,
        device_brand=row.device_brand,
        device_model=row.device_model,
        ip=row.ip,
        is_bot=row.is_bot,
    )


def _install_fp(row: InstallFingerprint) -> Fingerprint:
    return Fingerprint(
        id=row.install_id,
        event_ts=row.event_ts,
        platform=row.platform,
        os_family=row.os_family,
        os_version=row.os_version,
        os_major=row.os_major,
        device_brand=row.device_brand,
        device_model=row.device_model,
        ip=row.ip,
    )


# the (install fingerprint, verdict, winning_click_id) row settled_installs_for's query yields.
type _SettledInstallRow = Row[tuple[InstallFingerprint, Verdict | None, str | None]]


def _to_settled_install(row: _SettledInstallRow) -> SettledInstall:
    install, verdict, winning_click_id = row
    return SettledInstall(
        install=_install_fp(install),
        # no decision row yet -> the install is unprocessed -> PENDING (never a stored value).
        verdict=verdict if verdict is not None else Verdict.PENDING,
        winning_click_id=winning_click_id,
    )


async def _latest_decision(s: AsyncSession, install_id: str) -> Row[tuple[Verdict, str | None]] | None:
    """the install's current decision (verdict, winner) from the append-only log, newest wins.
    None when no decision exists yet."""
    return (
        await s.execute(
            select(InstallAttribution.verdict, InstallAttribution.winning_click_id)
            .where(InstallAttribution.install_id == install_id)
            .order_by(InstallAttribution.id.desc())
            .limit(1)
        )
    ).first()


async def _append_edges(s: AsyncSession, attribution_id: int, result: Attribution) -> None:
    """insert the qualifying edges frozen to this decision. a later decision appends its own set."""
    if not result.edges:
        return
    await s.execute(
        pg_insert(AttributionEdge),
        [
            {
                "attribution_id": attribution_id,
                "click_id": e.click_id,
                "confidence": Decimal(str(round(e.confidence, 3))),
                "is_winner": e.click_id == result.winning_click_id,
            }
            for e in result.edges
        ],
    )


async def _reconcile_claims(s: AsyncSession, install_id: str, result: Attribution) -> None:
    """release the claims this install no longer holds after a decision change. a web verdict keeps
    exactly its winning click (already claimed by the caller); any other verdict releases all of the
    install's claims. the winning click was acquired atomically before this write, so we only prune."""
    keep = result.winning_click_id if result.verdict == Verdict.WEB else None
    stmt = delete(ClickClaim).where(ClickClaim.install_id == install_id)
    if keep is not None:
        stmt = stmt.where(ClickClaim.click_id != keep)
    await s.execute(stmt)


class PgMatchStore:
    """MatchStore backed by the SQLAlchemy async engine owned by ``Database``."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def save_click(self, click: Fingerprint) -> None:
        stmt = (
            pg_insert(ClickFingerprint)
            .values(
                click_id=click.id,
                event_ts=click.event_ts,
                platform=click.platform,
                os_family=click.os_family,
                os_version=click.os_version,
                os_major=click.os_major,
                device_brand=click.device_brand,
                device_model=click.device_model,
                ip=click.ip,
                is_bot=click.is_bot,
            )
            .on_conflict_do_nothing(index_elements=[ClickFingerprint.click_id])
        )
        async with self._db.session() as s:
            await s.execute(stmt)
            await s.commit()

    async def save_install(self, install: Fingerprint) -> None:
        stmt = (
            pg_insert(InstallFingerprint)
            .values(
                install_id=install.id,
                event_ts=install.event_ts,
                platform=install.platform,
                os_family=install.os_family,
                os_version=install.os_version,
                os_major=install.os_major,
                device_brand=install.device_brand,
                device_model=install.device_model,
                ip=install.ip,
            )
            .on_conflict_do_nothing(index_elements=[InstallFingerprint.install_id])
        )
        async with self._db.session() as s:
            await s.execute(stmt)
            await s.commit()

    async def candidate_clicks(self, install: Fingerprint, window: timedelta) -> list[Fingerprint]:
        # exclude clicks another install already claimed (first-claim-wins); a click this install
        # itself holds is kept, so re-attribution can still pick it.
        claimed_by_other = (
            select(ClickClaim.click_id)
            .where(ClickClaim.click_id == ClickFingerprint.click_id, ClickClaim.install_id != install.id)
            .exists()
        )
        stmt = select(ClickFingerprint).where(
            ClickFingerprint.platform == install.platform,
            ClickFingerprint.is_bot.is_(False),
            ClickFingerprint.event_ts >= install.event_ts - window,
            ClickFingerprint.event_ts <= install.event_ts,
            ~claimed_by_other,
        )
        async with self._db.session() as s:
            rows = (await s.execute(stmt)).scalars().all()
        return [_click_fp(r) for r in rows]

    async def claim_click(self, install_id: str, click_id: str) -> bool:
        # ON CONFLICT DO UPDATE with a no-op set makes RETURNING yield the existing holder on a
        # conflict (and the new holder on a fresh insert), so we can tell whether we own it.
        stmt = (
            pg_insert(ClickClaim)
            .values(click_id=click_id, install_id=install_id)
            .on_conflict_do_update(index_elements=["click_id"], set_={"click_id": click_id})
            .returning(ClickClaim.install_id)
        )
        async with self._db.session() as s:
            holder = (await s.execute(stmt)).scalar_one()
            await s.commit()
        return holder == install_id

    async def settled_installs_for(self, click: Fingerprint, window: timedelta) -> list[SettledInstall]:
        # DISTINCT ON keeps the latest decision (highest id) per install - the current verdict.
        latest = (
            select(
                InstallAttribution.install_id,
                InstallAttribution.verdict,
                InstallAttribution.winning_click_id,
            )
            .distinct(InstallAttribution.install_id)
            .order_by(InstallAttribution.install_id, InstallAttribution.id.desc())
            .subquery()
        )
        stmt = (
            select(InstallFingerprint, latest.c.verdict, latest.c.winning_click_id)
            .outerjoin(latest, latest.c.install_id == InstallFingerprint.install_id)
            .where(
                InstallFingerprint.platform == click.platform,
                InstallFingerprint.event_ts >= click.event_ts,
                InstallFingerprint.event_ts <= click.event_ts + window,
            )
        )
        async with self._db.session() as s:
            rows = (await s.execute(stmt)).all()
        return [_to_settled_install(r) for r in rows]

    async def save_attribution(self, install_id: str, result: Attribution) -> None:
        """append a superseding decision row (never patch in place). idempotent: an unchanged
        verdict/winner, a redelivery or replay of the same computation, appends nothing, so the
        log records only real decision changes and re-running a handler is safe."""
        async with self._db.session() as s:
            current = await _latest_decision(s, install_id)
            if current is not None and (current.verdict, current.winning_click_id) == (
                result.verdict,
                result.winning_click_id,
            ):
                return  # unchanged decision, nothing to append

            attribution_id = (
                await s.execute(
                    pg_insert(InstallAttribution)
                    .values(install_id=install_id, verdict=result.verdict, winning_click_id=result.winning_click_id)
                    .returning(InstallAttribution.id)
                )
            ).scalar_one()
            await _append_edges(s, attribution_id, result)
            await _reconcile_claims(s, install_id, result)
            await s.commit()


def build_pg_store(db: Database) -> PgMatchStore:
    return PgMatchStore(db)
