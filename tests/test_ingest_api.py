"""API-layer tests: status mapping and validation. No database."""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from attribution_engine.db import get_session
from attribution_engine.ingest import api as api_module
from attribution_engine.ingest.api import app
from attribution_engine.ingest.schemas import RecordType
from attribution_engine.ingest.service import IngestOutcome, IngestResult

_CLICK = {"type": "click", "click_id": "c1", "ts": "2026-06-01T10:00:00Z"}


async def _no_session() -> AsyncIterator[None]:
    yield None  # store_record is stubbed (or fails validation first), so it's never used


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = _no_session
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _stub_outcome(outcome: IngestOutcome) -> object:
    async def _stub(_session: object, _payload: dict[str, Any]) -> IngestResult:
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
