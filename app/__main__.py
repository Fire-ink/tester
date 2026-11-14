"""Локальный запуск: python -m app

Бот работает через long polling, веб-панель — через uvicorn, в одном процессе.
Для Vercel используется api/index.py (режим webhook).
"""

import asyncio
import logging

import uvicorn

from app.config import get_settings
from app.factory import build


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    web_app, db, bot, dp = build(settings, webhook=False)
    await db.connect()

    info = await bot.get_webhook_info()
    if info.url:
        logging.warning(
            "У бота установлен webhook (%s) — polling не будет получать сообщения. "
            "Для локальной разработки используйте отдельного тестового бота.",
            info.url,
        )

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
