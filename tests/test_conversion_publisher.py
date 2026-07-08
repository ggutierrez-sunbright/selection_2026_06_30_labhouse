"""ConversionPublisher tests: one conversion is routed to every enabled network's queue."""

from datetime import UTC, datetime
from typing import cast

from pydantic import SecretStr

from attribution_engine.config import AdNetworkSettings, NetworkConfig, Networks
from attribution_engine.messaging.adnetwork.publisher import ConversionPublisher, build_conversion_publisher
from attribution_engine.messaging.adnetwork.schemas import Conversion
from attribution_engine.messaging.client import MessagingClient


class _RecordingClient:
    """Stand-in for a MessagingClient: records what queue each message went to, no real broker."""

    def __init__(self) -> None:
        self.published: list[tuple[Conversion, str]] = []
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def publish(self, message: Conversion, queue: object) -> None:
        self.published.append((message, queue.name))  # type: ignore[attr-defined]


def _conversion() -> Conversion:
    return Conversion(
        event_id="01JCONV", conversion_type="ip_ts", device_id="dev-1", event_ts=datetime(2026, 6, 1, tzinfo=UTC)
    )


def _network_config(name: str) -> NetworkConfig:
    return NetworkConfig(
        broker_url=f"amqp://{name}/", api_base_url=f"http://{name}", auth_token=SecretStr(f"{name}-token"), rps=10
    )


async def test_publishes_to_every_network_queue() -> None:
    clients = {"meta": _RecordingClient(), "tiktok": _RecordingClient(), "google": _RecordingClient()}
    publisher = ConversionPublisher(cast(dict[str, MessagingClient], clients))

    conversion = _conversion()
    await publisher.publish(conversion)

    # every network got exactly this conversion, on its own <prefix>.<network>.conversions queue
    assert clients["meta"].published == [(conversion, "adnetwork.meta.conversions")]
    assert clients["tiktok"].published == [(conversion, "adnetwork.tiktok.conversions")]
    assert clients["google"].published == [(conversion, "adnetwork.google.conversions")]


async def test_start_and_stop_reach_every_client() -> None:
    clients = {"meta": _RecordingClient(), "google": _RecordingClient()}
    publisher = ConversionPublisher(cast(dict[str, MessagingClient], clients))

    await publisher.start()
    await publisher.stop()

    assert all(c.started and c.stopped for c in clients.values())


def test_build_from_settings_skips_disabled_networks() -> None:
    settings = AdNetworkSettings(
        networks=Networks({"meta": _network_config("meta"), "google": _network_config("google")})
    )
    settings.networks["google"].enabled = False
    publisher = build_conversion_publisher(settings)
    assert set(publisher._targets) == {"meta"}  # only the enabled network is a target
