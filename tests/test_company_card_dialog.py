import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message

from src.bot.company_cards import CardDialog, LimitedDownload, company_card_router, file_keyboard
from src.integrations.company_card import CompanyCardError, CompanyDetails


def test_download_enforces_actual_size_even_without_telegram_metadata():
    with LimitedDownload(3) as buffer:
        buffer.write(b"abc")
        with pytest.raises(CompanyCardError):
            buffer.write(b"d")


def test_file_menu_survives_processing_and_supports_another_party():
    async def run():
        service = SimpleNamespace(
            extractor=SimpleNamespace(settings=SimpleNamespace(max_file_bytes=100)),
            extract=AsyncMock(return_value=CompanyDetails(legal_entity_name="Учебная компания", inn="0012345673")),
        )
        router = company_card_router(service)
        handler = router.callback_query.handlers[0].callback
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(CardDialog.choosing_party)
        await state.set_data({"nonce": "test", "owner_id": 42, "prompt_id": 7,
                              "file_id": "synthetic-file", "file_name": "contract.docx", "suffix": ".docx", "kind": "contract"})
        bot = SimpleNamespace(download=AsyncMock())
        callback = CallbackQuery.model_validate({
            "id": "query", "chat_instance": "synthetic", "data": "card_party:test:customer",
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}},
        }).as_(bot)
        with patch.object(CallbackQuery, "answer", new=AsyncMock()) as ack, \
                patch.object(Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=77))) as answer, \
                patch.object(Message, "edit_reply_markup", new=AsyncMock()):
            await handler(callback, state)
            service.extract.assert_awaited_once()
            assert service.extract.call_args.kwargs["party"] == "customer"
            assert (await state.get_data())["file_id"] == "synthetic-file"
            assert (await state.get_data())["prompt_id"] == 77
            assert "Заказчик" in answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].text
            await handler(callback, state)
            assert service.extract.await_count == 1
            assert ack.call_args.kwargs["show_alert"] is True
            new_callback = callback.model_copy(update={
                "data": "card_party:test:contractor",
                "message": callback.message.model_copy(update={"message_id": 77}),
            }).as_(bot)
            await handler(new_callback, state)
            assert service.extract.await_count == 2
            assert service.extract.call_args.kwargs["party"] == "contractor"
            assert bot.download.call_args_list[0].args[0] == bot.download.call_args_list[1].args[0]
        await storage.close()

    asyncio.run(run())


def test_error_keeps_file_and_restores_action_menu():
    async def run():
        service = SimpleNamespace(
            extractor=SimpleNamespace(settings=SimpleNamespace(max_file_bytes=100)),
            extract=AsyncMock(side_effect=CompanyCardError("В файле несколько компаний")),
        )
        handler = company_card_router(service).callback_query.handlers[0].callback
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(CardDialog.choosing_party)
        await state.set_data({"nonce": "test", "owner_id": 42, "prompt_id": 7,
                              "file_id": "synthetic", "file_name": "card.docx", "suffix": ".docx", "kind": "company_card"})
        callback = CallbackQuery.model_validate({
            "id": "query", "chat_instance": "synthetic", "data": "card_party:test:company",
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}},
        }).as_(SimpleNamespace(download=AsyncMock()))
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), \
                patch.object(Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=88))) as answer, \
                patch.object(Message, "edit_reply_markup", new=AsyncMock()):
            await handler(callback, state)
            assert any("несколько компаний" in call.args[0] for call in answer.call_args_list)
            assert answer.call_args.kwargs["reply_markup"] is not None
            assert (await state.get_data())["file_id"] == "synthetic"
            assert (await state.get_data())["prompt_id"] == 88
        await storage.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["main", "replace"])
def test_explicit_navigation_releases_active_file(action):
    async def run():
        service = SimpleNamespace(extract=AsyncMock())
        handler = company_card_router(service).callback_query.handlers[0].callback
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(CardDialog.choosing_party)
        await state.set_data({"nonce": "test", "owner_id": 42, "prompt_id": 7, "file_id": "synthetic"})
        callback = CallbackQuery.model_validate({
            "id": "query", "chat_instance": "synthetic", "data": f"card_nav:test:{action}",
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}},
        })
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), \
                patch.object(Message, "answer", new=AsyncMock()), \
                patch.object(Message, "edit_reply_markup", new=AsyncMock()):
            await handler(callback, state)
        assert await state.get_data() == {}
        assert await state.get_state() is None
        service.extract.assert_not_awaited()
        await storage.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["unknown", "contract", "company_card"])
def test_upload_routes_by_document_kind_and_replaces_old_file(kind):
    async def run():
        service = SimpleNamespace(
            extractor=SimpleNamespace(settings=SimpleNamespace(max_file_bytes=100)),
            detect=AsyncMock(return_value=kind),
            extract=AsyncMock(return_value=CompanyDetails(legal_entity_name="Учебная компания", inn="0012345673")),
        )
        router = company_card_router(service)
        handler = next(item.callback for item in router.message.handlers if item.callback.__name__ == "document")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_data({"file_id": "old", "nonce": "old-nonce"})
        message = Message.model_validate({
            "message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "document": {"file_id": "new", "file_unique_id": "new", "file_name": "new.docx", "file_size": 50},
        }).as_(SimpleNamespace(download=AsyncMock()))
        with patch.object(Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=99))):
            await handler(message, state)
        data = await state.get_data()
        assert data["file_id"] == "new" and data["nonce"] != "old-nonce"
        assert data["kind"] == kind
        service.detect.assert_awaited_once()
        if kind == "company_card":
            service.extract.assert_awaited_once()
            assert service.extract.call_args.kwargs["party"] == "company"
        else:
            service.extract.assert_not_awaited()
        await storage.close()

    asyncio.run(run())


def test_contract_menu_only_offers_two_parties_and_card_menu_has_no_party_selection():
    contract = [button.text for row in file_keyboard("test", "contract").inline_keyboard for button in row]
    assert "Заказчик" in contract and "Исполнитель" in contract
    assert "Карточка компании" not in contract
    card = [button.text for row in file_keyboard("test", "company_card").inline_keyboard for button in row]
    assert "Заказчик" not in card and "Исполнитель" not in card
    assert "Повторить распознавание" in card


@pytest.mark.parametrize("case", ["foreign_user", "stale_nonce", "missing_state", "wrong_message"])
def test_invalid_selections_never_download_or_extract(case):
    async def run():
        service = SimpleNamespace(extract=AsyncMock())
        router = company_card_router(service)
        handler = router.callback_query.handlers[0].callback
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(CardDialog.choosing_party)
        pending = {"nonce": "test", "owner_id": 42, "prompt_id": 7, "kind": "contract"}
        if case == "foreign_user":
            pending["owner_id"] = 99
        if case == "stale_nonce":
            pending["nonce"] = "new-file"
        if case == "wrong_message":
            pending["prompt_id"] = 8
        await state.set_data(pending)
        if case == "missing_state":
            await state.clear()
        bot = SimpleNamespace(download=AsyncMock())
        callback = CallbackQuery.model_validate({
            "id": "query", "chat_instance": "synthetic", "data": "card_party:test:contractor",
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}},
        }).as_(bot)
        with patch.object(CallbackQuery, "answer", new=AsyncMock()) as ack:
            await handler(callback, state)
            assert ack.call_args.kwargs["show_alert"] is True
        bot.download.assert_not_awaited()
        service.extract.assert_not_awaited()
        await storage.close()

    asyncio.run(run())
