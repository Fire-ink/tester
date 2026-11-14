"""Веб-панель оператора: список заявок, переписка и ответы клиентам от лица бота."""

import logging
import secrets
from pathlib import Path
from typing import Protocol

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.config import Settings
from app.db import Database, Message

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
MAX_MESSAGE_LENGTH = 4096  # лимит Telegram на длину текста


class MessageSender(Protocol):
    """Минимальный интерфейс бота, нужный панели (упрощает тесты)."""

    async def send_message(self, chat_id: int, text: str, **kwargs): ...


class LoginRequired(Exception):
    pass


def message_to_dict(m: Message) -> dict:
    return {
        "id": m.id,
        "direction": m.direction,
        "text": m.text,
        "author": m.author,
        "created_at": m.created_at,
    }


def create_app(db: Database, bot: MessageSender, settings: Settings) -> FastAPI:
    app = FastAPI(title="Support bot panel", docs_url=None, redoc_url=None)
    # same_site="lax" не даёт сторонним сайтам слать POST-формы от имени оператора (CSRF)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        https_only=settings.public_url.startswith("https://"),
        max_age=60 * 60 * 24 * 7,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=BASE_DIR / "templates")

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    def current_operator(request: Request) -> str:
        operator = request.session.get("operator")
        if not operator:
            raise LoginRequired()
        return operator

    def flash(request: Request, text: str, kind: str = "info") -> None:
        request.session.setdefault("flash", []).append({"text": text, "kind": kind})

    def render(request: Request, name: str, **context) -> HTMLResponse:
        messages = request.session.pop("flash", [])
        return templates.TemplateResponse(
            request,
            name,
            {"flash_messages": messages, "operator": request.session.get("operator"), **context},
        )

    async def load_ticket(ticket_id: int):
        ticket = await db.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        return ticket

    # --- auth --------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request, username: str = Form(...), password: str = Form(...)):
        ok_user = secrets.compare_digest(username.encode(), settings.admin_username.encode())
        ok_pass = secrets.compare_digest(password.encode(), settings.admin_password.encode())
        if not (ok_user and ok_pass):
            flash(request, "Неверный логин или пароль", "error")
            return RedirectResponse("/login", status_code=303)
        request.session.clear()
        request.session["operator"] = username
        return RedirectResponse("/tickets", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # --- pages -------------------------------------------------------------

    @app.get("/")
    async def index():
        return RedirectResponse("/tickets", status_code=303)

    @app.get("/tickets", response_class=HTMLResponse)
    async def tickets_page(
        request: Request, status: str = "open", operator: str = Depends(current_operator)
    ):
        if status not in ("open", "closed", "all"):
            status = "open"
        tickets = await db.list_tickets(None if status == "all" else status)
        return render(request, "tickets.html", tickets=tickets, status=status)

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    async def ticket_page(
        request: Request, ticket_id: int, operator: str = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        messages = await db.list_messages(ticket_id)
        await db.mark_read(ticket_id)
        return render(
            request,
            "ticket.html",
            ticket=ticket,
            messages=messages,
            max_length=MAX_MESSAGE_LENGTH,
        )

    # --- actions -----------------------------------------------------------

    @app.post("/tickets/{ticket_id}/reply")
    async def reply(
        request: Request,
        ticket_id: int,
        text: str = Form(...),
        operator: str = Depends(current_operator),
    ):
        ticket = await load_ticket(ticket_id)
        back = RedirectResponse(f"/tickets/{ticket_id}", status_code=303)
        text = text.strip()
        if not text:
            flash(request, "Сообщение пустое", "error")
            return back
        if len(text) > MAX_MESSAGE_LENGTH:
            flash(request, f"Сообщение длиннее {MAX_MESSAGE_LENGTH} символов", "error")
            return back

        try:
            sent = await bot.send_message(ticket.user.chat_id, text)
        except TelegramForbiddenError:
            flash(request, "Клиент заблокировал бота — сообщение не доставлено", "error")
            return back
        except TelegramAPIError as e:
            logger.exception("Ошибка отправки ответа в заявку %s", ticket_id)
            flash(request, f"Telegram вернул ошибку: {e.message}", "error")
            return back

        await db.add_outgoing_message(
            ticket_id, text, author=operator, tg_message_id=getattr(sent, "message_id", None)
        )
        if ticket.status == "closed":
            await db.set_status(ticket_id, "open")
        return back

    @app.post("/tickets/{ticket_id}/close")
    async def close_ticket(
        request: Request,
        ticket_id: int,
        notify: str | None = Form(None),
        operator: str = Depends(current_operator),
    ):
        ticket = await load_ticket(ticket_id)
        await db.set_status(ticket_id, "closed")
        await db.mark_read(ticket_id)
        if notify:
            try:
                await bot.send_message(
                    ticket.user.chat_id,
                    f"Заявка №{ticket_id} закрыта. Если остались вопросы — просто напишите сюда.",
                )
            except TelegramAPIError:
                flash(request, "Заявка закрыта, но уведомить клиента не удалось", "error")
        flash(request, f"Заявка №{ticket_id} закрыта")
        return RedirectResponse("/tickets", status_code=303)

    @app.post("/tickets/{ticket_id}/reopen")
    async def reopen_ticket(
        request: Request, ticket_id: int, operator: str = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        current = await db.get_open_ticket(ticket.user_id)
        if current and current.id != ticket_id:
            flash(request, f"У клиента уже есть открытая заявка №{current.id}", "error")
            return RedirectResponse(f"/tickets/{current.id}", status_code=303)
        await db.set_status(ticket_id, "open")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)

    # --- JSON API для автообновления страниц -------------------------------

    @app.get("/api/tickets/{ticket_id}/messages")
    async def api_messages(
        ticket_id: int, after: int = 0, operator: str = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        messages = await db.list_messages(ticket_id, after_id=after)
        if messages:
            await db.mark_read(ticket_id)
        return {"status": ticket.status, "messages": [message_to_dict(m) for m in messages]}

    @app.get("/api/tickets/unread")
    async def api_unread(operator: str = Depends(current_operator)):
        tickets = await db.list_tickets("open")
        return {"unread": sum(t.unread for t in tickets), "open": len(tickets)}

    return app
