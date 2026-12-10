#!/usr/bin/env python3
"""Показать каналы УДЯ 1..9 = первые 9 станций «Избранного радио» MA.

Тот же вызов, что ma_api.radio_favorites: radios.library_items(favorite=True,
order_by=...). Порядок — как настройка «Порядок каналов 1–9» провайдера:
  name        — по алфавиту (sort_name, по умолчанию)
  added_desc  — «недавно добавленные» (timestamp_added_desc, как сортирует
                по умолчанию страница Radio в UI MA)
Запуск:

  внутри контейнера MA:  docker exec -i <container> /app/venv/bin/python3 - < scripts/list_radio_channels.py
  снаружи (клиент установлен): python3 scripts/list_radio_channels.py ws://192.168.1.112:8095/ws [name|added_desc]

Примечания:
- webserver MA 2.10 на этом хосте: порт 8095 (8097 занят streams-сервером).
- при включённой авторизации (auth.db) неавторизованные команды молча
  висят — тогда смотрите список напрямую в БД: копия library.db,
  таблица radios WHERE favorite=1 ORDER BY sort_name / timestamp_added DESC.
"""

from __future__ import annotations

import asyncio
import json
import sys

WS_URL_DEFAULT = "ws://127.0.0.1:8095/ws"
# ключи SORT_KEYS сервера MA (music_assistant/controllers/music/media/base.py)
ORDERS = {"name": "sort_name", "added_desc": "timestamp_added_desc"}


async def _via_client(url: str, order_by: str) -> list[dict] | None:
    """Через music_assistant_client; None, если пакет не установлен."""
    try:
        from music_assistant_client import MusicAssistantClient  # noqa: PLC0415
    except ImportError:
        return None
    async with MusicAssistantClient(url) as mass:
        items = await mass.music.radios.library_items(favorite=True, order_by=order_by)
        return [item.to_dict() for item in items]


async def _via_aiohttp(url: str, order_by: str) -> list[dict]:
    """Сырой WS-запрос music/radios/library_items (как формирует клиент)."""
    import aiohttp  # noqa: PLC0415

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(url, timeout=10) as ws:
            await ws.send_json(
                {
                    "command": "music/radios/library_items",
                    "params": {"favorite": True, "order_by": order_by},
                    "message_id": 1,
                }
            )
            while True:
                msg = json.loads((await ws.receive()).data)
                if msg.get("message_id") != 1:
                    continue  # события/периодика — ждём ответ на наш запрос
                if not msg.get("success"):
                    raise RuntimeError(f"MA вернул ошибку: {msg}")
                return list(msg.get("result") or [])


async def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else WS_URL_DEFAULT
    order = sys.argv[2] if len(sys.argv) > 2 else "name"
    order_by = ORDERS.get(order, ORDERS["name"])
    items = await _via_client(url, order_by)
    if items is not None:
        print("(через music_assistant_client)")
    else:
        items = await _via_aiohttp(url, order_by)
        print("(через сырой WS-запрос aiohttp)")
    print(f"Избранное радио MA: всего {len(items)} станций (порядок: {order_by})")
    for i, radio in enumerate(items[:9], 1):
        print(f"{i}. {radio.get('name')} — {radio.get('uri')}")


asyncio.run(main())