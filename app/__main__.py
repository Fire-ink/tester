"""Запуск: python -m app

Бот (long polling) и веб-панель (uvicorn) работают в одном процессе
и используют общую базу и общий экземпляр Bot.
"""

import asyncio
import logging

import uvicorn
from aiogram import Bot, Dispatcher

from app.bot.handlers import create_router
from app.config import get_settings
from app.db import Database
from app.web.app import create_app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()

    db = Database(settings.database_path)
    await db.connect()

    bot = Bot(settings.bot_token)
    dp = Dispatcher()
    dp.include_router(create_router(db, settings))

    web_app = create_app(db, bot, settings)
    server = uvicorn.Server(
        uvicorn.Config(web_app, host=settings.web_host, port=settings.web_port, log_level="info")
    )

    polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    try:
        # uvicorn сам ловит Ctrl+C / SIGTERM и завершает serve()
        await server.serve()
    finally:
        await dp.stop_polling()
        await asyncio.gather(polling, return_exceptions=True)
        await bot.session.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
