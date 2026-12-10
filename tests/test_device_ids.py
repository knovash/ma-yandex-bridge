"""Тесты детерминированных id: ma_client == sa_client на РЕАЛЬНЫХ данных.

uid 409821939 и ожидаемые id взяты с прода .131
(config.json yandexUid + data/devices.json, снимок 2026-12-10).
Запуск: python3 tests/test_device_ids.py  (или pytest)

device_ids.py грузится по файлу (без импорта пакета), чтобы тест работал
вне MA-окружения: модуль самодостаточен (только stdlib).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "device_ids", Path(__file__).resolve().parent.parent / "yandex_bridge" / "device_ids.py"
)
device_ids = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(device_ids)

java_name_uuid_from_bytes = device_ids.java_name_uuid_from_bytes
music_device_id = device_ids.music_device_id
action_device_id = device_ids.action_device_id

UID = "409821939"

# комната -> ожидаемый id (devices.json с .131)
REAL_DEVICES = {
    "Спальня": "354bee69-3bb7-319c-8e7c-12039dce5a57",
    "Улица": "c356ae9e-6a6b-336c-917e-04732a63045d",
    "Гостиная": "409990c9-93a6-3cec-9979-522ed5da53ec",
    "Душ": "5725d73b-556e-3cc1-a87a-54f2e04429a4",
}


def test_java_name_uuid_from_bytes_version_and_variant() -> None:
    result = java_name_uuid_from_bytes(b"any")
    # версия 3 и вариант IETF
    assert result[14] == "3"
    assert result[19] in "89ab"


def test_music_device_id_matches_sa_client_real_devices() -> None:
    """ma_client выдаёт ТЕ ЖЕ id, что sa_client (УДЯ-привязки сохраняются при переносе)."""
    for room, expected_id in REAL_DEVICES.items():
        assert music_device_id(UID, room) == expected_id, f"room={room}"


def test_music_device_id_empty_uid_still_deterministic() -> None:
    seed_without_uid = "музыка||Тест"
    assert music_device_id("", "Тест") == java_name_uuid_from_bytes(seed_without_uid.encode("utf-8"))


def test_action_device_id_deterministic_and_distinct() -> None:
    """Кнопки: seed «действие|uid|room|имя» — стабильны между рестартами,
    различаются по имени кнопки и не пересекаются с id «музыка»."""
    a = action_device_id(UID, "Душ", "Переключи сюда")
    assert a == action_device_id(UID, "Душ", "Переключи сюда")
    assert a != action_device_id(UID, "Душ", "Дальше")
    assert a != action_device_id(UID, "Улица", "Переключи сюда")
    assert a != music_device_id(UID, "Душ")
    assert a[14] == "3" and a[19] in "89ab", "версия 3 / вариант IETF"
    assert action_device_id("", "Душ", "Дальше") == java_name_uuid_from_bytes(
        "действие||Душ|Дальше".encode()
    )


if __name__ == "__main__":
    test_java_name_uuid_from_bytes_version_and_variant()
    test_music_device_id_matches_sa_client_real_devices()
    test_music_device_id_empty_uid_still_deterministic()
    test_action_device_id_deterministic_and_distinct()
    print("OK: id ma_client полностью совпадают с sa_client на реальных данных .131")
