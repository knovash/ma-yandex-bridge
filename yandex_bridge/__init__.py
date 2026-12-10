"""Yandex Bridge provider для Music Assistant.

УДЯ-коннектор для MA-комнат: WS-клиент облака sa_server (?role=ma) принимает
запросы Яндекса (/v1.0/user/devices, query, action) и выполняет их ПРЯМЫМИ
вызовами API MA-сервера (self.mass.players / self.mass.player_queues) —
отдельный WS-клиент к MA не нужен (отличие от java-версии sa_client).

Этапы: M0 каркас (этот файл) → M1 cloud.py → M2 yandex_handler.py →
M3 push состояний → M4 перенос комнат (Душ, Улица).
План: cline/docs/plans/2026-12-10-ma-client-python-provider.md
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, ProviderFeature

from music_assistant.models.plugin import PluginProvider

from .config import CONF_CLOUD_TOKEN, CONF_CLOUD_URL, CONF_ROOMS, CONF_YANDEX_UID

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant_models.provider import ProviderManifest

    from .context import MassBridgeContext

LOGGER = logging.getLogger(__name__)

# провайдер не объявляет provider-фич (управление игроками идёт через core API)
SUPPORTED_FEATURES = set()


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> PluginProvider:
    """Создать экземпляр провайдера (вызывается при добавлении в MA)."""
    return YandexBridgeProvider(mass, manifest, config, SUPPORTED_FEATURES)


class YandexBridgeProvider(PluginProvider):
    """УДЯ-коннектор MA-комнат (Душ, Улица): облако sa_server → API MA."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature],
    ) -> None:
        """Инициализация экземпляра провайдера."""
        super().__init__(mass, manifest, config, supported_features)
        self._cloud_task = None
        self.id_gen_uid: str = str(self.get_config_value(CONF_YANDEX_UID) or "")

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Настройки провайдера (UI MA: Настройки → Провайдеры)."""
        return (
            ConfigEntry(
                key=CONF_CLOUD_URL,
                type=ConfigEntryType.STRING,
                label="Cloud URL",
                description="WS-адрес релея sa_server (amvera), напр. wss://host/ws",
                default_value="",
            ),
            ConfigEntry(
                key=CONF_CLOUD_TOKEN,
                type=ConfigEntryType.SECURE_STRING,
                label="Cloud token",
                description="instanceToken клиента (регистрируется в облаке)",
                default_value="",
            ),
            ConfigEntry(
                key=CONF_YANDEX_UID,
                type=ConfigEntryType.STRING,
                label="Yandex UID",
                description="Числовой uid владельца (входит в seed id устройств)",
                default_value="",
            ),
            ConfigEntry(
                key=CONF_ROOMS,
                type=ConfigEntryType.STRING,
                label="Комнаты",
                description=(
                    "MA-комнаты в формате Комната:player_id через запятую, напр.: "
                    "«Душ:ap1e2cdbba4f30,Улица:apaeac9ae1902f». player_id смотри в логе "
                    "провайдера (строка «MA players available») после сохранения настроек."
                ),
                default_value="",
            ),
        )

    async def handle_async_init(self) -> None:
        """Асинхронная инициализация: собрать контекст и стартовать WS к облаку."""
        # при повторной инициализации (update_config) — гасим старый коннектор,
        # иначе останутся два параллельных WS (старый продолжит цикл reconnect)
        if getattr(self, "_connector", None):
            await self._connector.stop()
            self._connector = None

        url = str(self.get_config_value(CONF_CLOUD_URL) or "").strip()
        token = str(self.get_config_value(CONF_CLOUD_TOKEN) or "").strip()
        self.id_gen_uid = str(self.get_config_value(CONF_YANDEX_UID) or "").strip()
        rooms_raw = str(self.get_config_value(CONF_ROOMS) or "").strip()

        # формат: Комната:player_id через запятую: «Душ:ap1e2cdbba4f30,Улица:apaeac9ae1902f»
        rooms: dict[str, str] = {}
        for chunk in rooms_raw.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            room, _, player_id = chunk.partition(":")
            rooms[room.strip()] = player_id.strip() or room.strip()

        from .context import MassBridgeContext

        self.ctx: MassBridgeContext = MassBridgeContext(
            uid=self.id_gen_uid, rooms=rooms, mass=self.mass
        )

        # подсказка для настройки «Комнаты»: все MA-плееры с их player_id
        try:
            players_info = [
                f"{p.name} = {p.player_id}" for p in self.mass.players.all_players()
            ]
            if players_info:
                LOGGER.info(
                    "MA players available (для поля «Комнаты»: Комната:player_id):\n\t%s",
                    "\n\t".join(players_info),
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("players listing failed: %s", exc)

        LOGGER.info(
            "YandexBridge init: uid=%s rooms=%s cloud=%s",
            self.id_gen_uid,
            {r: pid for r, pid in rooms.items()},
            url or "(не задан — коннектор не стартует)",
        )

        if url and token:
            from .cloud import CloudConnector

            self._connector = CloudConnector(self.ctx, url, token)
            self._connector.start()
            LOGGER.info("YandexBridge: cloud connector запущен")
        else:
            LOGGER.info("YandexBridge: cloud url/token не заданы — коннектор не стартует")

    async def loaded_in_mass(self) -> None:
        """Вызывается после полной загрузки провайдера."""
        LOGGER.info("YandexBridge loaded")

    async def unload(self, is_removed: bool = False) -> None:
        """Остановка: закрыть WS к облаку."""
        if getattr(self, "_connector", None):
            await self._connector.stop()
            self._connector = None
        LOGGER.info("YandexBridge unloaded (is_removed=%s)", is_removed)

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Реакция на изменение настроек: рестарт коннектора (MA сам перегрузит провайдера)."""
        LOGGER.info("YandexBridge config changed: %s — перечитываю настройки", changed_keys)
        await self.handle_async_init()
