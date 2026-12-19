"""voice_say — озвучка текста НАСТОЯЩИМ голосом Алисы на Яндекс-колонке.

Порт YandexAliceSay.java (sa_client v1.16, механизм AlexxIT/YandexStation,
облачный способ):
1) в УДЯ есть (создаётся) сценарий «SA voice <device_id>» с TTS-шагом
   (devices.capabilities.quasar, instance=tts, value.text); сценарии «ХА <id>»
   от старой интеграции Home Assistant переиспользуются (та же структура);
2) перед каждым вызовом текст обновляется (PUT m/v3/user/scenarios/{id});
3) сценарий запускается (POST m/user/scenarios/{id}/actions) — колонка
   синтезирует фразу своим движком. Без подписки, лимит 100 символов.
Авторизация m/-API (iot.quasar.yandex.ru) — cookies аккаунта (Session_id и
др., CONF_YA_COOKIES) + x-csrf-token со страницы yandex.ru/iot (кэш, сброс
на 403 с паузой 1.5с, до 3 попыток). api.iot.yandex.net сценарии редактировать
не умеет (проверено в sa_client).

Точка входа: voice_say(ctx, alice, value) → для /cmd?action=voice_say&alice=
<quasar_device_id>&value=<текст> (рутованные станции, commandslistener.sh).
Ответ — контракт слушателя: "ALICE ok" (колонка скажет сама) / "PIPER <url>"
(скачать wav + aplay) / "ERROR ...". Piper-режимы java в MA не переносятся
(в контейнере MA нет piper; LMS-плееров нет) — только alice_to_alice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

try:
    import aiohttp
except ImportError:  # модуль должен грузиться и без aiohttp (тесты)
    aiohttp = None  # type: ignore[assignment]

try:
    from .config import CONF_YA_COOKIES
except ImportError:  # standalone-загрузка по файлу (tests, local_run)
    try:
        from config import CONF_YA_COOKIES  # type: ignore[no-redef]
    except ImportError:
        CONF_YA_COOKIES = "ya_cookies"

LOGGER = logging.getLogger(__name__)

MASK_EN = "0123456789abcdef-"
MASK_RU = "оеаинтсрвлкмдпуяы"
UA_BROWSER = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)
BASE = "https://iot.quasar.yandex.ru"
TEXT_LIMIT = 100
CSRF_RE = re.compile(r'csrfToken2\\?":\s*\\?"([^"\\]+)')

# кэш csrf-токена веб-сессии (сбрасывается на 403)
_csrf: str | None = None
# Set-Cookie, полученные от страниц Яндекса в течение потока озвучки
# (браузер хранит их и шлёт в последующие мутации Quasar — антифрад-куки);
# чистится в начале каждого say/debug
_extra_cookies: dict[str, str] = {}


def _cookie_header(cookies: str) -> str:
    """Базовая строка кук + свежие Set-Cookie (приоритетнее — браузерная имитация)."""
    parts: dict[str, str] = {}
    for p in cookies.split(";"):
        if "=" in p:
            k, v = p.split("=", 1)
            parts[k.strip()] = v.strip()
    parts.update(_extra_cookies)
    return "; ".join(f"{k}={v}" for k, v in parts.items())


class AliceSayError(Exception):
    """Ошибка озвучки (текст попадает в ERROR-ответ /cmd)."""


# --- вспомогательные (чистые, тестируются напрямую) --------------------------


def fix_text(text: str) -> str:
    """Лимит облака — 100 символов; сжать пробелы (как java fix())."""
    t = re.sub(r" +", " ", str(text or "")).strip()
    return t[:TEXT_LIMIT]


def encode_uid(uid: str) -> str:
    """uid → русские буквы (Яндекс привередлив к голосовому триггеру)."""
    out: list[str] = []
    for ch in str(uid):
        i = MASK_EN.find(ch)
        if i < 0:
            raise ValueError(f"недопустимый символ id: {ch}")
        out.append(MASK_RU[i])
    return "".join(out)


def json_esc(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def tts_scenario_payload(name: str, trigger: str, device_id: str, text: str) -> str:
    """Payload TTS-сценария (шаблон scenario_speaker_tts из AlexxIT/YandexStation)."""
    return (
        '{"name":"' + json_esc(name) + '","icon":"home",'
        '"triggers":[{"trigger":{"type":"scenario.trigger.voice","value":"'
        + json_esc(trigger) + '"}}],'
        '"steps":[{"type":"scenarios.steps.actions.v2","parameters":{"items":[{"'
        'id":"' + json_esc(device_id) + '","type":"step.action.item.device","value":{'
        '"id":"' + json_esc(device_id) + '","item_type":"device","capabilities":[{'
        '"type":"devices.capabilities.quasar",'
        '"state":{"instance":"tts","value":{"text":"' + json_esc(text) + '"}}}]}}]}}]}'
    )


def find_scenario_id(scenarios_body: str, name: str) -> str | None:
    """id сценария по имени из списка.

    v2 (владелец 15.12): робастный JSON-парсинг — рекурсивный обход ответа
    /m/user/scenarios. Сценарий «ХА 0c1ae602…» содержит ВЛОЖЕННЫЕ объекты
    triggers/steps: прежний регэксп [^{}] между id и name на них ломался →
    сценарий не находился → мост пытался СОЗДАТЬ сценарий → 404
    DEVICE_NOT_FOUND → тишина вместо озвучки. Если тело не JSON — прежний
    регэксп-фолбэк (два порядка ключей, как java).
    """
    try:
        data = json.loads(scenarios_body)
    except Exception:  # noqa: BLE001 — тело не JSON
        data = None

    def _walk(node):
        if isinstance(node, dict):
            if node.get("name") == name and node.get("id"):
                return str(node["id"])
            for v in node.values():
                found = _walk(v)
                if found:
                    return found
        elif isinstance(node, list):
            for v in node:
                found = _walk(v)
                if found:
                    return found
        return None

    if data is not None:
        found = _walk(data)
        if found:
            return found

    quoted = re.escape(name)
    m = re.search(r'\{"id":"([^"]+)"[^{}]*?"name":"' + quoted + r'"', scenarios_body)
    if m:
        return m.group(1)
    m = re.search(r'"name":"' + quoted + r'"[^{}]*?"id":"([^"]+)"', scenarios_body)
    return m.group(1) if m else None


def parse_csrf(body: str) -> str:
    """csrfToken2 из страницы yandex.ru/iot (терпим к экранированным кавычкам)."""
    m = CSRF_RE.search(str(body or ""))
    if not m:
        raise AliceSayError("csrfToken2 не найден (cookies живы?)")
    return m.group(1)


def _cookies(ctx) -> str:
    """Строка кук аккаунта: provider.ya_cookies_raw() → provider.ya_cookies →
    ctx._ya_cookies_raw (sim); пусто → ошибка (как java headers())."""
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
    raise AliceSayError("cookies не заданы (Настройки голоса)")


def _headers(cookies: str, mutation: bool) -> dict[str, str]:
    h = {"Cookie": _cookie_header(cookies), "User-Agent": UA_BROWSER}
    if mutation:
        h["Origin"] = BASE
        h["Referer"] = BASE + "/"
    return h


async def _http_full(method: str, url: str, body: str | None,
                     headers: dict[str, str]) -> tuple[int, str, list]:
    """HTTP-слой + разбор Set-Cookie (отдельная функция — тесты подменяют её).
    Третий элемент — (name, value) из Set-Cookie: страницы Яндекса ставят
    антифрод-куки, которые обязаны уйти в последующие мутации Quasar."""
    if aiohttp is None:
        raise AliceSayError("aiohttp не установлен")
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(
            method, url, data=body, headers=headers
        ) as resp:
            set_cookies = []
            for raw in resp.headers.getall("Set-Cookie", []):
                first = raw.split(";", 1)[0]
                if "=" in first:
                    k, v = first.split("=", 1)
                    set_cookies.append((k.strip(), v.strip()))
            return resp.status, await resp.text(), set_cookies


async def _http_request(method: str, url: str, body: str | None,
                        headers: dict[str, str]) -> tuple[int, str]:
    """Обёртка для совместимости (Set-Cookie теряются)."""
    status, text, _ = await _http_full(method, url, body, headers)
    return status, text


async def _request(method: str, url: str, body: str | None,
                   cookies: str) -> tuple[int, str]:
    """Запрос с x-csrf-token на мутациях; 403 → сброс csrf, пауза 1.5с, до 3
    попыток (как java request()). Set-Cookie от страниц поглощается и уходит
    в последующие запросы (браузерная имитация антифрод-кук)."""
    global _csrf
    last: tuple[int, str] = (0, "")
    for attempt in range(1, 4):
        headers = _headers(cookies, mutation=method in ("PUT", "POST"))
        if method in ("PUT", "POST"):
            if _csrf is None:
                status, page, sc = await _http_full(
                    "GET", "https://yandex.ru/iot", None, _headers(cookies, False)
                )
                for k, v in sc:
                    _extra_cookies[k] = v
                if status != 200:
                    raise AliceSayError(f"yandex.ru/iot HTTP {status}")
                _csrf = parse_csrf(page)
            headers["x-csrf-token"] = _csrf
        status, text, sc = await _http_full(method, url, body, headers)
        for k, v in sc:
            _extra_cookies[k] = v
        LOGGER.info("ALICE %s %s → %s", method, url, status)
        if status != 403:
            return status, text
        LOGGER.warning(
            "ALICE 403 на %s %s (попытка %s/3) — обновляю csrf, пауза 1.5с",
            method, url, attempt,
        )
        _csrf = None
        last = (status, text)
        await asyncio.sleep(1.5)
    return last


def _check(status: int, body: str, what: str) -> None:
    if not 200 <= status < 300:
        raise AliceSayError(f"{what} HTTP {status} {str(body or '')[:160]}")


async def _say(cookies: str, device_id: str, text: str) -> None:
    """найти → (создать) → обновить текст → запустить (java say())."""
    global _csrf
    _extra_cookies.clear()  # свежий поток — антифрод-куки заново
    try:
        trigger = encode_uid(device_id) + "с"
    except ValueError as exc:
        raise AliceSayError(str(exc)) from exc
    payload = tts_scenario_payload("SA voice " + device_id, trigger, device_id, text)
    LOGGER.info(
        "ALICE создание сценария: device_id=%r trigger=%r payload=%s",
        device_id, trigger, payload[:400],
    )
    sid: str | None = None
    status, body = await _request("GET", f"{BASE}/m/user/scenarios", None, cookies)
    _check(status, body, "список сценариев")
    names = re.findall(r'"name":"([^"]{0,60})"', body)
    LOGGER.info(
        "ALICE scenarios: body=%s симв; имён=%s; ищем %r",
        len(body), len(names), "SA voice " + device_id,
    )
    LOGGER.info("ALICE scenarios имена: %s", names[:25])
    LOGGER.info("ALICE scenarios body[:800]: %s", body[:800])
    sid = find_scenario_id(body, "SA voice " + device_id) or find_scenario_id(
        body, "ХА " + device_id
    )
    if sid is None:
        status, body = await _request(
            "POST", f"{BASE}/m/v4/user/scenarios", payload, cookies
        )
        _check(status, body, "создание сценария")
        m = re.search(r'"scenario_id":"([^"]+)"', body)
        if not m:
            raise AliceSayError(
                "нет scenario_id в ответе: " + (body or "пусто")[:300]
            )
        sid = m.group(1)
    else:
        status, body = await _request(
            "PUT", f"{BASE}/m/v3/user/scenarios/{sid}", payload, cookies
        )
        _check(status, body, "обновление сценария")
    status, body = await _request(
        "POST", f"{BASE}/m/user/scenarios/{sid}/actions", "{}", cookies
    )
    _check(status, body, "запуск сценария")


# Карта «комната → УДЯ device_id станции» (владелец 15.12): m/user/devices
# для cookie-сессии моста отдаёт ПУСТО (скоуп), поэтому резолв станции для
# TTS-сценария идёт по этой карте. УДЯ-id станции видны в именах сценариев
# «SA voice <УДЯ-id>» в аккаунте (не меняются при переезде).
VOICE_ROOM_MAP = {
    "гостиная": "0c1ae602-f240-4f0d-ab20-f0cb52cd05ec",   # Лайт Фиолетовый Гостиная
    "спальня": "5560cb4c-e8df-4c22-b2f6-27d8c0d7e91e",   # Лайт Розовый Спальня
    "веранда": "a30d1c33-a153-4af5-adef-c3a757907f4b",   # Лайт Бирюзовый Веранда
    "душ": "ede2e7e9-f002-43f4-8c7e-aa29274b3e4b",       # Лайт Желтый Душ
    "улица": "314ef69e-645d-4a9e-9c5f-6547f3bb9620",     # Станция Стрит (Улица)
    "гараж": "5617c9ce-a078-41b8-8db6-82c901380c08",     # Лайт Фиолетовый Гараж
}


def voice_room_id(ctx, room: str) -> str | None:
    """УДЯ-id станции комнаты: RAW voice_map (JSON «комната»: «УДЯ-id»)
    → дефолт VOICE_ROOM_MAP (комнаты владельца). Реестр/сеть не нужны."""
    room_key = str(room or "").strip().lower()
    raw = ""
    provider = getattr(ctx, "provider", None)
    getter = getattr(provider, "voice_map_raw", None)
    if callable(getter):
        try:
            raw = str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            raw = ""
    if not raw:
        raw = str(getattr(ctx, "_voice_map_raw", "") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k, v in data.items():
                    if str(k).strip().lower() == room_key and str(v).strip():
                        return str(v).strip()
        except Exception:  # noqa: BLE001 — невалидный JSON: дефолт ниже
            pass
    return VOICE_ROOM_MAP.get(room_key)


async def station_device_id_for_room(cookies: str, room: str) -> str | None:
    """УДЯ device_id станции комнаты (из УДЯ m/user/devices).

    TTS-шаг сценария таргетит именно УДЯ device_id (как в сценариях java
    sa_client «SA voice 0c1ae602…»): quasar-id (LP…) даёт 404, application_id —
    404 DEVICE_NOT_FOUND (кейсы владельца 15.12). Станция ищется по
    quasar_info (он есть только у колонок Яндекса в комнате).
    """
    room_id = None
    try:
        status, body = await _request("GET", f"{BASE}/m/user/devices", None, cookies)
        _check(status, body, "список устройств")
        data = json.loads(body)
    except AliceSayError:
        raise
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("station lookup: GET devices failed: %s", exc)
        return None
    for r in data.get("rooms") or []:
        if str(r.get("name") or "").strip() == str(room).strip():
            room_id = r.get("id")
            break
    all_devices = data.get("devices") or []
    rooms_seen = sorted({str(d.get("room")) for d in all_devices})
    devices_in_room = [
        str(d.get("id"))
        for d in all_devices
        if d.get("room") == room_id
    ]
    LOGGER.info(
        "station lookup: room=%r -> id=%r; устройств всего: %s; в комнате: %s; rooms_seen: %s",
        room, room_id, len(all_devices), len(devices_in_room), rooms_seen,
    )
    for d in all_devices[:5]:
        LOGGER.info(
            "station lookup sample: id=%s room=%r quasar=%s name=%r",
            d.get("id"), d.get("room"), bool((d.get("quasar_info") or {}).get("device_id")),
            str(d.get("name"))[:30],
        )
    if not room_id:
        LOGGER.warning("station lookup: комната %r не найдена в УДЯ", room)
        return None
    for dev in data.get("devices") or []:
        if dev.get("room") != room_id:
            continue
        qid = (dev.get("quasar_info") or {}).get("device_id")
        if qid:
            LOGGER.info("station lookup: найдена станция %s", dev.get("id"))
            return str(dev.get("id"))
    LOGGER.warning("station lookup: колонки с quasar_info в комнате нет")
    return None


async def voice_say(ctx, alice: str | None, value: str | None) -> str:
    """Точка входа /cmd?action=voice_say&alice=<quasar_device_id>&value=<текст>.

    Возвращает контракт слушателя станции: "ALICE ok" (колонка скажет сама) /
    "ERROR <причина>". Piper-фолбэк java в MA не переносится (нет piper).
    """
    if not str(value or "").strip():
        return "ERROR пустой текст"
    if not str(alice or "").strip():
        return "ERROR нет параметра alice"
    try:
        cookies = _cookies(ctx)
        await _say(cookies, str(alice).lower().strip(), fix_text(str(value)))
        LOGGER.info("ALICE SAY ok: %s", value)
        return "ALICE ok"
    except AliceSayError as exc:
        # облачная озвучка недоступна (403 на мутациях Quasar и пр.) —
        # фолбэк: локальный Piper → «PIPER <url>» (станция качает и играет)
        try:
            from . import piper_tts
        except ImportError:  # standalone-загрузка модуля по файлу (тесты)
            import piper_tts  # type: ignore[no-redef]
        try:
            url = await piper_tts.fallback_url(ctx, str(value))
        except Exception as exc2:  # noqa: BLE001 — фолбэк не роняет контракт
            LOGGER.warning("piper fallback failed: %s", exc2)
            url = None
        if url:
            LOGGER.info("ALICE SAY недоступна (%s) — фолбэк Piper: %s", exc, url)
            return f"PIPER {url}"
        return f"ERROR AliceSay: {exc}"
    except Exception as exc:  # noqa: BLE001 — релей должен переживать всё
        LOGGER.exception("ALICE SAY неожиданная ошибка")
        return f"ERROR AliceSay: {exc}"


async def debug_report(cookies: str, alice_id: str | None = None) -> str:
    """Диагностика 403 (страница /alice_debug): состав кук, GET сценариев,
    csrf с двух источников (yandex.ru/iot vs iot.quasar) и PUT-тест с телом
    ответа. Значения кук НЕ выводятся — только имена."""
    lines: list[str] = []
    _extra_cookies.clear()
    names = sorted({p.split("=")[0].strip() for p in cookies.split(";") if "=" in p})
    lines.append(f"cookies: {len(names)} шт → {', '.join(names)}")
    missing = [c for c in ("Session_id", "sessionid2", "yandexuid") if c not in names]
    lines.append(
        "обязательные: " + ("все есть" if not missing else "НЕТ: " + ", ".join(missing))
    )
    status, body = await _http_request(
        "GET", f"{BASE}/m/user/scenarios", None, _headers(cookies, False)
    )
    lines.append(f"GET /m/user/scenarios → {status}; сценариев: {body.count('scenario_id')}")
    sid = None
    csrf_iot: str | None = None
    csrf_quasar: str | None = None
    if alice_id:
        sid = find_scenario_id(body, "SA voice " + alice_id) or find_scenario_id(
            body, "ХА " + alice_id
        )
        lines.append(f"сценарий колонки: {sid or 'не найден'}")
    for src, url in (("yandex.ru/iot", "https://yandex.ru/iot"),
                     ("iot.quasar", "https://iot.quasar.yandex.ru")):
        st, page, sc = await _http_full("GET", url, None, _headers(cookies, False))
        for k, v in sc:
            _extra_cookies[k] = v
        if st != 200:
            lines.append(f"csrf[{src}] → HTTP {st}")
            continue
        try:
            tok = parse_csrf(page)
            lines.append(f"csrf[{src}] → ok (длина {len(tok)})")
        except AliceSayError as exc:
            lines.append(f"csrf[{src}] → {exc}")
            tok = None
        if src == "yandex.ru/iot":
            csrf_iot = tok
        else:
            csrf_quasar = tok
    if alice_id and sid:
        payload = tts_scenario_payload(
            "SA voice " + alice_id, encode_uid(alice_id) + "с", alice_id, "тест"
        )
        for label, tok in (("yandex.ru/iot", csrf_iot), ("iot.quasar", csrf_quasar)):
            if not tok:
                continue
            h = _headers(cookies, mutation=True)
            h["x-csrf-token"] = tok
            stx, bodyx, scx = await _http_full(
                "PUT", f"{BASE}/m/v3/user/scenarios/{sid}", payload, h
            )
            for k, v in scx:
                _extra_cookies[k] = v
            lines.append(f"PUT c csrf[{label}] → {stx}: {str(bodyx)[:140]!r}")
    elif alice_id:
        lines.append("PUT-тест невозможен: сценарий колонки не найден")
    return "\n".join(lines)

