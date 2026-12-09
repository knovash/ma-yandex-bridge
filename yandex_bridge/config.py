"""Ключи config entries провайдера (Настройки → Провайдеры → Yandex Bridge (MA))."""

from __future__ import annotations

# WS-адрес облака sa_server (amvera), релей УДЯ-запросов
CONF_CLOUD_URL = "cloud_url"
# instanceToken этого клиента (выдаётся/регистрируется в облаке; см. TokenRegistry)
CONF_CLOUD_TOKEN = "cloud_token"
# числовой yandexUid владельца (входит в seed детерминированных id устройств)
CONF_YANDEX_UID = "yandex_uid"
# комнаты, которые берёт на себя ma_client, через запятую: «Душ,Улица»
CONF_ROOMS = "rooms"
