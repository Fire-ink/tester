"""Веб-панель: главная, заявки, статистика, управление операторами.

Ответы клиентам уходят от лица бота.
"""

import asyncio
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import timezone
from http import HTTPStatus
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import Update
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import auth
from app import stats as stats_module
from app.auth import Principal
from app.config import Settings
from app.db import Database, Message, Operator, OperatorExists

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
MAX_MESSAGE_LENGTH = 4096  # лимит Telegram на длину текста
MAX_NAME_LENGTH = 100
BUILTIN_ADMIN_NAME = "Администратор"
WEBHOOK_PATH = "/telegram/webhook"

ERROR_TEXTS = {
    403: "Раздел доступен только администраторам",
    404: "Страница не найдена",
    405: "Метод не поддерживается",
}


class MessageSender(Protocol):
    """Минимальный интерфейс бота, нужный панели (упрощает тесты)."""

    async def send_message(self, chat_id: int, text: str, **kwargs): ...


class LoginRequired(Exception):
    pass


BUILTIN_ADMIN_KEY = "builtin_admin"


@dataclass
class BuiltinAdmin:
    """Главный администратор: логин и пароль из окружения или заданные в профиле."""

    login: str
    password_hash: str | None  # None — пароль из ADMIN_PASSWORD
    aliases: set[str] = field(default_factory=set)  # все логины, которые он когда-либо носил

    @property
    def custom(self) -> bool:
        return self.password_hash is not None


def message_to_dict(m: Message, names: dict[str, str]) -> dict:
    return {
        "id": m.id,
        "direction": m.direction,
        "text": m.text,
        "author": m.author,
        "author_name": names.get(m.author, m.author) if m.author else None,
        "created_at": m.created_at,
    }


