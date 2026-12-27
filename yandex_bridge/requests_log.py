"""Журнал поисковых запросов «включи …» (порт SearchRequests.java sa_client).

Файл data/search_requests.txt рядом с модулем провайдера. На каждый запрос —
пара строк:
  [дд.мм.гггг чч:мм:сс] ЗАПРОС: <полученный текст>
  [дд.мм.гггг чч:мм:сс] РЕЗУЛЬТАТ: <что нашлось / не нашла>
Показывает страница /requests (вкладка «Голосовые запросы»). Файл переживает
рестарты и tar-деплои (распаковка не удаляет лишних файлов); при росте >600
строк остаются последние 300. Ошибки записи не ломают саму команду.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)

FILE = Path(__file__).resolve().parent / "data" / "search_requests.txt"
TIME_FMT = "%d.%m.%Y %H:%M:%S"
KEEP_LINES = 300
TRIM_AT = 600


def _append(line: str) -> None:
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        with FILE.open("a", encoding="utf-8") as f:
            f.write(datetime.now().strftime(TIME_FMT) + " " + line + "\n")
        _trim()
    except Exception as exc:  # noqa: BLE001 — журнал не ломает команду
        LOGGER.warning("requests_log write failed: %s", exc)


def log_request(request: str) -> None:
    """Текст полученного запроса («включи …»)."""
    _append("ЗАПРОС: " + str(request or "").strip())


def log_result(result: str) -> None:
    """Результат поиска — следующей строкой после ЗАПРОС (одна строка)."""
    text = str(result or "").strip().replace("\n", " ")
    _append("РЕЗУЛЬТАТ: " + text[:200])


def read_lines() -> list[str]:
    """Строки журнала (в порядке записи — старые сверху)."""
    try:
        return [ln for ln in FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []


# --- журнал действий (все входящие события с меткой источника) ----------------

FILE_EVENTS = Path(__file__).resolve().parent / "data" / "actions_log.txt"
EVENT_KEEP_LINES = 600
EVENT_TRIM_AT = 1500

# источник → (значок, подпись); значки разного цвета — как просил владелец
SOURCES: dict[str, tuple[str, str]] = {
    "root": ("🔴", "root (станция)"),
    "razdva": ("🔵", "Раз Два"),
    "udya": ("🟢", "УДЯ"),
    "tasker": ("🟠", "Tasker"),
    "tasker_out": ("📤", "Tasker→1821"),
    "bt": ("🟡", "BT-пульт"),
    "ma": ("➡️", "MA"),
}
UNKNOWN_SOURCE = ("⚪", "источник?")


def log_event(source: str, text: str, result: str = "") -> None:
    """Записать входящее действие: значок источника + описание → результат."""
    emoji, label = SOURCES.get(str(source or ""), UNKNOWN_SOURCE)
    line = f"{emoji} [{label}] {str(text or '').strip()}"
    res = str(result or "").strip().replace("\n", " ")
    if res:
        line += f" → {res[:160]}"
    try:
        FILE_EVENTS.parent.mkdir(parents=True, exist_ok=True)
        with FILE_EVENTS.open("a", encoding="utf-8") as f:
            f.write(datetime.now().strftime(TIME_FMT) + " " + line + "\n")
        _trim_events()
    except Exception as exc:  # noqa: BLE001 — журнал не ломает команду
        LOGGER.warning("actions_log write failed: %s", exc)


def read_events(limit: int = 200) -> list[str]:
    """Последние limit строк журнала действий (новые сверху)."""
    try:
        lines = [
            ln for ln in FILE_EVENTS.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
    except OSError:
        return []
    return list(reversed(lines[-limit:]))


def clear_events() -> None:
    """Очистить журнал действий (кнопка на /requests)."""
    try:
        FILE_EVENTS.unlink(missing_ok=True)
    except OSError as exc:
        LOGGER.warning("actions_log clear failed: %s", exc)


def _trim_events() -> None:
    try:
        lines = FILE_EVENTS.read_text(encoding="utf-8").splitlines()
        if len(lines) > EVENT_TRIM_AT:
            FILE_EVENTS.write_text(
                "\n".join(lines[-EVENT_KEEP_LINES:]) + "\n", encoding="utf-8"
            )
    except OSError as exc:
        LOGGER.warning("actions_log trim failed: %s", exc)


def _trim() -> None:
    try:
        lines = FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > TRIM_AT:
            FILE.write_text("\n".join(lines[-KEEP_LINES:]) + "\n", encoding="utf-8")
    except OSError as exc:  # noqa: BLE001
        LOGGER.warning("requests_log trim failed: %s", exc)
