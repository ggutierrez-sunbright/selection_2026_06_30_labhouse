"""Ingest API. Accepts one record per POST; schema is owned by the DB migrations."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Response, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import engine, get_session
from .service import IngestOutcome, IngestResult, store_record


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await engine.dispose()  # close the pool cleanly on shutdown


app = FastAPI(title="Attribution Engine - Ingest", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/ingest")
async def ingest(
    payload: Annotated[dict[str, Any], Body()],
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> IngestResult:
    try:
        result = await store_record(session, payload)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e
    # 201 = row created, 200 = duplicate (both 2xx so the harness never retries).
    response.status_code = status.HTTP_201_CREATED if result.outcome is IngestOutcome.ACCEPTED else status.HTTP_200_OK
    return result