def create_app(
    db: Database,
    bot: MessageSender,
    settings: Settings,
    dp: Dispatcher | None = None,
) -> FastAPI:
    """Собирает веб-приложение.

    Если передан ``dp``, включается приём апдейтов Telegram через webhook
    (режим для Vercel и других serverless-платформ).
    """
    app = FastAPI(title="Support bot panel", docs_url=None, redoc_url=None, openapi_url=None)
    # same_site="lax" не даёт сторонним сайтам слать POST-формы от имени оператора (CSRF)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        https_only=(settings.base_url or "").startswith("https://"),
        max_age=60 * 60 * 24 * 7,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=BASE_DIR / "templates")
    templates.env.filters["duration"] = stats_module.format_duration
    try:
        tz = ZoneInfo(settings.timezone)
    except ZoneInfoNotFoundError:
        logger.warning("Неизвестный часовой пояс %r, используется UTC", settings.timezone)
        tz = ZoneInfo("UTC")

    # --- сессия и права ----------------------------------------------------

    # Отпечаток учётных данных в cookie: смена пароля (или ADMIN_PASSWORD)
    # завершает все открытые сессии этого пользователя.
    env_fp = auth.session_fingerprint(
        settings.secret_key, f"builtin:{settings.admin_username}:{settings.admin_password}"
    )

    def operator_fp(op: Operator) -> str:
        return auth.session_fingerprint(settings.secret_key, f"op:{op.id}:{op.password_hash}")

    async def builtin_admin() -> BuiltinAdmin:
        """Текущие учётные данные главного администратора.

        Логин и пароль, заданные в профиле, действуют, пока не изменились
        ADMIN_USERNAME / ADMIN_PASSWORD. Новое значение в окружении — способ
        восстановить доступ, если пароль забыт.
        """
        aliases = {settings.admin_username}
        raw = await db.get_setting(BUILTIN_ADMIN_KEY)
        if raw:
            data = json.loads(raw)
            aliases.update(data.get("aliases", []))
            if hmac.compare_digest(data.get("env_fp", ""), env_fp):
                aliases.add(data["login"])
                return BuiltinAdmin(data["login"], data["password_hash"], aliases)
        return BuiltinAdmin(settings.admin_username, None, aliases)

    def builtin_fp(b: BuiltinAdmin) -> str:
        if not b.custom:
            return env_fp
        return auth.session_fingerprint(settings.secret_key, f"builtin:{b.login}:{b.password_hash}")

    async def check_builtin_password(b: BuiltinAdmin, password: str) -> bool:
        if b.custom:
            return await verify_password(password, b.password_hash)
        return hmac.compare_digest(password.encode(), settings.admin_password.encode())

    async def reserved_logins() -> set[str]:
        """Логины главного администратора (и прошлые) нельзя отдать операторам."""
        return {login.lower() for login in (await builtin_admin()).aliases}

    def start_session(request: Request, login: str, fp: str, builtin: bool) -> None:
        request.session.clear()
        request.session.update({"login": login, "fp": fp, "builtin": builtin})

    async def resolve_principal(request: Request) -> Principal | None:
        if hasattr(request.state, "me"):
            return request.state.me
        session = request.session
        login, fp = session.get("login"), session.get("fp")
        me = None
        if login and fp:
            if session.get("builtin"):
                b = await builtin_admin()
                if login == b.login and hmac.compare_digest(fp, builtin_fp(b)):
                    me = Principal(login=login, name=BUILTIN_ADMIN_NAME, role="admin")
            else:
                op = await db.get_operator_by_login(login)
                if op and op.is_active and hmac.compare_digest(fp, operator_fp(op)):
                    me = Principal(login=op.login, name=op.name, role=op.role, operator_id=op.id)
            if me is None:
                # отключили, сменили пароль или удалили — сессия больше не действует
                session.clear()
                flash(request, "Сессия завершена, войдите снова", "error")
        request.state.me = me
        return me

    async def current_operator(request: Request) -> Principal:
        me = await resolve_principal(request)
        if me is None:
            raise LoginRequired()
        return me

    async def require_admin(me: Principal = Depends(current_operator)) -> Principal:
        if not me.is_admin:
            raise HTTPException(status_code=403)
        return me

    async def author_names() -> dict[str, str]:
        names = await db.operator_names()
        for login in (await builtin_admin()).aliases:
            names[login] = BUILTIN_ADMIN_NAME
        return names

    # --- обработка ошибок --------------------------------------------------

    def is_api(request: Request) -> bool:
        return request.url.path.startswith(("/api/", "/telegram/"))

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if is_api(request):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        code = exc.status_code
        default = HTTPStatus(code).phrase if code in HTTPStatus._value2member_map_ else ""
        detail = exc.detail if exc.detail and exc.detail != default else ERROR_TEXTS.get(code, "Ошибка")
        if is_api(request):
            return JSONResponse({"detail": detail}, status_code=code, headers=exc.headers)
        try:
            await resolve_principal(request)  # чтобы показать меню
        except Exception:  # noqa: BLE001 — страница ошибки не должна падать сама
            request.state.me = None
        return render(request, "error.html", status_code=code, code=code, detail=detail)

    # --- вспомогательное ---------------------------------------------------

    def flash(request: Request, text: str, kind: str = "info") -> None:
        request.session.setdefault("flash", []).append({"text": text, "kind": kind})

    def render(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
        messages = request.session.pop("flash", [])
        return templates.TemplateResponse(
            request,
            name,
            {"flash_messages": messages, "me": getattr(request.state, "me", None), **context},
            status_code=status_code,
        )

    def public_base(request: Request) -> str:
        base = settings.base_url
        if not base:
            # адрес, по которому открыли панель
            base = str(request.base_url).rstrip("/")
            if not base.startswith(("http://localhost", "http://127.0.0.1")):
                base = base.replace("http://", "https://", 1)
        return base

    async def load_ticket(ticket_id: int):
        ticket = await db.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        return ticket

    async def load_operator(operator_id: int) -> Operator:
        op = await db.get_operator(operator_id)
        if op is None:
            raise HTTPException(status_code=404, detail="Оператор не найден")
        return op

    def since_iso(days: int) -> str:
        start = stats_module.period_start(days, tz).astimezone(timezone.utc)
        return start.isoformat(timespec="seconds")

    # PBKDF2 намеренно медленный — не блокируем event loop (в нём же работает бот)
    async def hash_password(password: str) -> str:
        return await asyncio.to_thread(auth.hash_password, password)

    async def verify_password(password: str, stored: str) -> bool:
        return await asyncio.to_thread(auth.verify_password, password, stored)

    # --- вход --------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if await resolve_principal(request):
            return RedirectResponse("/", status_code=303)
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request, username: str = Form(...), password: str = Form(...)):
        def fail(text: str = "Неверный логин или пароль"):
            flash(request, text, "error")
            return RedirectResponse("/login", status_code=303)

        b = await builtin_admin()
        given = auth.normalize_login(username) if b.custom else username
        if hmac.compare_digest(given.encode(), b.login.encode()):
            if not await check_builtin_password(b, password):
                return fail()
            start_session(request, b.login, builtin_fp(b), builtin=True)
            return RedirectResponse("/", status_code=303)

        op = await db.get_operator_by_login(auth.normalize_login(username))
        if op is None:
            await asyncio.to_thread(auth.verify_dummy, password)
            return fail()
        if not await verify_password(password, op.password_hash):
            return fail()
        if not op.is_active:
            return fail("Учётная запись отключена — обратитесь к администратору")
        await db.touch_operator_login(op.id)
        start_session(request, op.login, operator_fp(op), builtin=False)
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # --- главная -----------------------------------------------------------

    async def render_dashboard(
        request: Request,
        me: Principal,
        *,
        status_code: int = 200,
        form: dict | None = None,
        form_error: str | None = None,
        credentials: dict | None = None,
    ) -> HTMLResponse:
        today = stats_module.compute(await db.stats_rows(since_iso(1)), 1, tz)
        month = stats_module.compute(await db.stats_rows(since_iso(30)), 30, tz)
        activity = {row.name: row for row in month.operators}  # ключ — логин
        b = await builtin_admin()
        # у главного администратора могло быть несколько логинов — суммируем
        builtin_activity = stats_module.OperatorRow(b.login)
        for login in b.aliases:
            if row := activity.get(login):
                builtin_activity.closed += row.closed
                builtin_activity.replies += row.replies
        if me.builtin:
            activity[me.login] = builtin_activity
        return render(
            request,
            "index.html",
            status_code=status_code,
            today=today,
            activity=activity,
            operators=await db.list_operators() if me.is_admin else [],
            builtin=b,
            builtin_activity=builtin_activity,
            roles=auth.ROLES,
            form=form or {"role": "operator"},
            form_error=form_error,
            credentials=credentials,
            min_password=auth.MIN_PASSWORD_LENGTH,
            login_url=public_base(request) + "/login",
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, me: Principal = Depends(current_operator)):
        return await render_dashboard(request, me)

    # --- операторы (только администраторы) ---------------------------------

    @app.get("/operators")
    async def operators_redirect():
        return RedirectResponse("/#operators", status_code=303)

    @app.post("/operators", response_class=HTMLResponse)
    async def create_operator(
        request: Request,
        login: str = Form(""),
        name: str = Form(""),
        role: str = Form("operator"),
        password: str = Form(""),
        me: Principal = Depends(require_admin),
    ):
        login_n = auth.normalize_login(login)
        name = " ".join(name.split())[:MAX_NAME_LENGTH]
        form = {"login": login, "name": name, "role": role}

        error = auth.validate_login(login_n)
        if not error and not name:
            error = "Укажите имя — его видно в переписке и статистике"
        if not error and role not in auth.ROLES:
            error = "Неизвестная роль"
        if not error and login_n in await reserved_logins():
            error = "Этот логин занят главным администратором"
        generated = not password.strip()
        if generated:
            password = auth.generate_password()
        elif not error:
            error = auth.validate_password(password)

        if not error:
            try:
                await db.create_operator(
                    login_n, name, role, await hash_password(password), created_by=me.login
                )
            except OperatorExists:
                error = f"Логин «{login_n}» уже занят"
        if error:
            return await render_dashboard(
                request, me, status_code=400, form=form, form_error=error
            )

        logger.info("%s создал оператора %s (%s)", me.login, login_n, role)
        return await render_dashboard(
            request,
            me,
            credentials={
                "title": f"{auth.ROLES[role]} «{name}» создан",
                "login": login_n,
                "password": password,
                "generated": generated,
            },
        )

    @app.post("/operators/{operator_id}/password", response_class=HTMLResponse)
    async def reset_password(
        request: Request, operator_id: int, me: Principal = Depends(require_admin)
    ):
        op = await load_operator(operator_id)
        password = auth.generate_password()
        op.password_hash = await hash_password(password)
        await db.update_operator(op.id, password_hash=op.password_hash)
        if op.id == me.operator_id:
            start_session(request, op.login, operator_fp(op), builtin=False)
        logger.info("%s сбросил пароль оператора %s", me.login, op.login)
        return await render_dashboard(
            request,
            me,
            credentials={
                "title": f"Новый пароль для «{op.name}»",
                "login": op.login,
                "password": password,
                "generated": True,
                "note": "Старый пароль больше не действует, открытые сессии завершены.",
            },
        )

    @app.post("/operators/{operator_id}/active")
    async def set_active(
        request: Request,
        operator_id: int,
        active: str = Form(...),
        me: Principal = Depends(require_admin),
    ):
        op = await load_operator(operator_id)
        is_active = active == "1"
        if op.id == me.operator_id and not is_active:
            flash(request, "Нельзя отключить собственную учётную запись", "error")
        else:
            await db.update_operator(op.id, is_active=is_active)
            state = "снова может входить в панель" if is_active else "отключён — войти больше не сможет"
            flash(request, f"«{op.name}» {state}")
        return RedirectResponse("/#operators", status_code=303)

    @app.post("/operators/{operator_id}/role")
    async def set_role(
        request: Request,
        operator_id: int,
        role: str = Form(...),
        me: Principal = Depends(require_admin),
    ):
        op = await load_operator(operator_id)
        if role not in auth.ROLES:
            raise HTTPException(status_code=400, detail="Неизвестная роль")
        if op.id == me.operator_id:
            flash(request, "Нельзя изменить роль собственной учётной записи", "error")
        else:
            await db.update_operator(op.id, role=role)
            flash(request, f"«{op.name}» теперь {auth.ROLES[role].lower()}")
        return RedirectResponse("/#operators", status_code=303)

    # --- профиль -----------------------------------------------------------

    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request, me: Principal = Depends(current_operator)):
        return render(
            request,
            "account.html",
            roles=auth.ROLES,
            min_password=auth.MIN_PASSWORD_LENGTH,
            builtin=await builtin_admin() if me.builtin else None,
        )

    @app.post("/account/builtin")
    async def change_builtin_credentials(
        request: Request,
        login: str = Form(...),
        current: str = Form(...),
        new: str = Form(""),
        repeat: str = Form(""),
        me: Principal = Depends(current_operator),
    ):
        """Главный администратор меняет свой логин и/или пароль."""
        back = RedirectResponse("/account", status_code=303)
        if not me.builtin:
            raise HTTPException(status_code=403)
        b = await builtin_admin()
        if not await check_builtin_password(b, current):
            flash(request, "Текущий пароль указан неверно", "error")
            return back

        new_login = b.login if login.strip() == b.login else auth.normalize_login(login)
        error = None
        if new_login != b.login:
            error = auth.validate_login(new_login)
            if not error and await db.get_operator_by_login(new_login):
                error = f"Логин «{new_login}» уже занят оператором"
        if not error and new:
            error = auth.validate_password(new)
            if not error and new != repeat:
                error = "Новые пароли не совпадают"
        if not error and new_login == b.login and not new:
            error = "Укажите новый логин или новый пароль"
        if error:
            flash(request, error, "error")
            return back

        if new:
            password_hash = await hash_password(new)
        elif b.custom:
            password_hash = b.password_hash
        else:
            password_hash = await hash_password(settings.admin_password)
        await db.set_setting(
            BUILTIN_ADMIN_KEY,
            json.dumps(
                {
                    "login": new_login,
                    "password_hash": password_hash,
                    "env_fp": env_fp,
                    "aliases": sorted(b.aliases | {new_login}),
                }
            ),
        )
        updated = BuiltinAdmin(new_login, password_hash, b.aliases | {new_login})
        start_session(request, new_login, builtin_fp(updated), builtin=True)
        logger.info("Главный администратор сменил учётные данные (логин %s → %s)", b.login, new_login)
        what = []
        if new_login != b.login:
            what.append(f"логин теперь «{new_login}»")
        if new:
            what.append("пароль изменён")
        flash(request, "Готово: " + ", ".join(what) + ". На других устройствах нужно войти заново.")
        return back

    @app.post("/account/password")
    async def change_own_password(
        request: Request,
        current: str = Form(...),
        new: str = Form(...),
        repeat: str = Form(...),
        me: Principal = Depends(current_operator),
    ):
        back = RedirectResponse("/account", status_code=303)
        if me.builtin:
            return RedirectResponse("/account", status_code=303)
        op = await load_operator(me.operator_id)
        if not await verify_password(current, op.password_hash):
            flash(request, "Текущий пароль указан неверно", "error")
            return back
        error = auth.validate_password(new)
        if not error and new != repeat:
            error = "Новые пароли не совпадают"
        if error:
            flash(request, error, "error")
            return back
        op.password_hash = await hash_password(new)
        await db.update_operator(op.id, password_hash=op.password_hash)
        # эта сессия остаётся, остальные устройства будут разлогинены
        start_session(request, op.login, operator_fp(op), builtin=False)
        flash(request, "Пароль изменён. На других устройствах нужно будет войти заново.")
        return back

    # --- заявки ------------------------------------------------------------

    @app.get("/tickets", response_class=HTMLResponse)
    async def tickets_page(
        request: Request, status: str = "open", me: Principal = Depends(current_operator)
    ):
        if status not in ("open", "closed", "all"):
            status = "open"
        tickets = await db.list_tickets(None if status == "all" else status)
        return render(request, "tickets.html", tickets=tickets, status=status)

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    async def ticket_page(
        request: Request, ticket_id: int, me: Principal = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        messages = await db.list_messages(ticket_id)
        await db.mark_read(ticket_id)
        return render(
            request,
            "ticket.html",
            ticket=ticket,
            messages=messages,
            names=await author_names(),
            max_length=MAX_MESSAGE_LENGTH,
        )

    @app.post("/tickets/{ticket_id}/reply")
    async def reply(
        request: Request,
        ticket_id: int,
        text: str = Form(...),
        me: Principal = Depends(current_operator),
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
            ticket_id, text, author=me.login, tg_message_id=getattr(sent, "message_id", None)
        )
        if ticket.status == "closed":
            await db.set_status(ticket_id, "open")
        return back

    @app.post("/tickets/{ticket_id}/close")
    async def close_ticket(
        request: Request,
        ticket_id: int,
        notify: str | None = Form(None),
        me: Principal = Depends(current_operator),
    ):
        ticket = await load_ticket(ticket_id)
        await db.set_status(ticket_id, "closed", operator=me.login)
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
        request: Request, ticket_id: int, me: Principal = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        current = await db.get_open_ticket(ticket.user_id)
        if current and current.id != ticket_id:
            flash(request, f"У клиента уже есть открытая заявка №{current.id}", "error")
            return RedirectResponse(f"/tickets/{current.id}", status_code=303)
        await db.set_status(ticket_id, "open")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)

    # --- статистика --------------------------------------------------------

    @app.get("/stats", response_class=HTMLResponse)
    async def stats_page(
        request: Request, days: int = 30, me: Principal = Depends(current_operator)
    ):
        if days not in stats_module.PERIODS:
            days = 30
        rows = await db.stats_rows(since_iso(days))
        result = stats_module.compute(rows, days, tz)
        chart = {
            "kind": result.bucket_kind,
            "buckets": [
                {"label": b.label, "received": b.received, "closed": b.closed}
                for b in result.buckets
            ],
        }
        return render(
            request,
            "stats.html",
            stats=result,
            chart=chart,
            names=await author_names(),
            periods=stats_module.PERIODS,
            tz_name=settings.timezone,
        )

    # --- JSON API для автообновления страниц -------------------------------

    @app.get("/api/tickets/{ticket_id}/messages")
    async def api_messages(
        ticket_id: int, after: int = 0, me: Principal = Depends(current_operator)
    ):
        ticket = await load_ticket(ticket_id)
        messages = await db.list_messages(ticket_id, after_id=after)
        if messages:
            await db.mark_read(ticket_id)
        names = await author_names() if messages else {}
        return {
            "status": ticket.status,
            "messages": [message_to_dict(m, names) for m in messages],
        }

    @app.get("/api/tickets/unread")
    async def api_unread(me: Principal = Depends(current_operator)):
        open_count, unread = await db.count_open()
        return {"unread": unread, "open": open_count}

    # --- Telegram webhook и настройки (только администраторы) --------------

    if dp is not None:

        @app.post(WEBHOOK_PATH)
        async def telegram_webhook(request: Request):
            token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(token, settings.telegram_secret):
                raise HTTPException(status_code=403)
            update = Update.model_validate(await request.json(), context={"bot": bot})
            try:
                await dp.feed_update(bot, update)
            except Exception:
                # Отвечаем 200, иначе Telegram будет бесконечно повторять апдейт
                logger.exception("Ошибка обработки апдейта %s", update.update_id)
            return {"ok": True}

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, me: Principal = Depends(require_admin)):
        info, error = None, None
        try:
            info = await bot.get_webhook_info()
        except Exception as e:  # noqa: BLE001 — показываем любую ошибку администратору
            error = str(e)
        return render(
            request,
            "settings.html",
            info=info,
            error=error,
            expected_url=public_base(request) + WEBHOOK_PATH,
            webhook_enabled=dp is not None,
        )

    @app.post("/settings/webhook")
    async def set_webhook(request: Request, me: Principal = Depends(require_admin)):
        url = public_base(request) + WEBHOOK_PATH
        try:
            await bot.set_webhook(
                url,
                secret_token=settings.telegram_secret,
                allowed_updates=["message"],
                drop_pending_updates=False,
            )
            flash(request, f"Webhook установлен: {url}")
        except TelegramAPIError as e:
            flash(request, f"Telegram вернул ошибку: {e.message}", "error")
        return RedirectResponse("/settings", status_code=303)

    return app
