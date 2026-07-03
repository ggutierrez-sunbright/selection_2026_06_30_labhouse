from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # postgresql+asyncpg://user:pass@host:port/db
    database_url: str = "postgresql+asyncpg://attribution:attribution@localhost:5432/attribution"

    # connection pool
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # ingest broker (rabbit). The /ingest handler publishes each stored record here.
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"

    # ingest queue names are <prefix>.<record-type>s (ingest.clicks / installs / events).
    # declared by the messaging client's start(); see messaging.ingest.
    ingest_queue_prefix: str = "ingest"

    # poison-message cap. quorum queues count deliveries; after this many failed
    # attempts the broker dead-letters the message to <queue>.dlq instead of
    # redelivering forever
    ingest_delivery_limit: int = 20


settings = Settings()
