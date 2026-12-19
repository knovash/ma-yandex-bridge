"""Piper TTS — локальный синтез речи (фолбэк облачной озвучки Алисы).

Облачный voice_say (сценарии Quasar) требует «доверенной» сессии: fakesign-
сессии Яндекс выдаёт ограниченные, и Quasar блокирует мутации сценариев
(403 Forbidden) — озвучка голосом Алисы недоступна. Тогда текст синтезируется
локально бинарником Piper (/opt/piper) в wav, PhraseServer отдаёт файл по
/tts/<имя>, а станция (commandslistener sa_client-пейлоада) качает его и
играет через aplay — контракт ответа «PIPER <url>».
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
from pathlib import Path

try:
    from .config import PIPER_BINARY, PIPER_MODEL, PIPER_ON_RAW, raw_config_bool
except ImportError:  # standalone-загрузка модуля по файлу (тесты)
    PIPER_BINARY = "/opt/piper/piper/piper"  # type: ignore[no-redef]
    PIPER_MODEL = "/opt/piper/voices/ru_RU-irina-medium.onnx"  # type: ignore[no-redef]
    PIPER_ON_RAW = "piper_on"  # type: ignore[no-redef]

    def raw_config_bool(raw, default=False):  # type: ignore[misc]
        if raw is None:
            return default
        s = str(raw).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        return default

LOGGER = logging.getLogger(__name__)

# wav-файлы синтеза живут рядом с пакетом (data/tts), имя = sha1(text) — кэш
_TTS_DIR = Path(__file__).resolve().parent / "data" / "tts"
MIN_WAV_BYTES = 44  # заголовок RIFF — меньше = битый файл


def tts_dir() -> Path:
    """Каталог wav-файлов синтеза (создаётся при первом синтезе)."""
    _TTS_DIR.mkdir(parents=True, exist_ok=True)
    return _TTS_DIR


def safe_tts_file(name: str) -> Path | None:
    """Файл из каталога синтеза по имени (без путей, только .wav) — для /tts."""
    if not name.endswith(".wav") or "/" in name or "\\" in name or ".." in name:
        return None
    path = tts_dir() / name
    return path if path.is_file() else None


def piper_enabled(provider) -> bool:
    """Тумблер Piper-фолбэка (RAW piper_on; дефолт ВКЛ)."""
    if provider is None:
        return False
    try:
        raw = provider.mass.config.get_raw_provider_config_value(
            provider.instance_id, PIPER_ON_RAW
        )
    except Exception:  # noqa: BLE001 — конфиг недоступен
        raw = None
    return raw_config_bool(raw, True)


def lan_ip() -> str:
    """LAN-IP сервера моста (UDP-трюк, как _detect_lan_ip в __init__)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
        finally:
            sock.close()
    except Exception:  # noqa: BLE001 — страница не должна падать
        return "127.0.0.1"


async def synthesize(text: str) -> Path | None:
    """Синтезировать текст в wav (Piper, stdin → файл). None = нет бинарника/
    модели/ошибки запуска. Имя файла = sha1(model|text) — повторный текст
    играет из кэша без запуска Piper."""
    binary = Path(PIPER_BINARY)
    model = Path(PIPER_MODEL)
    if not (binary.is_file() and model.is_file()):
        LOGGER.warning("piper: нет бинарника (%s) или модели (%s)", binary, model)
        return None
    digest = hashlib.sha1((str(model) + "|" + text).encode()).hexdigest()[:16]
    out = tts_dir() / f"{digest}.wav"
    if out.is_file() and out.stat().st_size > MIN_WAV_BYTES:
        return out
    try:
        proc = await asyncio.create_subprocess_exec(
            str(binary), "-m", str(model), "-f", str(out),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        _, _ = await asyncio.wait_for(
            proc.communicate(str(text).encode()), timeout=120
        )
    except Exception as exc:  # noqa: BLE001 — синтез не должен ронять мост
        LOGGER.warning("piper synth failed: %s", exc)
        return None
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size <= MIN_WAV_BYTES:
        LOGGER.warning("piper synth: rc=%s файл=%s", proc.returncode, out.name)
        return None
    LOGGER.info("piper: синтез «%s» → %s (%d байт)", text[:60], out.name, out.stat().st_size)
    return out


async def fallback_url(ctx, text: str) -> str | None:
    """URL wav-файла для ответа «PIPER <url>» или None (фича выключена/ошибка)."""
    provider = getattr(ctx, "provider", None)
    if provider is None or not piper_enabled(provider):
        return None
    path = await synthesize(text)
    if path is None:
        return None
    port = 8888
    try:
        raw_port = provider.get_config_value("phrases_port")
        if raw_port is not None and int(raw_port) > 0:
            port = int(raw_port)
    except Exception:  # noqa: BLE001 — конфиг недоступен
        port = 8888
    return f"http://{lan_ip()}:{port}/tts/{path.name}"