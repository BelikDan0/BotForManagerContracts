import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.types import Update
from pydantic import ValidationError

from src.bot.middleware import AccessMiddleware
from src.config import AppSettings
from src.models import User, UserRole
from src.services.company_card import CompanyCardService, can_extract_card
from src.integrations.company_card import CompanyCardError


def test_open_preview_does_not_admit_blocked_users():
    assert can_extract_card(None, open_test_mode=True)
    assert not can_extract_card(None, open_test_mode=False)
    for role, active in ((UserRole.DISABLED, True), (UserRole.SALES, False)):
        user = User(id=1, telegram_id=42, full_name="Synthetic", role=role, is_active=active)
        assert not can_extract_card(user, open_test_mode=True)


def test_owner_required_only_in_closed_mode():
    fields = dict(_env_file=None, telegram_bot_token="synthetic-token", database_url="synthetic-url",
                  owner_telegram_id="", app_env="development")
    assert AppSettings(**fields, bot_open_test_mode=True).owner_telegram_id is None
    with pytest.raises(ValidationError):
        AppSettings(**fields, bot_open_test_mode=False)
    fields["app_env"] = "production"
    with pytest.raises(ValidationError):
        AppSettings(**fields, bot_open_test_mode=True)


class FakeSession:
    def __init__(self, user=None):
        self.scalar = AsyncMock(return_value=user)
        self.add = lambda row: None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass


@pytest.mark.parametrize("text,document,chat_type,allowed", [
    ("/start", False, "private", True),
    ("/menu", False, "private", True),
    ("/help@synthetic_bot", False, "private", True),
    (None, True, "private", True),
    (None, False, "private", False),
    ("/add_employee 42 owner Name", False, "private", False),
    ("/start", False, "group", False),
])
def test_guest_middleware_scope(text, document, chat_type, allowed):
    payload = {
        "update_id": 1,
        "message": {"message_id": 1, "date": 0,
                    "chat": {"id": 42, "type": chat_type},
                    "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"}},
    }
    if text is not None:
        payload["message"]["text"] = text
    if document:
        payload["message"]["document"] = {"file_id": "test", "file_unique_id": "unique",
                                            "file_name": "test.docx", "file_size": 100}
    event = Update.model_validate(payload)
    session = FakeSession()
    sessions = SimpleNamespace(begin=lambda: session)
    handler = AsyncMock()

    async def run():
        with patch("aiogram.types.Message.answer", new=AsyncMock()), patch("src.bot.middleware.add_audit") as audit:
            await AccessMiddleware(sessions, open_test_mode=True)(handler, event, {})
            assert handler.await_count == int(allowed)
            assert audit.call_args.kwargs["result"] == ("allowed" if allowed else "denied")

    asyncio.run(run())


def test_service_denies_before_llm_and_rechecks_after_llm():
    async def run():
        extractor = SimpleNamespace(extract_file=AsyncMock(return_value="details"))
        service = CompanyCardService(None, extractor, open_test_mode=True)
        service._check_and_audit = AsyncMock(return_value=False)
        with pytest.raises(CompanyCardError, match="Доступ"):
            await service.extract(42, "synthetic.docx")
        extractor.extract_file.assert_not_awaited()
        service._check_and_audit = AsyncMock(side_effect=[True, False])
        with pytest.raises(CompanyCardError, match="Доступ"):
            await service.extract(42, "synthetic.docx")
        assert service._check_and_audit.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("open_mode,blocked,callback_data,allowed", [
    (True, False, "card_party:nonce:customer", True),
    (True, False, "card_nav:nonce:main", True),
    (True, False, "card_nav:nonce:replace", True),
    (True, False, "card_home:upload", True),
    (True, False, "card_kind:nonce:contract", True),
    (True, True, "card_kind:nonce:company_card", False),
    (True, False, "card_home:grant", False),
    (True, True, "card_nav:nonce:main", False),
    (False, False, "card_party:nonce:customer", False),
    (True, True, "card_party:nonce:customer", False),
    (True, False, "owner:grant", False),
])
def test_guest_callbacks_are_scoped_and_blocked_users_denied(open_mode, blocked, callback_data, allowed):
    user = User(id=1, telegram_id=42, full_name="Synthetic", role=UserRole.DISABLED, is_active=True) if blocked else None
    sessions = SimpleNamespace(begin=lambda: FakeSession(user))
    handler = AsyncMock()
    event = Update.model_validate({
        "update_id": 2,
        "callback_query": {
            "id": "synthetic", "chat_instance": "synthetic", "data": callback_data,
            "from": {"id": 42, "is_bot": False, "first_name": "Synthetic"},
            "message": {"message_id": 1, "date": 0, "chat": {"id": 42, "type": "private"}},
        },
    })

    async def run():
        with patch("aiogram.types.CallbackQuery.answer", new=AsyncMock()), patch("src.bot.middleware.add_audit") as audit:
            await AccessMiddleware(sessions, open_test_mode=open_mode)(handler, event, {})
            assert handler.await_count == int(allowed)
            assert audit.call_args.kwargs["result"] == ("allowed" if allowed else "denied")

    asyncio.run(run())
