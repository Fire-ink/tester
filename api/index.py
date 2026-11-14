"""Точка входа для Vercel: ASGI-приложение в режиме webhook.

Vercel ищет в этом файле top-level переменную `app = FastAPI(...)`,
поэтому основное приложение подключается в неё через mount.
"""

from fastapi import FastAPI

from app.factory import build

panel, db, bot, dp = build(webhook=True)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/", panel)
