"""Приёмник фраз станций/Таскера: HTTP GET /cmd (замена java sa_client :8888).

Станция (bt.conf server=<ip-МА>:8888) шлёт /cmd?action=...&room=...&value=...
и ОЗВУЧИВАЕТ тело ответа (text/plain). Контракт совместим с HandlePathCmd.java:
- поиск/избранное: spotify_artist, spotify_track, spotify_album, spotify_playlist,
  favorite_name (MA-комната → player_id через ctx.resolve_player_id);
- команды плеера: ma_players, ma_state, ma_play_pause, ma_next, ma_prev, ma_volume,
  ma_vol_up, ma_vol_dn (порт MaCommands.java) и без префикса: play, pause, next,
  prev, volume, toggle_music, whats_playing/title, switch_room, switch_here;
- voice_say НЕ перенесён (этап 2: cookies+csrf+4 движка, см. план 2026-12-10).
redirect=<path> → 302 (как в java: Таскер открывает URL из ответа).
Запуск: из провайдера (__init__.py → PhraseServer(ctx, port)), MA в host-network,
поэтому порт слушается прямо на хосте .112.
"""

from __future__ import annotations

import logging

from aiohttp import web

try:
    from . import ma_api
except ImportError:  # standalone-загрузка модуля по файлу (тесты, scripts/local_run.py)
    import ma_api  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)

VOL_STEP = 10  # шаг ma_vol_up/ma_vol_dn


