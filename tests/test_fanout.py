"""Fan-out delivery tests: the pure, broker-free parts of the network workers.

Covers the pieces a worker leans on - the response check (the transient/permanent/success split, now
exception-typed), the per-network adapters (deterministic render, ``event_id`` always present), the
retry decorator, the rate limiter's spacing, and the backoff bound. The broker wiring in
``worker.build_worker`` is exercised via these seams rather than a live RabbitMQ.
"""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from faststream import FastStream, TestApp
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitBroker, TestRabbitBroker
from pydantic import SecretStr

import attribution_engine.fanout.worker as worker_module
from attribution_engine.config import NetworkConfig
from attribution_engine.fanout.adapters import BaseAdapter, ConversionDTO, get_adapter
from attribution_engine.fanout.adapters.google import GoogleAdapter
from attribution_engine.fanout.adapters.meta import MetaAdapter
from attribution_engine.fanout.adapters.tiktok import TikTokAdapter
from attribution_engine.fanout.config import fanout_settings
from attribution_engine.fanout.http import (
    Accepted,
    DeliveryClient,
    PermanentDeliveryError,
    TransientDeliveryError,
    raise_for_status,
)
from attribution_engine.fanout.retry import backoff_delay, with_backoff
from attribution_engine.fanout.throttle import RateLimiter
from attribution_engine.messaging.adnetwork.queues import network_topology
from attribution_engine.messaging.adnetwork.schemas import Conversion


def _conversion(**overrides: object) -> Conversion:
    base: dict[str, object] = {
        "event_id": "01JABCDEF",
        "conversion_type": "initial_purchase_weekly",
        "device_id": "device-1",
        "event_ts": datetime(2026, 6, 1, 12, 30, tzinfo=UTC),
        "revenue": Decimal("9.99"),
        "currency": "USD",
        "properties": {"campaign": "spring"},
    }
    return Conversion(**{**base, **overrides})


class TestRaiseForStatus:
    """The single home of the transient / permanent / success split, now exception-typed."""

    def test_200_returns_accepted_and_reads_duplicate_flag(self) -> None:
        assert raise_for_status(httpx.Response(200, json={"duplicate": False})) == Accepted(duplicate=False)
        assert raise_for_status(httpx.Response(200, json={"duplicate": True})) == Accepted(duplicate=True)

    def test_200_with_unreadable_body_is_still_accepted(self) -> None:
        assert raise_for_status(httpx.Response(200, content=b"not json")).duplicate is False

    def test_429_raises_transient_with_retry_after(self) -> None:
        with pytest.raises(TransientDeliveryError) as exc_info:
            raise_for_status(httpx.Response(429, headers={"Retry-After": "2"}, json={"error": "throttled"}))
        assert exc_info.value.retry_after == 2.0

    def test_429_without_header_has_no_forced_delay(self) -> None:
        with pytest.raises(TransientDeliveryError) as exc_info:
            raise_for_status(httpx.Response(429, json={"error": "throttled"}))
        assert exc_info.value.retry_after is None

    @pytest.mark.parametrize("status", [408, 425, 500, 502, 503, 504])
    def test_transient_statuses_raise_transient(self, status: int) -> None:
        with pytest.raises(TransientDeliveryError):
            raise_for_status(httpx.Response(status))

    @pytest.mark.parametrize("status", [400, 401, 403, 422])
    def test_permanent_statuses_raise_permanent(self, status: int) -> None:
        with pytest.raises(PermanentDeliveryError):
            raise_for_status(httpx.Response(status))

    def test_unknown_client_error_is_permanent(self) -> None:
        # an unlisted 4xx is our fault and won't self-heal -> DLQ, don't burn the delivery limit
        with pytest.raises(PermanentDeliveryError):
            raise_for_status(httpx.Response(418))

    def test_unknown_non_client_status_is_transient(self) -> None:
        with pytest.raises(TransientDeliveryError):
            raise_for_status(httpx.Response(302))

    def test_non_numeric_retry_after_falls_back_to_backoff(self) -> None:
        with pytest.raises(TransientDeliveryError) as exc_info:
            raise_for_status(httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}))
        assert exc_info.value.retry_after is None  # HTTP-date form unsupported -> worker uses its own backoff


