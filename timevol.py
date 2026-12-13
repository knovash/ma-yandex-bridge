"""Громкость по времени суток (паритет Player.schedule sa_client).

Строка «22:3,08:5» = в 22:00 громкость 3, в 08:00 громкость 5 — ступенчатые
пресеты по часам (sa_client valueVolumeByTime: последняя граница, час которой
≤ текущего). Раз в минуту PhraseServer (phrase.py._timevol_loop) выравнивает
громкость плееров с расписанием, пока включён глобальный тумблер (RAW
timevol_on); кнопка «Время-Громкость» на General управляет тумблером.
"""
from __future__ import annotations

from datetime import datetime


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
        now = datetime.now()
    past = {h: v for h, v in schedule.items() if h <= now.hour}
    if past:
        return past[max(past)]
    return schedule[max(schedule)]
