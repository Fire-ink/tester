from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str
    admin_username: str = "admin"
    admin_password: str
    secret_key: str

    admin_chat_id: int | None = None
    public_url: str = "http://localhost:8000"

    database_path: str = "data/bot.db"
    web_host: str = "0.0.0.0"
    web_port: int = 8000


@lru_cache
def get_settings() -> Settings:
    return Settings()
