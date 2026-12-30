"""Рутованные яндекс-станции («root Ястанции» :8888) — порт PageStations.java.

Что перенесено из java sa_client (web/PageStations.java):
- хранилище stations.json (формат тот же: {"stations":[…], "sshPassword":…,
  "yandexOui":[…]}) — здесь оно живёт в config entry `stations` провайдера
  (SECURE_STRING: внутри пароль root станций);
- script_status() — «паспорт» станции (MAC/SERIAL/ROOM/сервисы), парсится
  apply_status() и обновляет запись (имя станции берётся из УДЯ по серийнику);
- script_repoint() — полный репойнт: адрес сервера перепрописывается (включая
  server-строку bt.conf) и сервисы рестартуются всегда, BT-слушатели
  перезапускаются на новый адрес (bluetoothd не трогаем — пульты остаются
  на связи); (кнопки «обновить»/«обновить всё» — ТОЛЬКО по нажатию,
  автораундов нет);
- script_room_sync(), script_service(), script_service_remove(),
  script_bt_remove() — синк комнаты/сервисы/пульты;
- автопоиск станций в своей /24 (:2222 ssh = рут, :5555 adb, MAC из ARP).

Отличие от java: SSH не через системные ssh+sshpass (в контейнере MA их нет),
а через asyncssh (чистый python, ставится в venv: pip install asyncssh).
Скрипт по-прежнему уходит на stdin «sh -s» — без экранирования, как в java.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
from datetime import datetime
from pathlib import Path

import aiohttp

try:
    from .config import CONF_CLOUD_TOKEN, CONF_STATIONS
except ImportError:  # standalone-загрузка модуля по файлу (tests, scripts)
    from config import CONF_CLOUD_TOKEN, CONF_STATIONS  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)

try:
    import asyncssh  # type: ignore[import-not-found]

    SSH_OK = True
    SSH_IMPORT_ERROR = ""
except Exception as _exc:  # noqa: BLE001 — страница деградирует с подсказкой
    asyncssh = None  # type: ignore[assignment]
    SSH_OK = False
    SSH_IMPORT_ERROR = str(_exc)

SSH_USER = "root"
SSH_PORT = 2222  # dropbear рут-кита станций
SSH_CONNECT_TIMEOUT = 10
SSH_RUN_TIMEOUT = 35  # как java sshExec default (длинные установки не портируем)

YANDEX_IOT_INFO_URL = "https://api.iot.yandex.net/v1.0/user/info"

IP_RE = re.compile(r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})")
KEY_RE = re.compile(r"^[A-Z_]{1,16}$")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

SERVICES = ("sq", "ap", "wp", "bt")  # squeezelite | AirPlay | лок.команды | BT-пульт

# пустая запись станции (создаётся при добавлении ip — как java scanAdd/save)
EMPTY_STATION = {
    "name": "",
    "ip": "",
    "port": SSH_PORT,
    "mac": "",
    "serial": "",
    "room": "",
    "services": {},
    "btRemotes": "0",
    "btBonds": "",
    "btConf": "",
    "btPlayer": "",
    "aliceId": "",
    "statusAt": "",
}

# ==================== хранилище (config entry строкой JSON) ====================


def parse_stations_root(raw) -> dict:
    """Строка JSON конфига → нормализованный root (деградация → пустой список)."""
    root: dict = {}
    raw_str = raw if isinstance(raw, str) else (raw or "")
    if raw_str.strip():
        try:
            loaded = json.loads(raw_str)
            if isinstance(loaded, dict):
                root = loaded
        except Exception as exc:  # noqa: BLE001
            # битый JSON — предупредить раз; пустая строка (станций нет) —
            # норма, без предупреждения (кейс 20.12: спам на каждый /cmd)
            LOGGER.warning("stations json parse: %s", exc)
    stations = []
    for st in root.get("stations") or []:
        if not isinstance(st, dict):
            continue
        st = dict(EMPTY_STATION) | st
        st["ip"] = str(st.get("ip") or "").strip()
        if not st["ip"]:
            continue
        try:
            st["port"] = int(st.get("port") or SSH_PORT)
        except (TypeError, ValueError):
            st["port"] = SSH_PORT
        stations.append(st)
    root["stations"] = stations
    root["sshPassword"] = str(root.get("sshPassword") or "")
    root["yandexOui"] = [str(o).upper() for o in root.get("yandexOui") or []]
    return root


def stations_string(root: dict) -> str:
    """root → строка для config entry (человекочитаемый JSON, как в java)."""
    return json.dumps(root, ensure_ascii=False, indent=1)


def find_by_ip(stations: list[dict], ip: str | None) -> dict | None:
    if not ip:
        return None
    for st in stations:
        if st.get("ip") == ip:
            return st
    return None


def extract_ip(line: str) -> str | None:
    """Первый IP-подобный токен строки (принимает «имя;ip;порт» старого формата)."""
    m = IP_RE.search(line or "")
    if not m:
        return None
    ip = m.group(1)
    for part in ip.split("."):
        try:
            if int(part) > 255:
                return None
        except ValueError:
            return None
    return ip

# ==================== SSH (asyncssh; скрипт — на stdin «sh -s») ====================


def ssh_unavailable_message() -> str:
    return (
        "ошибка: asyncssh не установлен — в контейнере MA: "
        "/app/venv/bin/python -m pip install asyncssh"
    )


def password_problem_banner(out_text: str, password: str) -> str | None:
    """Предупреждение над выводом обновления (владелец 2026-12-13):
    ssh-пароль не задан или неверный → станции опрашиваются формально,
    mac/sn/фичи/пульты остаются пустыми."""
    has_pwd = bool((password or "").strip())
    if not out_text:
        return None
    if "не задан ssh-пароль" in out_text:
        return ("Задай ssh-пароль root станций (форма внизу страницы) и "
                "повтори «обновить всё» — без пароля mac/sn/фичи/пульты "
                "не заполняются.")
    low = out_text.lower()
    if has_pwd and ("permission denied" in low or "login failed" in low):
        return ("ssh-пароль, похоже, неверный — исправь в форме внизу "
                "страницы и повтори обновление.")
    return None


async def ssh_run(ip: str, port: int, password: str, script: str,
                  timeout: int = SSH_RUN_TIMEOUT) -> str:
    """Выполнить скрипт на станции (stdout+stderr, как java redirectErrorStream)."""
    if not SSH_OK:
        return ssh_unavailable_message()
    if not ip:
        return "ошибка: не задан ip"
    if not password:
        return "ошибка: не задан ssh-пароль (форма внизу страницы)"
    try:
        async with asyncssh.connect(
            ip,
            port=port,
            username=SSH_USER,
            password=password,
            known_hosts=None,  # = StrictHostKeyChecking=no, known_hosts=/dev/null
            connect_timeout=SSH_CONNECT_TIMEOUT,
        ) as conn:
            res = await asyncio.wait_for(conn.run("sh -s", input=script), timeout)
    except asyncio.TimeoutError:
        return f"таймаут ssh ({timeout}с)"
    except Exception as exc:  # noqa: BLE001 — asyncssh.Error/OSError/…
        return f"SSH ERROR: {exc}"
    out = str(res.stdout or "")
    if res.stderr:
        out += ("\n" if out else "") + str(res.stderr)
    return out.strip()


async def ssh_run_bytes(ip: str, port: int, password: str, script: str,
                        timeout: int = SSH_RUN_TIMEOUT) -> bytes:
    """Выполнить скрипт, вернуть СЫРОЙ stdout байтами (cat бинарников —
    для релея фич между станциями; base64 на busybox станций нет)."""
    if not SSH_OK or not ip or not password:
        return b""
    try:
        async with asyncssh.connect(
            ip,
            port=port,
            username=SSH_USER,
            password=password,
            known_hosts=None,
            connect_timeout=SSH_CONNECT_TIMEOUT,
        ) as conn:
            res = await asyncio.wait_for(
                conn.run("sh -s", input=script.encode("utf-8"), encoding=None),
                timeout,
            )
    except Exception:  # noqa: BLE001 — релей не должен падать
        return b""
    return bytes(res.stdout or b"")


async def ssh_put(ip: str, port: int, password: str, remote_path: str,
                  data: bytes, executable: bool) -> str:
    """Залить файл (бинарь-безопасно: scp на dropbear станций не работает)."""
    if not SSH_OK:
        return ssh_unavailable_message()
    if not ip:
        return "ошибка: не задан ip"
    if not password:
        return "ошибка: не задан ssh-пароль (форма внизу страницы)"
    cmd = f"cat > {remote_path}" + (f" && chmod 755 {remote_path}" if executable else "")
    try:
        async with asyncssh.connect(
            ip,
            port=port,
            username=SSH_USER,
            password=password,
            known_hosts=None,
            connect_timeout=SSH_CONNECT_TIMEOUT,
        ) as conn:
            res = await asyncio.wait_for(
                conn.run(cmd, input=data, encoding=None), SSH_RUN_TIMEOUT
            )
    except asyncio.TimeoutError:
        return f"таймаут ssh ({SSH_RUN_TIMEOUT}с): {remote_path}"
    except Exception as exc:  # noqa: BLE001
        return f"SSH PUT ERROR ({remote_path}): {exc}"
    out = res.stdout or b""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    res_text = str(out).strip()
    return res_text if res_text else f"залит: {remote_path}"

# ==================== скрипты станций (порт java script*) ====================


def script_status() -> str:
    """«Паспорт» станции: MAC/SERIAL/ROOM/адреса сервисов + установленность/живость.

    Ключи парсит apply_status(). ROOM — комната из whatplays.sh/commandslistener.sh
    (её рулят лок.команды и BT-пульт станции). BT_RUN v1.0.5: «работает» — если
    жив либо btrcv, либо Entware-стек фичи (bluetoothd -n -E под супервизором
    bt-listeners-start): «старт» обязан включать BT даже с нулём спаренных
    пультов (владелец 23.12, btrcv нет, пока пульт не подключён). Вендорский
    /usr/libexec/bluetooth/bluetoothd -E -d сигнатуру «-n -E» не матчит — после
    «стоп» честный «остановлен».
    """
    return (
        "MAC=$(cat /sys/class/net/wlan0/address 2>/dev/null)\n"
        "SERIAL=$(tr ' ' '\\n' </proc/cmdline | grep androidboot.serialno | cut -d= -f2)\n"
        "ROOM=$(sed -n \"s/^ROOM=//p\" /data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh 2>/dev/null"
        " | head -1 | sed \"s/[[:space:]]*#.*$//; s/^['\\\"]//; s/['\\\"]$//\")\n"
        "echo \"MAC=$MAC\"\n"
        "echo \"SERIAL=$SERIAL\"\n"
        "echo \"ALICEID=$(grep -m1 '^ALICEID=' /data/opt/bin/commandslistener.sh 2>/dev/null | cut -d= -f2- | sed \"s/^['\\\"]//; s/['\\\"]$//\")\"\n"
        "echo \"ROOM=$ROOM\"\n"
        "echo \"LMS=$(grep '^LMS=' /data/opt/bin/commandslistener.sh 2>/dev/null | head -1 | cut -d= -f2-)\"\n"
        "echo \"SAC=$(grep '^SAC=' /data/opt/bin/commandslistener.sh 2>/dev/null | head -1 | cut -d= -f2-)\"\n"
        "echo \"SQS=$(grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+' /etc/init.d/S98squeeze 2>/dev/null | sort -u | tr '\\n' ' ')\"\n"
        "echo \"SQ_INST=$([ -x /data/opt/bin/squeezelite ] && echo 1 || echo 0)\"\n"
        "echo \"SQ_RUN=$(pidof squeezelite >/dev/null 2>&1 && echo 1 || echo 0)\"\n"
        "echo \"WP_INST=$([ -f /data/opt/bin/commandslistener.sh ] || [ -f /data/opt/bin/whatplays.sh ] && echo 1 || echo 0)\"\n"
        "echo \"WP_RUN=$(ps | grep -q 'commandslistene[r]' && echo 1 || echo 0)\"\n"
        "echo \"AP_INST=$([ -f /etc/init.d/S99zairplay-lite1 ] || [ -d /data/opt/airplay ] && echo 1 || echo 0)\"\n"
        "echo \"AP_RUN=$(ps | grep -qE 'shairpo[r]t|avah[i]|nqpt[p]' && echo 1 || echo 0)\"\n"
        "echo \"BT_INST=$([ -x /data/opt/bin/btrcv ] && echo 1 || echo 0)\"\n"
        "BT_RUN=0\n"
        "ps | grep -q 'btrc[v]' && BT_RUN=1\n"
        "ps | grep -q 'bluetoot[h]d -n -E' && BT_RUN=1\n"
        "echo \"BT_RUN=$BT_RUN\"\n"
        "echo \"BT_REMOTES=$(grep -vcE '^#|^$|server|default' /data/opt/bt.conf 2>/dev/null || echo 0)\"\n"
        "echo \"BT_CONF=$(grep -vE '^#|^$' /data/opt/bt.conf 2>/dev/null | tr '\\n' '|')\"\n"
        "BONDS=$(for D in /opt/var/lib/bluetooth/*/; do for M in $(ls \"$D\" 2>/dev/null | grep -E ^[0-9A-F:]{17}$);"
        " do N=$(grep -h ^Name= \"$D$M/info\" 2>/dev/null | cut -d= -f2); echo \"$M ${N:-?}\"; done; done | sort -u | paste -sd,)\n"
        "echo \"BT_BONDS=$BONDS\"\n"
        "echo \"PROCS=$(ps | grep -cE 'commandslistene[r]|squeezelite')\"\n"
    )

def script_repoint(new_ip: str) -> str:
    """Полный репойнт (кнопка «обновить», порт scriptRepoint, обкатан 12.11):
    старый IP из SAC whatplays, замена в commandslistener и S98squeeze
    (remount rw/ro), рестарт S98squeeze и S97cmdlistener; затем bt.conf —
    server-строка на новый адрес (порт сохраняем, CR-хвосты чистим — баг
    Души: CR ломал парсеры и слушатели плодили «btrcv server») и перезапуск
    BT-слушателей обеих эпох (супервизоры пересобираются из uniq-строк;
    bluetoothd НЕ трогаем — пульты остаются на связи, слушатель сразу
    подхватывает новый адрес; на станциях без btkeys-grab.sh — только чистка)."""
    return (
        "WP=/data/opt/bin/commandslistener.sh\n"
        f"NEW={new_ip}\n"
        "OLD=$(grep -oE 'https?://[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+' $WP 2>/dev/null | head -1"
        " | grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+')\n"
        "echo \"было: ${OLD:-не найдено} -> стало: $NEW\"\n"
        "if [ -n \"$OLD\" ] && [ \"$OLD\" != \"$NEW\" ]; then\n"
        "  sed -i \"s/$OLD/$NEW/g\" $WP\n"
        "  mount -o remount,rw / 2>/dev/null\n"
        "  sed -i \"s/$OLD/$NEW/g\" /etc/init.d/S98squeeze 2>/dev/null\n"
        "  mount -o remount,ro / 2>/dev/null\n"
        "  echo 'адреса заменены'\n"
        "else\n"
        "  echo 'IP уже этот — только рестарт сервисов'\n"
        "fi\n"
        "/etc/init.d/S98squeeze stop 2>/dev/null; sleep 1; /etc/init.d/S98squeeze start 2>/dev/null\n"
        "ps | grep 'commandslistene[r]' | awk '{print $1}' | xargs kill 2>/dev/null; sleep 1\n"
        "/etc/init.d/S97cmdlistener start 2>/dev/null; sleep 2\n"
        "echo '--- теперь:'; grep -E '^LMS=|^SAC=' $WP\n"
        "echo '--- squeeze:'; grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+' /etc/init.d/S98squeeze | sort -u\n"
        "echo '--- процессов:'; ps | grep -cE 'commandslistene[r]|squeezelite'\n"
        # --- BT-пульт: bt.conf на новый адрес + рестарт слушателей (без bluetoothd) ---
        "BC=/data/opt/bt.conf\n"
        "if [ -f $BC ]; then\n"
        "  tr -d '\\r' < $BC > /tmp/bt.conf.n\n"
        "  PORT=$(grep -E '^server ' /tmp/bt.conf.n | head -1 | grep -oE ':[0-9]+' | head -1)\n"
        "  PORT=${PORT:-:8888}\n"
        "  echo \"server $NEW$PORT\" > /tmp/bt.conf.2\n"
        "  grep -vE '^server ' /tmp/bt.conf.n >> /tmp/bt.conf.2\n"
        "  cp /tmp/bt.conf.2 $BC\n"
        "  for p in $(ps | grep -E 'btke[y]s-(grab|listener)[.]sh|btrc[v]' | awk '{print $1}');"
        " do kill -9 $p 2>/dev/null; done\n"
        "  sleep 1\n"
        "  if [ -x /data/opt/bin/btkeys-grab.sh ]; then\n"
        "    tr -d '\\r' < $BC | awk 'NF>=2 && $1!=\"server\" && $1!=\"default\" && !s[$1]++'"
        " | while read u rest; do\n"
        "      room=$(printf '%s\\n' \"$rest\" | awk '{print $NF}')\n"
        "      setsid sh -c \"while :; do /data/opt/bin/btkeys-grab.sh $u '$room'"
        " >>/tmp/btkeys.err 2>&1; sleep 3; done\" </dev/null >/dev/null 2>&1 &\n"
        "    done\n"
        "    sleep 2; echo \"BT-слушатели перезапущены: btrcv=$(pidof btrcv | wc -w)\"\n"
        "  else\n"
        "    echo 'btkeys-grab.sh нет — слушатели только погашены'\n"
        "  fi\n"
        "  echo '--- bt.conf теперь:'; grep -vE '^#|^$' $BC\n"
        "fi"
    )

def script_room_sync(room: str) -> str:
    """Синк комнаты на станции (переехала в УДЯ): ROOM= в whatplays/commandslistener
    (remount rw/ro) + перезапись uniq-строк bt.conf на «uniq <room>» + рестарт."""
    return (
        "WP1=/data/opt/bin/whatplays.sh\n"
        "WP2=/data/opt/bin/commandslistener.sh\n"
        f"NEW='{room}'\n"
        "OLD=$(grep -hE '^ROOM=' $WP1 $WP2 2>/dev/null | head -1"
        " | sed -e \"s/^ROOM=//\" -e \"s/^['\\\"]//\" -e \"s/['\\\"].*$//\")\n"
        "echo \"room: ${OLD:-?} -> $NEW\"\n"
        "if [ \"$OLD\" != \"$NEW\" ]; then\n"
        "  mount -o remount,rw / 2>/dev/null\n"
        "  for F in $WP1 $WP2; do\n"
        "    [ -f \"$F\" ] && sed -i \"s/^ROOM=.*/ROOM='$NEW'/\" \"$F\"\n"
        "  done\n"
        "  sync; mount -o remount,ro / 2>/dev/null\n"
        "  echo ROOM_updated\n"
        "fi\n"
        "BC=/data/opt/bt.conf\n"
        "if [ -f \"$BC\" ] && [ -n \"$OLD\" ] && [ \"$OLD\" != \"$NEW\" ]; then\n"
        "  grep -E '^server ' \"$BC\" > /tmp/bt.conf.n\n"
        "  awk -v r=\"$NEW\" '!/^(server|#)/ && NF>=2 {print $1, r}' \"$BC\" >> /tmp/bt.conf.n\n"
        "  cp /tmp/bt.conf.n \"$BC\" && cat \"$BC\"\n"
        "fi\n"
        "sh /data/opt/bin/bt-listeners-start.sh 2>&1 | tail -3\n"
    )


# Гашение BT-стека моста с возвратом ВЕНДОРСКОГО bluetoothd (v1.0.5): слушатели
# обеих эпох + супервизоры (обёртки bt-listeners-start и while-цикл демона —
# иначе Entware bluetoothd воскресает через 5с и дерётся с вендорским), затем
# поднимаем /usr/libexec/bluetooth/bluetoothd -E -d (Алиса/bluealsa продолжает).
_BT_STACK_KILL = (
    "for p in $(ps | grep -E 'btke[y]s-(grab|listener)[.]sh|btrc[v]|"
    "bt-listeners-st[a]rt|bt-agent-superviso[r]|bluetooth[d] ' | awk '{print $1}');"
    " do kill -9 $p 2>/dev/null; done; "
    "killall -9 bluetoothd bluetoothctl tail 2>/dev/null; "
    "setsid sh -c 'setsid /usr/libexec/bluetooth/bluetoothd -E -d </dev/null >/dev/null 2>&1 &'"
    " >/dev/null 2>&1; echo 'вендор bluetoothd возвращён'"
)


def script_service(service: str, on: bool) -> str:
    """Вкл/выкл сервиса (только старт/стоп установленного): off = stop + kill +
    перенос init-скрипта в /data/opt/disabled (автостарт снят, rootfs RO);
    on = возврат init-скрипта в /etc/init.d + start. service: sq | ap | wp | bt."""
    service = service or "wp"
    if service == "sq":
        init = "S98squeeze"
        extra_kill = "killall squeezelite 2>/dev/null"
    elif service == "ap":
        init = "S99zairplay-lite1"
        extra_kill = (
            "killall shairport-sync 2>/dev/null; killall nqptp 2>/dev/null; "
            "killall avahi-daemon 2>/dev/null; killall avahi 2>/dev/null"
        )
    elif service == "bt":
        init = "S99btkeys"  # может не существовать — просто скрипт
        extra_kill = _BT_STACK_KILL
    else:
        init = "S97cmdlistener"
        extra_kill = (
            "ps | grep 'commandslistene[r]' | awk '{print $1}' | xargs -r kill 2>/dev/null; "
            "killall alice_ipc_mon tcpcat 2>/dev/null; "
            "ps | grep 'main[d] --cli' | awk '{print $1}' | xargs -r kill 2>/dev/null"
        )
    if on:
        if service == "bt":
            # v1.0.5: «стоп» уносил S99btkeys в disabled, а «старт» не
            # возвращал — после стоп→старт стек не поднимался при ребуте.
            return (
                "D=/data/opt/disabled\n"
                "if [ -f $D/S99btkeys ]; then\n"
                "  mount -o remount,rw /\n"
                "  cp $D/S99btkeys /etc/init.d/S99btkeys\n"
                "  chmod 755 /etc/init.d/S99btkeys\n"
                "  mount -o remount,ro /\n"
                "  echo 'автостарт возвращён'\n"
                "fi\n"
                "sh /data/opt/bin/bt-listeners-start.sh 2>&1; sleep 2\n"
            )
        return (
            "D=/data/opt/disabled\n"
            f"if [ -f $D/{init} ]; then\n"
            "  mount -o remount,rw /\n"
            f"  cp $D/{init} /etc/init.d/{init}\n"
            f"  chmod 755 /etc/init.d/{init}\n"
            "  mount -o remount,ro /\n"
            "  echo 'автостарт возвращён'\n"
            "fi\n"
            f"if [ -f /etc/init.d/{init} ]; then /etc/init.d/{init} start && echo 'start ок';"
            " else echo 'init-скрипта нет — сервис не установлен'; fi\n"
            "sleep 2\n"
        )
    return (
        f"I=/etc/init.d/{init}\n"
        "D=/data/opt/disabled\n"
        "mkdir -p $D\n"
        "[ -f $I ] && $I stop 2>/dev/null\n"
        f"{extra_kill}\n"
        "sleep 1\n"
        "if [ -f $I ]; then\n"
        "  mount -o remount,rw /\n"
        f"  mv $I $D/{init}\n"
        "  mount -o remount,ro /\n"
        "  echo 'автостарт снят'\n"
        "else\n"
        "  echo 'init-скрипта в /etc/init.d нет'\n"
        "fi\n"
    )


def script_service_remove(service: str) -> str:
    """ПОЛНОЕ удаление фичи со станции: stop init + процессы + init-скрипты
    (/etc/init.d и /data/opt/disabled, rootfs RO) + файлы фичи. Бинари-хелперы
    alice_ipc_mon/tcpcat у wp оставляем — без скриптов ничего не делают.
    v1.0.5: ветка bt (раньше «удалить» у BT-пульта попадала в else и сносила
    лок.команды). bt.conf тоже удаляется: uniq-строки восстановит синк v5
    bt-listeners-start из бондов при переустановке."""
    service = service or "wp"
    if service == "sq":
        init = "S98squeeze"
        extra_kill = "killall squeezelite 2>/dev/null"
        rm_files = "rm -f /data/opt/bin/squeezelite"
    elif service == "ap":
        init = "S99zairplay-lite1"
        extra_kill = (
            "killall shairport-sync 2>/dev/null; killall nqptp 2>/dev/null; "
            "killall avahi-daemon 2>/dev/null; killall avahi 2>/dev/null"
        )
        rm_files = "rm -rf /data/opt/airplay"
    elif service == "bt":
        init = "S99btkeys"
        extra_kill = _BT_STACK_KILL
        rm_files = (
            "rm -f /data/opt/bin/btrcv /data/opt/bin/bt-listeners-start.sh "
            "/data/opt/bin/bt-connect.sh /data/opt/bin/btkeys-grab.sh "
            "/data/opt/bt.conf"
        )
    else:
        init = "S97cmdlistener"
        extra_kill = (
            "ps | grep -E 'commandslistene[r]|whatplay[s]' | awk '{print $1}' | xargs -r kill 2>/dev/null; "
            "killall alice_ipc_mon tcpcat 2>/dev/null"
        )
        rm_files = "rm -f /data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh"
    return (
        f"I=/etc/init.d/{init}\n"
        "D=/data/opt/disabled\n"
        "[ -f \"$I\" ] && $I stop 2>/dev/null\n"
        f"{extra_kill}\n"
        "sleep 1\n"
        "mount -o remount,rw / 2>/dev/null\n"
        f"rm -f $I $D/{init} 2>/dev/null\n"
        "mount -o remount,ro / 2>/dev/null\n"
        f"{rm_files}\n"
        f"echo 'удалено: init {init} + файлы фичи'\n"
    )


def script_bt_remove(mac: str) -> str:
    """Отвязка BT-пульта (кнопка «удалить» у пульта): бонд (все хранилища),
    слушатель + супервизор, btmgmt-whitelist, строка bt.conf (пульт-«призрак»
    без бонда тоже вычищается). Порт java scriptBtRemove."""
    return (
        "U=" + mac.lower() + "\n"
        "M=$(echo $U | tr '[:lower:]' '[:upper:]')\n"
        "echo \"отвязываю $M (бонд + слушатель + bt.conf)...\"\n"
        "/opt/bin/bluetoothctl disconnect \"$M\" >/dev/null 2>&1\n"
        "/opt/bin/bluetoothctl remove \"$M\" >/dev/null 2>&1\n"
        "for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/;"
        " do rm -rf \"$D$M\" 2>/dev/null; done\n"
        "for p in $(ps | grep -E \"btke[y]s-(grab|listener)[.]sh $U|btrc[v] $U\" | awk '{print $1}');"
        " do kill -9 $p 2>/dev/null; done\n"
        "if [ -x /opt/bin/btmgmt ]; then printf 'del-device %s\\n' \"$M\" | /opt/bin/btmgmt >/dev/null 2>&1 &"
        " BP=$!; i=0; while [ $i -lt 5 ] && kill -0 $BP 2>/dev/null; do sleep 1; i=$((i+1)); done;"
        " kill -9 $BP 2>/dev/null; fi\n"
        "rm -f \"/tmp/bt.status.$(echo $U | tr ':' '.')\" 2>/dev/null\n"
        "[ -f /data/opt/bt.conf ] && { grep -v \"^$U \" /data/opt/bt.conf >/tmp/bt.conf.x 2>/dev/null;"
        " cp /tmp/bt.conf.x /data/opt/bt.conf; }\n"
        "echo '--- bt.conf теперь:'\n"
        "grep -vE '^#|^$' /data/opt/bt.conf 2>/dev/null\n"
    )


# bt-connect.sh на станции (автопоиск + подключение пульта, фон) — как java btConnect
BT_CONNECT_CMD = (
    "setsid sh -c 'setsid /bin/sh /data/opt/bin/bt-connect.sh </dev/null >/tmp/btc-page.log 2>&1 &'"
    " >/dev/null 2>&1; sleep 1; echo ЗАПУЩЕНО"
)
# v9.4.9+v9.4.12: короткий success-бип «пульт сопряжён» для пути отказа bt_connect —
# guard «пульт уже сопряжён» срабатывает ДО запуска bt-connect.sh, чей быстрый
# выход звучал в v9.4.5; без этого клик при подключённом пульте звучал тишиной.
# Fallback plughw:0,0 — при ALSA-клинче dmix (см. snd_play в bt-connect v9.4.12)
BT_CONFIRM_SOUND_CMD = (
    "F=/data/btremote/success.wav; [ -s \"$F\" ] || F=/data/btremote/ding.wav; "
    "[ -s \"$F\" ] || F=/data/opt/sounds/beep.wav; [ -s \"$F\" ] || exit 0; "
    "for P in $(pidof aplay 2>/dev/null); do kill -9 $P 2>/dev/null; done; "
    "aplay -q \"$F\" >/dev/null 2>&1 & AP=$!; "
    "( sleep 4; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 & wait $AP 2>/dev/null; "
    "[ $? = 0 ] && exit 0; "
    "aplay -D plughw:0,0 -q \"$F\" >/dev/null 2>&1 & AP=$!; "
    "( sleep 4; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 & wait $AP 2>/dev/null; exit 0"
)

# комплект фич рут-станции для переустановки на «чистой» станции
# Актуальные версии фич — в РЕПОЗИТОРИИ (station_features/, сняты со станций
# 17.12: wp с Веранды/Гостиной, bt с Гостиной/Веранды; sq/ap — из
# sa_client/alice-root-wizard payloads). «установить» ставит фичу из этих
# файлов — донор не нужен.
STATION_FEATURE_DIR = Path(__file__).parent / "station_features"

# сервис → ((файл в station_features/<svc>/, путь на станции, exec), …)
SERVICE_FILES: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "wp": (
        ("commandslistener.sh", "/data/opt/bin/commandslistener.sh", True),
        ("alice_ipc_mon", "/data/opt/bin/alice_ipc_mon", True),
        ("tcpcat", "/data/opt/bin/tcpcat", True),
        ("S97cmdlistener", "/etc/init.d/S97cmdlistener", True),
    ),
    "bt": (
        ("btrcv", "/data/opt/bin/btrcv", True),
        ("bt-listeners-start.sh", "/data/opt/bin/bt-listeners-start.sh", True),
        ("bt-connect.sh", "/data/opt/bin/bt-connect.sh", True),
        ("btkeys-grab.sh", "/data/opt/bin/btkeys-grab.sh", True),
        # v9.4.20: персистентный default-agent NoInputNoOutput — без него pair
        # падает AuthenticationFailed (SMP «Passkey entry failed», кейс .105)
        ("bt-agent-supervisor.sh", "/data/opt/bin/bt-agent-supervisor.sh", True),
        # v9: ding bt-connect — пушится станциям (локальный /data/btremote/),
        # никакого скачивания с моста; mp3 станция не играет → wav в репо
        ("sounds/ding.wav", "/data/btremote/ding.wav", False),
        ("sounds/success.wav", "/data/btremote/success.wav", False),
        # v9.4.10: мелодия ошибки «пульт не найден» (Terran Error) — играет
        # bt-connect на fail-выходе поиска
        ("sounds/fail.wav", "/data/btremote/fail.wav", False),
        # v9.4.14: бип нажатий BT-пульта — btkeys-grab играет /data/opt/sounds/
        # beep.wav (Лайтов путь, на свежих станциях его НЕТ → бип молчал,
        # кейс Стрит 29.12); wav в репо из beep.mp3 владельца
        ("sounds/beep.wav", "/data/opt/sounds/beep.wav", False),
        ("S99btkeys", "/etc/init.d/S99btkeys", True),
    ),
    "sq": (
        ("squeezelite", "/data/opt/bin/squeezelite", True),
        ("S98squeeze", "/etc/init.d/S98squeeze", True),
    ),
    "ap": (
        ("airplay.asoundrc", "/data/opt/airplay/.asoundrc", False),
        ("airplay-shairport-sync.conf", "/data/opt/airplay/shairport-sync.conf", False),
        ("S99zairplay-lite1", "/etc/init.d/S99zairplay-lite1", True),
    ),
}


def service_files_available(service: str) -> bool:
    """Есть ли в репо ПОЛНЫЙ комплект файлов фичи (для кнопки «установить»)."""
    manifest = SERVICE_FILES.get(service) or ()
    return bool(manifest) and all(
        (STATION_FEATURE_DIR / service / base).exists() for base, _, _ in manifest
    )


# ==================== разбор статуса и УДЯ-инфо ====================


def parse_kv(res: str) -> dict[str, str]:
    """Строки вида КЛЮЧ=значение с коротким ключом из [A-Z_] (порт parseKv)."""
    kv: dict[str, str] = {}
    for line in (res or "").splitlines():
        i = line.find("=")
        if 0 < i <= 16 and KEY_RE.match(line[:i]):
            kv[line[:i]] = line[i + 1:].strip()
    return kv


def remotes_of(st: dict) -> dict[str, str]:
    """Пульты станции: MAC (lower) → имя (бонды + uniq-строки bt.conf)."""
    out: dict[str, str] = {}
    for entry in str(st.get("btBonds") or "").split(","):
        t = entry.strip()
        sp = t.find(" ")
        mac = t if sp < 0 else t[:sp]
        if not MAC_RE.match(mac):
            continue
        out[mac.lower()] = "" if sp < 0 else t[sp + 1:].strip()
    for line in str(st.get("btConf") or "").split("|"):
        words = line.strip().split()
        if words and MAC_RE.match(words[0]):
            out.setdefault(words[0].lower(), "")
    return out


def learn_oui(root: dict, mac: str) -> None:
    """Рутованная станция = источник OUI-префикса Яндекса (порт learnOui)."""
    if not mac or len(mac) < 8:
        return
    oui = mac[:8].upper()
    if oui not in root["yandexOui"]:
        root["yandexOui"].append(oui)


def is_yandex_mac(mac: str, root: dict) -> bool:
    """MAC начинается с известного OUI-префикса Яндекса."""
    if not mac or len(mac) < 8:
        return False
    return mac[:8].upper() in root.get("yandexOui") or []


def cloud_token(provider) -> str:
    """OAuth-токен облака (CONF_CLOUD_TOKEN, как на «Настройках») для api.iot.yandex.net.

    НЕ Session_id из кук: iot api принимает OAuth Bearer — кука Session_id
    давала HTTP 401 на каждый «обновить всё» (имена/комнаты УДЯ не подтягивались).
    """
    getter = getattr(provider, "get_config_value", None)
    if not callable(getter):
        return ""
    try:
        return str(getter(CONF_CLOUD_TOKEN) or "").strip()
    except Exception:  # noqa: BLE001 — нет токена = нет матчинга, станции не трогаем
        return ""


async def fetch_yandex_info(token: str) -> dict | None:
    """Свежие устройства/комнаты УДЯ (api.iot.yandex.net/v1.0/user/info).

    Возвращает {"devices": [...], "rooms": [{"id","name"}, ...]} или None
    (Яндекс недоступен — текущие данные станций не трогаем, как в java).
    """
    if not token:
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                YANDEX_IOT_INFO_URL,
                headers={"Authorization": f"OAuth {token}"},
            ) as resp:
                if resp.status != 200:
                    LOGGER.warning("stations: iot user/info HTTP %s", resp.status)
                    return None
                data = await resp.json()
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("stations: iot user/info failed: %s", exc)
        return None
    return {
        "devices": [d for d in (data.get("devices") or []) if isinstance(d, dict)],
        "rooms": [r for r in (data.get("rooms") or []) if isinstance(r, dict)],
    }


def yandex_device_by_serial(yinfo: dict | None, serial: str) -> tuple[str, str]:
    """(имя, комната) станции УДЯ по серийнику (SERIAL cmdline = quasar_info.device_id).

    Переименование/переопределение комнаты станции в УДЯ подхватывается здесь.
    """
    if not yinfo or not serial:
        return "", ""
    room_name_by_id = {
        str(r.get("id") or ""): str(r.get("name") or "") for r in yinfo.get("rooms") or []
    }
    for dv in yinfo.get("devices") or []:
        qi = dv.get("quasar_info") or {}
        if not serial == qi.get("device_id"):
            continue
        name = str(dv.get("name") or "")
        room = room_name_by_id.get(str(dv.get("room") or ""), "")
        return name, room
    return "", ""


def player_of_room(ctx, room: str) -> str:
    """Плеер комнаты (ПРАВИЛО ВЛАДЕЛЬЦА: пульт станции рулит плеером КОМНАТЫ,
    привязка комната→плеер — конфиг провайдера). Пусто = в комнате нет плеера."""
    if not room:
        return ""
    try:
        pid = ctx.rooms.get(room)
        if not pid:
            return ""
        player = ctx.mass.players.get_player(pid) if ctx.mass else None
        return player.name if player else ""
    except Exception:  # noqa: BLE001
        return ""


async def local_ip() -> str:
    """Локальный IP хоста (UDP-«connect» к 8.8.8.8 — пакет не отправляется)."""
    loop = asyncio.get_running_loop()

    def _probe() -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                return str(s.getsockname()[0])
            finally:
                s.close()
        except Exception:  # noqa: BLE001
            return ""

    try:
        return await loop.run_in_executor(None, _probe)
    except Exception:  # noqa: BLE001
        return ""


def apply_status_sync(root: dict, st: dict, res: str, yinfo: dict | None) -> str:
    """Разбор вывода script_status() и обновление записи станции (порт applyStatus).

    Имя/комната станции берутся из УДЯ по серийнику (свежий yinfo); если комната
    на станции (ROOM=) не совпала с УДЯ — возвращается команда room_sync
    (вызывающий отправит её по ssh и допишет лог), как java roomSync.
    """
    kv = parse_kv(res)
    mac = kv.get("MAC", "")
    serial = kv.get("SERIAL", "")
    room = kv.get("ROOM", "")
    if mac:
        st["mac"] = mac
        learn_oui(root, mac)
    if serial:
        st["serial"] = serial
    if room:
        st["room"] = room
    name = str(st.get("name") or "")
    if room and (not name or name == "?" or name.startswith("станция ")):
        st["name"] = room
    # УДЯ: НАСТОЯЩЕЕ имя станции и её ТЕКУЩАЯ комната — по серийнику
    room_sync = ""
    if serial and yinfo:
        y_name, y_room = yandex_device_by_serial(yinfo, serial)
        if y_name:
            st["name"] = y_name
        if y_room:
            st["room"] = y_room
            # СИНХРОНИЗАЦИЯ ROOM-ONLY: колонка переехала в УДЯ — обновить
            # ROOM= на станции (whatplays/commandslistener + bt.conf)
            if y_room != room:
                room_sync = y_room
    services = {}
    for key, pref in (("sq", "SQ"), ("ap", "AP"), ("bt", "BT"), ("wp", "WP")):
        services[key] = {
            "inst": kv.get(f"{pref}_INST") == "1",
            "run": kv.get(f"{pref}_RUN") == "1",
        }
    st["services"] = services
    st["aliceId"] = kv.get("ALICEID", "").strip("'\"")
    st["btRemotes"] = kv.get("BT_REMOTES", "0")
    st["btBonds"] = kv.get("BT_BONDS", "")
    st["btConf"] = kv.get("BT_CONF", "")
    # «рулит плеером» — ТОЛЬКО реальный плеер из привязки комната→плеер.
    # bt.conf default теперь хранит КОМНАТУ УДЯ (пишет room_sync), поэтому
    # парсить его в плеер нельзя — иначе в поле «плеер» попадает комната
    # (кейс .115: «рулит плеером: Гостиная» при пустой комнате).
    st["btPlayer"] = ""
    room_player = player_of_room(_current_ctx(), str(st.get("room") or ""))
    if room_player:
        st["btPlayer"] = room_player
    st["statusAt"] = datetime.now().strftime("%d.%m %H:%M")
    return room_sync


# контекст для player_of_room проставляет StationsManager при создании
_current_ctx_holder: list = []


def _current_ctx():
    return _current_ctx_holder[0] if _current_ctx_holder else None


def set_context(ctx) -> None:
    """Проставить ctx для player_of_room (вызывается из StationsManager)."""
    if _current_ctx_holder and _current_ctx_holder[0] is ctx:
        return
    _current_ctx_holder.clear()
    _current_ctx_holder.append(ctx)


# ==================== менеджер: таймер + операции ====================


class StationsManager:
    """Обслуживание станций ТОЛЬКО по нажатию кнопки на странице (автораундов нет).

    «Обновить»/«обновить всё»: script_status() + script_repoint() (полный репойнт
    на IP этого сервера с рестартом сервисов + bt.conf и перезапуск BT-слушателей),
    apply_status, room_sync при переезде колонки в УДЯ. Результаты пишутся
    в config entry `stations`.
    """

    def __init__(self, ctx):
        self._ctx = ctx
        self._busy = False  # дедуп: обновление не должно идти параллельно само с собой
        self.last_round_at = ""
        self.last_round_log = ""
        self.last_scan_rows: list[dict] = []
        # адрес моста, с которым пользователь реально работает в LAN
        # (request.host кнопки на /stations) — приоритетнее UDP-пробы:
        # у хоста два адреса в одной сети (.112 static wlan0 + .123 DHCP
        # end1), проба возвращает адрес default-роута (.123), а станции
        # должны репойнтиться на статический адрес
        self.last_request_host: str = ""
        self.last_scan_at = ""
        self.last_scan_rooted: list[str] = []
        set_context(ctx)

    # --- lifecycle (задач не создаём — работа только по кнопке) ---

    def start(self) -> None:
        LOGGER.info("stations: менеджер готов (обновление по кнопке, автораундов нет)")

    def stop(self) -> None:
        pass

    # --- хранилище через провайдера (config entry CONF_STATIONS) ---

    def _root(self) -> dict:
        provider = getattr(self._ctx, "provider", None)
        raw = ""
        getter = getattr(provider, "stations_raw", None)
        if callable(getter):
            try:
                raw = getter() or ""
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("stations_raw failed: %s", exc)
        return parse_stations_root(raw)

    async def _save(self, root: dict) -> None:
        provider = getattr(self._ctx, "provider", None)
        setter = getattr(provider, "set_stations_root", None)
        if callable(setter):
            await setter(stations_string(root))
        else:  # standalone/sim — некуда persist'ить
            LOGGER.info("stations: провайдера нет — изменения не сохраняются")

    # --- обновление (только по кнопке «Обновить»/«обновить всё») ---

    async def run_round(self, only: str = "") -> str:
        """По станциям: статус + ПОЛНЫЙ репойнт (адрес + рестарт сервисов).
        only = ip или имя станции ('' = все). Сохраняет root, возвращает лог."""
        if self._busy:
            return "предыдущее обновление ещё идёт — подожди и повтори"
        self._busy = True
        try:
            return await self._run_round_inner(only)
        finally:
            self._busy = False

    async def _run_round_inner(self, only: str) -> str:
        root = self._root()
        password = root["sshPassword"]
        token = cloud_token(self._ctx.provider)
        # свежие устройства/комнаты УДЯ (сопоставление станций по серийнику)
        yinfo = await fetch_yandex_info(token) if token else None
        if token and yinfo is None:
            LOGGER.info("stations: yandexInfo недоступен — имена/комнаты УДЯ не обновляются")
        my_ip = await self._server_ip()
        out: list[str] = []
        touched = False
        for st in root["stations"]:
            ip = st["ip"]
            if only and ip != only and st.get("name") != only:
                continue
            out.append(f"=== {st.get('name') or ip} ({ip}) ===")
            script = script_status() + "\n" + script_repoint(my_ip or "127.0.0.1")
            res = await ssh_run(ip, st.get("port", SSH_PORT), password, script)
            out.append(res)
            touched = True
            if not res.startswith(("SSH", "таймаут", "ошибка")):
                room_sync = apply_status_sync(root, st, res, yinfo)
                if room_sync:
                    sync_out = await ssh_run(ip, st.get("port", SSH_PORT), password, script_room_sync(room_sync))
                    out.append(f"room-sync: {room_sync}\n{sync_out}")
                    LOGGER.info("stations room-sync %s -> %s", ip, room_sync)
                # ALICEID-сверка (владелец 18.12): чужой профиль Алисы в скрипте
                # станции -> объявления уходят на колонку донора. «Обновить»
                # перепрописывает ALICEID по привязке комнаты и перезапускает
                # слушателя
                alice_id = self._quasar_uuid_for_serial(yinfo, str(st.get("serial") or ""))
                if alice_id and str(st.get("aliceId") or "") != alice_id:
                    fix = (
                        "mount -o remount,rw / 2>/dev/null\n"
                        f"sed -i 's/^ALICEID=.*/ALICEID={alice_id}/' "
                        "/data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh 2>/dev/null\n"
                        "mount -o remount,ro / 2>/dev/null\n"
                        "/etc/init.d/S97cmdlistener stop 2>/dev/null\n"
                        "ps | grep 'commandslistene[r]' | awk '{print $1}' | xargs -r kill 2>/dev/null\n"
                        "/etc/init.d/S97cmdlistener start 2>/dev/null\n"
                        "echo ALICEID_synced\n"
                    )
                    out.append(await ssh_run(ip, st.get("port", SSH_PORT), password, fix))
                    st["aliceId"] = alice_id
                    LOGGER.info("stations alice-sync %s -> %s", ip, alice_id[:12])
            else:
                st["statusAt"] = datetime.now().strftime("%d.%m %H:%M")
        if only and not touched:
            out.append(f"станция не найдена: {only}")
        if touched and root["stations"]:
            await self._save(root)
        self.last_round_at = datetime.now().strftime("%d.%m %H:%M")
        self.last_round_log = "\n".join(out)
        LOGGER.info("stations обновление %s:\n%s", only or "ALL", self.last_round_log)
        return self.last_round_log

    # --- точечные операции (по ip, пароль из root) ---

    async def op_ssh(self, ip: str, script: str, timeout: int = SSH_RUN_TIMEOUT) -> str:
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        port = st.get("port", SSH_PORT) if st else SSH_PORT
        return await ssh_run(ip, port, root["sshPassword"], script, timeout)

    async def op_ssh_bytes(self, ip: str, script: str) -> bytes:
        """Сырой stdout команды на станции (cat файлов для релея фич)."""
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        port = st.get("port", SSH_PORT) if st else SSH_PORT
        return await ssh_run_bytes(ip, port, root["sshPassword"], script)

    async def bt_connect(self, ip: str) -> str:
        """bt-connect.sh на станции (автопоиск + подключение пульта, фон).

        v1.0.5: комнату СТАНЦИИ передаём вторым аргументом ($2=room) — раньше
        скрипт брал комнату из default-строки bt.conf, и протухший default
        (кейс .132: default «Гостиная» при станции в «Гараж») отправлял
        новый пульт рулить чужой комнатой (Гостиная → HomePod1 вместо
        Гараж → JBL white). Одинарные кавычки из комнаты вычищаем — room
        вклеивается внутрь одинарных кавычек setsid sh -c '...'."""
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        room = str((st or {}).get("room") or "").strip().replace("'", "")
        cmd = BT_CONNECT_CMD
        if room:
            # комната = ВТОРОЙ аргумент ($2=room), первый — MAC (пусто = автопоиск).
            # ВАЖНО: payload BT_CONNECT_CMD обёрнут в одиночные кавычки
            # (sh -c '…') — вставлять комнату надо В ДВОЙНЫХ: соседние '…'
            # склеиваются в одно слово и комната снова попадает в $1
            # (баг v1.0.5-v9.0: скрипт «искал» в скане имя комнаты —
            # пульт не находился никогда)
            cmd = cmd.replace(
                "/data/opt/bin/bt-connect.sh ",
                f'/data/opt/bin/bt-connect.sh "" "{room}" ', 1)
        # v9.4.4: НЕ убивать прогон в фазе CONNECT (жать кнопки!) — клики каждые
        # ~80с убивали connect-цикл до успеха (кейс Гараж 24.12 BPR2S: НАЙДЕН →
        # connect-цикл → клик → kill → снова поиск, по кругу). Файл фазы пишет
        # bt-connect.sh (v9.4.4) на входе в шаг 4; staleness 240с — зависший
        # прогон (убит сторожем RUN_MAX) не блокирует новые клики вечно.
        try:
            ph = (await self.op_ssh(
                ip, "cat /tmp/btc-phase 2>/dev/null", timeout=10)).strip()
            parts = ph.split()
            if (len(parts) == 2 and parts[0] == "connect"
                    and parts[1].isdigit()
                    and time.time() - int(parts[1]) < 240):
                return ("сопряжение уже идёт — фаза подключения (до ~2 мин). "
                        "ЖМИТЕ КНОПКИ ПУЛЬТА и не перезапускайте: страница "
                        "обновится сама по готовности (бип)")
        except Exception:  # noqa: BLE001 — фазу не прочитали → обычный запуск
            pass
        # v9.4.6: сопряжение — только когда пульта НЕТ (владелец 24.12: кнопку
        # показываем лишь при отсутствии пульта; живая проверка бондов — статус
        # страницы мог протухнуть со времени последнего «обновить»). Замена =
        # «удалить» пульт, затем кнопка/клик снова работают.
        try:
            raw_bonds = (await self.op_ssh(
                ip,
                "for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ "
                "/data/bluez_data/lib/bluetooth/*/; do ls \"$D\" 2>/dev/null; done "
                "| grep -E '^[0-9A-F:]{17}$' | sort -u | head -3",
                timeout=10))
            # строка бонда — строго MAC (мусор/чужой вывод не триггерит отказ)
            bonds = [ln.strip() for ln in raw_bonds.splitlines()
                     if MAC_RE.match(ln.strip())]
            if bonds:
                # протухший статус страницы — подтянуть свежий: кнопка скроется
                # (bt_connect статус не синхронизирует, «обновить» мог не быть)
                try:
                    res = await self.op_ssh(ip, script_status(), timeout=15)
                    apply_status_sync(root, st, res, None)
                    await self._save(root)
                except Exception:  # noqa: BLE001 — статус не критичен для отказа
                    pass
                # v9.4.9: короткий success-бип «пульт сопряжён» — звуковая
                # обратная связь клика (сам guard отказывает до запуска
                # bt-connect.sh, чей быстрый выход звучал в v9.4.5)
                try:
                    await self.op_ssh(ip, BT_CONFIRM_SOUND_CMD, timeout=10)
                except Exception:  # noqa: BLE001 — звук не критичен для отказа
                    pass
                return (f"пульт уже сопряжён ({bonds[0].upper()}) — "
                        "поиск не запускается. Замена: нажмите «удалить» у "
                        "пульта в списке, затем «подключить пульт»")
        except Exception:  # noqa: BLE001 — бонды не прочитались → обычный запуск
            pass
        # v9.1: каждый клик «подключить пульт» гасит прежние попытки —
        # иначе копии пишут в один bt-scan.out и душат скан друг друга
        kill_prev = ("kill -9 $(ps | grep 'bt-conn[e]ct.sh' | "
                     "sed 's/^ *//;s/ .*//') 2>/dev/null; ")
        return await self.op_ssh(ip, kill_prev + cmd)

    async def bt_remove(self, ip: str, mac: str) -> str:
        """Отвязать пульт + свежий статус (как java btRemove)."""
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        if not st:
            return f"станция не найдена: {ip}"
        res = await self.op_ssh(ip, script_bt_remove(mac) + "\n" + script_status())
        apply_status_sync(root, st, res, None)
        await self._save(root)
        return res

    async def service(self, ip: str, service: str, on: bool) -> str:
        """Вкл/выкл сервиса + свежий статус (как java serviceOn/Off).

        bt + on: если файлов фичи на станции нет (после «удалить»), обычный
        script_service зовёт отсутствующий bt-listeners-start.sh и ничего не
        происходит. «Старт» обязан включать BT даже с нуля (владелец 23.12) —
        сначала полная установка из репо (features_install_repo, в конце сама
        запускает слушателей и применяет статус), иначе — обычный старт.
        """
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        if not st:
            return f"станция не найдена: {ip}"
        if service == "bt" and on:
            probe = await self.op_ssh(
                ip,
                "if [ -x /data/opt/bin/bt-listeners-start.sh ]; "
                "then echo HAVE_BT_FILES; else echo MISS_BT_FILES; fi",
            )
            if "HAVE_BT_FILES" not in probe:
                return await self.features_install_repo(ip, service)
        res = await self.op_ssh(ip, script_service(service, on) + "\n" + script_status())
        apply_status_sync(root, st, res, None)
        await self._save(root)
        return res

    async def service_remove(self, ip: str, service: str) -> str:
        """ПОЛНОЕ удаление фичи + свежий статус (как java serviceRemove)."""
        root = self._root()
        st = find_by_ip(root["stations"], ip)
        if not st:
            return f"станция не найдена: {ip}"
        res = await self.op_ssh(ip, script_service_remove(service) + "\n" + script_status())
        apply_status_sync(root, st, res, None)
        await self._save(root)
        return res

    async def _server_ip(self) -> str:
        """Адрес моста для репойнта станций (bt.conf/SAC слушателя).

        Приоритет: 1) адрес из ЗАПРОСА пользователя (кнопки /stations ходят
        на тот адрес, по которому он реально открывает мост — статический
        .112); 2) mass.streams.base_url (может указывать на старый DHCP-адрес
        — тогда он НЕ должен перебивать явный request host); 3) UDP-проба
        local_ip() (адрес default-роута — самый ненадёжный).

        Хост может иметь несколько адресов в одной LAN (кейс 16.12: static
        .112 на wlan0 + DHCP .123 на end1)."""
        rh = str(getattr(self, "last_request_host", "") or "").strip()
        if rh and not rh.startswith("127.") and rh != "localhost":
            return rh
        try:
            burl = str(getattr(
                getattr(getattr(self._ctx, "mass", None), "streams", None),
                "base_url", "",
            ) or "")
            host = burl.split("//")[-1].split(":")[0].strip()
            if host:
                return host
        except Exception:  # noqa: BLE001 — фолбэк на UDP-пробу
            pass
        return await local_ip()

    @staticmethod
    def _quasar_uuid_for_serial(yinfo: dict | None, serial: str) -> str:
        """УДЯ-UUID станции (dv.id) — цель сценария «SA voice» в voice_say.

        Устройство ищется по серийнику (quasar_info.device_id == serial).
        НЕ путать с hex-id навыка «Раз Два» (alice_rooms) — другой idSpace:
        кейс 18.12 — hex в ALICEID давал 404 DEVICE_NOT_FOUND на voice_say.
        Пусто -> станции нет в УДЯ/нет yinfo (вызывающий оставит ALICEID).
        """
        if not yinfo or not serial:
            return ""
        for dv in yinfo.get("devices") or []:
            qi = dv.get("quasar_info") or {}
            if str(qi.get("device_id") or "") == serial:
                dv_id = str(dv.get("id") or "")
                if dv_id:
                    return dv_id
                return str(qi.get("uuid") or "")
        return ""

    async def features_install_repo(
        self, ip: str, service: str, server_ip: str | None = None
    ) -> str:
        """Установить фичу ИЗ РЕПОЗИТОРИЯ (station_features/<svc>/).

        Не зависит от станции-донора: файлы — актуальные версии, снятые
        в репо 17.12 (wp/bt) и из alice-root-wizard (sq/ap). После записи —
        bt.conf/room-sync/SAC (wp/bt), Entware+уникализация (ap),
        имя плеера = комната (sq), старт init, обновление статуса.
        server_ip — адрес моста для SAC/bt.conf станции (по умолчанию
        mass.streams.base_url → local_ip).
        """
        service = (service or "").strip()
        manifest = SERVICE_FILES.get(service) or ()
        if not manifest:
            return (
                f"установка из репо недоступна для фичи {service!r}: файлы не "
                "хранятся в репо"
            )
        # v9.4.19: btrcv по архитектуре станции — Лайты aarch64 → основная сборка;
        # Стрит .105 (armv7l, Amlogic) → armv7-сборка (aarch64-ELF на armv7 не
        # исполняется: кейс 25.12 «фича установлена, но не стартует» — шелл читал
        # бинарник как скрипт). bt/btrcv-armv7 — статик ARM 32-bit (armhf-build).
        station_arch = ""
        try:
            station_arch = (await self.op_ssh(
                ip, "uname -m", timeout=10)).strip()
        except Exception:  # noqa: BLE001 — арх не определили → основная сборка
            station_arch = ""
        need_armv7 = station_arch.startswith("armv7")
        if need_armv7 and not (STATION_FEATURE_DIR / service / "btrcv-armv7").exists():
            return "в репо нет btrcv-armv7 (для armv7-станции)"
        missing = [
            base for base, _, _ in manifest
            if not (STATION_FEATURE_DIR / service /
                    ("btrcv-armv7" if base == "btrcv" and need_armv7 else base)).exists()
        ]
        if missing:
            return f"в репо нет файлов: {', '.join(missing)}"
        root = self._root()
        st_t = find_by_ip(root["stations"], ip)
        room = str((st_t or {}).get("room") or "")
        server_ip = server_ip or await self._server_ip()
        password = root["sshPassword"]
        port_t = (st_t or {}).get("port", SSH_PORT) if st_t else SSH_PORT
        out: list[str] = [
            f"фичи ({service}) из репо → {ip}; комната: {room or '?'}"
        ]
        await self.op_ssh(ip, "mount -o remount,rw / 2>/dev/null")
        for base, path, executable in manifest:
            src = "btrcv-armv7" if base == "btrcv" and need_armv7 else base
            data = (STATION_FEATURE_DIR / service / src).read_bytes()
            await self.op_ssh(ip, f"mkdir -p '{path.rsplit('/', 1)[0]}'")
            await ssh_put(ip, port_t, password, path, data, executable)
            out.append(f"  {path}: ok ({len(data)} байт)")
        await self.op_ssh(ip, "mount -o remount,ro / 2>/dev/null")
        # УДЯ-истина по серийнику: UUID устройства (цель voice_say) и комната.
        # Авторитетнее сохранённой записи: комната могла уехать в УДЯ, а в
        # записи остаться с прошлого repos-инсталла («Гостиная» у Улицы).
        ud_uuid = ud_room = ""
        try:
            provider = getattr(self._ctx, "provider", None)
            token = str(provider.get_config_value("cloud_token") or "").strip() if provider else ""
            yinfo = await fetch_yandex_info(token) if token else None
            serial = str((st_t or {}).get("serial") or "")
            for dv in (yinfo or {}).get("devices") or []:
                qi = dv.get("quasar_info") or {}
                if str(qi.get("device_id") or "") == serial:
                    ud_uuid = str(dv.get("id") or "")
                    ud_room = next(
                        (str(rr.get("name") or "") for rr in (yinfo or {}).get("rooms") or []
                         if str(rr.get("id") or "") == str(dv.get("room") or "")), "")
                    break
        except Exception:  # noqa: BLE001 — УДЯ недоступна: не трогаем
            pass
        room_for_scripts = ud_room or room
        bt_conf = f"server {server_ip}:8888\ndefault {room_for_scripts}\n"
        if service in ("wp", "bt"):
            tail = (
                "mount -o remount,rw / 2>/dev/null\n"
                "mkdir -p /data/opt\n"
                # существующий bt.conf: обновить только строки server/default —
                # строки привязок пультов (кейс Гостиной: G20S PRO) сохранить;
                # нового файла — создать целиком
                "if [ -f /data/opt/bt.conf ]; then\n"
                f"  sed -i 's|^server .*|server {server_ip}:8888|' /data/opt/bt.conf\n"
                f"  sed -i 's|^default .*|default {room}|' /data/opt/bt.conf\n"
                "else\n"
                f"  printf 'server {server_ip}:8888\\ndefault {room}\\n' > /data/opt/bt.conf\n"
                "fi\n"
                # SAC слушателя — тоже на актуальный адрес моста (в репо-снапшоте
                # командlistener-а остался адрес донорской станции)
                f"sed -i 's|http://[0-9.]*:8888|http://{server_ip}:8888|g' "
                "/data/opt/bin/commandslistener.sh\n"
                # ROOM слушателя — комната станции (в репо-снапшоте донорская
                # «Гостиная»; кавычки обязательны: комнаты бывают с пробелом)
                f"sed -i \"s/^ROOM=.*/ROOM='{room_for_scripts}'/\" "
                "/data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh 2>/dev/null\n"
            )
            # ALICEID — профиль Алисы, привязанный к КОМНАТЕ станции (в репо-
            # снапшоте донорский: иначе озвучка уходит на колонку донора —
            # кейс 18.12: спросили на Веранде, ответил Лайт Гостиной)
            alice_id = ""
            try:
                provider = getattr(self._ctx, "provider", None)
                token = str(provider.get_config_value("cloud_token") or "").strip() if provider else ""
                yinfo = await fetch_yandex_info(token) if token else None
                alice_id = self._quasar_uuid_for_serial(
                    yinfo, str((st_t or {}).get("serial") or ""))
            except Exception:  # noqa: BLE001 — нет yinfo: ALICEID не трогаем
                alice_id = ""
            if ud_uuid:
                tail += (
                    "mount -o remount,rw / 2>/dev/null\n"
                    f"sed -i 's/^ALICEID=.*/ALICEID={ud_uuid}/' "
                    "/data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh 2>/dev/null\n"
                    "mount -o remount,ro / 2>/dev/null\n"
                )
            tail += (
                "mount -o remount,ro / 2>/dev/null\n"
                + script_service(service, True)
                + "\n" + script_status()
            )
        elif service == "sq":
            # имя squeezelite-плеера в Lyrion = комната станции (как squeezelite.sh)
            tail = (
                f"sed -i 's#^N=.*#N=\\\"{room}\\\"#' /etc/init.d/S98squeeze\n"
                "mount -o remount,ro / 2>/dev/null\n"
                + script_service("sq", True)
                + "\n" + script_status()
            )
        else:  # ap
            # Entware: shairport-sync/nqptp/avahi + уникальный avahi host-name
            tail = (
                "/opt/bin/opkg update >/dev/null 2>&1 || true\n"
                "/opt/bin/opkg install shairport-sync nqptp avahi >/dev/null 2>&1 || true\n"
                "SN=$(tr ' ' '\\n' < /proc/cmdline | grep androidboot.serialno | cut -d= -f2)\n"
                "[ -n \"$SN\" ] && sed -i \"s#yandexmicro-[A-Za-z0-9_-]*#yandexmicro-$SN#g\" "
                "/etc/init.d/S99zairplay-lite1\n"
                "mount -o remount,ro / 2>/dev/null\n"
                + script_service("ap", True)
                + "\n" + script_status()
            )
        out.append(f"TAIL-DEBUG:\n{tail}")
        res = await self.op_ssh(ip, tail)
        if ud_room:
            st_t["room"] = ud_room
        if ud_uuid:
            st_t["aliceId"] = ud_uuid
        if st_t is not None:
            apply_status_sync(root, st_t, res, None)
            await self._save(root)
        if service in ("wp", "bt"):
            out.append(f"  bt.conf: {bt_conf.replace(chr(10), ' | ')}")
        out.append(f"  статус: {res[:220]}")
        return "\n".join(out)

    # --- список/скан ---

    async def add_station(self, ip_or_line: str) -> str:
        """Добавить станцию по ip («*» = все найденные с рутом после скана).

        Сразу после добавления — опрос статуса (mac/sn/фичи) + имя/комната
        из УДЯ по серийнику: строка появляется в списке уже осмысленной,
        а не «станция ip» с пустой комнатой до первого «обновить всё».
        """
        root = self._root()
        targets = self.last_scan_rooted if ip_or_line.strip() in ("*", "ALL") else [ip_or_line]
        out: list[str] = []
        added: list[dict] = []
        for raw in targets:
            ip = extract_ip(raw)
            if not ip or find_by_ip(root["stations"], ip):
                continue
            st = dict(EMPTY_STATION)
            st["ip"] = ip
            st["port"] = SSH_PORT
            root["stations"].append(st)
            added.append(st)
        if not added:
            return "Новых станций нет — все уже в списке"
        provider = getattr(self._ctx, "provider", None)
        token = cloud_token(provider)
        yinfo = await fetch_yandex_info(token) if token else None
        password = root["sshPassword"]
        for st in added:
            res = await ssh_run(st["ip"], st["port"], password, script_status())
            at = datetime.now().strftime("%d.%m %H:%M")
            if res.startswith(("SSH", "таймаут", "ошибка")):
                st["name"] = f"станция {st['ip']}"
                st["statusAt"] = at
                out.append(f"добавлена {st['ip']} — статус недоступен ({res.splitlines()[0][:80]})")
                continue
            apply_status_sync(root, st, res, yinfo)
            if not str(st.get("name") or ""):
                st["name"] = f"станция {st['ip']}"
            out.append(
                f"добавлена {st['ip']}: {st.get('name')}"
                f" / комната: {st.get('room') or '?'}"
            )
        await self._save(root)
        return "\n".join(out)

    async def udja_debug(self) -> str:
        """Диагностика сопоставления «серийник списка ↔ устройства УДЯ».

        Показывает для каждой станции, что вернул матч по серийнику
        (quasar_info.device_id), и quasar-устройства УДЯ вне списка —
        чтобы было видно, почему у станции пустые имя/комната.
        """
        root = self._root()
        provider = getattr(self._ctx, "provider", None)
        token = cloud_token(provider)
        yinfo = await fetch_yandex_info(token) if token else None
        if not yinfo:
            return (
                "УДЯ недоступен (нет токена или api не ответил) — "
                "матч имени/комнаты по серийнику невозможен"
            )
        out = [
            f"УДЯ: устройств {len(yinfo['devices'])}, комнат {len(yinfo['rooms'])}"
        ]
        for st in root["stations"]:
            serial = str(st.get("serial") or "")
            if not serial:
                out.append(f"{st['ip']}: серийника нет — нажми «обновить» на станции")
                continue
            y_name, y_room = yandex_device_by_serial(yinfo, serial)
            out.append(
                f"{st.get('name') or st['ip']} ({st['ip']}) sn={serial[:10]}… → "
                + (
                    f"УДЯ: «{y_name}», комната «{y_room}»"
                    if y_name
                    else "В УДЯ НЕ НАЙДЕН (имя/комната не подтягиваются)"
                )
            )
        known = {str(st.get("serial") or "") for st in root["stations"]}
        extra: list[str] = []
        for dv in yinfo["devices"]:
            qi = dv.get("quasar_info") or {}
            did = str(qi.get("device_id") or "")
            if not did or did in known:
                continue
            room = next(
                (
                    str(r.get("name") or "")
                    for r in yinfo["rooms"]
                    if str(r.get("id") or "") == str(dv.get("room") or "")
                ),
                "",
            )
            extra.append(f"  «{dv.get('name')}» sn={did[:10]}… комната «{room}»")
        if extra:
            out.append("quasar-устройства УДЯ вне списка станций:")
            out.extend(extra[:15])
        return "\n".join(out)

    async def remove_station(self, ip: str) -> str:
        """Убрать станцию из списка (на самой станции ничего не делается)."""
        root = self._root()
        before = len(root["stations"])
        root["stations"] = [s for s in root["stations"] if s["ip"] != ip]
        removed = before - len(root["stations"])
        await self._save(root)
        return (
            f"Станция {ip} убрана из списка (на самой станции ничего не удалено)"
            if removed
            else f"станция не найдена: {ip}"
        )

    async def scan(self) -> str:
        """Автопоиск в своей /24: :2222 (рут ssh) и :5555 (adb), затем ARP → MAC."""
        base = await local_ip()
        if not base:
            return "ошибка: не удалось определить локальный ip"
        prefix = base.rsplit(".", 1)[0]
        t0 = datetime.now()
        sem = asyncio.Semaphore(64)

        async def probe(ip: str, port: int) -> bool:
            try:
                async with asyncio.timeout(0.7):
                    _, writer = await asyncio.open_connection(ip, port)
                    writer.close()
                    return True
            except Exception:  # noqa: BLE001 — refused/timeout = закрыт
                return False

        async def check(ip: str) -> tuple[str, bool, bool]:
            async with sem:
                p2 = await probe(ip, 2222)
                p5 = await probe(ip, 5555)
            return ip, p2, p5

        hosts = await asyncio.gather(*(check(f"{prefix}.{i}") for i in range(1, 255)))
        arp = read_arp()  # ПОСЛЕ скана: попытки connect наполняют ARP-таблицу
        root = self._root()
        rows: list[dict] = []
        rooted: list[str] = []
        for ip, p2, p5 in hosts:
            if ip == base:
                continue
            mac = arp.get(ip, "")
            if not p2 and not p5 and not mac:
                continue  # хост не отвечает — не показываем
            rows.append({
                "ip": ip,
                "mac": mac,
                "p2": p2,
                "p5": p5,
                "yandex": is_yandex_mac(mac, root),
            })
            if p2:
                rooted.append(ip)
        self.last_scan_rows = rows
        self.last_scan_rooted = rooted
        sec = int((datetime.now() - t0).total_seconds())
        self.last_scan_at = f"{prefix}.0/24, {sec} с"
        summary = (
            f"Скан {prefix}.0/24 завершён за {sec} с; "
            f"с рутом (:2222): {len(rooted)}, устройств в ARP: {len(arp)}"
        )
        LOGGER.info("stations scan: rooted=%s arp=%d", rooted, len(arp))
        return summary


def read_arp() -> dict[str, str]:
    """ARP-таблица хоста (/proc/net/arp): ip → mac (после скана там живые хосты)."""
    out: dict[str, str] = {}
    try:
        with open("/proc/net/arp", encoding="ascii", errors="replace") as fh:
            next(fh)  # строка заголовка
            for line in fh:
                parts = line.split()
                if len(parts) < 6:
                    continue
                ip, _hw, flags, _tmp, _dev, mac = parts[:6]
                if flags != "0x0" and MAC_RE.match(mac):
                    out[ip] = mac.lower()
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("read /proc/net/arp error: %s", exc)
    return out


# ==================== страница /stations (контент для _page_shell phrases) ====================


def _esc(text) -> str:
    return (
        str(text if text is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _sbtn(name: str, ip: str, args: str, label: str, warn: bool = False) -> str:
    cls = " class='btn-s danger'" if warn else " class='btn-s'"
    return (
        f"<form style='display:inline;padding:0;border:none;background:none' "
        f"method='post' action=''>"
        f"<input type='hidden' name='name' value='{_esc(name)}'>"
        f"<input type='hidden' name='ip' value='{_esc(ip)}'>"
        f"<input type='hidden' name='op' value='{args}'>"
        f"<button{cls}>{label}</button></form>"
    )


def _service_html(st: dict, key: str, title: str, installable: bool = False) -> str:
    """Сервисная ячейка: «работает/остановлен/не установлен» + кнопки
    вкл/выкл/удалить (у установленного) или «установить» (у отсутствующего,
    если файлы фичи есть в репо) — порт java-ячеек сервисов."""
    info = (st.get("services") or {}).get(key) or {}
    ip = st.get("ip", "")
    if not info.get("inst"):
        if installable:
            btn = _sbtn("", ip, f"inst:{key}", "установить")
            if key == "bt":
                # «старт» в не-установленном состоянии: фича обязана включаться
                # кнопкой старт даже после «удалить» (владелец 23.12) —
                # mgr.service() поднимет её переустановкой из репо (self-heal).
                btn += " " + _sbtn("", ip, f"srv:{key}:on", "старт")
            return f"<span class='off'>{title}: не установлен</span> {btn}"
        return (
            f"<span class='off'>{title}: не установлен "
            "<span class='muted'>(файлы в репо отсутствуют — установка донором)</span></span>"
        )
    state = (
        "<span class='ok'>работает</span>" if info.get("run") else "<span class='bad'>остановлен</span>"
    )
    btns = (
        _sbtn("", ip, f"srv:{key}:off", "стоп")
        + _sbtn("", ip, f"srv:{key}:on", "старт")
        + _sbtn("", ip, f"srvrm:{key}", "удалить", warn=True)
    )
    return f"<span class='srv muted'>{title}:</span> {state} {btns}"


def _station_row(n: int, st: dict) -> str:
    """Строка таблицы станции — №, статус, пульты, сервисы, кнопки
    (обновить / фичи с донора, если комплект не установлен / убрать)."""
    ip = st.get("ip", "")
    name = st.get("name") or ip
    services = st.get("services") or {}
    at = _esc(st.get("statusAt") or "")
    mac = _esc(st.get("mac") or "?")
    serial = _esc(st.get("serial") or "?")
    room = _esc(st.get("room") or "?")

    status_line = (
        f"<span class='muted'>{at}</span> mac={mac} sn={serial} комната=<b>{room}</b>"
    )
    cell_status = (
        f"<a href='http://{_esc(ip)}:8080' target='_blank'>{_esc(name)}</a> ({_esc(ip)})<br>"
        f"{status_line}"
    )

    remotes = remotes_of(st)
    remotes_html = _esc(str(st.get("btRemotes") or "0")) + " шт"
    if remotes:
        items = "".join(
            f"<li>{_esc(mac_addr.upper() + (' ' + nm if nm else ''))} "
            f"{_sbtn('', ip, f'btrm:{mac_addr}', 'удалить', warn=True)}</li>"
            for mac_addr, nm in remotes.items()
        )
        remotes_html += f"<ul style='margin:4px 0 0 16px;padding:0'>{items}</ul>"
    # «подключить пульт» — только когда пульта НЕТ (удалён или не подключалось
    # ни разу; владелец 24.12 — замена прежнего «всегда при установленном BT»,
    # 22.12): при сопряжённом пульте кнопка скрыта — замена через «удалить»
    # в списке выше (правило «один пульт на Лайт»). Серверная проверка живых
    # бондов — в bt_connect() (статус страницы мог протухнуть).
    if (services.get("bt") or {}).get("inst"):
        if not remotes:
            remotes_html += " " + _sbtn("", ip, "btconn", "подключить пульт")
        else:
            remotes_html += (
                " <span class='muted'>(замена пульта — сначала «удалить»)</span>"
            )
    bt_cell = remotes_html
    bt_conf = str(st.get("btConf") or "")
    if bt_conf:
        bt_cell += f"<br><span class='muted'>bt.conf: {_esc(bt_conf)}</span>"
    player = str(st.get("btPlayer") or "")
    if player:
        bt_cell += f"<br><span class='muted'>рулит плеером: <b>{_esc(player)}</b></span>"

    # сервисные ячейки («установить» — только если комплект файлов в репо)
    sq = _service_html(st, "sq", "squeezelite", service_files_available("sq"))
    ap = _service_html(st, "ap", "AirPlay", service_files_available("ap"))
    wp = _service_html(st, "wp", "лок.команды", service_files_available("wp"))
    bt = _service_html(st, "bt", "BT-пульт", service_files_available("bt"))

    # донорная кнопка «фичи (с <ip>)» — только если комплекта НЕТ в репо
    # (когда wp/bt покрываются репо — установка из station_features, донор не нужен)
    repo_ready = service_files_available("wp") and service_files_available("bt")

    buttons = (
        _sbtn("", ip, "upd", "обновить")
        + _sbtn("", ip, "rm", "убрать из списка", warn=True)
    )

    return (
        f"<tr>"
        f"<td class='n'>{n}</td>"
        f"<td>{cell_status}</td>"
        f"<td>{sq}</td>"
        f"<td>{ap}</td>"
        f"<td>{wp}</td>"
        f"<td>{bt}</td>"
        f"<td>{bt_cell}</td>"
        f"<td>{buttons}</td>"
        f"</tr>"
    )


def _station_terminal_form(stations: list[dict]) -> str:
    """Форма «выполнить на станции» (отладка: произвольный скрипт по SSH,
    вывод в pre#out). Только для рутованных станций с известным паролем."""
    opts = "".join(
        f"<option value='{_esc(st.get('ip') or '')}'>"
        f"{_esc(st.get('name') or st.get('ip'))}</option>"
        for st in stations
    )
    return (
        "<fieldset><legend><b>Выполнить на станции (SSH)</b></legend>"
        "<form method='POST' action='/stations' class='panel'>"
        f"<select name='ip'>{opts}</select> "
        "<input type='hidden' name='op' value='run'> "
        "<input type='text' name='script' size='60' placeholder='ps | grep -i listener' "
        "style='font-family:ui-monospace,monospace'> "
        "<button type='submit' class='btn-s'>выполнить</button>"
        "</form><small>Вывод — в журнале ниже. Скрипты фич: /data/opt/bin/.</small></fieldset>"
    )


# светлые стили страницы (поверх каркаса _page_shell): таблицы станций/скана,
# статусы ok/bad/off, кнопка-«опасная», лог операций
PAGE_INNER_STYLE = """
 .st td:first-child, .sc td:first-child { width:auto; font-weight:normal;
   color:#666; text-align:right; }
 .ok { color:#3c763d; } .bad { color:#a94442; } .off { color:#999; }
 .muted { color:#777; } .srv { font-size:12px; }
 .cmdt { font-size:inherit; margin:0; }
 .cmdt th { text-align:left; padding:0 12px 4px 0; }
 .cmdt td { color:inherit; padding:2px 12px 2px 0; vertical-align:top; }
 .cmdt .sp td { height:10px; padding:0; }
 button.danger { color:#a94442; border-color:#c94f44; background:#fbf0ef; }
 pre#out { margin:0 0 16px; padding:10px 12px; background:#f6f6f6;
   border:1px solid #ddd; white-space:pre-wrap; min-height:1em;
   font:12px/1.5 ui-monospace,monospace; }
 form.panel { margin:0 0 16px; }
 form.panel button { margin-left:8px; }
"""


# Голосовые команды лок.команд (commandslistener v8) — таблица на странице.
# ПРАВИЛО: меняем фичу (station_features/wp/commandslistener.sh) — обновляй
# этот список на этой же правке; синхронизацию сторожит тест
# test_stations_wp_commands_list_matches_script.
# Формат: (фраза-триггер без «Алиса,» — префикс добавляет рендер, описание).
WP_COMMANDS = [
    ("что играет", "озвучивает «артист — трек» плеера комнаты"),
    ("дальше / назад", "следующий / предыдущий трек"),
    ("повтор", "вкл/выкл повтор очереди (с озвучкой состояния)"),
    ("рандом", "вкл/выкл перемешивания (с озвучкой)"),
    ("переключи сюда", "перевести текущую музыку в плеер этой комнаты"),
    ("переключи музыку в/на Комнату/Плеер",
     "передать музыку плееру другой комнаты или плееру по имени "
     "(ответ, если не найдено)"),
    ("выбери колонку Имя", "привязать пульт/команды этой комнаты к плееру Имя"),
    ("спотифай / spotify [альбом|трек|плейлист] Запрос", "поиск Spotify"),
    ("избранное Имя", "избранное MA по имени"),
    ("файл Исполнитель", "Поиск в локальных файлах"),
    ("найди Исполнитель", "Поиск глобально в библиотеке"),
    ("радио Имя", "радиостанция по имени"),
    ("лимит N", "задать лимит громкости комнаты"),
    ("какой лимит", "узнать текущий лимит"),
]
WP_COMMANDS_BREAKS = (4, 6)  # индексы строк, после которых пустой разделитель


def commands_html() -> str:
    """Таблица «Голосовые команды лок.команд» для страницы /stations."""
    rows: list[str] = []
    for i, (ph, desc) in enumerate(WP_COMMANDS):
        rows.append(
            f"<tr><td>«Алиса, {_esc(ph)}»</td><td>{_esc(desc)}</td></tr>"
        )
        if i in WP_COMMANDS_BREAKS:
            rows.append("<tr class='sp'><td colspan='2'></td></tr>")
    return (
        "<fieldset><legend><b>Голосовые команды лок.команд</b> "
        "<small>триггер — первое слово фразы после «Алиса»; команды рулят плеером "
        "КОМНАТЫ станции; перед выполнением диалог Алисы отменяется, ответ "
        "озвучивается (Алиса/Piper)</small></legend>"
        "<table class='cmdt'><tr><th>Фраза</th><th>Что делает</th></tr>"
        + "".join(rows) + "</table></fieldset>"
    )


def render_page(mgr: StationsManager, root: dict, out_text: str = "",
                banner: str = "", poll_ip: str = "") -> str:
    """Контент вкладки «root Ястанции» (каркас с закладками строит
    phrases._page_shell). Обновление — только по кнопке, автораундов нет;
    после «подключить пульт» (poll_ip задан) страница сама допрашивает
    GET ?btpoll=<ip> и перезагружается по готовности (порт java btpoll)."""
    ssh_state = (
        "<span class='ok'>asyncssh на месте</span>"
        if SSH_OK
        else f"<span class='bad'>asyncssh не установлен ({_esc(SSH_IMPORT_ERROR)}) — "
        "в контейнере MA: /app/venv/bin/python -m pip install asyncssh</span>"
    )
    stations_html = "".join(
        _station_row(i + 1, st) for i, st in enumerate(root["stations"])
    )
    scan_html = ""
    if mgr.last_scan_rows:
        listed = {str(st.get("ip") or "") for st in root["stations"]}
        rows = "".join(
            f"<tr><td class='n'>{i + 1}</td>"
            f"<td>{_esc(r['ip'])}</td>"
            f"<td class='muted'>{_esc(r['mac'] or '?')}</td>"
            f"<td>{'<span class=ok>рут :2222</span>' if r['p2'] else '<span class=off>-</span>'}</td>"
            f"<td>{'adb :5555' if r['p5'] else '<span class=off>-</span>'}</td>"
            f"<td>{'Яндекс' if r['yandex'] else ''}</td>"
            + (
                (
                    "<td class='muted'>в списке</td>"
                    if r["ip"] in listed
                    else f"<td>{_sbtn('', r['ip'], 'add', 'добавить')}</td>"
                )
                if r["p2"]
                else "<td></td>"
            )
            + "</tr>"
            for i, r in enumerate(mgr.last_scan_rows)
        )
        scan_html = (
            "<fieldset><legend><b>Скан сети</b> "
            f"<small>{_esc(mgr.last_scan_at)}</small></legend>"
            "<table class='sc'><tr><th>#</th><th>IP</th><th>MAC</th>"
            "<th>2222</th><th>5555</th><th>OUI</th><th></th></tr>" + rows + "</table>"
            + _sbtn("", "*", "add", "добавить все станции с рутом")
            + "</fieldset>"
        )
    pwd = _esc(root.get("sshPassword") or "")
    upd_line = (
        f"последнее обновление: <b>{_esc(mgr.last_round_at)}</b>"
        if mgr.last_round_at
        else "ещё не обновлялось — жми «обновить всё»"
    )
    poll_html = ""
    if poll_ip:
        # в JS попадают только цифры и точки из ip (форма могла прислать мусор)
        ip_js = "".join(c for c in poll_ip if c.isdigit() or c == ".") or "0.0.0.0"
        poll_html = (
            f"<p class='muted' id='btpoll-hint'>идёт сопряжение пульта на "
            f"{_esc(poll_ip)} — поиск до 1 минуты, вся попытка до 3 минут; "
            "страница обновится сама по готовности (бип)…</p><script>(function(){"
            f"var ip='{ip_js}',n=0,h=document.getElementById('btpoll-hint');"
            "var t=setInterval(function(){"
            "fetch(location.pathname+'?btpoll='+ip,{cache:'no-store'})"
            ".then(function(r){return r.text()})"
            ".then(function(s){s=s.trim();"
            "if(s==='ok'||s==='fail'||++n>70){clearInterval(t);"
            # v9.4.11: уход на ЧИСТЫЙ /stations (без query) — location.reload()
            # на странице, загруженной POST, переотправлял форму → прогон
            # перезапускался сам (кейс Гараж 24.12)
            "location.href=location.pathname;}"
            "else if(h){h.textContent='идёт сопряжение пульта '+ip+'… ('+(n*3)+'с)';}})"
            ".catch(function(){});},3000);})();</script>"
        )
    return (
        f"<style>{PAGE_INNER_STYLE}</style>"
        f"<p><b>root Ястанции</b> · {upd_line}. {ssh_state}.<br>"
        "<small>Обновление — только вручную по кнопкам «обновить»/«обновить всё» "
        "(автораундов нет): опрос станции (mac/sn/room/фичи/пульты) + полный репойнт "
        "на адрес этого сервера с рестартом сервисов; имена/комнаты — из УДЯ по "
        "серийнику; при переезде колонки в другую комнату — синк комнаты.</small></p>"
        + poll_html
        + commands_html()
        + "<table class='st'>"
        "<tr><th>#</th><th>Станция</th><th>squeezelite</th>"
        "<th>AirPlay</th><th>лок.команды</th><th>BT-пульт</th>"
        "<th>пульты</th><th>операции</th></tr>"
        + (stations_html or "<tr><td colspan='8' class='muted'>список пуст — просканируй сеть</td></tr>")
        + "</table>"
        "<div style='margin:0 0 16px'>"
        + _sbtn("", "", "updall", "обновить всё")
        + _sbtn("", "", "scan", "скан сети")
        + _sbtn("", "", "udja", "диагностика УДЯ")
        + "</div>"
        + scan_html
        + (
            f"<p style='color:#c00;margin:8px 0'><b>{_esc(banner)}</b></p>"
            if banner
            else ""
        )
        + f"<pre id='out'>{_esc(out_text)}</pre>"
        "<form method='post' action='' class='panel'>"
        f"<input type='hidden' name='op' value='pwd'>"
        "ssh-пароль root станций: "
        f"<input type='password' name='pwd' value='{pwd}' size='12'>"
        "<button class='btn-s'>сохранить пароль</button></form>"
        "<form method='post' action='' class='panel'>"
        f"<input type='hidden' name='op' value='add'>"
        "добавить станцию по ip: <input type='text' name='ip' size='15' placeholder='192.168.1.123'>"
        "<button class='btn-s'>добавить</button> "
        "<span class='muted'>формат прежний совместим: «имя;ip» или просто ip</span></form>"
        + _station_terminal_form(root["stations"])
    )

