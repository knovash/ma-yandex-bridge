"""Локальный запуск ma_client standalone (без MA-сервера).

Для отработки контура ma_client ↔ sa_server без прод-облака:
1. собрать и запустить локальный релей:
   cd /home/konstantin/IdeaProjects/sa_server
   JAVA_HOME=~/.jdks/corretto-18.0.2 mvn -q -DskipTests package
   java -jar target/cloud-server-1.0.jar --server.port=18080
2. запустить этот скрипт:
   CLOUD_URL=ws://127.0.0.1:18080/ws \\
   CLOUD_TOKEN=$(cat .env.token) \\
   YANDEX_UID=409821939 \\
   ROOMS=Душ,Улица \\
   python3 scripts/local_run.py
3. смоделировать Яндекс (реальный access_token резолвится облаком в uid):
   TOKEN=$(cat .env.token)
   curl -s -H \"Authorization: Bearer $TOKEN\" http://127.0.0.1:18080/v1.0/user/devices
   curl -s -X POST -H \"Authorization: Bearer $TOKEN\" -H \"Content-Type: application/json\" \\
        -d '{\"payload\":{\"devices\":[{\"id\":\"<id>\",\"capabilities\":[...]}]}}' \\
        http://127.0.0.1:18080/v1.0/user/devices/query
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "yandex_bridge"))


def _load_module(name: str):
    spec = importlib.util.spec_from_file_location(name, f"{BASE}/yandex_bridge/{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для @dataclass (поиск по __module__)
    spec.loader.exec_module(module)
    return module


context_mod = _load_module("context")
LocalSimContext = context_mod.LocalSimContext

cloud_mod = _load_module("cloud")
CloudConnector = cloud_mod.CloudConnector

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)


async def main() -> None:
    cloud_url = os.environ.get("CLOUD_URL", "ws://127.0.0.1:18080/ws")
    token = os.environ.get("CLOUD_TOKEN", "")
    uid = os.environ.get("YANDEX_UID", "")
    rooms = [r.strip() for r in os.environ.get("ROOMS", "").split(",") if r.strip()]

    if not token or not rooms:
        print("нужны env: CLOUD_TOKEN, YANDEX_UID, ROOMS (см. докстринг модуля)")
        sys.exit(1)

    ctx = LocalSimContext(uid=uid, rooms=rooms)
    connector = CloudConnector(ctx, cloud_url, token)
    connector.start()
    LOGGER = logging.getLogger("local_run")
    LOGGER.info(
        "standalone ma_client: uid=%s rooms=%s cloud=%s", uid, rooms, cloud_url
    )
    await asyncio.Event().wait()  # держим процесс


if __name__ == "__main__":
    asyncio.run(main())
