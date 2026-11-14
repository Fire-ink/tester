import re

import pytest

from app import auth
from tests.conftest import login, make_ticket, new_client


def extract_password(html: str) -> str:
    m = re.search(r'<code class="secret">([^<]+)</code>', html)
    assert m, "в ответе нет карточки с паролем"
    return m.group(1)


async def create(client, **data):
    form = {"login": "anna", "name": "Анна Смирнова", "role": "operator", "password": ""}
    form.update(data)
    return await client.post("/operators", data=form)


# --- auth ---------------------------------------------------------------------


def test_password_hashing():
    h = auth.hash_password("correct horse")
    assert h.startswith("pbkdf2_sha256$")
    assert auth.verify_password("correct horse", h)
    assert not auth.verify_password("wrong", h)
    assert not auth.verify_password("x", "garbage")
    assert auth.hash_password("same") != auth.hash_password("same")  # разная соль


def test_generated_password_is_readable():
    for _ in range(50):
        pwd = auth.generate_password()
        assert len(pwd) == 12
        assert not set(pwd) & set("0O1lI")


@pytest.mark.parametrize("login,ok", [("anna", True), ("a.smirnova_2", True), ("an", False),
                                      ("-anna", False), ("анна", False), ("a" * 33, False)])
def test_login_validation(login, ok):
    assert (auth.validate_login(login) is None) == ok


# --- создание и вход ----------------------------------------------------------


async def test_admin_creates_operator_who_can_log_in(app, client, db):
    await login(client)
    r = await create(client, login="  Anna ")
    assert r.status_code == 200
    assert "Оператор «Анна Смирнова» создан" in r.text
    password = extract_password(r.text)
    assert "Скопировать доступ" in r.text

    op = await db.get_operator_by_login("anna")  # логин приводится к нижнему регистру
    assert op.name == "Анна Смирнова" and op.role == "operator" and op.created_by == "admin"

    async with new_client(app) as anna:
        await login(anna, "ANNA", password)
        r = await anna.get("/")
        assert "Здравствуйте, Анна Смирнова" in r.text
        assert "Новый оператор" not in r.text  # управление операторами — только админам
        assert (await db.get_operator(op.id)).last_login_at is not None


async def test_operator_reply_is_signed_with_name(app, client, db, bot):
    await login(client)
    password = extract_password((await create(client)).text)
    ticket = await make_ticket(db)
    async with new_client(app) as anna:
        await login(anna, "anna", password)
        await anna.post(f"/tickets/{ticket.id}/reply", data={"text": "Здравствуйте!"})
        await anna.post(f"/tickets/{ticket.id}/close")
        r = await anna.get(f"/tickets/{ticket.id}")
        assert "Анна Смирнова ·" in r.text
    assert bot.sent[0] == (42, "Здравствуйте!")
    assert (await db.get_ticket(ticket.id)).closed_by == "anna"

    r = await client.get("/")  # статистика оператора видна админу на главной
    row = r.text[r.text.index("<div class=\"op-name\">Анна Смирнова"):]
    row = row[: row.index("</tr>")]
    assert re.search(r'data-label="Разобрано за 30 дн.">1</td>', row)
    assert re.search(r'data-label="Ответов">1</td>', row)


async def test_admin_can_set_own_password(client, db):
    await login(client)
    r = await create(client, password="my-secret-123")
    assert "my-secret-123" in r.text
    op = await db.get_operator_by_login("anna")
    assert auth.verify_password("my-secret-123", op.password_hash)


@pytest.mark.parametrize(
    "data,error",
    [
        ({"login": "a"}, "Логин: 3–32 символа"),
        ({"name": "  "}, "Укажите имя"),
        ({"login": "ADMIN"}, "занят главным администратором"),
        ({"password": "short"}, "не короче 8"),
        ({"role": "root"}, "Неизвестная роль"),
    ],
)
async def test_create_validation(client, db, data, error):
    await login(client)
    r = await create(client, **data)
    assert r.status_code == 400
    assert error in r.text
    assert await db.list_operators() == []


async def test_duplicate_login(client, db):
    await login(client)
    await create(client)
    r = await create(client, name="Другая Анна")
    assert r.status_code == 400 and "уже занят" in r.text
    assert len(await db.list_operators()) == 1


