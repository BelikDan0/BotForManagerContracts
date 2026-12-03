import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message

from src.bot.contracts import ContractWizard, contract_router, edit_card
from src.integrations.company_card import CompanyDetails
from src.integrations.contract_terms import ContractInputError


def callback(data="cw:test:create", message_id=7, sender=42):
    return CallbackQuery.model_validate({
        "id": "synthetic", "chat_instance": "synthetic", "data": data,
        "from": {"id": sender, "is_bot": False, "first_name": "Synthetic"},
        "message": {"message_id": message_id, "date": 0, "chat": {"id": 42, "type": "private"}},
    })


@pytest.mark.parametrize("case", ["foreign_user", "wrong_nonce", "wrong_message", "wrong_state"])
def test_stale_or_foreign_confirmation_cannot_create(case):
    async def run():
        service = SimpleNamespace(is_owner=AsyncMock(return_value=True), step=AsyncMock(return_value=True), create=AsyncMock())
        router = contract_router(service, None)
        advance = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.confirm)
        pending = {"owner_id": 42, "nonce": "test", "prompt_id": 7}
        if case == "foreign_user":
            pending["owner_id"] = 99
        if case == "wrong_nonce":
            pending["nonce"] = "new"
        if case == "wrong_message":
            pending["prompt_id"] = 8
        await state.set_data(pending)
        if case == "wrong_state":
            await state.set_state(ContractWizard.complete)
        with patch.object(CallbackQuery, "answer", new=AsyncMock()) as answer:
            await advance(callback(), state)
            assert answer.call_args.kwargs["show_alert"] is True
        service.create.assert_not_awaited()
        await storage.close()

    asyncio.run(run())


def test_revoked_owner_cannot_use_valid_confirmation():
    async def run():
        service = SimpleNamespace(is_owner=AsyncMock(return_value=True), step=AsyncMock(return_value=False), create=AsyncMock())
        router = contract_router(service, None)
        advance = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.confirm)
        await state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()):
            await advance(callback(), state)
        service.step.assert_awaited_once_with(42, "confirm_step")
        service.create.assert_not_awaited()
        await storage.close()

    asyncio.run(run())


def test_card_corrections_validate_identifiers_and_preserve_bank_fields():
    card = CompanyDetails(legal_entity_name="Учебная компания", inn="0012345673").model_dump()
    corrected = edit_card(card, "Адрес: Учебный адрес\nБИК: 000000001")
    assert corrected.address == "Учебный адрес"
    assert corrected.bank_details.bik == "000000001"
    assert corrected.inn == "0012345673"
    with pytest.raises(ContractInputError):
        edit_card(card, "ИНН: 0000000000")


def test_plain_customer_brand_requires_explicit_confirmation():
    async def run():
        service = SimpleNamespace(is_owner=AsyncMock(return_value=True), step=AsyncMock(return_value=True))
        router = contract_router(service, None)
        handler = next(item.callback for item in router.message.handlers if item.callback.__name__ == "brand")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.brand)
        await state.set_data({"owner_id": 42, "nonce": "test", "direction": "Chilly Pepper",
                              "customer": {"legal_entity_name": "Учебный клиент"}})
        message = Message.model_validate({
            "message_id": 8, "date": 0, "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"}, "text": "Chilly Pepper",
        })
        with patch.object(Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=9))) as answer:
            await handler(message, state)
            assert "Название совпадает с направлением агентства" in answer.call_args.args[0]
        assert await state.get_state() == ContractWizard.brand_review.state
        assert (await state.get_data())["brand_name"] == "Chilly Pepper"
        await storage.close()
    asyncio.run(run())


def test_known_inn_uses_existing_project_brand():
    async def run():
        service = SimpleNamespace(is_owner=AsyncMock(return_value=True), step=AsyncMock(return_value=True),
                                  customer_brand=AsyncMock(return_value=(12, "Учебный бренд")),
                                  brands=AsyncMock())
        router = contract_router(service, None)
        advance = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.direction)
        await state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7,
                              "customer": {"legal_entity_name": "Учебный клиент", "inn": "0012345673"}})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(
            Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=9))
        ):
            await advance(callback("cw:test:d0"), state)
        data = await state.get_data()
        assert data["brand_id"] == 12 and data["brand_locked"] is True
        assert data["brand_name"] == "Учебный бренд"
        assert await state.get_state() == ContractWizard.brand_review.state
        service.brands.assert_not_awaited()
        await storage.close()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["seo", "crm", "direct", "site"])
