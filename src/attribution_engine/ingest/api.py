"""Ingest API. Accepts one record per POST; schema is owned by the DB migrations."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import Database, build_database
from ..messaging.client import MessagingClient
from ..messaging.ingest.client import build_ingest_client
from .service import IngestOutcome, IngestResult, store_record


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Build the resources here and hang them off app.state: they are started and stopped
    # in this one scope. Both are context managers on the stack, so every teardown runs
    # (LIFO) even if one raises, and a failure part-way still unwinds what was set up.
    async with AsyncExitStack() as stack:
        app.state.db = await stack.enter_async_context(build_database().lifespan())
        app.state.ingest_client = await stack.enter_async_context(build_ingest_client().lifespan())
        yield


app = FastAPI(title="Attribution Engine - Ingest", lifespan=lifespan)


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


def get_ingest_client(request: Request) -> MessagingClient:
    client: MessagingClient = request.app.state.ingest_client
    return client


async def get_session(db: Annotated[Database, Depends(get_db)]) -> AsyncIterator[AsyncSession]:
    """A per-request session over the app's shared pool."""
    async with db.session() as session:
        yield session


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/ingest")
async def ingest(
    payload: Annotated[dict[str, Any], Body()],
    session: Annotated[AsyncSession, Depends(get_session)],
    client: Annotated[MessagingClient, Depends(get_ingest_client)],
    response: Response,
) -> IngestResult:
    try:
        result = await store_record(session, client, payload)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e
    # 201 = row created, 200 = duplicate (both 2xx so the harness never retries).
    response.status_code = status.HTTP_201_CREATED if result.outcome is IngestOutcome.ACCEPTED else status.HTTP_200_OK
    return result
