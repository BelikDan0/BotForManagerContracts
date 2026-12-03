import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.integrations.callback_ack import acknowledge


class TemporaryNetworkError(Exception):
    pass


class RejectedCallback(Exception):
    pass


class CallbackAcknowledgmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_network_failure_retries_only_the_acknowledgment(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=[TemporaryNetworkError("PRIVATE_TOKEN"), True]))
        with self.assertLogs("src.integrations.callback_ack", level="WARNING") as logs:
            self.assertTrue(await acknowledge(callback, retryable_errors=(TemporaryNetworkError,), pause=0))
        self.assertEqual(callback.answer.await_count, 2)
        self.assertNotIn("PRIVATE_TOKEN", str(logs.output))

    async def test_unavailable_ack_does_not_stop_or_repeat_the_business_action(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=TemporaryNetworkError("PRIVATE_PAYLOAD")))
        operation = AsyncMock(return_value="document card")
        async def handler():
            await acknowledge(callback, retryable_errors=(TemporaryNetworkError,), pause=0)
            return await operation()
        with self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            self.assertEqual(await handler(), "document card")
        self.assertEqual(callback.answer.await_count, 2)
        operation.assert_awaited_once()

    async def test_denial_still_returns_without_running_business_action(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=TemporaryNetworkError()))
        operation = AsyncMock()
        async def handler(allowed):
            if not allowed:
                await acknowledge(callback, "Доступ запрещён", show_alert=True,
                                  retryable_errors=(TemporaryNetworkError,), pause=0)
                return
            await operation()
        with self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            await handler(False)
        operation.assert_not_awaited()
        self.assertEqual(callback.answer.call_args.args, ("Доступ запрещён",))
        self.assertEqual(callback.answer.call_args.kwargs, {"show_alert": True})

    async def test_expired_callback_is_not_retried(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=RejectedCallback("PRIVATE_METHOD")))
        with self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            self.assertFalse(await acknowledge(callback, ignored_errors=(RejectedCallback,), pause=0))
        self.assertEqual(callback.answer.await_count, 1)

    async def test_timeout_is_bounded_and_returns_false(self):
        async def never():
            await asyncio.Event().wait()
        callback = SimpleNamespace(answer=AsyncMock(side_effect=never))
        with self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            self.assertFalse(await acknowledge(callback, timeout=0.01, attempts=2, pause=0))
        self.assertEqual(callback.answer.await_count, 2)

    async def test_cancellation_is_not_swallowed_or_retried(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await acknowledge(callback, pause=0)
        self.assertEqual(callback.answer.await_count, 1)

    async def test_programming_errors_are_not_silenced(self):
        callback = SimpleNamespace(answer=AsyncMock(side_effect=TypeError("invalid implementation")))
        with self.assertRaises(TypeError):
            await acknowledge(callback, pause=0)
        self.assertEqual(callback.answer.await_count, 1)
