"""Одноразовые ссылки доступа к приватному навыку «раз два» (Диалоги).

Внутренний веб-API консоли dialogs.yandex.ru (реверс app.js dev-console,
проверен живым тестом 2026-12-13 с куками владельца из CONF_YA_COOKIES):

1) GET  https://dialogs.yandex.ru/developer/skills/<skill_id>/sharing
   (Cookie: ya_cookies) → в шеле HTML «secretkey» — CSRF-токен консоли
   (если сессия невалидна, у шела нет «displayName» → куки протухли);
2) POST https://dialogs.yandex.ru/developer/app-store-api/apps/<skill_id>/shares/link
   ?channel=aliceSkill, заголовки Cookie + x-csrf-token: <secretkey>
   → 200 {"result": "<key>"};
3) ссылка https://dialogs.yandex.ru/share?key=<key> — ОДНОРАЗОВАЯ: первый
   переход даёт доступ к приватному навыку, потом ключ гаснет (есть лимит
   активных ключей — ошибка «share-limit-exceed» в консоли).

users-list: GET .../app-store-api/apps/<skill_id>/shares/users-list
?channel=aliceSkill → {"result": {"users": [{uid, login}], "can_be_shared"}}.

Куки берутся из конфига моста (страница Cookies) — это должна быть сессия
АККАУНТА АВТОРА навыка: чужой аккаунт приватный навык расшарить не может.
Пользователям моста ссылку выдаёт автор (t.me/yandex_bridge).
Кнопка на /razdva (phrases._handle_razdva_share) использует generate_share_link.
"""
from __future__ import annotations

import json
import logging
import re

import aiohttp

LOGGER = logging.getLogger(__name__)

_DIALOGS = "https://dialogs.yandex.ru"
_SKILL_PAGE_URL = _DIALOGS + "/developer/skills/{skill_id}/sharing"
_API_BASE = _DIALOGS + "/developer/app-store-api"
_SHARE_URL = "https://dialogs.yandex.ru/share?key={key}"
_CHANNEL = "aliceSkill"  # channel-enum dev-console для Alice-навыков
_TIMEOUT = aiohttp.ClientTimeout(total=15)
_UA = "Mozilla/5.0 (X11; Linux x86_64) ma_client-yandex-bridge"
_SECRETKEY_RE = re.compile(r'"secretkey":"([^"]+)"')

class DialogsShareError(RuntimeError):
    """Ошибка генерации/чтения ссылки доступа (текст для страницы /razdva)."""


def cookies_of(ctx) -> str:
    """Куки для Диалогов из конфига моста (provider.ya_cookies_raw → ya_cookies →
    ctx._ya_cookies_raw sim, как alice_say._cookies).

    Для генерации ссылок доступа это должна быть сессия аккаунта АВТОРА
    навыка — чужой аккаунт приватный навык расшарить не может.
    """
    provider = getattr(ctx, "provider", None)
    for getter in (
        getattr(provider, "ya_cookies_raw", None),
        getattr(provider, "ya_cookies", None),
    ):
        if callable(getter):
            try:
                raw = str(getter() or "").strip()
            except Exception:  # noqa: BLE001
                raw = ""
            if raw:
                return raw
    raw = str(getattr(ctx, "_ya_cookies_raw", "") or "").strip()
    if raw:
        return raw
    raise DialogsShareError(
        "куки не заданы — на странице Cookies войди с аккаунта автора навыка "
        "(обычному пользователю ссылку выдаёт автор: t.me/yandex_bridge)"
    )


def extract_secretkey(html: str) -> str:
    """CSRF-токен консоли («secretkey») из шела страницы навыка."""
    m = _SECRETKEY_RE.search(html or "")
    if not m:
        raise DialogsShareError("консоль не отдала secretkey — куки протухли?")
    return m.group(1)


