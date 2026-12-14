"""Тесты Piper TTS (piper_tts.py): тумблер, синтез, fallback_url, фолбэк в
voice_say, UI-тумблер и POST /piper_on. Сеть/бинарник подменяются.
Запуск: python3 tests/test_piper.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import stat
import sys
import types
from pathlib import Path

from aiohttp import web

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))


def _load(name: str, path: Path, package: bool = False):
    kwargs = {}
    if package:
        kwargs["submodule_search_locations"] = [str(path.parent)]
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# --- стабы music_assistant* ДО загрузки провайдера ----------------------------


class _ConfigEntry:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


class _ProviderConfig:
    def __init__(self, instance_id: str = "yandex_test") -> None:
        self.instance_id = instance_id
        self.values: dict = {}


_ma_models_config_entries = types.ModuleType("music_assistant_models.config_entries")
_ma_models_config_entries.ConfigEntry = _ConfigEntry
_ma_models_config_entries.ConfigValueOption = type(
    "ConfigValueOption",
    (),
    {"__init__": lambda self, value=None, title=None: setattr(self, "value", value)},
)
_ma_models_config_entries.ProviderConfig = _ProviderConfig
_ma_models_enums = types.ModuleType("music_assistant_models.enums")
_ma_models_enums.ConfigEntryType = type(
    "ConfigEntryType", (), {"STRING": 1, "SECURE_STRING": 2, "INTEGER": 3,
                            "BOOLEAN": 4, "LABEL": 5}
)
_ma_models_enums.ProviderFeature = type("ProviderFeature", (), {})
_ma_models_pkg = types.ModuleType("music_assistant_models")
_ma_models = types.ModuleType("music_assistant.models")
_ma_plugin = types.ModuleType("music_assistant.models.plugin")


class _PluginProvider:
    def __init__(self, mass, manifest, config, supported_features) -> None:
        self.mass = mass
        self.config = config

    @property
    def instance_id(self) -> str:
        return self.config.instance_id

    def get_config_value(self, key: str, default=None):
        return default

    def _update_config_value(self, key: str, value, encrypted: bool = False, immediate: bool = False) -> None:
        self.mass.config.set_raw_provider_config_value(
            self.instance_id, key, value, encrypted=encrypted, immediate=immediate
        )
        entry = self.config.values.get(key)
        if entry is not None:
            entry.value = self.mass.config.get_raw_provider_config_value(self.instance_id, key)


_ma_plugin.PluginProvider = _PluginProvider
sys.modules["music_assistant_models"] = _ma_models_pkg
sys.modules["music_assistant_models.config_entries"] = _ma_models_config_entries
sys.modules["music_assistant_models.enums"] = _ma_models_enums
sys.modules["music_assistant"] = types.ModuleType("music_assistant")
sys.modules["music_assistant.models"] = _ma_models
sys.modules["music_assistant.models.plugin"] = _ma_plugin

_bridge_pkg = _load("yandex_bridge", BRIDGE / "__init__.py", package=True)
config_mod = _load("config", BRIDGE / "config.py")
_load("ma_api", BRIDGE / "ma_api.py")
piper_tts = _load("piper_tts", BRIDGE / "piper_tts.py")
_load("context", BRIDGE / "context.py")
phrases = _load("phrases", BRIDGE / "phrases.py")
alice_say = _load("alice_say", BRIDGE / "alice_say.py")

YandexBridgeProvider = _bridge_pkg.YandexBridgeProvider
PhraseServer = phrases.PhraseServer


# --- фейки --------------------------------------------------------------------


class _FakePlayer:
    def __init__(self, pid: str, name: str) -> None:
        self.player_id = pid
        self.name = name
        self.available = True
        self.is_web_player = False


class _FakePlayers:
    def __init__(self, players) -> None:
        self._players = players

    def all_players(self):
        return list(self._players)

    def get_player(self, pid):
        return next((p for p in self._players if p.player_id == pid), None)


class _FakeMassConfig:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_raw_provider_config_value(self, instance_id: str, key: str, default=None):
        return self.store.get(key, default)

    def set_raw_provider_config_value(self, instance_id: str, key: str, value, encrypted=False, immediate=False) -> None:
        self.store[key] = value


class _FakeMass:
    def __init__(self, players=None) -> None:
        self.config = _FakeMassConfig()
        self.players = _FakePlayers(players or [])


class _FakeProvider:
    def __init__(self) -> None:
        self.mass = _FakeMass()
        self._piper_on = True
        self.piper_toggle_calls: list[bool] = []

    @property
    def instance_id(self) -> str:
        return "yandex_test"

    def get_config_value(self, key: str, default=None):
        return 8888 if key == "phrases_port" else default

    def piper_enabled(self) -> bool:
        return self._piper_on

    async def set_piper_enabled(self, enabled: bool) -> bool:
        self.piper_toggle_calls.append(bool(enabled))
        self._piper_on = bool(enabled)
        return bool(enabled)


class _FakeCtx:
    def __init__(self, provider, players=None) -> None:
        self.provider = provider
        self.mass = provider.mass
        if players:
            self.mass.players._players = list(players)
        self.rooms: dict[str, str] = {}
        self.uid = "409821939"


class _FakePlayer:
    def __init__(self, pid: str, name: str) -> None:
        self.player_id = pid
        self.name = name
        self.available = True
        self.is_web_player = False


def _tmp_dir(name: str) -> Path:
    import tempfile
    d = Path(tempfile.gettempdir()) / f"piper_t_{name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


class _FakeRequest:
    def __init__(self, form: dict[str, str] | None = None) -> None:
        self._form = form or {}

    async def post(self) -> dict[str, str]:
        return dict(self._form)


def _server(ctx) -> PhraseServer:
    srv = PhraseServer(ctx, port=0)
    srv._check_yandex_name = lambda token: asyncio.sleep(0, result="K")
    return srv


# --- тумблер провайдера --------------------------------------------------------


def _provider() -> YandexBridgeProvider:
    return YandexBridgeProvider(_FakeMass(), None, _ProviderConfig(), set())


def test_piper_enabled_default_true() -> None:
    prov = _provider()
    assert prov.piper_enabled() is True, "дефолт — ВКЛ"


def test_piper_enabled_toggle() -> None:
    prov = _provider()
    assert asyncio.run(prov.set_piper_enabled(False)) is False
    assert prov.piper_enabled() is False
    assert prov.mass.config.store["piper_on"] == "false"
    assert asyncio.run(prov.set_piper_enabled(True)) is True
    assert prov.mass.config.store["piper_on"] == "true"


# --- синтез и fallback_url -----------------------------------------------------


def _fake_binary(tmp: Path) -> tuple[str, str]:
    """Shell-скрипт «piper»: пишет валидный wav-подобный файл (>44 байт)."""
    bin_path = tmp / "fake_piper.sh"
    bin_path.write_text(
        "#!/bin/sh\n"
        'out=""\n'
        'prev=""\n'
        'for a in "$@"; do\n'
        '  if [ "$prev" = "-f" ]; then out="$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        "cat > /dev/null\n"
        "tr '\\0' 'A' < /dev/zero | head -c 300 > \"$out\"\n"
        "printf 'RIFF' | dd of=\"$out\" bs=1 seek=0 conv=notrunc 2>/dev/null\n"
    )
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)
    model = tmp / "fake_model.onnx"
    model.write_bytes(b"fake")
    return str(bin_path), str(model)


def test_synthesize_creates_wav_and_caches() -> None:
    binary, model = _fake_binary(_tmp_dir("synth"))
    piper_tts.PIPER_BINARY = binary
    piper_tts.PIPER_MODEL = model
    path = asyncio.run(piper_tts.synthesize("привет"))
    assert path is not None and path.is_file() and path.stat().st_size > 44
    cached = asyncio.run(piper_tts.synthesize("привет"))
    assert cached == path, "повторный текст — из кэша"


def test_synthesize_without_binary_none() -> None:
    piper_tts.PIPER_BINARY = str(_tmp_dir("none") / "nope")
    piper_tts.PIPER_MODEL = str(_tmp_dir("none") / "nope.onnx")
    assert asyncio.run(piper_tts.synthesize("тест")) is None


def test_fallback_url_format() -> None:
    binary, model = _fake_binary(_tmp_dir("url"))
    piper_tts.PIPER_BINARY = binary
    piper_tts.PIPER_MODEL = model
    prov = _FakeProvider()
    ctx = _FakeCtx(prov)
    url = asyncio.run(piper_tts.fallback_url(ctx, "что играет"))
    assert url is not None
    assert "http://" in url and "/tts/" in url and url.endswith(".wav")
    prov.mass.config.store["piper_on"] = "false"  # тумблер ВЫКЛ (как RAW)
    assert asyncio.run(piper_tts.fallback_url(ctx, "что играет")) is None


def test_safe_tts_file_blocks_traversal() -> None:
    assert piper_tts.safe_tts_file("../../etc/passwd.wav") is None
    assert piper_tts.safe_tts_file("nope.wav") is None


DEV = "0c1ae602-f240-4f0d-ab20-f0cb52cd05ec"


# --- фолбэк в voice_say ---------------------------------------------------------


def test_voice_say_falls_back_to_piper_on_cloud_failure() -> None:
    """Облако 403 на мутациях → voice_say возвращает «PIPER <url>»."""
    binary, model = _fake_binary(_tmp_dir("fb"))
    piper_tts.PIPER_BINARY = binary
    piper_tts.PIPER_MODEL = model
    piper_tts.tts_dir()
    prov = _FakeProvider()
    ctx = _FakeCtx(prov)
    prov.ya_cookies_raw = lambda: "Session_id=x"  # дойти до мутаций

    async def fake_http(method, url, body, headers):
        if url.endswith("/m/user/scenarios"):
            return 200, '[{"id":"s1","name":"SA voice ' + DEV + '"}]', []
        if url == "https://yandex.ru/iot":
            return 200, '{"csrfToken2":"tok"}', []
        return 403, "Forbidden\n", []

    alice_say._http_full = fake_http
    alice_say._csrf = None
    result = asyncio.run(alice_say.voice_say(ctx, DEV, "проверка"))
    assert result.startswith("PIPER http://"), result
    assert "/tts/" in result and result.endswith(".wav")


def test_voice_say_no_piper_when_disabled() -> None:
    """Тумблер Piper ВЫКЛ — облачная ошибка возвращается как есть (ERROR)."""
    piper_tts.PIPER_BINARY = str(_tmp_dir("off") / "fake.sh")
    piper_tts.PIPER_MODEL = str(_tmp_dir("off") / "fake.onnx")
    prov = _FakeProvider()
    prov._piper_on = False
    prov.ya_cookies_raw = lambda: "Session_id=x"
    ctx = _FakeCtx(prov)

    async def fake_http(method, url, body, headers):
        if url.endswith("/m/user/scenarios"):
            return 200, '[{"id":"s1","name":"SA voice ' + DEV + '"}]', []
        if url == "https://yandex.ru/iot":
            return 200, '{"csrfToken2":"tok"}', []
        return 403, "Forbidden\n", []

    alice_say._http_full = fake_http
    alice_say._csrf = None
    result = asyncio.run(alice_say.voice_say(ctx, DEV, "проверка"))
    assert result.startswith("ERROR AliceSay:"), "Piper ВЫКЛ — без фолбэка"


# --- страница General: тумблер Piper + POST --------------------------------------


def test_root_renders_piper_toggle() -> None:
    prov = _FakeProvider()
    prov._piper_on = True
    ctx = _FakeCtx(prov, [_FakePlayer("ap1", "HomePod2")])
    srv = _server(ctx)
    srv._yandex_iot_info = lambda token: asyncio.sleep(0, result=[])
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "action='/piper_on'" in page
    assert "Озвучка Piper: ВКЛ" in page
    assert ">Выключить</button>" in page
    assert "name='enabled' value='false'" in page


def test_post_piper_on_toggles() -> None:
    prov = _FakeProvider()
    srv = _server(_FakeCtx(prov))
    try:
        asyncio.run(srv._handle_piper_on(_FakeRequest({"enabled": "false", "back": "/"})))
        raise AssertionError("должен быть HTTPFound")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/"
    assert prov.piper_toggle_calls == [False]
    assert prov._piper_on is False


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    sys.exit(1 if failed else 0)
