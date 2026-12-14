"""Тесты ya_login — «Войти по коду с телефона» (порт YandexQrLogin sa_client).

Сеть не поднимается: транспорт (_get_auth/_post_raw/_jar_cookies) подменяется
стабами. Проверяется конвейер шагов 1-7 (порядок passport-endpoint'ов, парсинг
CSRF/track_id, фильтрация нужных кук, сохранение через колбэк) и pure-хелперы.
Запуск: python3 tests/test_ya_login.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))  # from config import ... в ya_login.py (standalone)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ya_login = _load("ya_login")


AUTH_HTML = '''<html><script>
  CSRF__ = "tok123";
</script></html>'''


class _FakeLogin(ya_login.YaPhoneLogin):
    """YaPhoneLogin с подменённым транспортом (ответы по скрипту)."""

    def __init__(self, script, jar=None, save=None, html: str = AUTH_HTML) -> None:
        super().__init__(save_cookies=save)
        self.script = list(script)  # ответы _post_raw по порядку
        self.html = html
        self.jar = list(jar or [])  # (name, value, domain)
        self.calls: list[tuple[str, list[tuple[str, str]]]] = []

    def _make_session(self):
        # транспорт заменён стабами — реальная aiohttp-сессия не нужна
        self._session = object()
        return self._session

    async def _get_auth(self) -> str:
        return self.html

    async def _post_raw(self, url, form_pairs):
        self.calls.append((url, list(form_pairs)))
        return self.script.pop(0)

    def _jar_cookies(self):
        return list(self.jar)


def _run(coro):
    return asyncio.run(coro)


# --- pure helpers -------------------------------------------------------------


def test_merge_cookie() -> None:
    """merge_cookie: только NEEDED, без дублей, хвост Set-Cookie отрезается."""
    assert ya_login.merge_cookie("", "Session_id=s1; Path=/; Domain=.yandex.ru") == (
        "Session_id=s1"
    )
    assert (
        ya_login.merge_cookie("Session_id=s1", "sessionid2=s2; Path=/")
        == "Session_id=s1; sessionid2=s2"
    )
    assert ya_login.merge_cookie("Session_id=s1", "Session_id=s9") == "Session_id=s1"
    assert ya_login.merge_cookie("", "_ym_uid=x; Path=/") == ""
    assert ya_login.merge_cookie("", "") == ""
    assert ya_login.merge_cookie("", "garbage") == ""
    assert (
        ya_login.merge_cookie("", "yandex_login=user") == "yandex_login=user"
    )


def test_has_session_and_names_and_login() -> None:
    """has_session_cookies / cookie_names / login_from_cookies."""
    raw = "Session_id=a; sessionid2=b; yandex_login=user; yandexuid=1"
    assert ya_login.has_session_cookies(raw)
    assert not ya_login.has_session_cookies("")
    assert ya_login.cookie_names(raw) == (
        "Session_id, sessionid2, yandex_login, yandexuid"
    )
    assert ya_login.cookie_names("") == "?"
    assert ya_login.cookie_names("---") == "?"
    assert ya_login.login_from_cookies(raw) == "user"
    assert ya_login.login_from_cookies("Session_id=a") == ""


def test_collect_needed() -> None:
    """collect_needed: только нужные имена и только yandex-домены."""
    got = ya_login.collect_needed(
        [
            ("Session_id", "s1", ".yandex.ru"),
            ("_ym_uid", "m1", ".yandex.ru"),
            ("i", "i1", ".yandex.com"),
            ("sessionid2", "s2", "other.org"),
        ]
    )
    assert got == "Session_id=s1; i=i1"


def test_extract_csrf() -> None:
    """CSRF__ = "…" из html /auth."""
    assert ya_login.extract_csrf(AUTH_HTML) == "tok123"
    assert ya_login.extract_csrf("no csrf here") == ""
    assert ya_login.extract_csrf(None) == ""


# --- шаги 1-5: start ----------------------------------------------------------


def test_start_happy_path() -> None:
    """start: GET /auth → create → multistep (новый track) → fingerprint → push."""
    flow = _FakeLogin(
        script=[
            (200, '{"id":"t1"}', []),
            (200, '{"track_id":"t2"}', []),
            (200, "{}", []),
            (200, '{"status":"ok"}', []),
        ]
    )
    _run(flow.start(" user "))
    assert flow.login == "user"
    assert flow.csrf == "tok123"
    assert flow.track_id == "t2", "трек подменяется новым id из multistep_start"
    assert flow.started_at > 0
    assert "запрос отправлен" in flow.last_status
    urls = [u for u, _ in flow.calls]
    assert urls == [
        ya_login.API + "/track/create",
        ya_login.API + "/auth/multistep_start",
        ya_login.API + "/js_fingerprint",
        ya_login.API + "/auth/challenge_send_push",
    ]
    # логин в multistep_start — urlencoded, track_id из шага 2
    assert flow.calls[1][1] == [("track_id", "t1"), ("login", "user")]
    assert "retpath" in dict(flow.calls[0][1])
    assert dict(flow.calls[2][1])["js_fingerprint"] == ya_login.JS_FINGERPRINT


def test_start_no_csrf() -> None:
    """Без CSRF (капча) — стоп до passport-endpoint'ов."""
    flow = _FakeLogin(script=[], html="<html>captcha</html>")
    _run(flow.start("user"))
    assert flow.calls == []
    assert "CSRF" in flow.last_status
    assert flow.track_id == ""


