from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # postgresql+asyncpg://user:pass@host:port/db
    database_url: str = "postgresql+asyncpg://attribution:attribution@localhost:5432/attribution"


settings = Settings()
