"""Учётные записи операторов: хеширование паролей, генерация, проверка логинов."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

# PBKDF2-HMAC-SHA256, число итераций — по рекомендации OWASP.
# Значение хранится в самом хеше, поэтому его можно повышать без миграции.
PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128

ROLES = {"operator": "Оператор", "admin": "Администратор"}

LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
# Без похожих символов (0/O, 1/l/I), чтобы пароль легко было продиктовать
PASSWORD_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = PBKDF2_ITERATIONS
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(actual, _unb64(digest))
    except (ValueError, TypeError):
        return False


# Хеш для проверки при несуществующем логине: время ответа не выдаёт,
# есть ли такой оператор
_DUMMY_HASH: str | None = None


def verify_dummy(password: str) -> None:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_hex(8))
    verify_password(password, _DUMMY_HASH)


def generate_password(length: int = 12) -> str:
    while True:
        pwd = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))
        # хотя бы одна цифра, строчная и заглавная буква
        if any(c.isdigit() for c in pwd) and any(c.islower() for c in pwd) and any(c.isupper() for c in pwd):
            return pwd


def normalize_login(login: str) -> str:
    return login.strip().lower()


def validate_login(login: str) -> str | None:
    if not LOGIN_RE.match(login):
        return "Логин: 3–32 символа, латинские буквы, цифры, «.», «_» или «-», начинается с буквы или цифры"
    return None


def validate_password(password: str) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Пароль должен быть не короче {MIN_PASSWORD_LENGTH} символов"
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Пароль должен быть не длиннее {MAX_PASSWORD_LENGTH} символов"
    return None


def session_fingerprint(secret: str, value: str) -> str:
    """Отпечаток пароля для сессии: смена пароля разлогинивает все устройства."""
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()[:24]


@dataclass
class Principal:
    """Вошедший в панель пользователь."""

    login: str
    name: str
    role: str
    operator_id: int | None = None  # None — главный администратор из настроек

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def builtin(self) -> bool:
        return self.operator_id is None
