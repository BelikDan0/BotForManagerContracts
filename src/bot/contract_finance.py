"""Repair confirmed historical drafts without creating another contract/file."""
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from src.integrations.contract_terms import ContractInputError
from src.services.contract_finance import ContractFinanceService


def contract_finance_router(service: ContractFinanceService) -> Router:
    router = Router(name="contract_finance")

    @router.message(Command("contract_finance"))
    async def populate(message: Message) -> None:
        if message.chat.type != "private":
            await message.answer("Операция доступна в личном чате собственника.")
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or not 0 < int(parts[1]) < 2**31:
            await message.answer("Формат: /contract_finance ID_договора. Например: /contract_finance 1")
            return
        try:
            await message.answer(await service.populate(message.from_user.id, int(parts[1])), parse_mode=None)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
        except Exception:
            await message.answer("Не удалось сохранить услуги и график. Проверьте миграции БД и повторите операцию.")

    return router
