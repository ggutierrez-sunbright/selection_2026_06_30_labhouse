"""Database resource: owns the engine + connection pool.

Mirrors the messaging client. Construction is cheap (just config); ``start`` builds
the engine and session factory, ``stop`` disposes the pool. There is no module-level
instance: each entry point builds its own with ``build_database`` and owns its lifecycle
in one scope (the API on ``app.state``, the matcher and tests in their own), so a pool
is always started and stopped in the same place.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .config import settings


class Database:
    def __init__(self, url: str, pool_size: int, max_overflow: int) -> None:
        self._url = url
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self._engine: AsyncEngine | None = None
        self._sessionmaker: async_sessionmaker[AsyncSession] | None = None

    async def start(self) -> None:
        self._engine = create_async_engine(
            self._url,
            pool_pre_ping=True,
            pool_size=self._pool_size,
            max_overflow=self._max_overflow,
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)

    async def stop(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._sessionmaker = None

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[Database]:
        await self.start()
        try:
            yield self
        finally:
            await self.stop()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        if self._sessionmaker is None:
            raise RuntimeError("Database.start() has not been called")
        async with self._sessionmaker() as session:
            yield session


def build_database() -> Database:
    return Database(settings.database_url, settings.db_pool_size, settings.db_max_overflow)