def test_start_empty_login() -> None:
    """Пустой логин — запрос не отправляется."""
    flow = _FakeLogin(script=[])
    _run(flow.start("   "))
    assert flow.calls == []
    assert flow.last_status == "укажите логин Яндекса"


def test_start_no_track_id() -> None:
    """passport не выдал track_id — внятный статус с телом ответа."""
    flow = _FakeLogin(
        script=[
            (200, "{}", []),
            (200, "{}", []),
            (200, "{}", []),
            (200, "{}", []),
        ]
    )
    _run(flow.start("user"))
    assert flow.track_id == ""
    assert "track_id" in flow.last_status


def test_start_transport_error() -> None:
    """Сетевая ошибка не роняет флоу — статус «ошибка запуска»."""

    class _Broken(_FakeLogin):
        async def _get_auth(self):
            raise OSError("boom")

    flow = _Broken(script=[])
    _run(flow.start("user"))
    assert "ошибка запуска" in flow.last_status


# --- шаги 6-7: submit_code ----------------------------------------------------


def test_submit_code_wrong_code() -> None:
    """check-push-code с errors — код не принят, коммита нет."""
    flow = _FakeLogin(
        script=[(200, '{"errors":["code.not_found"]}', [])],
    )
    flow.track_id = "t2"
    status = _run(flow.submit_code("477 515"))
    assert status == flow.last_status
    assert "код не принят" in status and "запросите новый" in status
    assert len(flow.calls) == 1, "после errors коммита не будет"
    assert flow.calls[0][0].endswith("check-push-code")
    assert dict(flow.calls[0][1])["code"] == "477515", "пробелы вычищены"


