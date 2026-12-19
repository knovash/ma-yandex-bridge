"""Громкость по времени суток (паритет Player.schedule sa_client).

Строка «22:3,08:5» = в 22:00 громкость 3, в 08:00 громкость 5 — ступенчатые
пресеты по часам (sa_client valueVolumeByTime: последняя граница, час которой
≤ текущего). Ставится ТОЛЬКО при включении плеера — timevol.apply_for_player
из точек включения (УДЯ on/channel в context.do_command, фразы play/search в
phrases.py); таймера нет. Глобальный тумблер (RAW timevol_on, кнопка на
General) блокирует фичу для всех плееров.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

try:
    from .config import TIMEVOL_TZ, CONF_TIMEVOL_WINDOW, TIMEVOL_WINDOW_DEFAULT_MIN
except ImportError:  # standalone-загрузка модуля по файлу (тесты)
    TIMEVOL_TZ = "Europe/Moscow"  # type: ignore[no-redef]
    CONF_TIMEVOL_WINDOW = "timevol_window_min"  # type: ignore[no-redef]
    TIMEVOL_WINDOW_DEFAULT_MIN = 5  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)

# «плеер играл N минут назад (или менее)» — пресет НЕ применяется, плеер
# включается на текущей громкости (паритет checkLastPlayTimeExpired sa_client:
# diff > delayExpire → «истёк»; здесь окно фикс. 5 минут по указанию владельца)
RECENT_PLAY_WINDOW_S = 5 * 60
# player_id → time.monotonic() последней активности воспроизведения (заполняют
# ma_api-примитивы play/play_media/group/pause/play_pause/next/prev); в памяти
# процесса — после рестарта моста история пуста, пресет применяется как обычно
_LAST_PLAY: dict[str, float] = {}


def note_playing(player_id: str) -> None:
    """Отметить активность воспроизведения плеера (saveLastTime sa_client)."""
    if player_id:
        _LAST_PLAY[player_id] = time.monotonic()


def played_recently(player_id: str, window_s: int | None = None) -> bool:
    """True = плеер играл window_s (по умолчанию RECENT_PLAY_WINDOW_S) назад
    или менее (checkLastPlayTimeExpired sa_client: NOT expired). Такой плеер
    включается на текущей громкости."""
    window = RECENT_PLAY_WINDOW_S if window_s is None else window_s
    ts = _LAST_PLAY.get(player_id)
    return ts is not None and (time.monotonic() - ts) <= window


def _window_seconds(ctx) -> int:
    """Окно «время-громкости» в секундах — RAW-настройка CONF_TIMEVOL_WINDOW
    (минуты, глобальная для всех плееров; дефолт TIMEVOL_WINDOW_DEFAULT_MIN,
    кламп 1..120)."""
    provider = getattr(ctx, "provider", None)
    mass = getattr(ctx, "mass", None)
    if provider is None or mass is None:
        return TIMEVOL_WINDOW_DEFAULT_MIN * 60
    try:
        raw = mass.config.get_raw_provider_config_value(
            provider.instance_id, CONF_TIMEVOL_WINDOW
        )
    except Exception:  # noqa: BLE001
        raw = None
    try:
        minutes = int(str(raw).strip())
    except (TypeError, ValueError):
        minutes = TIMEVOL_WINDOW_DEFAULT_MIN
    return max(1, min(120, minutes)) * 60


def parse_timevol(value: str | None) -> dict[int, int]:
    """«22:3,08:5» → {22: 3, 8: 5} (час → громкость, как sa_client schedule).

    Битые пары/часы вне 0–23/громкости вне 0–100 отбрасываются (как
    stringSplitToIntMap2 sa_client: filter length==2). Пустое → {}.
    """
    out: dict[int, int] = {}
    for part in str(value or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        bits = piece.split(":")
        if len(bits) != 2:
            continue
        try:
            hour = int(bits[0].strip())
            vol = int(bits[1].strip())
        except ValueError:
            continue
        if 0 <= hour <= 23 and 0 <= vol <= 100:
            out[hour] = vol  # дубликаты: последнее значение (как sa_client)
    return out


def timevol_string(schedule: dict[int, int]) -> str:
    """{8: 5, 22: 3} → «8:5,22:3» (канонично по возрастанию часа, как mapToString)."""
    return ",".join(f"{hour}:{vol}" for hour, vol in sorted(schedule.items()))


def _local_now() -> datetime:
    """Местное время владельца (TIMEVOL_TZ): контейнер MA живёт в UTC, а границы
    пресетов — местные. ZoneInfo недоступен (голый python без tzdata) → наивное
    now (как раньше)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(TIMEVOL_TZ))
    except Exception as exc:  # noqa: BLE001 — нет zoneinfo/tzdata
        LOGGER.debug("zoneinfo(%s) недоступен (%s) — системное время", TIMEVOL_TZ, exc)
        return datetime.now()


