"""Durable registry export orchestration, independent of Telegram and SQL SDKs."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, AsyncContextManager, Protocol

from src.integrations.google_sheets_adapter import GoogleSheetsAdapter, SyncError

logger = logging.getLogger(__name__)


class RegistrySchemaError(RuntimeError):
    """The registry schema needs Alembic migrations, rather than an API retry."""

    def __init__(self) -> None:
        super().__init__(
            "Схема БД реестра не обновлена. Остановите бота, выполните из корня проекта "
            "python -m alembic upgrade head и запустите бота снова."
        )


def is_schema_error(error: Exception) -> bool:
    """Recognize missing PostgreSQL tables/columns without inspecting SQL payload."""
    original = getattr(error, "orig", error)
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return code in {"42P01", "42703"}


@dataclass(frozen=True)
class RegistryState:
    """Persisted singleton queue; versions prevent losing concurrent changes."""

    requested_version: int = 0
    completed_version: int = 0
    status: str = "idle"
    attempts: int = 0
    next_attempt_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error_code: str | None = None


@dataclass(frozen=True)
class SyncAttempt:
    version: int
    number: int


@dataclass(frozen=True)
class SyncFailure:
    """Only bounded internal error codes may be persisted, never API payloads."""

    code: str
    retryable: bool
    retry_after: float = 0


def finish_state(
    current: RegistryState, attempt: SyncAttempt, *, now: datetime,
    failure: SyncFailure | None, mock: bool, max_attempts: int,
) -> RegistryState:
    """Apply a completed attempt without acknowledging newer DB changes."""
    newer = current.requested_version > attempt.version
    if failure is None:
        return replace(
            current, completed_version=attempt.version,
            status="pending" if newer else ("mocked" if mock else "synced"),
            attempts=0, next_attempt_at=None, last_error_code=None,
            last_success_at=current.last_success_at if mock else now,
        )
    retry = failure.retryable and attempt.number < max_attempts
    delay = max(min(3600, 5 * 2 ** min(attempt.number - 1, 10)), failure.retry_after)
    return replace(
        current, status="pending" if newer else ("retry" if retry else "failed"),
        attempts=0 if newer else attempt.number,
        next_attempt_at=now if newer else (now + timedelta(seconds=delay) if retry else None),
        last_error_code=failure.code,
    )


def retry_after_seconds(value: str | None, now: datetime) -> float:
    """Accept both Retry-After seconds and an HTTP date; ignore malformed values."""
    from email.utils import parsedate_to_datetime
    import math

    if not value:
        return 0
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = (parsedate_to_datetime(value) - now).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, delay) if math.isfinite(delay) else 0


class RegistryRepository(Protocol):
    """DB boundary; lock must cover claim, Google writes and completion."""

    def lock(self) -> AsyncContextManager[bool]: ...
    async def claim(self, *, mock: bool) -> SyncAttempt | None: ...
    async def snapshot(self) -> Mapping[str, list[dict[str, Any]]]: ...
    async def finish(self, attempt: SyncAttempt, failure: SyncFailure | None, *, mock: bool) -> None: ...


class RegistrySyncWorker:
    """Rebuild latest confirmed data, retaining failures durably for safe retry."""

    def __init__(self, repository: RegistryRepository, adapter: GoogleSheetsAdapter,
                 *, poll_seconds: float = 5) -> None:
        self.repository = repository
        self.adapter = adapter
        self.poll_seconds = poll_seconds

    async def run_once(self) -> bool:
        """Process one generation; return False if idle or another worker owns it."""
        async with self.repository.lock() as acquired:
            if not acquired:
                return False
            attempt = await self.repository.claim(mock=self.adapter.mock)
            if attempt is None:
                return False
            failure = None
            try:
                snapshot = await self.repository.snapshot()
                await self.adapter.rebuild_all(snapshot)
            except SyncError as error:
                code = f"google_http_{error.status_code}" if error.status_code else "google_sync_error"
                failure = SyncFailure(code, error.retryable, retry_after_seconds(
                    error.retry_after, datetime.now(timezone.utc),
                ))
            except RegistrySchemaError:
                raise
            except (ValueError, TypeError):
                failure = SyncFailure("invalid_registry_dto", False)
            except Exception:
                # Snapshot/DB failure may be transient. No source text is logged.
                failure = SyncFailure("registry_snapshot_error", True)
            await self.repository.finish(attempt, failure, mock=self.adapter.mock)
            return True

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until stopped; in-flight HTTP work is drained on graceful shutdown."""
        schema_missing = False
        while not stop.is_set():
            try:
                await self.run_once()
                if schema_missing:
                    logger.info("Registry database schema is available; worker resumed")
                schema_missing = False
            except RegistrySchemaError as error:
                if not schema_missing:
                    logger.error("%s", error)
                schema_missing = True
            except Exception as error:
                # If DB/audit commit failed, leave the queue recoverable on restart.
                logger.error("Registry worker failed error=%s", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
