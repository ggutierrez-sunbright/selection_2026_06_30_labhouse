"""Shared test fixtures.

Integration tests never touch the application database. This provisions a DISPOSABLE database
for the session - the configured DB name with a ``_test`` suffix - creates the schema on it,
points the app settings at it (so ``build_database()``, including the matcher consumer's own
lifespan, targets it too), and drops it afterwards.

Two guards make an accidental hit on a real database impossible: the derived name must end in
``_test`` and differ from the configured one, and we only ever CREATE/DROP that derived name -
never the base database. So running the suite cannot wipe dev or prod data, even if
``DATABASE_URL`` points at a real server.

Integration tests need a live Postgres server; select them with ``-m integration``. The server
comes from ``DATABASE_URL`` (the compose Postgres is on host port 5433):

    DATABASE_URL=postgresql+asyncpg://attribution:attribution@localhost:5433/attribution \\
        uv run pytest -m integration
"""

from collections.abc import AsyncIterator
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import attribution_engine.conversions.models  # register scheduled-send tables on Base.metadata
import attribution_engine.matcher.models  # noqa: F401  # register matcher tables on Base.metadata
from attribution_engine.config import settings
from attribution_engine.db import Database, build_database
from attribution_engine.models import Base


@pytest.fixture(scope="session")
async def disposable_db() -> AsyncIterator[None]:
    """Create a fresh ``<db>_test`` database for the session and drop it at the end."""
    parts = urlsplit(settings.database_url)
    base_name = parts.path.lstrip("/")
    test_name = f"{base_name}_test"
    # guard: only ever create/drop a clearly-derived test database, never the configured one.
    assert test_name.endswith("_test") and test_name != base_name, "refusing to run against a non-test database"

    admin_url = urlunsplit(parts._replace(path="/postgres"))  # maintenance db to CREATE/DROP from
    test_url = urlunsplit(parts._replace(path=f"/{test_name}"))

    async def _admin(sql: str) -> None:
        # CREATE/DROP DATABASE can't run inside a transaction, so use an autocommit connection.
        engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        async with engine.connect() as conn:
            await conn.execute(text(sql))
        await engine.dispose()

    await _admin(f'DROP DATABASE IF EXISTS "{test_name}" WITH (FORCE)')
    await _admin(f'CREATE DATABASE "{test_name}"')

    schema_engine = create_async_engine(test_url)
    async with schema_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await schema_engine.dispose()

    original = settings.database_url
    settings.database_url = test_url
    try:
        yield
    finally:
        settings.database_url = original
        await _admin(f'DROP DATABASE IF EXISTS "{test_name}" WITH (FORCE)')


@pytest.fixture(scope="session")
async def database(disposable_db: None) -> AsyncIterator[Database]:
    """Pooled handle on the disposable test database. Shared by every integration test."""
    db = build_database()
    await db.start()
    yield db
    await db.stop()


@pytest.fixture(scope="session")
async def disposable_broker() -> AsyncIterator[None]:
    """create a disposable <vhost>_test rabbitmq vhost for the session and point the app's rabbitmq_url at it,
    so tests that publish to the real broker are isolated from any live consumer (the compose matcher)
    draining the shared / vhost

    uses the management http api on the amqp port + 10000 (rabbit's convention, 5676 -> 15676)
    a fresh vhost grants the user no permissions, so we also grant full permissions on it

    only ever creates or deletes a clearly-derived _test vhost, never the configured one
    """
    parts = urlsplit(settings.rabbitmq_url)
    base_vhost = parts.path.lstrip("/")
    test_vhost = f"{base_vhost or 'default'}_test"
    assert test_vhost.endswith("_test") and test_vhost != base_vhost, "refusing to touch a non-test vhost"

    user = parts.username or "guest"
    password = parts.password or "guest"
    mgmt_port = (parts.port or 5672) + 10000  # rabbit publishes management at the amqp port + 10000
    mgmt = f"http://{parts.hostname or 'localhost'}:{mgmt_port}/api"
    vpath = quote(test_vhost, safe="")

    async def _mgmt(method: str, path: str, **kw: object) -> httpx.Response:
        async with httpx.AsyncClient(auth=(user, password)) as http:
            return await http.request(method, f"{mgmt}/{path}", **kw)  # type: ignore[arg-type]

    (await _mgmt("PUT", f"vhosts/{vpath}")).raise_for_status()
    (
        await _mgmt(
            "PUT", f"permissions/{vpath}/{quote(user, safe='')}", json={"configure": ".*", "write": ".*", "read": ".*"}
        )
    ).raise_for_status()

    original = settings.rabbitmq_url
    settings.rabbitmq_url = urlunsplit(parts._replace(path=f"/{test_vhost}"))
    try:
        yield
    finally:
        settings.rabbitmq_url = original
        await _mgmt("DELETE", f"vhosts/{vpath}")  # best-effort teardown
