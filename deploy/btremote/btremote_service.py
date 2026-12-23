#!/usr/bin/python3
"""BT-пульт этого сервера: evdev-демон + управление для страницы /btremote моста.

Читает кнопки спаренного BT-пульта из /dev/input (EVIOCGRAB, только value=1 —
нажатия) и стреляет HTTP в мост: 127.0.0.1:8888/cmd?action=..&room=..&value=..
— та же раскладка, что btkeys-grab v5.2 на рут-Лайт (владелец 22.12).

Управление (для страницы /btremote контейнера, сеть host):
  GET http://127.0.0.1:8890/status  → JSON
  GET http://127.0.0.1:8890/on      → включить слежение
  GET http://127.0.0.1:8890/off     → выключить
  GET http://127.0.0.1:8890/pair    → сопряжение нового пульта (~35 с, блокирует)
  GET http://127.0.0.1:8890/devices → список BT-устройств

Комната (btremote_room) и шаг громкости (remote_volume_step) читаются из
settings.json моста — обновление подхватывается при каждом сохранении.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import select
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_DIR = '/var/lib/btremote' if os.geteuid() == 0 else os.path.expanduser(
    '~/.local/share/btremote')
ENABLED_FILE = os.path.join(STATE_DIR, "enabled")
KNOWN_FILE = os.path.join(STATE_DIR, "known.json")
SETTINGS = "/root/music-assistant/data/settings.json"
MA_CMD = "http://127.0.0.1:8888/cmd"
CTRL_HOST = "127.0.0.1"
CTRL_PORT = 8890
CONF_CANDIDATES = (
    "/etc/btremote.conf",
    os.path.expanduser("~/.config/btremote/btremote.conf"),
)
EVIOCGRAB = 0x40044590
EV_KEY = 1
EV_FMT = "llHHI"          # input_event на 64-битной системе (24 байта)
KEYMAP = {
    105: "prev", 165: "prev",
    106: "next", 163: "next",
    353: "play_pause", 164: "play_pause", 272: "play_pause",
    115: "volume_up", 114: "volume_dn",
    113: "stop_all",                      # Mute — «выключи музыку везде»
    172: "switch_here",                   # Home — «переключи сюда»
    103: "prev_channel", 280: "prev_channel",
    104: "prev_channel",                  # PageUp — избранное назад (G20S дескриптор)
    108: "next_channel", 281: "next_channel",
    109: "next_channel",                  # PageDown — избранное вперёд
}
DIGITS = {c: c - 1 for c in range(2, 12)}      # клавиши 1..9,0 → канал 1..10
SEARCH_CODES = {408, 418, 217, 582}            # Search → «что играет»
REMOTE_HINTS = ("remote", "keyboard", "g20", "bpr2", "atv", "пульт")
EXCLUDE_HINTS = ("at translated set",)         # встроенная клавиатура ноутбука (atkbd)

_enabled = False
stop_evt = threading.Event()
watcher_thread: threading.Thread | None = None
known: dict[str, str] = {}
log_lines: list[str] = []
_s_cache: dict | None = None
_s_ts = 0.0


def log(msg: str) -> None:
    stamp = time.strftime("%m-%d %H:%M:%S")
    log_lines.append(f"{stamp} {msg}")
    del log_lines[:-100]
    print(f"[btremote] {msg}", flush=True)


def state_load() -> bool:
    try:
        return open(ENABLED_FILE, encoding="ascii").read().strip() == "1"
    except OSError:
        return False


def state_save(v: bool) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(ENABLED_FILE, "w", encoding="ascii") as fh:
        fh.write("1" if v else "0")


def known_load() -> None:
    global known
    try:
        known = {str(k): str(v) for k, v in json.load(
            open(KNOWN_FILE, encoding="utf-8")).items()}
    except Exception:  # noqa: BLE001 — нет файла/битый JSON
        known = {}


def known_save() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        json.dump(known, open(KNOWN_FILE, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        log(f"known save failed: {exc}")


def settings_read() -> dict:
    """btremote_room + remote_volume_step из settings.json моста (кэш 30 с)."""
    global _s_cache, _s_ts
    now = time.time()
    if _s_cache is not None and now - _s_ts < 30:
        return _s_cache
    room, step = "", 3
    try:
        data = json.load(open(SETTINGS, encoding="utf-8"))
        vals = data["providers"]["yandex_bridge"]["values"]
        room = str(vals.get("btremote_room") or "").strip()
        step = int(float(str(vals.get("remote_volume_step") or 3) or 3))
    except Exception as exc:  # noqa: BLE001 — настроек нет → дефолт
        log(f"settings read failed: {exc}")
    _s_cache = {"room": room, "step": max(1, min(100, step))}
    _s_ts = now
    return _s_cache


def conf_read() -> dict:
    """Опциональный конфиг: KEY=VALUE строки (server=, room=). Файл не задан
    или пуст — значения по умолчанию (MA_CMD; room из settings.json моста)."""
    for cand in CONF_CANDIDATES:
        try:
            conf = {}
            with open(cand, encoding="utf-8") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln or ln.startswith("#") or "=" not in ln:
                        continue
                    k, _, v = ln.partition("=")
                    conf[k.strip().lower()] = v.strip()
            if conf:
                return conf
        except OSError:
            continue
    return {}


def cmd(action: str, value: int | None = None) -> None:
    st = settings_read()
    conf = conf_read()
    base = conf.get("server") or MA_CMD
    room = conf.get("room") or st["room"]
    qs = f"action={urllib.parse.quote(action)}"
    if room:
        qs += f"&room={urllib.parse.quote(room)}"
    if value is not None:
        qs += f"&value={int(value)}"
    try:
        urllib.request.urlopen(f"{base}?{qs}", timeout=4).read()
        log(f"→ {action} (room={room or '-'}"
            + (f", value={value}" if value is not None else "") + ")")
    except Exception as exc:  # noqa: BLE001 — кнопка не должна ронять демон
        log(f"✗ {action}: {exc}")


def handle_key(code: int) -> None:
    if code in SEARCH_CODES:
        cmd("whats_playing_text")
        return
    if code in DIGITS:
        cmd("channel", DIGITS[code])
        return
    action = KEYMAP.get(code)
    if action:
        cmd(action)
    else:
        log(f"код {code} (не маплено)")


def ev_devices() -> list[tuple[str, str]]:
    """BT-HID event-устройства: идём через sysfs-симлинки /sys/class/input/eventX
    (на обычных системах /dev/input/eventN — нода без симлинка, имя из sysfs не
    прочитать — баг 22.12: ev_devices возвращал [] и watcher «не видел» пульт).
    Фильтр: BT-HID (sysfs путь содержит /bluetooth/) или имя с ключевыми
    словами пульта. Встроенную клавиатуру ноутбука (AT Translated Set 2) и
    чужие демоны (btremote.service — event0 adc-keys) не трогаем."""
    out: list[tuple[str, str]] = []
    for ev_link in sorted(glob.glob("/sys/class/input/event*")):
        try:
            inp = os.path.dirname(os.path.realpath(ev_link))
            name = ""
            try:
                name = open(os.path.join(inp, "name"), encoding="utf-8",
                            errors="replace").read().strip()
            except OSError:
                pass
            path = os.path.realpath(inp)
            name_low = name.lower()
            excluded = any(k in name_low for k in EXCLUDE_HINTS)
            hit = (not excluded) and (
                "/bluetooth/" in path + "/"
                or any(k in name_low for k in REMOTE_HINTS))
            if not hit:
                continue
            dev_node = "/dev/input/" + os.path.basename(ev_link)
            out.append((dev_node, name or dev_node))
        except OSError:
            continue
    return out


def grab_and_read() -> None:
    """Открыть event-устройства с EVIOCGRAB и читать нажатия (value=1)."""
    fds: dict[int, tuple[str, str]] = {}
    for ev, name in ev_devices():
        try:
            fd = os.open(ev, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            log(f"open {ev}: {exc}")
            continue
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1)
        except OSError:
            pass  # grab не критичен
        fds[fd] = (ev, name)
    if not fds:
        log("нет подходящих event-устройств (пульт не спарен/не подключён)")
        return
    log("слушаю: " + ", ".join(f"{e} ({n})" for e, n in fds.values()))
    size = struct.calcsize(EV_FMT)
    while not stop_evt.is_set() and _enabled and fds:
        ready, _, _ = select.select(list(fds), [], [], 1.0)
        for fd in ready:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                ev, nm = fds.pop(fd)
                os.close(fd)
                log(f"{ev} ({nm}) исчезло")
                continue
            for off in range(0, len(data) - size + 1, size):
                _, _, etype, code, value = struct.unpack_from(EV_FMT, data, off)
                if etype == EV_KEY and value == 1:
                    handle_key(code)
    for fd in list(fds):
        try:
            os.close(fd)
        except OSError:
            pass


def watcher_loop() -> None:
    log("watcher старт")
    while not stop_evt.is_set() and _enabled:
        grab_and_read()
        if _enabled and not stop_evt.is_set():
            # BPR2S «normally connectable»: при нажатии кнопки пульт сам
            # переподключается — переподхват событий быстрый (2с)
            log("устройства пропали — повтор через 2с")
            time.sleep(2)
    log("watcher стоп")


def watcher_start() -> None:
    global watcher_thread
    if watcher_thread is not None and watcher_thread.is_alive():
        return
    stop_evt.clear()
    watcher_thread = threading.Thread(target=watcher_loop, daemon=True,
                                      name="btremote-evdev")
    watcher_thread.start()


def watcher_stop() -> None:
    stop_evt.set()
    if watcher_thread is not None:
        watcher_thread.join(timeout=6)
        watcher_thread = None


def run_ctl(*args: str, timeout: int = 8) -> str:
    try:
        return subprocess.run(["bluetoothctl", *args], capture_output=True,
                              text=True, timeout=timeout).stdout
    except Exception as exc:  # noqa: BLE001
        log(f"bluetoothctl {args}: {exc}")
        return ""


def pair_routine() -> dict:
    """Сопряжение нового пульта: скан 18с → первое неизвестное → pair/trust/connect."""
    run_ctl("power", "on")
    run_ctl("agent", "on")
    run_ctl("default-agent")
    run_ctl("discoverable", "on")
    run_ctl("pairable", "on")
    before = {ln.split()[1] for ln in run_ctl("devices").splitlines()
              if len(ln.split()) > 1}
    run_ctl("scan", "on")
    time.sleep(18)
    run_ctl("scan", "off")
    new: list[tuple[str, str]] = []
    for ln in run_ctl("devices").splitlines():
        parts = ln.split()
        if len(parts) > 2 and parts[1] not in before and parts[1] not in known:
            new.append((parts[1], " ".join(parts[2:])))
    if not new:
        return {"ok": False,
                "error": "новых устройств не найдено — переведите пульт в режим сопряжения и повторите"}
    mac, name = new[0]
    result: dict = {"ok": True, "mac": mac, "name": name}
    for op in ("pair", "trust", "connect"):
        out = run_ctl(op, mac, timeout=15)
        low = out.lower()
        ok = "succeeded" in low or op == "trust" or "connected" in low
        result[op] = "ok" if ok else out.strip()[-80:]
    if result.get("pair") != "ok":
        result["ok"] = False
        result["error"] = "сопряжение не удалось: " + str(result.get("pair"))[:100]
    else:
        known[mac] = name
        known_save()
    return result


class Ctrl(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args) -> None:  # noqa: A002 — тишина в лог
        pass

    def _json(self, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 — http.server стиль
        path = urllib.parse.urlparse(self.path).path.strip("/")
        global _enabled
        if path == "status":
            self._json({
                "service": "btremote",
                "enabled": _enabled,
                "watcher": bool(watcher_thread is not None
                                and watcher_thread.is_alive()),
                "known": known,
                "settings": settings_read(),
            })
            return
        if path == "on":
            _enabled = True
            state_save(True)
            watcher_start()
            log("ВКЛ (страница /btremote)")
            self._json({"ok": True, "enabled": True})
            return
        if path == "off":
            _enabled = False
            state_save(False)
            watcher_stop()
            log("ВЫКЛ (страница /btremote)")
            self._json({"ok": True, "enabled": False})
            return
        if path == "devices":
            self._json({"devices": [n for _, n in ev_devices()]})
            return
        if path == "pair":
            self._json(pair_routine())
            return
        self.send_response(404)
        self.end_headers()


def main() -> None:
    global _enabled
    os.makedirs(STATE_DIR, exist_ok=True)
    known_load()
    _enabled = state_load()
    log(f"старт: enabled={_enabled} (управление http://{CTRL_HOST}:{CTRL_PORT})")
    if _enabled:
        watcher_start()
    ThreadingHTTPServer((CTRL_HOST, CTRL_PORT), Ctrl).serve_forever()


if __name__ == "__main__":
    main()
