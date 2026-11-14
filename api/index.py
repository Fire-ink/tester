"""Точка входа для Vercel: ASGI-приложение в режиме webhook."""

from app.factory import build

app, _db, _bot, _dp = build(webhook=True)
