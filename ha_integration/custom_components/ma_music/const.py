"""Константы интеграции MA Music (дашборд «Музыка» через мост ma_client)."""

DOMAIN = "ma_music"

CONF_HOST = "host"
DEFAULT_HOST = "192.168.1.112:8888"

# таймауты HTTP-запросов к мосту, сек
TIMEOUT_ROOMS = 10
TIMEOUT_PLAY = 20
TIMEOUT_NOW_PLAYING = 15

# интервалы опроса
UPDATE_ROOMS_MIN = 5
UPDATE_NOW_PLAYING_SEC = 60