def expected_volume(
    schedule: dict[int, int], now: datetime | None = None
) -> int | None:
    """Пресет громкости для текущего часа (valueVolumeByTime sa_client).

    Берётся последняя граница с часом ≤ текущего (в 22:00 уже ночная
    громкость). Если ни одна не наступила (раннее утро до первой границы) —
    действует последняя граница предыдущих суток (max час): sa_client в этом
    случае падал бы на Optional.get — здесь цикл суток замкнут. Пустое
    расписание → None (плеер без расписания не трогаем).
    """
    if not schedule:
        return None
    if now is None:
        now = _local_now()  # местное время владельца (Europe/Moscow), не UTC
    past = {h: v for h, v in schedule.items() if h <= now.hour}
    if past:
        return past[max(past)]
    return schedule[max(schedule)]


async def apply_for_player(ctx, player_id: str) -> bool:
    """Пресет «Время-Громкость» при ВКЛЮЧЕНИИ плеера (паритет wakeAndSetVolume
    sa_client: перед стартом воспроизведения громкость = valueVolumeByTime()).

    Вызывается из точек включения — УДЯ on/channel (context.do_command) и
    фразы play/search (phrases.py). Таймера нет: пока плеер выключен, громкость
    никто не трогает. Тихо пропускает (возвращает False, ничего не ставит):
    провайдера нет / тумблер timevol_on ВЫКЛ / у плеера нет расписания /
    громкость уже на пресете / MA недоступен. True = громкость установлена.
    """
    provider = getattr(ctx, "provider", None)
    if provider is None:
        return False
    enabled = getattr(provider, "timevol_enabled", None)
    if not callable(enabled) or not enabled():
        return False
    raw_map = getattr(provider, "player_timevol_raw", None)
    if not callable(raw_map):
        return False
    try:
        sched_str = str(raw_map().get(player_id, "") or "")
    except Exception as exc:  # noqa: BLE001 — конфиг недоступен
        LOGGER.warning("timevol apply: расписания недоступны: %s", exc)
        return False
    schedule = parse_timevol(sched_str)
    if not schedule:
        return False
    target = expected_volume(schedule)
    if target is None:
        return False
    if played_recently(player_id, _window_seconds(ctx)):
        # паритет checkLastPlayTimeExpired sa_client: играл недавно (окно из
        # настроек «Время-громкость: окно, мин») — включаем на текущей громкости
        LOGGER.info(
            "timevol: %s играл недавно — включаю на текущей громкости",
            player_id,
        )
        return False
    mass = getattr(ctx, "mass", None)
    if mass is None:
        return False
    try:
        player = mass.players.get_player(player_id)
    except Exception:  # noqa: BLE001 — плеер исчез/MA не отвечает
        return False
    if player is None:
        return False
    cur = int(getattr(player, "volume_level", 0) or 0)
    if cur == target:
        return False
    try:
        from . import ma_api
    except ImportError:  # standalone-загрузка модуля по файлу (тесты)
        import ma_api  # type: ignore[no-redef]
    if not await ma_api.volume_set(mass, player_id, target):
        return False
    note_playing(player_id)  # плеер сейчас начнёт играть — фиксирую активность
    LOGGER.info(
        "timevol: %s громкость %d→%d при включении (пресет «%s»)",
        player_id, cur, target, timevol_string(schedule),
    )
    return True