def parse_share_key(body: str) -> str:
    """Тело ответа shares/link → ключ ссылки (JSON {"result": "<key>"})."""
    try:
        data = json.loads(body or "")
    except ValueError as exc:
        raise DialogsShareError(f"неожиданный ответ Диалогов: {(body or '')[:80]}") from exc
    key = str(data.get("result") or "") if isinstance(data, dict) else ""
    if not key:
        raise DialogsShareError("Диалоги не вернули ключ ссылки")
    return key


def share_url(key: str) -> str:
    """Одноразовая ссылка доступа из ключа."""
    return _SHARE_URL.format(key=key)


_ACCOUNT_RE = re.compile(r'"displayName":"([^"]+)"')


async def share_link_with_account(ctx, skill_id: str) -> tuple[str, str]:
    """Одноразовая ссылка + имя аккаунта (displayName владельца кук).

    Имя аккаунта показываем на /razdva вместо списка чужих доступов —
    страницу users-list (с другими пользователями) пользователь не видит.
    """
    cookies = cookies_of(ctx)
    skill_id = (skill_id or "").strip()
    if not skill_id:
        raise DialogsShareError("не задан ID навыка (поле на этой странице)")
    async with aiohttp.ClientSession(timeout=_TIMEOUT) as s:
        async with s.get(
            _SKILL_PAGE_URL.format(skill_id=skill_id),
            headers={"Cookie": cookies, "User-Agent": _UA},
        ) as r:
            page = await r.text()
        m = _ACCOUNT_RE.search(page)
        if not m:
            raise DialogsShareError(
                "куки протухли — обнови их на странице Cookies "
                "(сессия аккаунта автора навыка)"
            )
        secret = extract_secretkey(page)
        account = m.group(1)
        async with s.post(
            f"{_API_BASE}/apps/{skill_id}/shares/link",
            params={"channel": _CHANNEL},
            headers={
                "Cookie": cookies,
                "x-csrf-token": secret,
                "Accept": "application/json",
                "User-Agent": _UA,
            },
        ) as r:
            body = await r.text()
            if r.status != 200:
                raise DialogsShareError(f"Диалоги: HTTP {r.status} на генерацию ссылки")
    return share_url(parse_share_key(body)), account


async def generate_share_link(ctx, skill_id: str) -> str:
    """Одноразовая ссылка доступа к навыку (dialogs.yandex.ru/share?key=…)."""
    url, _ = await share_link_with_account(ctx, skill_id)
    return url


async def users_list(ctx, skill_id: str) -> dict:
    """Текущий доступ к навыку: {"users": [{uid, login}], "can_be_shared": bool}.

    НА СТРАНИЦЕ /razdva НЕ ИСПОЛЬЗУЕТСЯ: список чужих доступов пользователю
    не показываем (решение владельца 2026-12-13) — там только аккаунт автора.
    Оставлено как клиент API (на будущее: отзыв доступа DELETE shares/users)."""
    cookies = cookies_of(ctx)
    skill_id = (skill_id or "").strip()
    if not skill_id:
        raise DialogsShareError("не задан ID навыка (поле на этой странице)")
    async with aiohttp.ClientSession(timeout=_TIMEOUT) as s:
        async with s.get(
            f"{_API_BASE}/apps/{skill_id}/shares/users-list",
            params={"channel": _CHANNEL},
            headers={"Cookie": cookies, "Accept": "application/json", "User-Agent": _UA},
        ) as r:
            body = await r.text()
            if r.status != 200:
                raise DialogsShareError(f"Диалоги: HTTP {r.status} на список доступа")
    try:
        result = (json.loads(body) or {}).get("result") or {}
    except ValueError as exc:
        raise DialogsShareError("неожиданный ответ Диалогов (users-list)") from exc
    return {
        "users": [
            {"uid": str(u.get("uid") or ""), "login": str(u.get("login") or "")}
            for u in (result.get("users") or [])
            if isinstance(u, dict)
        ],
        "can_be_shared": bool(result.get("can_be_shared", True)),
    }