def test_submit_code_success_saves_cookies() -> None:
    """Коммит: куки из jar + Set-Cookie, Session_id есть → сохранение колбэком."""
    saved: list[str] = []

    async def _save(cookies: str) -> None:
        saved.append(cookies)

    flow = _FakeLogin(
        script=[
            (200, "{}", []),  # check-push-code — код верный
            (200, "{}", [  # commit → Set-Cookie
                "Session_id=s1; Path=/; Domain=.yandex.ru; HttpOnly",
                "yandexuid=u9; Path=/; Domain=.yandex.ru",
                "_ym_uid=x; Path=/",  # метрика — должна отфильтроваться
            ]),
        ],
        jar=[
            ("i", "i_jar", ".yandex.ru"),
            ("Session_id", "s_jar", ".yandex.ru"),
            ("_ym_uid", "m1", ".yandex.ru"),
        ],
        save=_save,
    )
    flow.track_id = "t2"
    status = _run(flow.submit_code("477515"))
    assert "ГОТОВО" in status
    assert flow.cookies_saved
    # как в java: jar имеет приоритет, Set-Cookie — только недостающие имена
    assert "Session_id=s_jar" in flow.cookies, "Session_id из jar"
    assert "yandexuid=u9" in flow.cookies, "yandexuid довбит Set-Cookie"
    assert "i=i_jar" in flow.cookies, "кука из jar"
    assert "_ym_uid" not in flow.cookies, "метрика отфильтрована"
    assert flow.cookies.count("Session_id=") == 1, "без дублей (jar + header)"
    assert saved == [flow.cookies], "колбэк получил ровно строку кук"
    assert len(flow.calls) == 2
    assert flow.calls[1][0].endswith("multi-step-commit-push-code")


def test_submit_code_commit_without_session() -> None:
    """Коммит без Session_id — кук нет, сохранения нет."""
    saved: list[str] = []

    async def _save(cookies: str) -> None:
        saved.append(cookies)

    flow = _FakeLogin(
        script=[
            (200, "{}", []),
            (200, "{}", []),
        ],
        save=_save,
    )
    flow.track_id = "t2"
    status = _run(flow.submit_code("477515"))
    assert "не отдал куки сессии" in status
    assert not flow.cookies_saved
    assert saved == []


def test_submit_code_guards() -> None:
    """Пустой код и запуск без флоу — ранние выходы без запросов."""
    flow = _FakeLogin(script=[])
    assert _run(flow.submit_code("  ")) == "введите код с телефона"
    assert _run(flow.submit_code("123")) == "сначала отправьте запрос на телефон"
    assert flow.calls == []


def test_submit_code_transport_error() -> None:
    """Сетевая ошибка на проверке кода — статус «ошибка ввода кода»."""

    class _Broken(_FakeLogin):
        async def _post_raw(self, url, form_pairs):
            raise OSError("boom")

    flow = _Broken(script=[])
    flow.track_id = "t2"
    assert "ошибка ввода кода" in _run(flow.submit_code("123"))


# --- статус страницы ----------------------------------------------------------


def test_status_for_page() -> None:
    """status_for_page: до старта и после (логин + возраст)."""
    flow = _FakeLogin(script=[])
    assert flow.status_for_page() == "не запускался"
    flow.track_id = "t"
    flow.started_at = flow.started_at or 0
    import time

    flow.started_at = time.time() - 5
    flow.login = "user"
    page_status = flow.status_for_page()
    assert "логин: user" in page_status and " сек назад" in page_status


def test_extract_keeps_full_cookie_string() -> None:
    """Явная Cookie-строка сохраняется ЦЕЛИКОМ (yc/ys/spravka/… — антифрод-куки
    Quasar), не только NEEDED_COOKIES; таблица devtools — как раньше (только
    NEEDED)."""
    raw = (
        "Cookie: e-cookie-deprecation=1; sessar=1.2.a; Session_id=3:123.abc; "
        "sessionid2=3:123.fakesign000; yandex_login=novashki; yandexuid=946; "
        "yashr=964; yc=1600000000000"
    )
    out = ya_login.extract_cookies(raw)
    for piece in (
        "yc=1600000000000",
        "sessar=1.2.a",
        "yashr=964",
        "Session_id=3:123.abc",
        "sessionid2=3:123.fakesign000",
        "yandex_login=novashki",
    ):
        assert piece in out, piece
    # таблица devtools — прежнее поведение (только NEEDED_COOKIES)
    raw2 = "Session_id\t3:tab1\nsessionid2\t3:tab2\nyandexuid\t946"
    out2 = ya_login.extract_cookies(raw2)
    assert out2 == "Session_id=3:tab1; sessionid2=3:tab2; yandexuid=946"


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов ya_login (код с телефона) прошли")


if __name__ == "__main__":
    main()
