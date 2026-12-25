"""Тесты ding bt-connect v9: HTTP-роута /sounds на мосте НЕТ (случайный из
v8 убран — мост файлы станциям не раздаёт), ding.wav доставляется пуш-
механизмом станции (SERVICE_FILES bt → /data/btremote/ding.wav), а
bt-connect.sh играет ТОЛЬКО локальный файл — никакого wget/SAC.
Запуск: python3 tests/test_bt_ding_push.py  (или pytest)
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))  # standalone-загрузка stations (как в test_piper)

import stations  # noqa: E402

BT = stations.STATION_FEATURE_DIR / "bt"


def test_no_sounds_route_on_bridge() -> None:
    """Случайный роут /sounds из v8 убран: phrases.py не раздаёт звуки."""
    src = (BRIDGE / "phrases.py").read_text(encoding="utf-8")
    assert "_handle_sound" not in src
    assert "/sounds/" not in src


def test_ding_pushed_by_service_files() -> None:
    """ding.wav/success.wav/fail.wav в репо (RIFF) и в манифесте bt: пуш на
    /data/btremote/*.wav, не-exec; комплект файлов фичи полный
    (кнопка «установить» доступна)."""
    for name in ("ding", "success", "fail"):
        wav = BT / "sounds" / f"{name}.wav"
        assert wav.is_file() and wav.read_bytes()[:4] == b"RIFF"
        assert (f"sounds/{name}.wav", f"/data/btremote/{name}.wav", False) \
            in stations.SERVICE_FILES["bt"]
    assert stations.service_files_available("bt")


def test_btconnect_local_file_only() -> None:
    """bt-connect v9: ding() играет только локальный /data/btremote/ding.wav —
    скачивания с моста нет (ни wget, ни SAC-строк, ни /sounds-ссылок)."""
    src = (BT / "bt-connect.sh").read_text(encoding="utf-8")
    assert "SND=/data/btremote/ding.wav" in src
    assert "SUC=/data/btremote/success.wav" in src, "success-звук локальный"
    assert "success-ding:" in src, "успех логируется (диагностика без звука)"
    assert "0b." in src and "Connected: yes" in src, (
        "уже-подключённый пульт: success сразу, без холостого поиска"
    )
    assert "wget" not in src, "HTTP-скачивание убрано"
    assert "SAC=" not in src, "адрес моста в bt-connect не нужен"
    assert "/sounds/ding.wav" not in src, "ссылки на мост в ding() нет"
    # фоллбек-бипы станции остаются легитимными (/data/opt/sounds/beep*.wav)
    body = src.split("ding(){", 1)[1].split("\n}", 1)[0]
    assert 'aplay -q "$SND" >/dev/null 2>&1 &' in body, (
        "v9.4.14: ding ФОНОВЫЙ (fire-and-forget) — snd_play с wait растягивал "
        "интервал ding'ов до ~9с (владелец 25.12)")
    assert "wait" not in body, "ding не должен блокировать итерацию поиска"


def test_btconn_room_is_second_arg() -> None:
    """Кнопка «подключить пульт» зовёт bt-connect.sh '' '<room>' — комната в $2,
    НЕ в слоте MAC (баг: комната в $1 → скрипт «искал» в скане имя комнаты,
    пульт не находился никогда). Скрипт дополнительно нормализует аргументы."""
    src = (BRIDGE / "stations.py").read_text(encoding="utf-8")
    assert 'bt-connect.sh "" "{room}"' in src, "комната в $2, в двойных кавычках"
    assert "kill -9 $(ps | grep 'bt-conn[e]ct.sh'" in src, "дедупликация копий"
    sh = (BT / "bt-connect.sh").read_text(encoding="utf-8")
    assert 'case "$MAC" in' in sh, "нормализация «MAC или комната» в скрипте"
    assert 'ROOM="${ROOM:-$MAC}"; MAC=""' in sh


def test_btconnect_search_time_limits() -> None:
    """v9.4 (владелец 24.12: «ограничить время поиска 1 минутой»): стена поиска
    WAIT — по часам (кванты-итерации тянyt и 8-10с, счётчик n+=5 растягивал
    «60с» до ~2 мин), весь прогон — глобальным сторожем RUN_MAX=180с: маркер
    /tmp/btc-page.done появляется ВСЕГДА. Сторож не отравляет маркер нового
    прогона (kill -0 $$) и обезврежен при найденном узле. Страница: текст про
    1 минуту поиска, JS-поллинг ограничен тем же бюджетом (70×3с ≈ 210с)."""
    sh = (BT / "bt-connect.sh").read_text(encoding="utf-8")
    assert 'RUN_MAX="${BT_RUN_MAX:-180}"' in sh, "глобальный сторож прогона"
    assert "kill -0 $$" in sh, "сторож не пишет fail в маркер нового прогона"
    assert sh.index('kill -9 "$WDOG"') < sh.rindex('echo ok > "$DONE"'), (
        "перед финальным ok-маркером сторож обезврежен (ранний ok тихого "
        "выхода 0b безопасен: сирота-сторож видит мёртвый $$ и молчит)")
    assert "T0=$(date +%s)" in sh and '[ "$EL" -ge "$WAIT" ] && break' in sh, (
        "поиск ограничен по часам (wall clock), не по квантам n+=5")
    assert "/opt/var/lib/bluetooth/*/" in sh and "sort -u" in sh, (
        "v9.4.1: шаг 0b читает бонды из ВСЕХ трёх хранилищ (кейс Гараж .132: "
        "бонд G20SPRO в /opt/var/lib — быстрый путь не срабатывал)")
    assert sh.count("/opt/var/lib/bluetooth/*/") >= 3, (
        "v9.4.3: бонды/имя — из всех хранилищ (0b, BONDED-проверка, Name)")
    assert "уже подключён, слушатель работает" in sh and "exit 0" in sh, (
        "v9.4.3: Connected+Paired+слушатель жив → выход с маркером ok: "
        "без поисков, pair-попыток и рестарта слушателя")
    assert "/data/btremote/success.wav /data/btremote/ding.wav" in sh, (
        "v9.4.5: тихий выход даёт КОРОТКИЙ success-бип-подтверждение "
        "(«нажал — а звука нет», кейс Гараж 24.12), один звук — не цикл")
    assert 'echo "connect $(date +%s)" > /tmp/btc-phase' in sh, (
        "v9.4.4: скрипт пишет фазу CONNECT для моста")
    assert sh.count("rm -f /tmp/btc-phase") >= 4, (
        "v9.4.4: фаза чистится на всех выходах (ok, fail ×3, сторож)")
    src = (BRIDGE / "stations.py").read_text(encoding="utf-8")
    assert "btc-phase" in src and "фаза подключения" in src, (
        "v9.4.4: мост не убивает прогон в фазе CONNECT — клик возвращает "
        "«жмите кнопки» (кейс Гараж 24.12: клики каждые ~80с убивали "
        "connect-цикл BPR2S до успеха)")
    assert "пульт уже сопряжён" in src, (
        "v9.4.6: bt_connect отказывает при живом бонде (сопряжение — только "
        "когда пульта нет)")
    assert "BT_CONFIRM_SOUND_CMD" in src, (
        "v9.4.9: отказ «пульт уже сопряжён» звучит коротким success-бипом "
        "(guard отказывает до запуска скрипта — звук должен идти с моста)")
    assert "btrcv-armv7" in src, (
        "v9.4.19: features_install_repo ставит btrcv по архитектуре станции — "
        "Стрит .105 armv7l получает btrcv-armv7 (aarch64-ELF на armv7 не "
        "исполняется: шелл читал бинарник как скрипт)")
    sh = (BT / "bt-connect.sh").read_text(encoding="utf-8")
    assert "fail_snd" in sh and "snd_play /data/btremote/fail.wav" in sh, (
        "v9.4.10: fail «пульт не найден» играет мелодию ошибки (Terran Error, "
        "fail.wav пушится с BT-фичей) через snd_play")
    assert sh.count("fail_snd") >= 4, (
        "v9.4.10: мелодия ошибки на ВСЕХ fail-ветках (пульт не найден / пара "
        "не прошла / узел не появился)")
    assert "snd_play(){" in sh and "plughw:0,0" in sh, (
        "v9.4.12: snd_play — default, при зависании (ALSA-клинч dmix: "
        "PREPARED/hw_ptr=0, кейс Гараж 24.12 23:19: звуки молчали) fallback "
        "plughw:0,0; ding/fail_snd/play_s идут через snd_play")
    grab = (BT / "btkeys-grab.sh").read_text(encoding="utf-8")
    assert "перезапустил нас" in grab and "kill -0 $PPID" in grab, (
        "v9.4.15: звук успешного (пере)подключения — наблюдатель появления "
        "узла пульта в btkeys-grab (пульт уснул → нажатие кнопки → реконнект "
        "→ ДВОЙНОЙ success «пульт снова с нами»); сироты-наблюдатели умирают "
        "с родителем")
    src = (BRIDGE / "stations.py").read_text(encoding="utf-8")
    assert "поиск до 1 минуты" in src, "честный текст на странице"
    assert "++n>70" in src, "JS-поллинг ограничен бюджетом прогона (~210с)"


if __name__ == "__main__":
    test_no_sounds_route_on_bridge()
    test_ding_pushed_by_service_files()
    test_btconnect_local_file_only()
    test_btconn_room_is_second_arg()
    test_btconnect_search_time_limits()
    print("OK")
