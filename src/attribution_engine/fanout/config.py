"""dedicated config for a fanout worker: only what one worker process needs from the env.

the network it serves FANOUT_NETWORK plus the ad-network delivery block (broker urls, endpoints, tokens, rate caps)
the delivery block reuses the shared AdNetworkSettings model, so pub/sub sides describe a network the same way
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..config import AdNetworkSettings, NetworkConfig
from ..messaging.adnetwork.schemas import Network


class FanoutSettings(BaseSettings):
    # env_nested_delimiter + a direct adnetwork instance so per-field overrides like
    # ADNETWORK__NETWORKS__GOOGLE__RPS merge onto the default, same as the app-wide Settings
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        env_nested_delimiter="__",
        nested_model_default_partial_update=True,
    )

    # which network this worker serves. set per service in compose. required at run time (served_network)
    network: Network | None = Field(default=None, validation_alias="FANOUT_NETWORK")

    # the shared ad-network delivery config (ADNETWORK__...) same as the publish side
    adnetwork: AdNetworkSettings = AdNetworkSettings()

    def served_network(self) -> tuple[Network, NetworkConfig]:
        """
        the network this worker serves and its delivery config
        raises if unset or not enabled
        """
        if not self.network:
            raise RuntimeError("FANOUT_NETWORK is required: it selects which network this worker serves")
        enabled = self.adnetwork.networks.enabled()
        if self.network not in enabled:
            raise RuntimeError(f"FANOUT_NETWORK={self.network!r} is not an enabled network in settings")
        return self.network, enabled[self.network]


fanout_settings = FanoutSettings()