async def test_wrong_password_and_unknown_login(client):
    for username in ("nobody", "admin"):
        r = await client.post("/login", data={"username": username, "password": "nope"})
        assert r.headers["location"] == "/login"
    r = await client.get("/login")
    assert "Неверный логин или пароль" in r.text


# --- права ----------------------------------------------------------------------


async def test_operator_cannot_manage(app, client, db):
    await login(client)
    password = extract_password((await create(client)).text)
    admin_op = await db.create_operator("boss", "Босс", "admin", auth.hash_password("x" * 8), "admin")

    async with new_client(app) as anna:
        await login(anna, "anna", password)
        for method, url, data in [
            ("get", "/settings", None),
            ("post", "/settings/webhook", None),
            ("post", "/operators", {"login": "evil", "name": "Evil"}),
            ("post", f"/operators/{admin_op.id}/active", {"active": "0"}),
            ("post", f"/operators/{admin_op.id}/password", None),
            ("post", f"/operators/{admin_op.id}/role", {"role": "operator"}),
        ]:
            r = await getattr(anna, method)(url, data=data) if data else await getattr(anna, method)(url)
            assert r.status_code == 403, url
            assert "только администраторам" in r.text
    assert (await db.get_operator(admin_op.id)).is_active
    assert await db.get_operator_by_login("evil") is None


async def test_promoted_admin_can_manage(app, client, db):
    await login(client)
    password = extract_password((await create(client)).text)
    op = await db.get_operator_by_login("anna")
    await client.post(f"/operators/{op.id}/role", data={"role": "admin"})

    async with new_client(app) as anna:
        await login(anna, "anna", password)
        r = await create(anna, login="petr", name="Пётр")
        assert r.status_code == 200
        # себя отключить или понизить нельзя
        await anna.post(f"/operators/{op.id}/active", data={"active": "0"})
        await anna.post(f"/operators/{op.id}/role", data={"role": "operator"})
        me = await db.get_operator(op.id)
        assert me.is_active and me.role == "admin"
    assert (await db.get_operator_by_login("petr")).created_by == "anna"


# --- отключение и пароли ---------------------------------------------------------


async def test_deactivation_ends_session(app, client, db):
    await login(client)
    password = extract_password((await create(client)).text)
    op = await db.get_operator_by_login("anna")

    async with new_client(app) as anna:
        await login(anna, "anna", password)
        assert (await anna.get("/tickets")).status_code == 200

        await client.post(f"/operators/{op.id}/active", data={"active": "0"})
        r = await anna.get("/tickets")
        assert r.status_code == 303 and r.headers["location"] == "/login"
        assert "Сессия завершена" in (await anna.get("/login")).text

        r = await anna.post("/login", data={"username": "anna", "password": password})
        assert "отключена" in (await anna.get("/login")).text

        await client.post(f"/operators/{op.id}/active", data={"active": "1"})
        await login(anna, "anna", password)


async def test_password_reset_invalidates_old_password(app, client, db):
    await login(client)
    old = extract_password((await create(client)).text)
    op = await db.get_operator_by_login("anna")

    async with new_client(app) as anna:
        await login(anna, "anna", old)
        r = await client.post(f"/operators/{op.id}/password")
        new = extract_password(r.text)
        assert new != old and "Новый пароль для «Анна Смирнова»" in r.text

        assert (await anna.get("/")).status_code == 303  # старая сессия закрыта
        await anna.post("/login", data={"username": "anna", "password": old})
        assert (await anna.get("/")).status_code == 303
        await login(anna, "anna", new)


async def test_change_own_password(app, client, db):
    await login(client)
    old = extract_password((await create(client)).text)

    async with new_client(app) as anna, new_client(app) as phone:
        await login(anna, "anna", old)
        await login(phone, "anna", old)

        await anna.post("/account/password", data={"current": "wrong", "new": "n" * 8, "repeat": "n" * 8})
        assert "Текущий пароль указан неверно" in (await anna.get("/account")).text
        await anna.post("/account/password", data={"current": old, "new": "n" * 8, "repeat": "m" * 8})
        assert "не совпадают" in (await anna.get("/account")).text

        await anna.post("/account/password", data={"current": old, "new": "new-pass-1", "repeat": "new-pass-1"})
        r = await anna.get("/account")
        assert r.status_code == 200 and "Пароль изменён" in r.text  # эта сессия жива
        assert (await phone.get("/")).status_code == 303  # другое устройство — нет
        await login(phone, "anna", "new-pass-1")