class PhraseServer:
    """aiohttp-сервер /cmd внутри MA ( host-network → станции бьют напрямую)."""

    def __init__(self, ctx, port: int = 8888) -> None:
        """ctx — MassBridgeContext (rooms/mass), port — порт слушателя."""
        self.ctx = ctx
        self.port = int(port)
        self._runner: web.AppRunner | None = None

    async def start(self) -> bool:
        """Поднять HTTP-сервер. False = не удалось занять порт (не роняет провайдер)."""
        app = web.Application()
        app.router.add_get("/cmd", self._handle_cmd)
        app.router.add_get("/", self._handle_root)
        self._runner = web.AppRunner(app)
        try:
            await self._runner.setup()
            site = web.TCPSite(self._runner, "0.0.0.0", self.port)
            await site.start()
        except OSError as exc:
            LOGGER.error("PhraseServer: не удалось занять :%s — %s", self.port, exc)
            await self.stop()
            return False
        LOGGER.info("PhraseServer: слушаю http://0.0.0.0:%s/cmd", self.port)
        return True

    async def stop(self) -> None:
        """Остановить HTTP-сервер (restарт провайдера / выгрузка MA)."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            LOGGER.info("PhraseServer остановлен")

    async def _handle_cmd(self, request: web.Request) -> web.Response:
        """GET /cmd: параметр redirect → 302, иначе тело ответа = текст озвучки."""
        params = dict(request.query)
        redirect = (params.get("redirect") or "").strip()
        try:
            text = await handle_phrase(self.ctx, params)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("phrase /cmd failed")
            text = f"ERROR phrase handler: {exc}"
        LOGGER.info("/cmd %s → %s", request.query_string, text.splitlines()[0][:120])
        if redirect.startswith("/"):
            return web.Response(status=302, headers={"Location": redirect})
        return web.Response(text=text, content_type="text/plain")

    async def _handle_root(self, request: web.Request) -> web.Response:
        """GET / — заглушка-паспорт (удобно curl'ом проверять живость)."""
        return web.Response(
            text=f"MA phrase server (yandex_bridge), port {self.port}\n"
            "GET /cmd?action=...&room=...&value=...\n",
            content_type="text/plain",
        )


# --- роутинг фраз (чистая логика, тестируется без aiohttp) --------------------


async def handle_phrase(ctx, params: dict) -> str:
    """Выполнить фразу, вернуть текст для озвучки станцией.

    Параметры как в java: action, room, value, volume, player, redirect
    (redirect обрабатывает HTTP-слой PhraseServer). value: '+' на станциях
    кодирует пробел — aiohttp сам декодирует и %20, и '+'.
    """
    action = (params.get("action") or "").strip()
    if not action:
        return "BAD REQUEST NO ACTION IN QUERY"
    room = (params.get("room") or "").strip() or None
    value = params.get("value")
    if value is not None:
        value = str(value).replace("+", " ").strip()
    volume = params.get("volume")  # пока не используется (зарезервировано как в java)

    # поиск/избранное — MA-комната обязательна
    if action.startswith("spotify_") or action == "favorite_name":
        return await _search_play(ctx, action, room, value)

    # базовые команды плеера комнаты (порт CommandsWithPlayer)
    if action in (
        "toggle_music", "play", "pause", "next", "prev", "volume",
        "whats_playing", "whats_playing_text", "title",
        "switch_room", "switch_here",
    ):
        return await _room_command(ctx, action, room, value)

    # ma_* команды (порт MaCommands.java): player по имени/id, room как fallback
    if action == "ma_players":
        return _players_text(ctx)
    if action == "ma_state":
        return _player_state_text(ctx, (params.get("player") or room or "").strip())
    if action == "ma_volume":
        return await _volume_set_text(ctx, params.get("player"), value)
    if action in ("ma_vol_up", "ma_vol_dn"):
        return await _volume_step_text(ctx, params.get("player"), action)
    if action in ("ma_play_pause", "ma_next", "ma_prev"):
        return await _ma_simple_text(ctx, action, params.get("player"))

    if action == "voice_say":
        return "ERROR voice_say не перенесён (этап 2, план 2026-12-10) — пока только на sa_client"
    return f"ERROR unknown action: {action}"


async def _search_play(ctx, action: str, room: str | None, value: str | None) -> str:
    """spotify_*/favorite_name: MA-комната → player_id → ma_api."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    query = (value or "").strip()
    if not query:
        return "ERROR пустое value"
    mass = ctx.mass
    if action == "spotify_artist":
        return await ma_api.artist_top_tracks_play(mass, pid, query)
    if action == "favorite_name":
        return await ma_api.favorite_name_play(mass, pid, query)
    media_type = {
        "spotify_track": ("track", "трек"),
        "spotify_album": ("album", "альбом"),
        "spotify_playlist": ("playlist", "плейлист"),
    }.get(action)
    if not media_type:
        return f"ERROR unknown action: {action}"
    return await ma_api.search_first_play(mass, pid, query, media_type[0], media_type[1])


async def _room_command(ctx, action: str, room: str | None, value: str | None) -> str:
    """Команды «в комнате»: toggle/play/pause/next/prev/volume/whats_playing/switch."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    mass = ctx.mass
    if action == "toggle_music":
        st = ma_api.player_state(mass, pid)
        if st["playback"] == "playing":
            return "MA: пауза" if await ma_api.pause(mass, pid) else "ERROR ma pause"
        return "MA: играем" if await ma_api.play(mass, pid) else "ERROR ma play"
    if action == "play":
        return "MA: играем" if await ma_api.play(mass, pid) else "ERROR ma play"
    if action == "pause":
        return "MA: пауза" if await ma_api.pause(mass, pid) else "ERROR ma pause"
    if action == "next":
        return "ma next OK" if await ma_api.next_track(mass, pid) else "ERROR ma next"
    if action == "prev":
        return "ma prev OK" if await ma_api.previous_track(mass, pid) else "ERROR ma prev"
    if action == "volume":
        try:
            level = int((value or "").strip())
        except ValueError:
            return f"ERROR volume: value=0..100, пришло: {value}"
        if not 0 <= level <= 100:
            return f"ERROR volume: 0..100, пришло: {level}"
        ok = await ma_api.volume_set(mass, pid, level)
        return f"MA: громкость {level}" if ok else "ERROR ma volume_set"
    if action in ("whats_playing", "whats_playing_text", "title"):
        return await ma_api.whats_playing_text(mass, pid)
    if action == "switch_here":
        return await _switch_transfer(ctx, room)
    if action == "switch_room":
        # value — целевая комната (если известна), иначе текущая комната станции
        target = value if value in ctx.rooms else room
        return await _switch_transfer(ctx, target)
    return f"ERROR unknown action: {action}"


async def _switch_transfer(ctx, target_room: str | None) -> str:
    """Перенос воспроизведения: первая играющая комната → target (transfer_queue).

    auto_play=True: источник может встать на паузу к моменту команды — переносим
    и запускаем. MA сам разбирает синхрогруппы целевого плеера.
    """
    target_pid = ctx.resolve_player_id(target_room) if target_room else None
    if not target_pid:
        return f"ERROR ma transfer: комната не найдена (room={target_room})\n{_players_text(ctx)}"
    for src_room in ctx.rooms:
        src_pid = ctx.resolve_player_id(src_room)
        if not src_pid or src_pid == target_pid:
            continue
        st = ma_api.player_state(ctx.mass, src_pid)
        if st["playback"] != "playing":
            continue
        try:
            await ctx.mass.player_queues.transfer_queue(src_pid, target_pid, True)
            return f"MA: перенёс воспроизведение из «{src_room}» в «{target_room}»"
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("transfer_queue(%s → %s) failed: %s", src_pid, target_pid, exc)
            return f"ERROR ma transfer: {exc}"
    return "ERROR ma transfer: нет играющей комнаты для переноса"


# --- ma_* хелперы (порт MaCommands.java: резолв плеера по имени/id) ------------


def _all_players(ctx) -> list:
    try:
        return sorted(ctx.mass.players.all_players(), key=lambda p: p.name)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("players listing failed: %s", exc)
        return []


def _player_ref(ctx, ref: str | None) -> str | None:
    """player_id по точному id или уникальному имени (дубль имени → None, как в java)."""
    ref = (ref or "").strip()
    if not ref:
        return None
    players = _all_players(ctx)
    for p in players:
        if p.player_id == ref:
            return p.player_id
    matches = [p for p in players if (p.name or "").lower() == ref.lower()]
    return matches[0].player_id if len(matches) == 1 else None


def _playback_str(player) -> str:
    st = getattr(player, "playback_state", None)
    return st.value if st is not None and hasattr(st, "value") else str(st or "idle")


def _players_text(ctx) -> str:
    players = _all_players(ctx)
    if not players:
        return "MA плееров нет"
    lines = []
    for p in players:
        lines.append(
            f"{p.name} | {p.player_id} | {_playback_str(p)}"
            f" | vol {int(getattr(p, 'volume_level', 0) or 0)}"
            + ("" if getattr(p, "available", True) else " | UNAVAILABLE")
        )
    return "\n".join(lines)


def _player_state_text(ctx, ref: str) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    p = ctx.mass.players.get_player(pid)
    return (
        f"{p.name}: {_playback_str(p)}, громкость {int(getattr(p, 'volume_level', 0) or 0)}"
        + ("" if getattr(p, "available", True) else ", UNAVAILABLE")
        + f" ({pid})"
    )


async def _ma_simple_text(ctx, action: str, ref: str | None) -> str:
    """ma_play_pause / ma_next / ma_prev → ma_api (текст ответа как в java)."""
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    if action == "ma_play_pause":
        ok = await ma_api.play_pause(ctx.mass, pid)
        what = "play_pause"
    elif action == "ma_next":
        ok = await ma_api.next_track(ctx.mass, pid)
        what = "next"
    else:
        ok = await ma_api.previous_track(ctx.mass, pid)
        what = "prev"
    if not ok:
        return f"ERROR ma {what}"
    p = ctx.mass.players.get_player(pid)
    return f"ma {what} OK ({p.name if p else pid})"


async def _volume_set_text(ctx, ref: str | None, value: str | None) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    try:
        level = int((value or "").strip())
    except ValueError:
        return f"ERROR ma_volume: value=0..100, пришло: {value}"
    if not 0 <= level <= 100:
        return f"ERROR ma_volume: 0..100, пришло: {level}"
    ok = await ma_api.volume_set(ctx.mass, pid, level)
    if not ok:
        return "ERROR ma volume_set"
    p = ctx.mass.players.get_player(pid)
    return f"ma volume_set {level} OK ({p.name if p else pid})"


async def _volume_step_text(ctx, ref: str | None, action: str) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    cur = ma_api.player_state(ctx.mass, pid)["volume"]
    step = VOL_STEP if action == "ma_vol_up" else -VOL_STEP
    level = max(0, min(100, cur + step))
    ok = await ma_api.volume_set(ctx.mass, pid, level)
    if not ok:
        return "ERROR ma volume_set"
    p = ctx.mass.players.get_player(pid)
    return f"ma volume {cur}→{level} OK ({p.name if p else pid})"
