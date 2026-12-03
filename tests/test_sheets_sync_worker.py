"""Queue/worker behavior without Google, PostgreSQL or optional SDKs."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock

from src.integrations.google_sheets_adapter import SyncError, TABS
from src.services.sheets_sync import (
    RegistrySchemaError, RegistryState, RegistrySyncWorker, SyncAttempt,
    finish_state, is_schema_error, retry_after_seconds,
)


class MemoryRepository:
    def __init__(self):
        self.state = RegistryState(requested_version=1, status="pending")
        self.data = {tab: [] for tab in TABS}
        self.data["Проекты"] = [{"id": 1, "name": "confirmed"}]
        self.busy = False
        self.audit = []

    @asynccontextmanager
    async def lock(self):
        if self.busy:
            yield False
            return
        self.busy = True
        try:
            yield True
        finally:
            self.busy = False

    async def claim(self, *, mock):
        if self.state.status == "failed":
            return None
        if self.state.next_attempt_at and self.state.next_attempt_at > datetime.now(timezone.utc):
            return None
        if (self.state.completed_version >= self.state.requested_version
                and self.state.status != "running" and not (self.state.status == "mocked" and not mock)):
            return None
        self.state = replace(self.state, status="running", attempts=self.state.attempts + 1)
        self.audit.append("started")
        return SyncAttempt(self.state.requested_version, self.state.attempts)

    async def snapshot(self):
        return self.data

    async def finish(self, attempt, failure, *, mock):
        self.state = finish_state(self.state, attempt, now=datetime.now(timezone.utc),
                                  failure=failure, mock=mock, max_attempts=3)
        self.audit.append("failed" if failure else ("mocked" if mock else "success"))

    def change(self):
        self.state = replace(self.state, requested_version=self.state.requested_version + 1,
                             status="running" if self.busy else "pending", attempts=0, next_attempt_at=None)


class SheetsSyncWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = MemoryRepository()
        self.adapter = AsyncMock()
        self.adapter.mock = False
        self.worker = RegistrySyncWorker(self.repo, self.adapter, poll_seconds=0.01)

    def error(self, retryable=True, retry_after=None):
        return SyncError("PRIVATE_PAYLOAD", tab="Проекты", operation="rebuild", retryable=retryable,
                         status_code=429 if retryable else 403, retry_after=retry_after)

    async def test_success_acks_version_and_idles(self):
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.repo.state.status, "synced")
        self.assertEqual(self.repo.state.completed_version, 1)
        self.assertIsNotNone(self.repo.state.last_success_at)
        self.assertFalse(await self.worker.run_once())
        self.adapter.rebuild_all.assert_awaited_once_with(self.repo.data)
        self.assertEqual(self.repo.audit, ["started", "success"])

    async def test_quota_is_persisted_without_false_success(self):
        self.adapter.rebuild_all.side_effect = self.error(retry_after="120")
        await self.worker.run_once()
        state = self.repo.state
        self.assertEqual(state.status, "retry")
        self.assertEqual(state.completed_version, 0)
        self.assertEqual(state.last_error_code, "google_http_429")
        self.assertGreater(state.next_attempt_at, datetime.now(timezone.utc) + timedelta(seconds=110))
        self.assertIsNone(state.last_success_at)
        self.assertFalse(await self.worker.run_once())
        self.assertEqual(self.repo.audit, ["started", "failed"])

    async def test_retry_reads_fresh_database_snapshot(self):
        self.adapter.rebuild_all.side_effect = self.error()
        await self.worker.run_once()
        self.repo.state = replace(self.repo.state, next_attempt_at=None)
        self.repo.data = {tab: [] for tab in TABS}
        self.adapter.rebuild_all.side_effect = None
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "synced")
        self.assertEqual(self.adapter.rebuild_all.call_args.args[0], self.repo.data)

    async def test_permanent_error_waits_for_manual_rebuild_or_new_change(self):
        self.adapter.rebuild_all.side_effect = self.error(retryable=False)
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "failed")
        self.assertFalse(await self.worker.run_once())
        self.repo.change()
        self.adapter.rebuild_all.side_effect = None
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.repo.state.completed_version, 2)

    async def test_retry_limit_prevents_infinite_attempts(self):
        self.adapter.rebuild_all.side_effect = self.error()
        for _ in range(3):
            self.repo.state = replace(self.repo.state, next_attempt_at=None)
            await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "failed")
        self.assertFalse(await self.worker.run_once())
        self.assertEqual(self.adapter.rebuild_all.await_count, 3)

    async def test_changes_during_export_remain_pending(self):
        async def write(_):
            self.repo.change()
        self.adapter.rebuild_all.side_effect = write
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "pending")
        self.assertEqual(self.repo.state.completed_version, 1)
        self.assertEqual(self.repo.state.requested_version, 2)
        self.adapter.rebuild_all.side_effect = None
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "synced")
        self.assertEqual(self.repo.state.completed_version, 2)

    async def test_failed_old_generation_does_not_block_newer_changes(self):
        async def write(_):
            self.repo.change()
            raise self.error(retryable=False)
        self.adapter.rebuild_all.side_effect = write
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "pending")
        self.assertEqual(self.repo.state.attempts, 0)
        self.assertEqual(self.repo.state.completed_version, 0)

    async def test_mock_is_distinct_from_real_success_and_replayed_in_live_mode(self):
        self.adapter.mock = True
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "mocked")
        self.assertIsNone(self.repo.state.last_success_at)
        self.assertFalse(await self.worker.run_once())
        self.adapter.mock = False
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.repo.state.status, "synced")

    async def test_exclusive_lock_skips_other_worker(self):
        self.repo.busy = True
        self.assertFalse(await self.worker.run_once())
        self.adapter.rebuild_all.assert_not_awaited()

    async def test_snapshot_failure_is_recoverable(self):
        self.repo.snapshot = AsyncMock(side_effect=RuntimeError("PRIVATE_DB_URL"))
        await self.worker.run_once()
        self.assertEqual(self.repo.state.last_error_code, "registry_snapshot_error")
        self.assertEqual(self.repo.state.status, "retry")

    async def test_invalid_dto_is_terminal(self):
        self.adapter.rebuild_all.side_effect = ValueError("PRIVATE_DTO")
        await self.worker.run_once()
        self.assertEqual(self.repo.state.last_error_code, "invalid_registry_dto")
        self.assertEqual(self.repo.state.status, "failed")

    async def test_uncommitted_completion_is_recovered_on_restart(self):
        original_finish = self.repo.finish
        self.repo.finish = AsyncMock(side_effect=RuntimeError("audit unavailable"))
        with self.assertRaises(RuntimeError):
            await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "running")
        self.assertEqual(self.repo.state.completed_version, 0)
        self.repo.finish = original_finish
        await self.worker.run_once()
        self.assertEqual(self.repo.state.status, "synced")

    async def test_graceful_shutdown_drains_inflight_write(self):
        started, finish, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def write(_):
            started.set()
            await finish.wait()
        self.adapter.rebuild_all.side_effect = write
        task = asyncio.create_task(self.worker.run(stop))
        await started.wait()
        stop.set()
        self.assertFalse(task.done())
        finish.set()
        await task
        self.assertEqual(self.repo.state.status, "synced")

    def test_retry_after_http_date_and_malformed_headers(self):
        now = datetime(2026, 11, 14, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Sat, 14 Nov 2026 00:02:00 GMT", now), 120)
        for value in (None, "bad", "nan", "-10", "inf"):
            self.assertEqual(retry_after_seconds(value, now), 0)

    async def test_missing_schema_logs_once_and_recovers_after_migration(self):
        stop = asyncio.Event()
        calls = 0
        async def claim(*, mock):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise RegistrySchemaError()
            stop.set()
            return None
        self.repo.claim = claim
        with self.assertLogs("src.services.sheets_sync", level="INFO") as logs:
            await self.worker.run(stop)
        self.assertEqual(sum("ERROR" in line for line in logs.output), 1)
        self.assertIn("alembic upgrade head", logs.output[0])
        self.assertIn("worker resumed", logs.output[-1])
        self.adapter.rebuild_all.assert_not_awaited()

    async def test_missing_schema_in_snapshot_does_not_ack_or_write(self):
        self.repo.snapshot = AsyncMock(side_effect=RegistrySchemaError())
        with self.assertRaises(RegistrySchemaError):
            await self.worker.run_once()
        self.assertEqual(self.repo.state.completed_version, 0)
        self.assertEqual(self.repo.audit, ["started"])
        self.adapter.rebuild_all.assert_not_awaited()

    def test_schema_errors_are_detected_by_code_without_reading_payload(self):
        from types import SimpleNamespace
        for code in ("42P01", "42703"):
            error = RuntimeError("PRIVATE_SQL_PAYLOAD")
            error.orig = SimpleNamespace(sqlstate=code)
            self.assertTrue(is_schema_error(error))
        for code in ("42501", "08006", None):
            error = RuntimeError("registry_sync_state does not exist")
            error.orig = SimpleNamespace(pgcode=code)
            self.assertFalse(is_schema_error(error))


if __name__ == "__main__":
    unittest.main()