def test_configured_template_requests_details_after_terms(kind):
    from src.integrations.contract_templates import terms_example
    from src.services.contracts import ContractService
    from src.integrations.contract_templates import template_path

    async def run():
        service = ContractService(None, SimpleNamespace(contract_template_path=str(template_path(kind))))
        service.step = AsyncMock(return_value=True)
        router = contract_router(service, None)
        handler = next(item.callback for item in router.message.handlers if item.callback.__name__ == "terms")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.terms)
        await state.set_data({"owner_id": 42, "nonce": "test", "template_kind": None})
        message = Message.model_validate({
            "message_id": 8, "date": 0, "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"}, "text": terms_example(kind),
        })
        with patch.object(Message, "answer", new=AsyncMock()) as answer:
            await handler(message, state)
        assert await state.get_state() == {"seo": ContractWizard.seo_details, "crm": ContractWizard.crm_details, "direct": ContractWizard.direct_details, "site": ContractWizard.site_details}[kind].state
        data = await state.get_data()
        assert data["template_profile"] == kind
        assert data["template_kind"] is None  # Keep the configured file selection.
        assert {"seo": "Сайты:", "crm": "Суд:", "direct": "Первый период Директа:", "site": "Этап 1 до:"}[kind] in answer.call_args.args[0]
        await storage.close()
    asyncio.run(run())


def test_old_custom_confirmation_returns_to_terms_before_generating():
    async def run():
        service = SimpleNamespace(is_owner=AsyncMock(return_value=True), step=AsyncMock(return_value=True), template_profile=lambda kind: "seo", create=AsyncMock())
        router = contract_router(service, None)
        advance = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.confirm)
        await state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7, "template_kind": None})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()):
            await advance(callback(), state)
        assert await state.get_state() == ContractWizard.terms.state
        assert (await state.get_data())["template_profile"] == "seo"
        service.create.assert_not_awaited()
        await storage.close()
    asyncio.run(run())


def test_manager_cannot_publish_with_a_forged_create_button():
    async def run():
        service = SimpleNamespace(step=AsyncMock(return_value=True), is_owner=AsyncMock(return_value=False), create=AsyncMock())
        router = contract_router(service, None)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.confirm)
        await state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7, "request_id": "synthetic"})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()) as answer:
            await handler(callback(), state)
            assert "Создание договора подтверждает собственник" in answer.call_args.args[0]
        service.create.assert_not_awaited()
        await storage.close()
    asyncio.run(run())


def test_manager_can_save_questionnaire_without_creating_contract():
    async def run():
        service = SimpleNamespace(step=AsyncMock(return_value=True), is_owner=AsyncMock(return_value=False), create=AsyncMock())
        router = contract_router(service, None)
        handler = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "advance")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        await state.set_state(ContractWizard.confirm)
        await state.set_data({"owner_id": 42, "nonce": "test", "prompt_id": 7, "request_id": "synthetic"})
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(Message, "answer", new=AsyncMock()):
            await handler(callback("cw:test:save"), state)
        assert await state.get_state() == ContractWizard.prepared.state
        assert (await state.get_data())["request_id"] == "synthetic"
        service.create.assert_not_awaited()
        await storage.close()
    asyncio.run(run())


def test_resume_uses_saved_questionnaire_and_invalidates_old_buttons():
    from src.integrations.contract_terms import TERMS_EXAMPLE, parse_contract_terms

    class SavedStorage(MemoryStorage):
        async def saved_dialog(self, key):
            return ContractWizard.prepared.state, {
                "owner_id": key.user_id, "request_id": "synthetic", "nonce": "old", "prompt_id": 7,
                "customer": {"legal_entity_name": "Synthetic customer", "inn": "0012345673"},
                "executor": {"legal_entity_name": "Synthetic executor", "inn": "0012345673"},
                "terms": parse_contract_terms(TERMS_EXAMPLE).serialize(), "terms_text": TERMS_EXAMPLE,
                "template_kind": None, "brand_name": "Synthetic brand", "direction": "Chilly Pepper",
            }

    async def run():
        service = SimpleNamespace(step=AsyncMock(return_value=True), is_owner=AsyncMock(return_value=False),
                                  settings=SimpleNamespace(contract_template_path=None), create=AsyncMock())
        router = contract_router(service, None)
        resume = next(item.callback for item in router.callback_query.handlers if item.callback.__name__ == "resume_button")
        storage = SavedStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=42, user_id=42))
        with patch.object(CallbackQuery, "answer", new=AsyncMock()), patch.object(
            Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=99))
        ) as answer:
            await resume(callback("contract:resume"), state)
            buttons = answer.call_args.kwargs["reply_markup"].inline_keyboard
            assert any(":save" in row[0].callback_data for row in buttons)
            assert not any(":create" in row[0].callback_data for row in buttons)
        data = await state.get_data()
        assert data["nonce"] != "old" and data["prompt_id"] == 99
        assert await state.get_state() == ContractWizard.confirm.state
        service.create.assert_not_awaited()
        await storage.close()
    asyncio.run(run())
