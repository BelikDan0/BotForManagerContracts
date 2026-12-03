"""Authorized natural-language search orchestration; no data writes or SQL by AI."""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from src.integrations.assistant_query import AssistantQuery, AssistantQueryError


@dataclass(frozen=True)
class AssistantAnswer:
    text: str
    project_id: int | None = None
    create_contract: bool = False


class SearchRepository(Protocol):
    async def authorize(self, telegram_id: int, *, private: bool) -> bool: ...
    async def search(self, telegram_id: int, query: AssistantQuery) -> AssistantAnswer: ...
    async def failure(self, telegram_id: int) -> None: ...


class QueryInterpreter(Protocol):
    async def interpret(self, text: str, *, today, project_id: int | None = None) -> AssistantQuery: ...


class AssistantService:
    """Reauthorize after model latency; model sees the question, not DB contents."""

    def __init__(self, repository: SearchRepository, interpreter: QueryInterpreter) -> None:
        self.repository, self.interpreter = repository, interpreter

    async def authorize(self, telegram_id: int, *, private: bool) -> bool:
        """Authorize opening the search UI without querying business data."""
        return await self.repository.authorize(telegram_id, private=private)

    async def ask(self, telegram_id: int, text: str, *, private: bool,
                  project_id: int | None = None) -> AssistantAnswer:
        if not await self.authorize(telegram_id, private=private):
            return AssistantAnswer("Доступ запрещён. Поиск доступен сотрудникам в личном чате.")
        if not 2 <= len(text.strip()) <= 1500:
            return AssistantAnswer("Запрос должен содержать от 2 до 1500 символов.")
        try:
            query = await self.interpreter.interpret(
                text, today=datetime.now(ZoneInfo("Europe/Moscow")).date(), project_id=project_id,
            )
        except AssistantQueryError:
            await self.repository.failure(telegram_id)
            raise
        try:
            return await self.repository.search(telegram_id, query)
        except Exception:
            await self.repository.failure(telegram_id)
            raise