class TestDeliveryClient:
    """The POST wrapper: a real response is checked; a transport failure raises TransientDeliveryError."""

    async def test_transport_error_raises_transient(self) -> None:
        def boom(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        client = DeliveryClient("http://mock/networks/meta", SecretStr("meta-token"))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
        with pytest.raises(TransientDeliveryError):
            await client.deliver({"event_id": "e1"})
        await client.aclose()

    async def test_posts_to_events_with_bearer_token(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("Authorization")
            return httpx.Response(200, json={"status": "accepted", "duplicate": False})

        client = DeliveryClient("http://mock/networks/meta/", SecretStr("meta-token"))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        result = await client.deliver({"event_id": "e1"})
        assert result == Accepted(duplicate=False)
        assert seen["url"] == "http://mock/networks/meta/events"  # trailing slash normalized, /events appended
        assert seen["auth"] == "Bearer meta-token"
        await client.aclose()


class TestAdapters:
    """Each adapter renders through its typed DTO; the ``event_id`` envelope is non-negotiable."""

    @pytest.mark.parametrize("adapter", [MetaAdapter(), TikTokAdapter(), GoogleAdapter()])
    def test_event_id_is_always_present(self, adapter: BaseAdapter[Any]) -> None:
        assert adapter.payload(_conversion())["event_id"] == "01JABCDEF"

    def test_event_id_is_required_by_the_dto(self) -> None:
        # every DTO subclasses ConversionDTO, so a payload without event_id cannot be constructed
        assert "event_id" in ConversionDTO.model_fields
        assert ConversionDTO.model_fields["event_id"].is_required()

    def test_render_is_deterministic(self) -> None:
        conv = _conversion()
        assert MetaAdapter().payload(conv) == MetaAdapter().payload(conv)

    def test_render_is_json_ready(self) -> None:
        # mode="json": the payload must survive a round-trip with no custom encoders
        import json

        assert json.loads(json.dumps(GoogleAdapter().payload(_conversion())))["conversion_value"] == "9.99"

    def test_meta_uses_epoch_seconds_from_event_ts(self) -> None:
        payload = MetaAdapter().payload(_conversion())
        assert payload["event_name"] == "initial_purchase_weekly"
        assert payload["event_time"] == int(datetime(2026, 6, 1, 12, 30, tzinfo=UTC).timestamp())
        assert payload["user_data"] == {"device_id": "device-1"}
        assert payload["value"] == "9.99"  # Decimal rendered exact as string
        assert payload["currency"] == "USD"
        assert payload["custom_data"] == {"campaign": "spring"}

    def test_tiktok_uses_iso_event_time(self) -> None:
        payload = TikTokAdapter().payload(_conversion())
        assert payload["event"] == "initial_purchase_weekly"
        assert payload["event_time"] == "2026-06-01T12:30:00Z"
        assert payload["context"] == {"device_id": "device-1"}

    def test_google_maps_revenue_and_currency(self) -> None:
        payload = GoogleAdapter().payload(_conversion())
        assert payload["conversion_action"] == "initial_purchase_weekly"
        assert payload["conversion_date_time"] == "2026-06-01T12:30:00Z"
        assert payload["conversion_value"] == "9.99"
        assert payload["currency_code"] == "USD"
        assert payload["custom_variables"] == {"campaign": "spring"}

    def test_adapters_omit_absent_optional_fields(self) -> None:
        conv = _conversion(revenue=None, currency=None, properties={})
        # exclude_none drops the revenue/currency fields entirely rather than emitting nulls
        assert "value" not in MetaAdapter().payload(conv)
        assert "currency" not in MetaAdapter().payload(conv)
        assert "conversion_value" not in GoogleAdapter().payload(conv)
        assert "custom_variables" not in GoogleAdapter().payload(conv)  # empty properties -> field dropped


class TestRegistry:
    def test_known_networks_resolve_to_their_adapter(self) -> None:
        assert isinstance(get_adapter("meta"), MetaAdapter)
        assert isinstance(get_adapter("tiktok"), TikTokAdapter)
        assert isinstance(get_adapter("google"), GoogleAdapter)

    def test_unknown_network_raises(self) -> None:
        # a network with no adapter is a misconfiguration; the worker fails loud at startup, not
        # silently into the DLQ
        with pytest.raises(LookupError):
            get_adapter("snapchat")


class _RecordingDelivery:
    """Stand-in for ``DeliveryClient``: records the payloads it is handed, returns a preset
    ``Accepted``, makes no real HTTP call. Callable so the lifespan's ``DeliveryClient(...)`` returns
    this same instance (patched over the module name)."""

    def __init__(self, result: Accepted) -> None:
        self._result = result
        self.payloads: list[dict[str, Any]] = []

    def __call__(self, *_args: object, **_kwargs: object) -> _RecordingDelivery:
        return self

    async def deliver(self, payload: dict[str, Any]) -> Accepted:
        self.payloads.append(payload)
        return self._result

    async def aclose(self) -> None:
        pass


class TestWorker:
    """The handler wiring: lifespan opens the client into the context, the subscriber renders via the
    adapter and delivers. Runs on the in-memory ``TestRabbitBroker`` - no real broker, no Postgres."""

    async def test_accepted_conversion_is_rendered_and_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = _RecordingDelivery(Accepted(duplicate=False))
        monkeypatch.setattr(worker_module, "DeliveryClient", recorder)
        config = NetworkConfig(
            broker_url="amqp://meta/",
            api_base_url="http://mock/networks/meta",
            auth_token=SecretStr("meta-token"),
            rps=1000,
        )
        app = worker_module.build_worker("meta", config)
        main_queue, _dlq = network_topology("meta")
        broker = app.broker
        assert isinstance(broker, RabbitBroker)  # narrow app.broker (base type) to reach publish(queue=)

        async with TestRabbitBroker(broker), TestApp(app):
            await broker.publish(_conversion(), queue=main_queue)

        # lifespan opened the client into the context, DI resolved it into the handler, and the meta
        # adapter shaped the frozen conversion before the (stubbed) POST.
        assert len(recorder.payloads) == 1
        assert recorder.payloads[0]["event_id"] == "01JABCDEF"
        assert recorder.payloads[0]["event_name"] == "initial_purchase_weekly"

    def test_create_app_requires_a_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fanout_settings, "network", None)
        with pytest.raises(RuntimeError, match="FANOUT_NETWORK is required"):
            worker_module.create_app()

    def test_create_app_rejects_an_unenabled_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fanout_settings, "network", "does-not-exist")
        with pytest.raises(RuntimeError, match="not an enabled network"):
            worker_module.create_app()

    def test_create_app_builds_for_the_configured_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fanout_settings, "network", "meta")
        assert isinstance(worker_module.create_app(), FastStream)


