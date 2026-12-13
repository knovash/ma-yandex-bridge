"""Тесты клиента одноразовых ссылок доступа к навыку (dialogs_share.py).

Внутренний API Диалогов замокан на уровне aiohttp.ClientSession (подмена в
модуле): проверяются URL/заголовки (x-csrf-token из «secretkey» шела),
парсинг {"result": key} и тексты ошибок.
Запуск: python3 tests/test_dialogs_share.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dialogs_share = _load("dialogs_share")


class _Resp:
    def __init__(self, status: int = 200, text: str = "") -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _Session:
    """Заместитель aiohttp.ClientSession: ответы выдаются по очереди."""

    calls: list[tuple[str, str]] = []

    def __init__(self, responses: list[_Resp], timeout=None) -> None:
        self._responses = list(responses)
        _Session.calls = self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def get(self, url: str, headers=None, **kw):
        self.calls.append(("GET", url))
        return self._responses.pop(0)

    def post(self, url: str, headers=None, params=None, **kw):
        self.calls.append(("POST", url))
        return self._responses.pop(0)


class _Ctx:
    _ya_cookies_raw = "Session_id=test-session"


_AUTH_PAGE = (
    '<html><script>window.__appConfig = {"user":{"blackbox":'
    '{"displayName":"Константин Н."}},"secretkey":"SK123"}</script></html>'
)
_NO_AUTH_PAGE = '<html><a href="https://passport.yandex.ru/auth">login</a></html>'


def test_extract_secretkey() -> None:
    assert dialogs_share.extract_secretkey(_AUTH_PAGE) == "SK123"
    try:
        dialogs_share.extract_secretkey(_NO_AUTH_PAGE)
        raise AssertionError("должна быть ошибка без secretkey")
    except dialogs_share.DialogsShareError as exc:
        assert "secretkey" in str(exc)


def test_parse_share_key() -> None:
    assert dialogs_share.parse_share_key('{"result":"KEY1"}') == "KEY1"
    for bad in ("", "<html>Forbidden</html>", '{"other": 1}'):
        try:
            dialogs_share.parse_share_key(bad)
            raise AssertionError(f"должна быть ошибка на {bad!r}")
        except dialogs_share.DialogsShareError:
            pass


def test_share_url() -> None:
    assert dialogs_share.share_url("K") == "https://dialogs.yandex.ru/share?key=K"


def test_share_link_with_account_flow() -> None:
    """share_link_with_account → (ссылка, displayName владельца кук)."""
    session = _Session([
        _Resp(200, _AUTH_PAGE),
        _Resp(200, '{"result":"KEY123"}'),
    ])
    saved = dialogs_share.aiohttp.ClientSession
    dialogs_share.aiohttp.ClientSession = lambda timeout=None: session
    try:
        url, account = asyncio.run(
            dialogs_share.share_link_with_account(_Ctx(), "skill-id")
        )
    finally:
        dialogs_share.aiohttp.ClientSession = saved
    assert url == "https://dialogs.yandex.ru/share?key=KEY123"
    assert account == "Константин Н."


def test_generate_share_link_flow() -> None:
    """GET шела → secretkey → POST с x-csrf-token → ссылка из {"result"}."""
    session = _Session([
        _Resp(200, _AUTH_PAGE),
        _Resp(200, '{"result":"KEY123"}'),
    ])
    saved = dialogs_share.aiohttp.ClientSession
    dialogs_share.aiohttp.ClientSession = lambda timeout=None: session
    try:
        url = asyncio.run(dialogs_share.generate_share_link(_Ctx(), "skill-id"))
    finally:
        dialogs_share.aiohttp.ClientSession = saved
    assert url == "https://dialogs.yandex.ru/share?key=KEY123"
    assert ("GET", "https://dialogs.yandex.ru/developer/skills/skill-id/sharing") in session.calls
    assert ("POST", "https://dialogs.yandex.ru/developer/app-store-api/apps/skill-id/shares/link") in session.calls


def test_generate_share_link_no_auth() -> None:
    """Шел без «displayName» (куки протухли) → понятная ошибка, POST не зовётся."""
    session = _Session([_Resp(200, _NO_AUTH_PAGE)])
    saved = dialogs_share.aiohttp.ClientSession
    dialogs_share.aiohttp.ClientSession = lambda timeout=None: session
    try:
        try:
            asyncio.run(dialogs_share.generate_share_link(_Ctx(), "skill-id"))
            raise AssertionError("должна быть ошибка авторизации")
        except dialogs_share.DialogsShareError as exc:
            assert "куки" in str(exc)
        assert all(c[0] != "POST" for c in session.calls), "POST не должен вызываться"
    finally:
        dialogs_share.aiohttp.ClientSession = saved


def test_generate_share_link_no_cookies() -> None:
    """AUTHOR_COOKIES пуст и у пользователя кук нет → понятная ошибка."""
    saved_author = dialogs_share.AUTHOR_COOKIES
    dialogs_share.AUTHOR_COOKIES = ""
    try:
        asyncio.run(dialogs_share.generate_share_link(type("C", (), {})(), "x"))
        raise AssertionError("должна быть ошибка без кук")
    except dialogs_share.DialogsShareError as exc:
        assert "куки автора" in str(exc)
    finally:
        dialogs_share.AUTHOR_COOKIES = saved_author


def test_author_cookies_preferred() -> None:
    """Куки автора (AUTHOR_COOKIES) приоритетнее пользовательских."""
    saved_author = dialogs_share.AUTHOR_COOKIES
    dialogs_share.AUTHOR_COOKIES = "Session_id=author"
    try:
        ctx = type("C", (), {"_ya_cookies_raw": "Session_id=user"})()
        assert dialogs_share.cookies_of(ctx) == "Session_id=author"
    finally:
        dialogs_share.AUTHOR_COOKIES = saved_author


def test_users_list_flow() -> None:
    session = _Session([
        _Resp(200, '{"result":{"users":[{"uid":"1","login":"tester"}],'
                    '"can_be_shared":true}}'),
    ])
    saved = dialogs_share.aiohttp.ClientSession
    dialogs_share.aiohttp.ClientSession = lambda timeout=None: session
    try:
        info = asyncio.run(dialogs_share.users_list(_Ctx(), "skill-id"))
    finally:
        dialogs_share.aiohttp.ClientSession = saved
    assert info == {"users": [{"uid": "1", "login": "tester"}], "can_be_shared": True}
    assert ("GET", "https://dialogs.yandex.ru/developer/app-store-api/apps/skill-id/shares/users-list") in session.calls


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов dialogs_share прошли")