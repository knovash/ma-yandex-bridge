"""Тесты иконки провайдера (yandex_bridge/icon.png).

MA 2.10.15 сам сканирует папку провайдера на icon.png/icon.svg
(helpers/images.py detect_provider_icons, svg приоритетнее png) и отдаёт
картинку фронтенду api-командой providers/icon (base64 data URI).
Файл обязан существовать и быть валидным PNG 128×128 — иначе иконка
провайдера молча пропадает со страницы настроек плагина в MA.
Запуск: python3 tests/test_provider_icon.py  (или pytest)
"""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICON = ROOT / "yandex_bridge" / "icon.png"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# эталон — копия из sa_client (lms-plugin/.../html/images/icon.png)
SA_CLIENT_ICON_MD5 = "f6def8bb57fb85c27b93ce3854b4b751"


def _png_size(data: bytes) -> tuple[int, int]:
    """Размер PNG из IHDR (байты 16..24: width, height big-endian uint32)."""
    if not data.startswith(PNG_MAGIC):
        raise AssertionError("это не PNG (нет сигнатуры)")
    if data[12:16] != b"IHDR":
        raise AssertionError("первый чанк не IHDR")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def test_icon_exists() -> None:
    assert ICON.is_file(), f"нет файла иконки: {ICON} — иконка провайдера пропадёт из UI MA"


def test_icon_is_valid_png_128() -> None:
    data = ICON.read_bytes()
    width, height = _png_size(data)
    assert (width, height) == (128, 128), f"ожидался размер 128×128, получен {width}×{height}"


def test_icon_matches_sa_client_original() -> None:
    """Копия из sa_client не изменена/не повреждена (md5 эталона)."""
    digest = hashlib.md5(ICON.read_bytes()).hexdigest()
    assert digest == SA_CLIENT_ICON_MD5, f"md5 icon.png {digest} != эталон sa_client"


def test_publish_script_ships_icon() -> None:
    """publish_github.sh публикует icon.png (публичное репо = будущий PR в каталог MA)."""
    script = (ROOT / "scripts" / "publish_github.sh").read_text(encoding="utf-8")
    assert "yandex_bridge/icon.png" in script, "publish_github.sh не публикует icon.png"


if __name__ == "__main__":
    test_icon_exists()
    test_icon_is_valid_png_128()
    test_icon_matches_sa_client_original()
    test_publish_script_ships_icon()
    print("OK: иконка провайдера icon.png на месте (PNG 128×128, md5 как в sa_client, публикуется)")