class TestDeliverConversion:
    """The DLQ-vs-requeue decision, tested on the plain function (no broker). ``_attempt_delivery`` is
    patched so the in-process retries/backoff don't run - here we only assert the outcome mapping."""

    async def _deliver(self, monkeypatch: pytest.MonkeyPatch, attempt: Callable[..., Awaitable[Accepted]]) -> None:
        monkeypatch.setattr(worker_module, "_attempt_delivery", attempt)
        await worker_module.deliver_conversion(
            _conversion(),
            network="meta",
            adapter=MetaAdapter(),
            limiter=RateLimiter(rps=1000),
            delivery=cast(DeliveryClient, object()),  # unused: _attempt_delivery is patched
        )

    async def test_accepted_returns_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def ok(*_a: object, **_k: object) -> Accepted:
            return Accepted(duplicate=False)

        await self._deliver(monkeypatch, ok)  # no exception -> the message is acked

    async def test_permanent_failure_goes_to_dlq(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def boom(*_a: object, **_k: object) -> Accepted:
            raise PermanentDeliveryError("permanent 400")

        with pytest.raises(RejectMessage):  # -> DLQ, skipping any requeue
            await self._deliver(monkeypatch, boom)

    async def test_exhausted_transient_requeues(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def boom(*_a: object, **_k: object) -> Accepted:
            raise TransientDeliveryError("transient 503")

        # re-raised as-is (not RejectMessage), so NACK_ON_ERROR requeues; the delivery limit is the cap
        with pytest.raises(TransientDeliveryError):
            await self._deliver(monkeypatch, boom)


class TestRateLimiter:
    async def test_spaces_successive_acquires(self) -> None:
        limiter = RateLimiter(rps=20)  # 50ms between sends
        start = time.monotonic()
        for _ in range(3):
            await limiter.acquire()
        elapsed = time.monotonic() - start
        # first acquire is free, then two 50ms gaps -> at least ~100ms, well under a lax ceiling
        assert elapsed >= 0.09


class TestBackoff:
    @pytest.mark.parametrize("attempt", [0, 1, 2, 5, 20])
    def test_delay_within_full_jitter_bound(self, attempt: int) -> None:
        for _ in range(50):
            delay = backoff_delay(attempt, base=0.5, cap=30.0)
            assert 0.0 <= delay <= min(30.0, 0.5 * 2**attempt)


class TestRetryDecorator:
    """``with_backoff``: retry on ``TransientDeliveryError`` and nothing else, up to ``attempts``
    tries. base=cap=0 so the backoff sleep is a no-op and the tests don't actually wait."""

    async def test_retries_transient_then_succeeds(self) -> None:
        calls = 0

        @with_backoff(attempts=5, base=0.0, cap=0.0)
        async def flaky() -> Accepted:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise TransientDeliveryError("transient 503")
            return Accepted(duplicate=False)

        assert await flaky() == Accepted(duplicate=False)
        assert calls == 3  # two transient tries, then success

    async def test_gives_up_after_attempts(self) -> None:
        calls = 0

        @with_backoff(attempts=3, base=0.0, cap=0.0)
        async def always_503() -> Accepted:
            nonlocal calls
            calls += 1
            raise TransientDeliveryError("transient 503")

        with pytest.raises(TransientDeliveryError):  # exhausted -> re-raised for the caller to DLQ
            await always_503()
        assert calls == 3  # exactly `attempts` tries, no more

    async def test_permanent_error_is_not_caught(self) -> None:
        calls = 0

        @with_backoff(attempts=5, base=0.0, cap=0.0)
        async def rejected() -> Accepted:
            nonlocal calls
            calls += 1
            raise PermanentDeliveryError("permanent 400")

        with pytest.raises(PermanentDeliveryError):  # not a transient error -> passes straight through
            await rejected()
        assert calls == 1  # no retry