async def change_builtin(client, **data):
    form = {"login": "admin", "current": "secret", "new": "", "repeat": ""}
    form.update(data)
    await client.post("/account/builtin", data=form)
    return (await client.get("/account")).text


async def test_builtin_admin_changes_login_and_password(app, client, db):
    await login(client)
    ticket = await make_ticket(db)
    await client.post(f"/tickets/{ticket.id}/reply", data={"text": "ответ под старым логином"})

    async with new_client(app) as laptop:
        await login(laptop)
        page = await change_builtin(client, login="Boss", new="new-secret-1", repeat="new-secret-1")
        assert "логин теперь «boss», пароль изменён" in page
        assert 'value="boss"' in page

        assert (await client.get("/")).status_code == 200  # текущая сессия жива
        assert (await laptop.get("/")).status_code == 303  # другие устройства — нет

        # старые логин и пароль больше не работают
        await laptop.post("/login", data={"username": "admin", "password": "secret"})
        assert (await laptop.get("/")).status_code == 303
        await laptop.post("/login", data={"username": "boss", "password": "secret"})
        assert (await laptop.get("/")).status_code == 303
        await login(laptop, "boss", "new-secret-1")

    # ответ, отправленный под старым логином, всё ещё подписан администратором
    r = await client.get(f"/tickets/{ticket.id}")
    assert "Администратор ·" in r.text
    r = await client.get("/")
    assert "boss" in r.text and "Вы за 30 дней" in r.text


async def test_builtin_change_only_password_keeps_login(client):
    await login(client)
    page = await change_builtin(client, new="new-secret-1", repeat="new-secret-1")
    assert "Готово: пароль изменён" in page
    await client.post("/logout")
    await login(client, "admin", "new-secret-1")


async def test_builtin_change_validation(client, db):
    await login(client)
    await create(client)  # оператор anna
    assert "Текущий пароль указан неверно" in await change_builtin(client, login="boss", current="wrong")
    assert "уже занят оператором" in await change_builtin(client, login="anna")
    assert "Логин: 3–32 символа" in await change_builtin(client, login="b")
    assert "не совпадают" in await change_builtin(client, new="aaaaaaaa", repeat="bbbbbbbb")
    assert "Укажите новый логин или новый пароль" in await change_builtin(client)
    assert await db.get_setting("builtin_admin") is None
    await client.post("/logout")
    await login(client)  # ничего не изменилось


async def test_old_builtin_logins_reserved(client):
    await login(client)
    await change_builtin(client, login="boss", new="new-secret-1", repeat="new-secret-1")
    for taken in ("admin", "boss"):
        r = await create(client, login=taken)
        assert r.status_code == 400 and "занят главным администратором" in r.text


async def test_operators_cannot_change_builtin(app, client):
    await login(client)
    password = extract_password((await create(client)).text)
    async with new_client(app) as anna:
        await login(anna, "anna", password)
        r = await anna.post("/account/builtin", data={"login": "x", "current": "secret"})
        assert r.status_code == 403


async def test_env_password_change_restores_access(client, settings, db, bot, dp):
    """Забыли пароль — новый ADMIN_PASSWORD в окружении возвращает вход по переменным."""
    from app.web.app import create_app

    await login(client)
    await change_builtin(client, login="boss", new="forgotten-1", repeat="forgotten-1")

    settings.admin_password = "rotated-pass"
    async with new_client(create_app(db, bot, settings, dp=dp)) as c2:
        c2.cookies = client.cookies
        assert (await c2.get("/")).status_code == 303  # старые сессии завершены
        await c2.post("/login", data={"username": "boss", "password": "forgotten-1"})
        assert (await c2.get("/")).status_code == 303
        await login(c2, "admin", "rotated-pass")


async def test_error_pages_are_html(client):
    await login(client)
    r = await client.get("/no-such-page")
    assert r.status_code == 404 and "Страница не найдена" in r.text and "Главная" in r.text
    r = await client.get("/api/tickets/999/messages")
    assert r.status_code == 404 and r.json() == {"detail": "Заявка не найдена"}
