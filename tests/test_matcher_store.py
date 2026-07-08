"""Integration tests for the Postgres MatchStore. Require a live Postgres.

Run with:  DATABASE_URL=... pytest -m integration

Covers the DB-specific behaviour the pure verdict tests (test_matcher.py) can't: the coarse
candidate window, bot exclusion, the backward late-click lookup, and that re-attribution
appends a superseding decision (never patches in place) while an unchanged verdict is a no-op.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from attribution_engine.db import Database
from attribution_engine.matcher.fingerprint import Fingerprint
from attribution_engine.matcher.models import AttributionEdge, InstallAttribution, Platform, Verdict
from attribution_engine.matcher.scoring import Attribution, ScoredEdge
from attribution_engine.matcher.store_pg import PgMatchStore
from attribution_engine.models import RawClick, RawInstall

pytestmark = pytest.mark.integration

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)
WINDOW = timedelta(hours=72)


@pytest.fixture
async def store(database: Database) -> PgMatchStore:
    return PgMatchStore(database)


async def _seed_raw_click(db: Database, click_id: str) -> None:
    """Clicks/installs FK to the raw ingest tables, so those rows must exist first."""
    async with db.session() as s:
        s.add(RawClick(click_id=click_id, ts=T0, raw={}))
        await s.commit()


async def _seed_raw_install(db: Database, install_id: str) -> None:
    async with db.session() as s:
        s.add(RawInstall(install_id=install_id, device_id=f"dev-{install_id}", ts=T0, raw={}))
        await s.commit()


def _click_fp(click_id: str, event_ts: datetime, *, is_bot: bool = False) -> Fingerprint:
    return Fingerprint(
        id=click_id,
        event_ts=event_ts,
        platform=Platform.IOS,
        os_version="26.4",
        os_major=26,
        ip="ip",
        is_bot=is_bot,
    )


def _install_fp(install_id: str, event_ts: datetime) -> Fingerprint:
    return Fingerprint(id=install_id, event_ts=event_ts, platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")


async def test_candidate_clicks_bounds_window_and_excludes_bots(database: Database, store: PgMatchStore) -> None:
    tag = uuid.uuid4()
    install = _install_fp(f"i-{tag}", T0 + timedelta(hours=1))
    in_window = f"c-in-{tag}"
    too_old = f"c-old-{tag}"
    bot = f"c-bot-{tag}"

    for cid, ts, is_bot in [
        (in_window, T0, False),  # inside [install-window, install]
        (too_old, T0 - timedelta(hours=100), False),  # before the window
        (bot, T0, True),  # inside the window but a bot
    ]:
        await _seed_raw_click(database, cid)
        await store.save_click(_click_fp(cid, ts, is_bot=is_bot))

    candidates = await store.candidate_clicks(install, WINDOW)
    ids = {c.id for c in candidates}
    assert in_window in ids
    assert too_old not in ids
    assert bot not in ids


async def test_settled_installs_for_finds_late_click_target(database: Database, store: PgMatchStore) -> None:
    tag = uuid.uuid4()
    install_id = f"i-{tag}"
    # install sits after the click but within its window: the late click could revise it.
    await _seed_raw_install(database, install_id)
    await store.save_install(_install_fp(install_id, T0 + timedelta(hours=2)))
    await store.save_attribution(install_id, Attribution(Verdict.ORGANIC, None, ()))

    late_click = _click_fp(f"c-{tag}", T0)
    settled = await store.settled_installs_for(late_click, WINDOW)

    match = next(si for si in settled if si.install.id == install_id)
    assert match.verdict is Verdict.ORGANIC
    assert match.winning_click_id is None


async def test_save_attribution_appends_superseding_decision(database: Database, store: PgMatchStore) -> None:
    tag = uuid.uuid4()
    install_id = f"i-{tag}"
    click_id = f"c-{tag}"
    await _seed_raw_install(database, install_id)
    await _seed_raw_click(database, click_id)

    # first pass: organic, no edges.
    await store.save_attribution(install_id, Attribution(Verdict.ORGANIC, None, ()))
    # late click flips it to web with one winning edge; appends a NEW decision, keeps the old one.
    await store.save_attribution(
        install_id,
        Attribution(Verdict.WEB, click_id, (ScoredEdge(click_id, T0, 0.875),)),
    )

    async with database.session() as s:
        decisions = (
            (
                await s.execute(
                    select(InstallAttribution)
                    .where(InstallAttribution.install_id == install_id)
                    .order_by(InstallAttribution.id)
                )
            )
            .scalars()
            .all()
        )
        # edges hang off the winning (latest) decision, frozen to it.
        latest = decisions[-1]
        edges = (
            (await s.execute(select(AttributionEdge).where(AttributionEdge.attribution_id == latest.id)))
            .scalars()
            .all()
        )

    # both decisions survive: history is append-only, newest wins.
    assert [d.verdict for d in decisions] == [Verdict.ORGANIC, Verdict.WEB]
    assert latest.winning_click_id == click_id
    assert len(edges) == 1  # organic decision carried zero edges; the web decision has exactly one
    assert edges[0].click_id == click_id
    assert edges[0].is_winner is True
    assert float(edges[0].confidence) == 0.875


async def test_save_attribution_is_idempotent_on_unchanged_verdict(database: Database, store: PgMatchStore) -> None:
    tag = uuid.uuid4()
    install_id = f"i-{tag}"
    await _seed_raw_install(database, install_id)

    # same computation replayed / redelivered: only the first appends a decision row.
    for _ in range(3):
        await store.save_attribution(install_id, Attribution(Verdict.ORGANIC, None, ()))

    async with database.session() as s:
        decisions = (
            (await s.execute(select(InstallAttribution).where(InstallAttribution.install_id == install_id)))
            .scalars()
            .all()
        )
    assert len(decisions) == 1  # unchanged verdict never re-appends
