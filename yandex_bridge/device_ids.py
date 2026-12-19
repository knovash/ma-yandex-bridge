"""Детерминированные id устройств «Музыка» — совместимы с sa_client (Java).

sa_client (SmartHome.java):
    deviceId = UUID.nameUUIDFromBytes(("музыка|" + uid + "|" + room).getBytes(UTF_8))

Java nameUUIDFromBytes = MD5-хеш байтов с установкой битов версии 3 и варианта
IETF (namespace НЕ используется). Здесь — точное воспроизведение, проверено на
реальных данных .131 (uid 409821939, комнаты Спальня/Улица/Гостиная/Душ).

Благодаря детерминизму ma_client выдаёт ТЕ ЖЕ id, что и sa_client: при переносе
комнаты в ma_client УДЯ-устройство не пересоздаётся (привязки сохраняются).
"""

from __future__ import annotations

import hashlib
import uuid

DEVICE_SEED_PREFIX = "музыка"
# seed устройств-действий (кнопок): sa_client создавал их с randomUUID
# (SmartHome.createDeviceToggle) и хранил в data/devices.json — ma_client
# вычисляет id динамически, поэтому seed детерминированный: без этого при
# каждом /v1.0/user/devices УДЯ видел бы НОВЫЕ id и плодил дубли.
ACTION_SEED_PREFIX = "действие"


def java_name_uuid_from_bytes(data: bytes) -> str:
    """Точный эквивалент java.util.UUID.nameUUIDFromBytes(bytes)."""
    md5 = bytearray(hashlib.md5(data).digest())
    md5[6] = (md5[6] & 0x0F) | 0x30  # version 3
    md5[8] = (md5[8] & 0x3F) | 0x80  # variant IETF
    return str(uuid.UUID(bytes=bytes(md5)))


def music_device_id(yandex_uid: str | int, room: str) -> str:
    """Id устройства «Музыка» для комнаты — совпадает с id, выдаваемым sa_client."""
    seed = f"{DEVICE_SEED_PREFIX}|{yandex_uid or ''}|{room}"
    return java_name_uuid_from_bytes(seed.encode("utf-8"))


def action_device_id(yandex_uid: str | int, room: str, name: str) -> str:
    """Id устройства-действия (кнопки) комнаты: стабильный между рестартами.

    Имя кнопки в seed: уникален для каждой кнопки комнаты и одновременно
    детерминирован — пере-сохранение настроек не пересоздаёт устройства в УДЯ.
    """
    seed = f"{ACTION_SEED_PREFIX}|{yandex_uid or ''}|{room}|{name}"
    return java_name_uuid_from_bytes(seed.encode("utf-8"))
