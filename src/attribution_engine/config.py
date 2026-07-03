from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # postgresql+asyncpg://user:pass@host:port/db
    database_url: str = "postgresql+asyncpg://attribution:attribution@localhost:5432/attribution"

    # Connection pool. Effective max connections per process = pool_size + max_overflow.
    # Mind Postgres max_connections when scaling replicas: replicas * (pool_size + max_overflow).
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # Ingest broker (RabbitMQ). The /ingest handler publishes each stored record here.
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"

    # Ingest queue names are <prefix>.<record-type>s (ingest.clicks / installs / events).
    # Declared by the messaging client's start(); see messaging.ingest.
    ingest_queue_prefix: str = "ingest"


settings = Settings()
