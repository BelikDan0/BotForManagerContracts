"""Telegram boundary checks without network requests (runtime dependencies required)."""
import importlib.util
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

HAS_RUNTIME = all(importlib.util.find_spec(module) for module in
                  ("aiogram", "sqlalchemy", "pypdf", "docx", "openai", "pydantic_settings"))
if HAS_RUNTIME:
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import CallbackQuery, Message, ErrorEvent, Update
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import AnswerCallbackQuery
    from src.bot.document_workflow import DocumentDialog, document_workflow_router
    from src.bot.contracts import ContractWizard, contract_router
    from src.integrations.contract_terms import ContractInputError
    from src.services.workspace import Screen
    from src.bot.telegram_transport import telegram_errors_router


@unittest.skipUnless(HAS_RUNTIME, "Bot runtime dependencies are required")
class DocumentDialogTests(unittest.IsolatedAsyncioTestCase):
    async def test_recheck_refreshes_review_without_registering_signature(self):
        service = SimpleNamespace(recheck=AsyncMock(), signature_view=AsyncMock(return_value=Screen("Updated review")),
                                  accept=AsyncMock())
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "navigate")
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()) as answer:
            await handler(self.callback("flow:recheck:2"), self.state)
        service.recheck.assert_awaited_once_with(42, 2, private=True)
        service.signature_view.assert_awaited_once_with(42, 2, private=True)
        service.accept.assert_not_awaited()
        self.assertEqual(answer.call_args.args[0], "Updated review")

    async def test_network_error_log_contains_no_exception_payload_or_replay(self):
        router = telegram_errors_router()
        handler = router.errors.handlers[0].callback
        error = TelegramNetworkError(method=AnswerCallbackQuery(callback_query_id="synthetic"), message="PRIVATE_TOKEN_AND_PAYLOAD")
        event = ErrorEvent(update=Update(update_id=99, callback_query=self.callback("flow:signature:1")), exception=error)
        with self.assertLogs("src.bot.telegram_transport", level="ERROR") as logs:
            await handler(event)
        self.assertIn("AnswerCallbackQuery", str(logs.output))
        self.assertNotIn("PRIVATE_TOKEN_AND_PAYLOAD", str(logs.output))

    async def test_signature_view_opens_even_when_callback_ack_connection_is_reset(self):
        service = SimpleNamespace(signature_view=AsyncMock(return_value=Screen("Synthetic document review")))
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "navigate")
        error = TelegramNetworkError(method=AnswerCallbackQuery(callback_query_id="synthetic"), message="Connection reset")
        with patch.object(CallbackQuery, "answer", new=AsyncMock(side_effect=error)) as ack, \
             patch.object(Message, "answer", new=AsyncMock()) as answer, \
             self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            await handler(self.callback("flow:signature:1"), self.state)
        self.assertEqual(ack.await_count, 2)
        service.signature_view.assert_awaited_once_with(42, 1, private=True)
        self.assertEqual(answer.call_args.args[0], "Synthetic document review")

    async def test_network_failure_on_denial_does_not_allow_foreign_confirmation(self):
        service = SimpleNamespace(accept=AsyncMock())
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "navigate")
        error = TelegramNetworkError(method=AnswerCallbackQuery(callback_query_id="synthetic"), message="Connection reset")
        with patch.object(CallbackQuery, "answer", new=AsyncMock(side_effect=error)), \
             self.assertLogs("src.integrations.callback_ack", level="WARNING"):
            await handler(self.callback("flow:accept:1", sender=99), self.state)
        service.accept.assert_not_awaited()

    async def asyncSetUp(self):
        self.storage = MemoryStorage()
        self.state = FSMContext(storage=self.storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        self.addAsyncCleanup(self.storage.close)

    def callback(self, data, *, sender=42):
        return CallbackQuery.model_validate({"id": "synthetic", "chat_instance": "synthetic", "data": data,
            "from": {"id": sender, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}}})

    async def test_foreign_private_callback_cannot_approve_or_preview(self):
        service = SimpleNamespace(accept=AsyncMock(), preview=AsyncMock())
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "navigate")
        with patch.object(CallbackQuery, "answer", new=AsyncMock()) as answer:
            await handler(self.callback("flow:accept:1", sender=99), self.state)
            self.assertTrue(answer.call_args.kwargs["show_alert"])
        service.accept.assert_not_awaited()
        service.preview.assert_not_awaited()

    async def test_owner_only_return_is_checked_before_entering_comment_state(self):
        service = SimpleNamespace(comment_context=AsyncMock(side_effect=ContractInputError("Доступ запрещён")))
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "navigate")
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()):
            await handler(self.callback("flow:return:1:1"), self.state)
        self.assertIsNone(await self.state.get_state())
        self.assertNotIn("flow_object", await self.state.get_data())

    async def test_staff_submit_creates_request_and_never_publishes_contract(self):
        contracts = SimpleNamespace(step=AsyncMock(return_value=True), create=AsyncMock(), is_owner=AsyncMock(return_value=False))
        flow = SimpleNamespace(submit=AsyncMock(return_value=3), notification_targets=AsyncMock(return_value=[]),
                               request_view=AsyncMock(return_value=Screen("Заявка сохранена")))
        router = contract_router(contracts, None, workflow=flow)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        await self.state.set_state(ContractWizard.confirm)
        await self.state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7, "request_id": "synthetic"})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()):
            await handler(self.callback("cw:test:submit"), self.state)
        flow.submit.assert_awaited_once()
        contracts.create.assert_not_awaited()
        self.assertEqual(await self.state.get_state(), ContractWizard.prepared.state)

    async def test_revoked_access_blocks_signed_upload_before_download(self):
        service = SimpleNamespace(upload_context=AsyncMock(side_effect=ContractInputError("Договор недоступен")), upload=AsyncMock())
        router = document_workflow_router(service)
        handler = next(item.callback for item in router.message.handlers if item.callback.__name__ == "signed_upload")
        await self.state.set_state(DocumentDialog.signed_file)
        await self.state.set_data({"flow_actor": 42, "flow_contract": 9, "flow_upload_key": "synthetic", "flow_signed_date": "15.11.2026"})
        message = Message.model_validate({"message_id": 8, "date": 0, "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "document": {"file_id": "synthetic", "file_unique_id": "synthetic", "file_name": "signed.pdf", "file_size": 100}})
        with patch.object(Message, "answer", new=AsyncMock()):
            await handler(message, self.state)
        service.upload.assert_not_awaited()
