"""Ad-network messaging tests: config env overrides, queue topology, frozen conversion, and
the per-network client factory. All pure unit, no broker.
"""

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr, ValidationError

from attribution_engine.config import AdNetworkSettings, NetworkConfig, Networks, Settings
from attribution_engine.messaging.adnetwork.client import build_active_adnetwork_clients, build_adnetwork_client
from attribution_engine.messaging.adnetwork.queues import dlq_name, network_topology, queue_name
from attribution_engine.messaging.adnetwork.schemas import Conversion
from attribution_engine.messaging.client import MessagingClient


def _make_network_config(name: str, enabled: bool = True) -> NetworkConfig:
    return NetworkConfig(
        broker_url=f"amqp://{name}/",
        api_base_url=f"http://{name}",
        auth_token=SecretStr(f"{name}_token"),
        rps=10,
        enabled=enabled,
    )


@pytest.fixture
def ad_network_settings() -> AdNetworkSettings:
    networks = ("meta", "tiktok", "google")
    return AdNetworkSettings(networks=Networks({name: _make_network_config(name) for name in networks}))


class TestNetworksFromEnv:
    """Settings().adnetwork.networks: the RootModel + nested_model_default_partial_update behavior.

    Specific and easy to break inadvertently (a plain dict, or a default_factory instead of a
    direct instance, would silently lose per-field override), so it is worth testing exhaustively.
    """

    def test_defaults_load_the_three_networks(self) -> None:
        nets = Settings().adnetwork.networks
        assert set(nets.enabled()) == {"meta", "tiktok", "google"}
        assert nets["google"].rps == 30

    def test_per_field_override_keeps_siblings_and_other_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ADNETWORK__NETWORKS__GOOGLE__RPS", "7")
        nets = Settings().adnetwork.networks
        assert nets["google"].rps == 7  # the one field we set
        assert nets["google"].broker_url == "amqp://guest:guest@rabbitmq-google:5672/"  # kept from default
        assert nets["meta"].rps == 50  # sibling network untouched

    def test_enabled_false_disables_one_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ADNETWORK__NETWORKS__GOOGLE__ENABLED", "false")
        nets = Settings().adnetwork.networks
        assert "google" in nets.root  # still configured
        assert "google" not in nets.enabled()  # but not delivered to

    def test_new_network_added_purely_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ADNETWORK__NETWORKS__SNAPCHAT__BROKER_URL", "amqp://guest:guest@rabbitmq-snapchat:5672/")
        monkeypatch.setenv("ADNETWORK__NETWORKS__SNAPCHAT__API_BASE_URL", "http://mock-adnetwork:8080/networks/snapchat")
        monkeypatch.setenv("ADNETWORK__NETWORKS__SNAPCHAT__AUTH_TOKEN", "snap-token")
        monkeypatch.setenv("ADNETWORK__NETWORKS__SNAPCHAT__RPS", "25")
        nets = Settings().adnetwork.networks
        assert "snapchat" in nets.enabled()
        assert nets["snapchat"].rps == 25


class TestQueueTopology:
    """Per-network queue naming and dead-letter wiring (a poison conversion must park, not loop)."""

    def test_queue_and_dlq_names(self) -> None:
        assert queue_name("meta") == "adnetwork.meta.conversions"
        assert dlq_name("meta") == "adnetwork.meta.conversions.dlq"

    def test_main_queue_dead_letters_to_its_dlq(self) -> None:
        main, dlq = network_topology("meta")
        assert main.name == "adnetwork.meta.conversions"
        assert dlq.name == "adnetwork.meta.conversions.dlq"
        assert main.durable is True
        assert main.arguments is not None
        assert main.arguments["x-dead-letter-exchange"] == ""
        assert main.arguments["x-dead-letter-routing-key"] == "adnetwork.meta.conversions.dlq"
        assert main.arguments["x-delivery-limit"] == 20


class TestConversion:
    """The frozen conversion invariant: transport never mutates a minted conversion."""

    def test_is_frozen(self) -> None:
        conv = Conversion(
            event_id="e1", conversion_type="ip_ts", device_id="d1", event_ts=datetime(2026, 6, 1, tzinfo=UTC)
        )
        with pytest.raises(ValidationError):
            conv.event_id = "e2"  # type: ignore[misc]


class TestClientFactory:
    """build_active_adnetwork_clients / build_adnetwork_client: a client per enabled network."""

    def test_skips_disabled_networks(self, ad_network_settings: AdNetworkSettings) -> None:
        ad_network_settings.networks["google"].enabled = False
        clients = build_active_adnetwork_clients(ad_network_settings)
        assert set(clients) == {"meta", "tiktok"}
        assert all(isinstance(client, MessagingClient) for client in clients.values())

    def test_builds_a_client_for_one_network(self) -> None:
        assert isinstance(build_adnetwork_client("meta", _make_network_config("meta")), MessagingClient)
