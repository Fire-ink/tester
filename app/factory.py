import os

from aiogram import Bot, Dispatcher
from fastapi import FastAPI

from app.bot.handlers import create_router
from app.config import Settings, get_settings
from app.db import Database
from app.web.app import create_app


def build(settings: Settings | None = None, webhook: bool = True) -> tuple[FastAPI, Database, Bot, Dispatcher]:
    """Собирает БД, бота, диспетчер и веб-приложение.

    webhook=True  — апдейты Telegram приходят на /telegram/webhook (Vercel);
    webhook=False — бот работает через long polling (локальный запуск).
    """
    settings = settings or get_settings()
    db = Database(settings.database_url)
    if os.environ.get("VERCEL") and db.dialect == "sqlite":
        raise RuntimeError(
            "На Vercel нужна внешняя база: подключите Postgres (например, Neon в Vercel Marketplace) "
            "или задайте переменную DATABASE_URL. Файл SQLite на Vercel не сохраняется."
        )
    bot = Bot(settings.bot_token)
    dp = Dispatcher()
    dp.include_router(create_router(db, settings))
    web_app = create_app(db, bot, settings, dp=dp if webhook else None)
    return web_app, db, bot, dp
