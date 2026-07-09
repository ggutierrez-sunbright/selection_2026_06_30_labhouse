"""Ingest API. Accepts one record per POST; schema is owned by the DB migrations."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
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


@app.exception_handler(ValidationError)
async def on_invalid_record(request: Request, exc: ValidationError) -> JSONResponse:
    """the body is taken as a raw dict, so store_record validates the record schema by hand and a bad
    one raises pydantic's ValidationError here rather than at FastAPI's boundary. map it to a 422 in one
    place so the routes stay clean and this 422 matches the shape FastAPI emits for a malformed body.
    include_context drops a custom validator's non-serializable ctx from the payload."""
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors(include_context=False))})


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
    # a schema-invalid record raises ValidationError, mapped to 422 by the app handler above.
    result = await store_record(session, client, payload)
    # 201 = row created, 200 = duplicate (both 2xx so the harness never retries).
    response.status_code = status.HTTP_201_CREATED if result.outcome is IngestOutcome.ACCEPTED else status.HTTP_200_OK
    return result
