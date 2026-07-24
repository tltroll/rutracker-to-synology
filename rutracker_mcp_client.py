"""Клиент скачивания .torrent через rutracker-mcp (GET /torrent/{id}).

Вся работа с RuTracker инкапсулирована в сервисе rutracker-mcp; бот лишь забирает готовый
.torrent-файл по topic_id и кладёт его в Synology Download Station.
"""
import logging
from typing import Optional

import aiohttp

from config import RUTRACKER_MCP_BEARER, RUTRACKER_MCP_URL

logger = logging.getLogger(__name__)


class RutrackerMCPError(Exception):
    """Не удалось получить .torrent от rutracker-mcp."""


class RutrackerMCPClient:
    """Скачивание .torrent-файла по topic_id."""

    def __init__(
        self,
        base_url: str = RUTRACKER_MCP_URL,
        bearer: Optional[str] = RUTRACKER_MCP_BEARER,
        timeout: int = 60,
    ):
        # RUTRACKER_MCP_URL указывает на .../mcp; для /torrent/{id} нужен корень сервиса.
        self._base_url = base_url.rstrip("/")
        if self._base_url.endswith("/mcp"):
            self._base_url = self._base_url[: -len("/mcp")]
        self._headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def download_torrent(self, topic_id: str) -> bytes:
        """Возвращает содержимое .torrent-файла (bytes). Бросает RutrackerMCPError при ошибке."""
        url = f"{self._base_url}/torrent/{topic_id}"
        session = await self._get_session()
        try:
            async with session.get(url, headers=self._headers) as resp:
                data = await resp.read()
                if resp.status != 200:
                    detail = data.decode("utf-8", "replace")[:200]
                    raise RutrackerMCPError(
                        f"rutracker-mcp вернул {resp.status}: {detail}"
                    )
                if not data:
                    raise RutrackerMCPError("пустой .torrent-файл")
                return data
        except aiohttp.ClientError as exc:
            logger.error("Сетевая ошибка скачивания torrent %s: %s", topic_id, exc)
            raise RutrackerMCPError("rutracker-mcp недоступен") from exc
