"""Вход в Яндекс «кодом с телефона» — страница /ya_cookies (:8888).

Порт YandexQrLogin sa_client v1.16 (реверс passport.yandex.ru/pwl-yandex,
шаги 1-6 проверены вживую curl'ом до check-push-code):

  1) GET  /auth                                                → куки сессии + CSRF__ из html
  2) POST /pwl-yandex/api/passport/track/create                → track_id
  3) POST /pwl-yandex/api/passport/auth/multistep_start {track_id, login} → НОВЫЙ track_id
  4) POST /pwl-yandex/api/passport/js_fingerprint {track_id, js_fingerprint}
  5) POST /pwl-yandex/api/passport/auth/challenge_send_push {track_id}
       → телефон (приложение Яндекс / Yandex ID) показывает Confirmation code
  6) POST /pwl-yandex/api/passport/auth/check-push-code {track_id, code}   → {} = код верный
  7) POST /pwl-yandex/api/passport/auth/multi-step-commit-push-code {track_id, code}
       → авторизация; куки сессии прилетают в Set-Cookie (и в cookie jar).

Куки сохраняются в конфиг провайдера (CONF_YA_COOKIES) через колбэк
save_cookies — сразу, без рестарта моста.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote_plus

import aiohttp

PASSPORT = "https://passport.yandex.ru"
API = PASSPORT + "/pwl-yandex/api/passport"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Анти-бот фингерпринт (произвольный хэш; шаг 4 passport только логирует)
JS_FINGERPRINT = "8f14e45fceea167a5a36dedd4bea2543"

# Куки аккаунта Яндекса, нужные для облачных сценариев УДЯ (PageYaCookies.NEEDED).
# Метрика (_ym_*), gdpr, bh, yabs-sid и пр. в авторизации не участвуют.
NEEDED_COOKIES: tuple[str, ...] = (
    "Session_id",
    "sessionid2",
    "yandex_login",
    "yandexuid",
    "i",
    "yp",
    "sessar",
    "L",
    "yuidss",
    "ymex",
)

# Минимум для озвучки Алисой (YandexAliceSay sa_client: авторизация m/-API —
# Session_id + csrf; изменение сценариев УДЯ требует и yandexuid).
REQUIRED_COOKIES: tuple[str, ...] = ("Session_id", "sessionid2", "yandexuid")


def missing_required_cookies(cookie_header: str | None) -> list[str]:
    """Обязательные куки, которых нет в строке (в порядке REQUIRED_COOKIES)."""
    present = {
        pair.split("=", 1)[0].strip().lower()
        for pair in (cookie_header or "").split(";")
        if "=" in pair
    }
    return [n for n in REQUIRED_COOKIES if n.lower() not in present]

POST_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": PASSPORT,
    "Referer": PASSPORT + "/auth",
    "Content-Type": "application/x-www-form-urlencoded",
}


# ---------------------------------------------------------------- pure helpers


def merge_cookie(current: str, set_cookie_header: str | None) -> str:
    """Добавить куку из заголовка Set-Cookie («name=value; Path=/; …»)."""
    if not set_cookie_header:
        return current
    eq = set_cookie_header.find("=")
    if eq <= 0:
        return current
    name = set_cookie_header[:eq].strip()
    value = set_cookie_header[eq + 1 :]
    semi = value.find(";")
    if semi >= 0:
        value = value[:semi]
    value = value.strip()
    if not any(n.lower() == name.lower() for n in NEEDED_COOKIES):
        return current
    if f"{name}=" in current:
        return current
    return f"{name}={value}" if not current else f"{current}; {name}={value}"


def has_session_cookies(cookies_header: str | None) -> bool:
    """Есть ли Session_id в строке кук (признак успешного логина)."""
    return bool(cookies_header) and "Session_id" in cookies_header


def collect_needed(cookies: list[tuple[str, str, str]]) -> str:
    """«name=value; …» из пар (name, value, domain) — только NEEDED и yandex-домен."""
    parts: list[str] = []
    for name, value, domain in cookies:
        if not any(n.lower() == name.lower() for n in NEEDED_COOKIES):
            continue
        if "yandex" not in (domain or ""):
            continue
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def cookie_names(cookie_header: str | None) -> str:
    """Имена кук из сохранённой строки (для статуса страницы)."""
    out: list[str] = []
    for pair in (cookie_header or "").split(";"):
        name = pair.split("=", 1)[0].strip() if "=" in pair else pair.strip()
        if not name or name == "---":
            continue
        out.append(name)
    return ", ".join(out) if out else "?"


def login_from_cookies(cookie_header: str | None) -> str:
    """Логин из куки yandex_login (префилл поля «Логин Яндекса»)."""
    for pair in (cookie_header or "").split(";"):
        eq = pair.find("=")
        if eq > 0 and pair[:eq].strip().lower() == "yandex_login":
            return pair[eq + 1 :].strip()
    return ""


def extract_cookies(raw: str | None) -> str:
    """Нужные куки из вставки любого вида (PageYaCookies.extractCookies).

    Понимает: таблицу devtools (строки «имя TAB значение TAB домен…»),
    заголовок Cookie («имя=значение; имя2=значение2»), пары имя=значение
    по строкам — в любой последовательности. Возвращает «name=value; …»
    только из NEEDED_COOKIES (в их порядке); '' — если ни одной не найдено.
    Явная Cookie-строка (заголовок «Cookie: …» или «n=v; n=v; …» ≥3 пар)
    сохраняется ЦЕЛИКОМ: антифрод Quasar смотрит весь набор кук
    (yc/ys/i/spravka/…), фильтрация до NEEDED ломает мутации (403 Forbidden).
    """
    if not raw or not raw.strip():
        return ""
    found: dict[str, str] = {}
    all_pairs: dict[str, str] = {}
    explicit_cookie_string = False
    for line in raw.splitlines():
        line = line.strip()
        # заголовок целиком («Cookie: имя=значение; …») → срезать имя заголовка
        if line.lower().startswith("cookie:"):
            line = line[7:].strip()
            explicit_cookie_string = True
        if "\t" in line:  # devtools-таблица: имя TAB значение TAB…
            fields = line.split("\t")
            pairs = (
                [f"{fields[0].strip()}={fields[1].strip()}"]
                if len(fields) >= 2
                else [line]
            )
        else:
            pairs = line.split(";")
            # табы потерялись при копировании (отрисованная таблица/чат):
            # строка «Session_id 3:17969… .yandex.ru …» без «=» — парсим
            # по пробелам: имя = первый токен, значение = второй
            eq = line.find("=")
            if " " in line and (eq < 0 or " " in line[:eq]):
                tokens = line.split()
                if len(tokens) >= 2:
                    pairs = [f"{tokens[0]}={tokens[1]}"]
            elif len(pairs) >= 3:
                explicit_cookie_string = True  # «n=v; n=v; n=v» — явная строка
        for pair in pairs:
            eq = pair.find("=")
            if eq <= 0:
                continue
            name = pair[:eq].strip()
            value = pair[eq + 1 :].strip()
            if not value:
                continue
            if name not in all_pairs:
                all_pairs[name] = value
            for needed in NEEDED_COOKIES:
                if needed.lower() == name.lower() and needed not in found:
                    found[needed] = value
    if explicit_cookie_string and len(all_pairs) >= 3:
        # полная Cookie-строка — сохраняем весь набор (антифрод Quasar)
        return "; ".join(f"{n}={v}" for n, v in all_pairs.items())
    return "; ".join(f"{n}={found[n]}" for n in NEEDED_COOKIES if n in found)


def extract_csrf(html: str | None) -> str:
    """CSRF__ = "…" из html страницы /auth."""
    if not html:
        return ""
    marker = 'CSRF__ = "'
    i = html.find(marker)
    if i < 0:
        return ""
    j = html.find('"', i + len(marker))
    return html[i + len(marker) : j] if j >= 0 else ""


def _json_body(text: str) -> dict[str, Any]:
    """JSON-объект из ответа passport (битое тело → {})."""
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _json_field(text: str, key: str) -> str:
    """Значение строкового поля из json-ответа (или '')."""
    value = _json_body(text).get(key)
    return value if isinstance(value, str) else ""


# ------------------------------------------------------------------- the flow


class YaPhoneLogin:
    """Живой флоу входа по коду с телефона (один экземпляр на мост).

    Транспорт (_get_auth/_post_raw/_jar_cookies) вынесен в методы — тесты
    подменяют их, не поднимая сеть. _post_raw возвращает (status, text,
    set_cookie_headers) вместо aiohttp-объектов.
    """

    def __init__(
        self, save_cookies: Callable[[str], Awaitable[None]] | None = None
    ) -> None:
        self._save_cookies = save_cookies
        self._session: aiohttp.ClientSession | None = None
        self.login = ""
        self.track_id = ""
        self.csrf = ""
        self.started_at = 0.0
        self.cookies = ""
        self.cookies_saved = False
        self.last_status = "не запускался"

    # ---------------------------------------------------------------- transport

    def _make_session(self) -> aiohttp.ClientSession:
        """Свежая сессия паспорта (jar с куками), как новый CookieManager в java."""
        old = self._session
        if old and not old.closed:
            try:  # close() — корутина: закрываем фоновым таском
                asyncio.get_running_loop().create_task(old.close())
            except RuntimeError:
                pass  # нет живого цикла (тесты со стабами) — отдаём GC
        timeout = aiohttp.ClientTimeout(total=15)
        jar = aiohttp.CookieJar()
        self._session = aiohttp.ClientSession(cookie_jar=jar, timeout=timeout)
        return self._session

    async def _get_auth(self) -> str:
        """Шаг 1: GET /auth — html страницы (куки остаются в jar)."""
        session = self._session or self._make_session()
        async with session.get(
            PASSPORT + "/auth", headers={"User-Agent": UA}
        ) as resp:
            return await resp.text()

    async def _post_raw(
        self, url: str, form_pairs: list[tuple[str, str]]
    ) -> tuple[int, str, list[str]]:
        """POST form-encoded с обязательными заголовками (паритет postRaw java)."""
        session = self._session or self._make_session()
        body = "&".join(f"{k}={v}" for k, v in form_pairs)
        headers = dict(POST_HEADERS)
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        async with session.post(url, data=body, headers=headers) as resp:
            text = await resp.text()
            return resp.status, text, resp.headers.getall("Set-Cookie", [])

    def _jar_cookies(self) -> list[tuple[str, str, str]]:
        """Куки из jar: (name, value, domain)."""
        out: list[tuple[str, str, str]] = []
        if not self._session:
            return out
        for morsel in self._session.cookie_jar:
            out.append((morsel.key, morsel.value, morsel.get("domain", "")))
        return out

    # -------------------------------------------------------------- start (1-5)

    async def start(self, login: str) -> None:
        """Шаги 1-5: fresh-сессия паспорта + трек + пуш кода на телефон."""
        self.cookies_saved = False
        self.cookies = ""
        self.login = (login or "").strip()
        if not self.login:
            self.last_status = "укажите логин Яндекса"
            return
        try:
            self._make_session()
            # 1) страница логина: куки + CSRF__
            html = await self._get_auth()
            self.csrf = extract_csrf(html)
            if not self.csrf:
                self.last_status = (
                    "passport не отдал CSRF (капча?) — попробуйте позже"
                )
                return
            # 2) трек
            _, body, _ = await self._post_raw(
                f"{API}/track/create",
                [
                    ("display_language", "ru"),
                    ("language", "ru"),
                    ("country", "ru"),
                    ("retpath", PASSPORT),
                ],
            )
            self.track_id = _json_field(body, "id")
            # 3) начало входа с логином (трек подменяется новым id)
            _, body, _ = await self._post_raw(
                f"{API}/auth/multistep_start",
                [("track_id", self.track_id), ("login", quote_plus(self.login))],
            )
            self.track_id = _json_field(body, "track_id") or self.track_id
            # 4) анти-бот фингерпринт (произвольный хэш)
            await self._post_raw(
                f"{API}/js_fingerprint",
                [("track_id", self.track_id), ("js_fingerprint", JS_FINGERPRINT)],
            )
            # 5) пуш на телефон
            _, push_body, _ = await self._post_raw(
                f"{API}/auth/challenge_send_push",
                [("track_id", self.track_id)],
            )
            self.started_at = time.time()
            self.last_status = (
                "запрос отправлен: на телефоне (Yandex ID / приложение Яндекса) "
                "появится код подтверждения — введите его в поле ниже "
                "(код живёт несколько минут)"
            )
            if not self.track_id:
                self.last_status = (
                    f"passport не выдал track_id (create: {push_body[:120]!r}) "
                    "— попробуйте позже"
                )
        except Exception as exc:  # noqa: BLE001
            self.last_status = f"ошибка запуска: {exc}"

    # ------------------------------------------------------- code submit (6-7)

    async def submit_code(self, code: str) -> str:
        """Шаги 6-7: проверка кода + коммит → куки. Возвращает текст статуса."""
        code = "".join((code or "").split())
        if not code:
            self.last_status = "введите код с телефона"
            return self.last_status
        if not self.track_id:
            self.last_status = "сначала отправьте запрос на телефон"
            return self.last_status
        try:
            # 6) проверка кода
            _, body, _ = await self._post_raw(
                f"{API}/auth/check-push-code",
                [("track_id", self.track_id), ("code", quote_plus(code))],
            )
            if "errors" in _json_body(body):
                self.last_status = (
                    f"код не принят: {body[:200]} — если код верный, но старый: "
                    "запросите новый (кнопка выше)"
                )
                return self.last_status
            # 7) коммит авторизации
            _, body, set_cookies = await self._post_raw(
                f"{API}/auth/multi-step-commit-push-code",
                [("track_id", self.track_id), ("code", quote_plus(code))],
            )
            collected = collect_needed(self._jar_cookies())
            for sc in set_cookies:
                collected = merge_cookie(collected, sc)
            if has_session_cookies(collected):
                self.cookies = collected
                self.cookies_saved = True
                self.last_status = (
                    "ГОТОВО: cookies Яндекса получены автоматически "
                    f"({cookie_names(collected)}) — озвучка голосом Алисы активна"
                )
                if self._save_cookies:
                    await self._save_cookies(collected)
            else:
                self.last_status = (
                    "код принят, но коммит не отдал куки сессии "
                    f"(ответ: {body[:120]}; set-cookie: {len(set_cookies)} шт)"
                )
            return self.last_status
        except Exception as exc:  # noqa: BLE001
            self.last_status = f"ошибка ввода кода: {exc}"
            return self.last_status

    # -------------------------------------------------------------------- page

    def age_seconds(self) -> int:
        """Возраст флоу (для страницы)."""
        return int(time.time() - self.started_at) if self.started_at else 0

    def status_for_page(self) -> str:
        """Краткий статус для страницы /ya_cookies."""
        if not self.started_at:
            return self.last_status
        return (
            f"{self.last_status} (логин: {self.login}, "
            f"{self.age_seconds()} сек назад)"
        )
