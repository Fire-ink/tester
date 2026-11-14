import hashlib
import os
from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str
    admin_username: str = "admin"
    admin_password: str
    secret_key: str

    admin_chat_id: int | None = None
    # Публичный адрес панели (https://….vercel.app). На Vercel, если не задан,
    # берётся production-домен проекта из VERCEL_PROJECT_PRODUCTION_URL.
    public_url: str | None = None

    # Локально — файл SQLite, на Vercel — Postgres (Neon и т. п.).
    # Интеграции Vercel кладут адрес в DATABASE_URL или POSTGRES_URL.
    database_url: str = Field(
        default="data/bot.db",
        validation_alias=AliasChoices("DATABASE_URL", "POSTGRES_URL"),
    )

    # Секрет, которым Telegram подписывает запросы на webhook
    # (заголовок X-Telegram-Bot-Api-Secret-Token). По умолчанию выводится из SECRET_KEY.
    webhook_secret: str | None = None

    # Часовой пояс для статистики (границы суток на графиках)
    timezone: str = "Europe/Moscow"

    web_host: str = "0.0.0.0"
    web_port: int = 8000

    @property
    def base_url(self) -> str | None:
        if self.public_url:
            return self.public_url.rstrip("/")
        vercel_domain = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL")
        if vercel_domain:
            return f"https://{vercel_domain}"
        return None

    @property
    def telegram_secret(self) -> str:
        if self.webhook_secret:
            return self.webhook_secret
        # Telegram допускает только A-Z, a-z, 0-9, _ и -; hex подходит
        return hashlib.sha256(f"webhook:{self.secret_key}".encode()).hexdigest()


@lru_cache
def get_settings() -> Settings:
    return Settings()
