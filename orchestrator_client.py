"""Клиент HTTP-оркестратора, который выбирает лучшую раздачу через AI (Cursor-агент).

Оркестратор сам ходит в RuTracker через MCP — бот лишь передаёт запрос и получает
готовый выбор (или уточняющий вопрос).
"""
import logging
from typing import Any, Optional

import aiohttp

from config import ORCHESTRATOR_URL, ORCHESTRATOR_TIMEOUT

logger = logging.getLogger(__name__)


class OrchestratorError(Exception):
    """Ошибка обращения к оркестратору. `status` — HTTP-код (или 0 при сетевой ошибке)."""

    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(f"{status}: {detail}")

    @property
    def session_expired(self) -> bool:
        return self.status == 410


class OrchestratorClient:
    """Тонкая обёртка над POST /select оркестратора."""

    def __init__(self, base_url: str = ORCHESTRATOR_URL, timeout: int = ORCHESTRATOR_TIMEOUT):
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def select(
        self,
        query: Optional[str] = None,
        *,
        kind: Optional[str] = None,
        year: Optional[int] = None,
        session_id: Optional[str] = None,
        answer: Optional[str] = None,
    ) -> dict[str, Any]:
        """Возвращает результат подбора: ok / clarify / not_found.

        Новый поиск — передать `query` (+ опц. `kind`/`year`).
        Ответ на уточнение — передать `session_id` + `answer`.
        """
        payload: dict[str, Any] = {}
        if query is not None:
            payload["query"] = query
        if kind:
            payload["kind"] = kind
        if year:
            payload["year"] = year
        if session_id:
            payload["session_id"] = session_id
        if answer is not None:
            payload["answer"] = answer

        session = await self._get_session()
        try:
            async with session.post(f"{self._base_url}/select", json=payload) as resp:
                body = await resp.json(content_type=None)
                if resp.status != 200:
                    detail = (body or {}).get("detail") if isinstance(body, dict) else None
                    raise OrchestratorError(resp.status, detail or "ошибка оркестратора")
                return body
        except TimeoutError as exc:
            # aiohttp при срабатывании ClientTimeout поднимает asyncio.TimeoutError
            # (в Py3.13 — тот же builtin TimeoutError), который не наследуется от ClientError.
            logger.error("Таймаут обращения к оркестратору (%sс)", self._timeout.total)
            raise OrchestratorError(0, "оркестратор не ответил вовремя, попробуйте ещё раз") from exc
        except aiohttp.ClientError as exc:
            logger.error("Сетевая ошибка обращения к оркестратору: %s", exc)
            raise OrchestratorError(0, "оркестратор недоступен") from exc
