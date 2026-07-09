from pydantic import BaseModel, Field, RootModel, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .messaging.adnetwork.schemas import Network


class NetworkConfig(BaseModel):
    """one ad network's own settings. each network is an independent failure domain, so
    nothing here is shared or derived across networks: its own broker, endpoint, token, cap.
    """

    broker_url: str  # this network's delivery broker
    api_base_url: str  # POST conversions to {api_base_url}/events
    auth_token: SecretStr  # bearer token for this network
    rps: int  # client-side throttle to stay under the network's rate cap
    enabled: bool = True  # flip off to stop delivering to this network without dropping its block


class Networks(RootModel[dict[Network, NetworkConfig]]):
    """The configured ad networks, keyed by name: the source of truth for which networks exist.

    Add a network by adding a block, disable one with enabled=false, no code change. Because
    this is a model (not a bare dict), pydantic-settings merges env overrides per field with
    nested_model_default_partial_update, so a single field of one network can be set from the
    environment while the rest keep their defaults, e.g. ``ADNETWORK__NETWORKS__GOOGLE__RPS=10``
    or ``ADNETWORK__NETWORKS__META__BROKER_URL=...``.
    """

    def __getitem__(self, name: Network) -> NetworkConfig:
        return self.root[name]

    def enabled(self) -> dict[Network, NetworkConfig]:
        """The networks we actually deliver to right now (provisioning and fan-out iterate this)."""
        return {name: cfg for name, cfg in self.root.items() if cfg.enabled}


class AdNetworkSettings(BaseModel):
    """ad-network delivery. one broker + one config block per network."""

    # queues are <prefix>.<network>.conversions; see messaging.adnetwork.
    queue_prefix: str = "adnetwork"

    # poison-message cap for the per-network conversion queues, same mechanism as ingest.
    delivery_limit: int = 20

    # direct instance (not default_factory) so per-field env overrides merge onto it; see Networks.
    networks: Networks = Networks(
        {
            "meta": NetworkConfig(
                broker_url="amqp://guest:guest@rabbitmq-meta:5672/",
                api_base_url="http://mock-adnetwork:8080/networks/meta",
                auth_token=SecretStr("meta-token"),
                rps=50,
            ),
            "tiktok": NetworkConfig(
                broker_url="amqp://guest:guest@rabbitmq-tiktok:5672/",
                api_base_url="http://mock-adnetwork:8080/networks/tiktok",
                auth_token=SecretStr("tiktok-token"),
                rps=50,
            ),
            "google": NetworkConfig(
                broker_url="amqp://guest:guest@rabbitmq-google:5672/",
                api_base_url="http://mock-adnetwork:8080/networks/google",
                auth_token=SecretStr("google-token"),
                rps=30,
            ),
        }
    )


class MatcherSettings(BaseModel):
    """attribution window + verdict knobs, kept out of code so they're tunable."""

    # an install can only match a click that precedes it by at most this long.
    # bounds the candidate lookup and the join. PLACEHOLDER - size from the natural click->install
    attribution_window_hours: int = 72

    # fan-out window (README section 4): an in-app event is forwarded only when its event_ts is
    # within this many days AFTER the install. later events are stored, never forwarded. business
    # rule, not wall-clock, so it prunes the fetch query and stays replay-safe (no now() in it).
    forward_window_days: int = 30

    # two knobs, not one: threshold = is the best candidate good enough
    # margin = does it clearly beat the second.
    match_threshold: float = 0.5
    match_margin: float = 0.1

    # last-touch tiebreak: when the top candidates tie on confidence (would-be ambiguous),
    # credit the most-recent click if it precedes the runner-up by at least this many hours.
    # os+model+ip is a fingerprint many devices share, so same-signal clicks are common and
    # unbreakable by score; recency is the discriminator (see experiments/). clicks closer
    # than this stay genuinely ambiguous. set very high to disable and keep pure ambiguous.
    recency_tiebreak_hours: float = 1.0

    # scorer weights (relative; normalized by their sum).
    # os_version is a reliable cross-signal
    weight_os_version: float = 0.5
    # device_model only matches on android
    weight_device_model: float = 0.35
    # ip is a weak tiebreak.
    weight_ip: float = 0.15


class SchedulerSettings(BaseModel):
    """the delayed-send sweeper: how often it looks for due scheduled_conversions and how it claims them."""

    # gap between sweeps. a due row waits at most this long past due_at before it fires,
    # so the 3h trial_qualified delay dominates and a few seconds of slack here is invisible.
    sweep_interval_seconds: float = 5.0

    # rows claimed per sweep. bounds one sweep's work and one transaction's lock footprint.
    batch_size: int = 100

    # a claim is a lease: if the worker that took a row dies before delivering, the CLAIMED row
    # sits as the latest state forever. a later sweep reclaims it once the claim is older than this,
    # so a crash mid-send self-heals. set it well above a normal send so live claims are never stolen.
    claim_lease_seconds: float = 300.0

    # startup readiness gate: the migrations run in another service (the ingest api), so a cold-start
    # scheduler can reach the DB before the schema exists. it probes the tables this many times, waiting
    # this long between tries, before giving up and exiting without ever sweeping. covers the boot race,
    # not steady state, once ready the loop trusts the schema.
    startup_max_attempts: int = 30
    startup_probe_interval_seconds: float = 2.0


class Settings(BaseSettings):
    # env_nested_delimiter lets nested fields be set as ADNETWORK__DELIVERY_LIMIT etc.
    # nested_model_default_partial_update merges an env override onto the default instance
    # instead of replacing it, so ADNETWORK__NETWORKS__GOOGLE__RPS sets one field and leaves
    # the rest (and the other networks) untouched. Needs direct default instances, not factories.
    # the flat fields below keep their names so compose's DATABASE_URL / RABBITMQ_URL work.
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        env_nested_delimiter="__",
        nested_model_default_partial_update=True,
    )

    # postgresql+asyncpg://user:pass@host:port/db
    database_url: str = "postgresql+asyncpg://attribution:attribution@localhost:5432/attribution"

    # connection pool
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # ingest broker (rabbit). The /ingest handler publishes each stored record here.
    # host-side default; compose publishes rabbitmq-ingest on 5676 to dodge a 5672 already in use.
    rabbitmq_url: str = "amqp://guest:guest@localhost:5676/"

    # ingest queue names are <prefix>.<record-type>s (ingest.clicks / installs / events).
    ingest_queue_prefix: str = "ingest"

    # poison-message cap. quorum queues count deliveries; after this many failed attempts
    # the broker dead-letters the message to <queue>.dlq instead of redelivering forever.
    ingest_delivery_limit: int = 20

    # direct instance (not default_factory) so nested_model_default_partial_update can merge
    # per-field env overrides down into adnetwork.networks; see AdNetworkSettings.networks.
    adnetwork: AdNetworkSettings = AdNetworkSettings()
    matcher: MatcherSettings = Field(default_factory=MatcherSettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)


settings = Settings()
