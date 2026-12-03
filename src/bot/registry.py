"""Owner commands for durable Google registry export; no SQL in handlers."""
from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.services.sheets_repository import PostgresRegistryRepository
from src.services.sheets_sync import RegistrySchemaError


def registry_router(service: PostgresRegistryRepository, *, enabled: bool, mock: bool) -> Router:
    router = Router(name="google_registry")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Пересобрать реестр из БД", callback_data="registry:rebuild"),
    ], [InlineKeyboardButton(text="Обновить статус", callback_data="registry:status")]])

    async def show_status(message: Message, telegram_id: int) -> None:
        try:
            state = await service.status(telegram_id, private=message.chat.type == "private")
        except RegistrySchemaError:
            await message.answer("Реестр пока недоступен: требуется обновление базы данных. Обратитесь к администратору.")
            return
        if state is None:
            await message.answer("Реестр доступен только собственнику в личном чате.")
            return
        labels = {"idle": "Ожидает изменений", "pending": "В очереди", "running": "Выгрузка выполняется",
                  "retry": "Ожидает повторной попытки", "failed": "Ошибка — требуется проверка",
                  "mocked": "Выполнена имитация; Google Таблица не обновлялась", "synced": "Выгружено в Google Таблицу"}
        lines = ["Синхронизация реестра", labels.get(state.status, "Неизвестный статус")]
        if not enabled:
            lines.append("Автоматическая выгрузка выключена в настройках.")
        if mock:
            lines.append("Включён mock-режим: запись в Google отключена.")
        if state.last_success_at:
            lines.append(f"Последняя успешная запись: {state.last_success_at:%d.%m.%Y %H:%M} UTC")
        if state.next_attempt_at:
            lines.append(f"Следующий повтор: {state.next_attempt_at:%d.%m.%Y %H:%M} UTC")
        if state.last_error_code:
            lines.append(f"Код ошибки: {state.last_error_code}")
        await message.answer("\n".join(lines), reply_markup=keyboard)

    async def rebuild(message: Message, telegram_id: int) -> None:
        try:
            allowed = await service.request_rebuild(telegram_id, private=message.chat.type == "private")
        except RegistrySchemaError:
            await message.answer("Пересборка не запущена: требуется обновление базы данных. Обратитесь к администратору.")
            return
        if not allowed:
            await message.answer("Пересборка доступна только собственнику в личном чате.")
            return
        text = "Пересборка реестра из подтверждённых данных БД поставлена в очередь."
        if not enabled:
            text += " Обработка начнётся после включения автоматической выгрузки."
        elif mock:
            text += " Включена имитация: Google Таблица не будет изменена."
        else:
            text += " Результат: /registry_status."
        await message.answer(text)

    @router.message(Command("registry_status"))
    async def status_command(message: Message) -> None:
        await show_status(message, message.from_user.id)

    @router.message(Command("registry_rebuild"))
    async def rebuild_command(message: Message) -> None:
        await rebuild(message, message.from_user.id)

    @router.callback_query(F.data.in_({"registry:status", "registry:rebuild"}))
    async def registry_callback(callback: CallbackQuery) -> None:
        await answer_callback(callback)
        if isinstance(callback.message, Message):
            handler = rebuild if callback.data == "registry:rebuild" else show_status
            await handler(callback.message, callback.from_user.id)

    return router
