"""API-layer tests: status mapping and validation. No database."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from attribution_engine.ingest import api as api_module
from attribution_engine.ingest.api import app, get_ingest_client, get_session
from attribution_engine.ingest.service import IngestOutcome, IngestResult
from attribution_engine.messaging.ingest.schemas import RecordType

_CLICK = {"type": "click", "click_id": "c1", "ts": "2026-06-01T10:00:00Z"}


async def _no_session() -> AsyncIterator[None]:
    yield None  # store_record is stubbed (or fails validation first), so it's never used


@asynccontextmanager
async def _inert_lifespan() -> AsyncIterator[object]:
    yield object()  # no real DB/broker in unit tests


def _inert_factory() -> SimpleNamespace:
    return SimpleNamespace(lifespan=_inert_lifespan)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # Keep the lifespan from building real resources; override the injected deps too.
    monkeypatch.setattr(api_module, "build_database", _inert_factory)
    monkeypatch.setattr(api_module, "build_ingest_client", _inert_factory)
    app.dependency_overrides[get_session] = _no_session
    app.dependency_overrides[get_ingest_client] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _stub_outcome(outcome: IngestOutcome) -> object:
    async def _stub(_session: object, _client: object, _payload: dict[str, Any]) -> IngestResult:
        return IngestResult(outcome, RecordType.CLICK, "c1")

    return _stub


def test_new_record_returns_201(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "store_record", _stub_outcome(IngestOutcome.ACCEPTED))
    r = client.post("/ingest", json=_CLICK)
    assert r.status_code == 201
    assert r.json() == {"outcome": "accepted", "record_type": "click", "record_id": "c1"}


def test_duplicate_returns_200(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "store_record", _stub_outcome(IngestOutcome.DUPLICATE))
    r = client.post("/ingest", json=_CLICK)
    assert r.status_code == 200
    assert r.json()["outcome"] == "duplicate"


def test_invalid_record_returns_422(client: TestClient) -> None:
    # Real store_record runs; validation fails before any DB access.
    r = client.post("/ingest", json={"type": "nope"})
    assert r.status_code == 422
