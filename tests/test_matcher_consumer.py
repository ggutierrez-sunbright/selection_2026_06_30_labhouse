"""Integration tests for the matcher consumer. Require a live Postgres.

Run with:  DATABASE_URL=... pytest -m integration

These drive the subscribers end to end: publish a record through ``TestRabbitBroker`` while
``TestApp`` runs the app's lifespan, so the DB pool is opened and registered in the context and
the store is resolved into the handler via ``Depends`` - exactly the wiring the unit/store tests
don't touch. The verdict logic itself is covered pure in test_matcher.py; here we assert the
plumbing (handler runs -> injected store persists) and the two join directions.

The FastStream test broker runs the handler inline, so once ``publish`` returns the write is done.
Records are published straight to the matcher queues, bypassing ingest, so the raw parent rows the
fingerprints FK to are seeded first (ingest would have stored them).
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from faststream import TestApp
from faststream.rabbit import TestRabbitBroker
from sqlalchemy import delete, select

import attribution_engine.matcher.consumer as c
from attribution_engine.db import Database
from attribution_engine.matcher.models import (
    AttributionEdge,
    ClickFingerprint,
    InstallAttribution,
    InstallFingerprint,
    Verdict,
)
from attribution_engine.messaging.ingest.queues import INGEST_QUEUES
from attribution_engine.messaging.ingest.schemas import ClickIn, InstallIn, RecordType
from attribution_engine.models import RawClick, RawInstall

pytestmark = pytest.mark.integration

TB = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
# in-app-browser UA: carries the ios hardware id (iphone18,2 -> iphone17promax) so a click can
# cross-match an install's marketing name; parses to ios 26.4.
IOS_INSTAGRAM = (
    "Instagram 421.1.6.39.52 (iPhone18,2; iOS 26_4; en_US; en; scale=3.00; 1320x2868; 910922286) AppleWebKit/420+"
)


class _StubPublisher:
    """no-op stand-in for the conversion publisher: these tests assert the attribution plumbing,
    not fan-out, and the real publisher would dial the per-network brokers (docker hostnames not
    resolvable from the host test run)."""

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def publish(self, conversion: object) -> None: ...


@pytest.fixture(autouse=True)
def stub_publisher(monkeypatch: pytest.MonkeyPatch) -> None:
    """swap the publisher the lifespan builds for a no-op, so TestApp's lifespan doesn't try to
    connect to the network brokers. fan-out delivery is covered by the unit trigger tests + e2e."""
    monkeypatch.setattr(c, "build_conversion_publisher", lambda *a, **k: _StubPublisher())


@pytest.fixture
async def clean(database: Database) -> None:
    """Clear the matcher-derived tables so each test's candidate set is only what it seeds.
    The raw ingest tables are left alone; only fingerprints/verdicts/edges are matcher-owned."""
    async with database.session() as s:
        for table in (AttributionEdge, InstallAttribution, InstallFingerprint, ClickFingerprint):
            await s.execute(delete(table))
        await s.commit()


async def _seed_raw(database: Database, *, click_id: str | None = None, install_id: str | None = None) -> None:
    async with database.session() as s:
        if click_id is not None:
            s.add(RawClick(click_id=click_id, ts=TB, raw={}))
        if install_id is not None:
            s.add(RawInstall(install_id=install_id, device_id=f"dev-{install_id}", ts=TB, raw={}))
        await s.commit()


def _install_msg(install_id: str) -> InstallIn:
    return InstallIn(
        type=RecordType.INSTALL,
        install_id=install_id,
        device_id=f"dev-{install_id}",
        ts=TB + timedelta(hours=1),
        ip="ip",
        platform="ios",
        os_version="26.4",
        device_model="iphone17promax",
    )


def _click_msg(click_id: str) -> ClickIn:
    return ClickIn(type=RecordType.CLICK, click_id=click_id, ts=TB, ip="ip", user_agent=IOS_INSTAGRAM)


async def _verdict(database: Database, install_id: str) -> InstallAttribution | None:
    # append-only log: the current verdict is the latest decision row (highest id).
    async with database.session() as s:
        return (
            await s.execute(
                select(InstallAttribution)
                .where(InstallAttribution.install_id == install_id)
                .order_by(InstallAttribution.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def test_on_install_attributes_matching_click(database: Database, clean: None) -> None:
    """Forward join: a click arrives, then its install; on_install scores the candidate and
    writes a web verdict. Proves the handler ran and the Depends-injected store persisted."""
    cid, iid = f"c-{uuid.uuid4()}", f"i-{uuid.uuid4()}"
    await _seed_raw(database, click_id=cid, install_id=iid)

    async with TestRabbitBroker(c.broker), TestApp(c.app):
        await c.broker.publish(_click_msg(cid), queue=INGEST_QUEUES[RecordType.CLICK])
        await c.broker.publish(_install_msg(iid), queue=INGEST_QUEUES[RecordType.INSTALL])

    row = await _verdict(database, iid)
    assert row is not None
    assert row.verdict is Verdict.WEB
    assert row.winning_click_id == cid


async def test_late_click_reattributes_settled_install(database: Database, clean: None) -> None:
    """Backward join: an install settles organic (no clicks yet), then a late click that precedes
    it arrives; on_click re-scores the install and flips the verdict to web - the reorder-recovery
    path that lives only in the consumer."""
    cid, iid = f"c-{uuid.uuid4()}", f"i-{uuid.uuid4()}"
    await _seed_raw(database, click_id=cid, install_id=iid)

    async with TestRabbitBroker(c.broker), TestApp(c.app):
        await c.broker.publish(_install_msg(iid), queue=INGEST_QUEUES[RecordType.INSTALL])
        settled = await _verdict(database, iid)
        assert settled is not None and settled.verdict is Verdict.ORGANIC  # no candidate yet

        await c.broker.publish(_click_msg(cid), queue=INGEST_QUEUES[RecordType.CLICK])

    row = await _verdict(database, iid)
    assert row is not None
    assert row.verdict is Verdict.WEB
    assert row.winning_click_id == cid


async def test_bot_click_is_not_a_candidate(database: Database, clean: None) -> None:
    """A bot-flagged click is stored but excluded from candidate lookup, so the install settles
    organic. Guards that the handler's is_bot short-circuit + the store's bot filter both hold."""
    cid, iid = f"c-{uuid.uuid4()}", f"i-{uuid.uuid4()}"
    await _seed_raw(database, click_id=cid, install_id=iid)
    bot_click = ClickIn(type=RecordType.CLICK, click_id=cid, ts=TB, ip="ip", user_agent="okhttp/4.9.1")

    async with TestRabbitBroker(c.broker), TestApp(c.app):
        await c.broker.publish(bot_click, queue=INGEST_QUEUES[RecordType.CLICK])
        await c.broker.publish(_install_msg(iid), queue=INGEST_QUEUES[RecordType.INSTALL])

    row = await _verdict(database, iid)
    assert row is not None
    assert row.verdict is Verdict.ORGANIC
    async with database.session() as s:  # but the bot click is still recorded (audit, not loss)
        stored = (await s.execute(select(ClickFingerprint).where(ClickFingerprint.click_id == cid))).scalar_one()
        assert stored.is_bot is True
