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
                description="MA-комнаты через запятую, напр.: Душ,Улица",
                default_value="",
            ),
        )

    async def handle_async_init(self) -> None:
        """Асинхронная инициализация: здесь стартует WS-клиент облака (M1)."""
        rooms = self.get_config_value(CONF_ROOMS)
        LOGGER.info(
            "YandexBridge init: uid=%s rooms=%s cloud=%s",
            self.id_gen_uid,
            rooms,
            self.get_config_value(CONF_CLOUD_URL),
        )
        # TODO(M1): self._cloud_task = self.mass.create_task(self._cloud_loop())
        LOGGER.info("YandexBridge: cloud connector не активен (каркас M0, старт в M1)")

    async def loaded_in_mass(self) -> None:
        """Вызывается после полной загрузки провайдера."""
        LOGGER.info("YandexBridge loaded")

    async def unload(self, is_removed: bool = False) -> None:
        """Остановка: закрыть WS к облаку."""
        # TODO(M1): отменить self._cloud_task, закрыть соединение
        LOGGER.info("YandexBridge unloaded (is_removed=%s)", is_removed)

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Реакция на изменение настроек (перезапустить коннектор облака)."""
        LOGGER.info("YandexBridge config changed: %s", changed_keys)
        # TODO(M1/M4): если изменились url/token/rooms — рестарт WS-коннектора
