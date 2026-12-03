import asyncio
from io import BytesIO
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from time import monotonic

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.integrations.company_card import CompanyCardError, PARTY_LABELS
from src.services.company_card import CompanyCardService
from src.integrations.contract_terms import ContractInputError


class CardDialog(StatesGroup):
    choosing_party = State()


class LimitedDownload(BytesIO):
    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise CompanyCardError("Файл превышает допустимый размер")
        return super().write(data)


def home_keyboard(role: str | None = None) -> InlineKeyboardMarkup:
    if role not in {"owner", "pm", "sales"}:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📎 Загрузить файл", callback_data="card_home:upload"),
        ]])
    rows = [
        [InlineKeyboardButton(text="👥 Мои клиенты", callback_data="desk:home")],
        [InlineKeyboardButton(text="📨 Мои заявки", callback_data="flow:mine:0")],
        [InlineKeyboardButton(text="▶️ Продолжить анкету", callback_data="contract:resume")],
        [InlineKeyboardButton(text="📎 Загрузить файл", callback_data="card_home:upload")],
        [InlineKeyboardButton(text="📝 Новая анкета договора", callback_data="contract:new")],
        [InlineKeyboardButton(text="🔎 Найти в базе", callback_data="assistant:search")],
    ]
    if role == "owner":
        rows += [
        [InlineKeyboardButton(text="📥 Загрузить банковскую выписку", callback_data="stmt:accounts")],
        [InlineKeyboardButton(text="💳 Поступления и возвраты", callback_data="settle:list:0:0")],
        [InlineKeyboardButton(text="✅ Согласования и подписание", callback_data="flow:inbox:0")],
        [InlineKeyboardButton(text="🔌 Проверить Google (собственник)", callback_data="integrations:google")],
        [InlineKeyboardButton(text="📊 Реестр Google (собственник)", callback_data="registry:status")],
        [InlineKeyboardButton(text="👥 Команда и статусы (собственник)", callback_data="project_controls:help")],
        ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def file_keyboard(nonce: str, kind: str = "unknown") -> InlineKeyboardMarkup:
    actions = {"customer": "Заказчик", "contractor": "Исполнитель"} if kind == "contract" else (
        {"company": "Повторить распознавание"} if kind == "company_card" else {}
    )
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"card_party:{nonce}:{party}")]
        for party, label in actions.items()
    ]
    if kind == "contract":
        rows += [[InlineKeyboardButton(text="🔎 Найти условия договора", callback_data=f"card_read:{nonce}:conditions")]]
    if kind == "unknown":
        rows += [[InlineKeyboardButton(text="Это договор", callback_data=f"card_kind:{nonce}:contract")],
                 [InlineKeyboardButton(text="Это карточка одного юрлица", callback_data=f"card_kind:{nonce}:company_card")]]
    else:
        rows += [[InlineKeyboardButton(text="Уточнить тип документа", callback_data=f"card_nav:{nonce}:kind")]]
    return InlineKeyboardMarkup(inline_keyboard=rows + [[
        InlineKeyboardButton(text="📎 Другой файл", callback_data=f"card_nav:{nonce}:replace"),
        InlineKeyboardButton(text="🏠 Главное меню", callback_data=f"card_nav:{nonce}:main"),
    ]])


async def send_file_menu(message: Message, state: FSMContext) -> None:
    pending = await state.get_data()
    kind = pending.get("kind", "unknown")
    description = {
        "contract": "Договор. Чьи реквизиты показать? Можно проверить обе стороны без повторной отправки файла.",
        "company_card": "Карточка одного юрлица. Можно повторить распознавание или выбрать другой файл.",
        "unknown": "Уточните тип документа: договор с несколькими сторонами или карточка одного юрлица?",
    }[kind]
    menu = await message.answer(
        f"📄 Файл: {pending['file_name']}\n\n{description}",
        reply_markup=file_keyboard(pending["nonce"], kind), parse_mode=None,
    )
    await state.update_data(prompt_id=menu.message_id)


async def send_home(message: Message, state: FSMContext, *, upload: bool = False, role: str | None = None) -> None:
    await state.clear()
    await message.answer(
        "Пришлите новый файл DOCX/PDF в этот чат." if upload else
        "🏠 Главное меню\n\nОткройте «Мои клиенты», чтобы выбрать договор и действие кнопками. "
        "Анкета сохраняется автоматически: к ней можно вернуться кнопкой «Продолжить анкету».\n\n"
        "Отправьте карточку компании или договор файлом DOCX/PDF. "
        "Затем выберите действие в меню файла. Текст передаётся настроенной модели; "
        "результат нужно проверить по оригиналу. Данные проекта не изменяются. "
        "Сканы без текстового слоя пока не поддерживаются.\n\n"
        "Для поиска по сохранённым данным напишите вопрос обычными словами: "
        "«Реквизиты компании Ромашка» или «Кто просрочил оплату?».",
        reply_markup=home_keyboard(role),
    )


def company_card_router(service: CompanyCardService) -> Router:
    router = Router(name="company_cards")
    semaphore = asyncio.Semaphore(2)

    async def download(bot, pending, path):
        with LimitedDownload(service.extractor.settings.max_file_bytes) as buffer:
            await bot.download(pending["file_id"], destination=buffer)
            await asyncio.to_thread(path.write_bytes, buffer.getvalue())

    @router.message(Command("start", "menu", "cancel"))
    async def start(message: Message, state: FSMContext, authenticated_user=None):
        await send_home(message, state, role=authenticated_user.role.value if authenticated_user else None)

    @router.message(Command("help"))
    async def help_message(message: Message, state: FSMContext):
        await message.answer(
            "Загрузите DOCX/PDF. Карточка одного юрлица распознаётся автоматически; "
            "для договора выберите заказчика или исполнителя. Если тип неясен, я уточню его. "
            "Новый файл заменяет предыдущий. "
            "/menu — главное меню; анкета договора сохраняется для продолжения."
            "\n/clients — мои клиенты и договоры, действия кнопками."
            "\n/new_contract — подготовить анкету; создание договора подтверждает собственник."
            "\n/resume_contract — продолжить сохранённую анкету."
            "\n/requests — мои заявки на согласование."
            "\n/approvals — очередь решений собственника."
            "\n/conditions оплата — найти выдержки в выбранном загруженном договоре."
            "\n/draft ID — скачать доступный черновик."
            "\n/drafts — последние доступные черновики."
            "\n/registry_status — состояние реестра Google (собственник)."
            "\n/registry_rebuild — пересобрать реестр из БД (собственник)."
            "\n/ask ваш вопрос — найти реквизиты, договоры, счета или оплаты в БД."
            "\n/contract_finance ID — добавить услуги и график старого договора (собственник)."
            "\n/project_controls — назначения сотрудников и рабочие статусы (собственник)."
        )
        if await state.get_state() == CardDialog.choosing_party.state:
            await send_file_menu(message, state)

    @router.message(F.document)
    async def document(message: Message, state: FSMContext):
        if message.chat.type != "private" or message.from_user is None:
            await message.answer("Отправьте документ в личный чат с ботом.")
            return
        upload = message.document
        suffix = Path(upload.file_name or "").suffix.lower()
        limit = service.extractor.settings.max_file_bytes
        if suffix not in (".docx", ".pdf"):
            await message.answer("Пришлите файл DOCX или PDF. Текущий файл остаётся доступен.")
            return
        if upload.file_size is None or not 0 < upload.file_size <= limit:
            await message.answer(f"Допустимый размер файла: до {limit // 1024 // 1024} МБ.")
            return
        # Keep only Telegram references; the file stays selected until explicit navigation.
        await state.set_data({
            "file_id": upload.file_id, "file_name": (upload.file_name or f"Файл{suffix}")[:255],
            "suffix": suffix, "nonce": token_hex(8), "owner_id": message.from_user.id,
            "kind": "unknown",
        })
        await state.set_state(CardDialog.choosing_party)
        try:
            await message.answer("Файл принят. Определяю тип документа…")
            async with semaphore:
                with TemporaryDirectory(prefix="company-card-") as directory:
                    path = Path(directory) / f"card{suffix}"
                    await download(message.bot, await state.get_data(), path)
                    kind = await service.detect(message.from_user.id, path)
            await state.update_data(kind=kind)
        except CompanyCardError as error:
            await message.answer(str(error), parse_mode=None)
            await send_file_menu(message, state)
            return
        except Exception:
            await message.answer("Не удалось определить тип документа. Укажите его вручную.")
            await send_file_menu(message, state)
            return
        if kind == "company_card":
            await extract_and_show(message, state, message.bot, "company")
        else:
            await send_file_menu(message, state)

    @router.callback_query(F.data.startswith("card_party:") | F.data.startswith("card_nav:") | F.data.startswith("card_home:") | F.data.startswith("card_kind:") | F.data.startswith("card_read:"))
    async def select_party(callback: CallbackQuery, state: FSMContext, authenticated_user=None):
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != "private":
            await answer_callback(callback, "Работа с файлами доступна в личном чате.", show_alert=True)
            return
        if callback.data == "card_home:upload":
            await answer_callback(callback)
            await send_home(message, state, upload=True, role=authenticated_user.role.value if authenticated_user else None)
            return
        parts = (callback.data or "").split(":")
        pending = await state.get_data()
        valid = (
            len(parts) == 3
            and ((parts[0] == "card_party" and (
                    (pending.get("kind") == "contract" and parts[2] in ("customer", "contractor"))
                    or (pending.get("kind") == "company_card" and parts[2] == "company")))
                 or (parts[0] == "card_kind" and pending.get("kind") == "unknown" and parts[2] in ("contract", "company_card"))
                 or (parts[0] == "card_read" and pending.get("kind") == "contract" and parts[2] == "conditions")
                 or (parts[0] == "card_nav" and parts[2] in ("main", "replace", "kind")))
            and await state.get_state() == CardDialog.choosing_party.state
            and pending.get("nonce") == parts[1]
            and pending.get("owner_id") == callback.from_user.id
            and pending.get("prompt_id") == message.message_id
        )
        if not valid:
            await answer_callback(callback, "Это меню устарело. Используйте последнее меню файла или /help.", show_alert=True)
            return
        await answer_callback(callback)
        if parts[0] == "card_read":
            await message.answer(
                "Напишите тему командой, например:\n/conditions оплата\n/conditions расторжение\n/conditions сроки\n\n"
                "Покажу точные выдержки только из выбранного файла. Допсоглашения и другие версии здесь не учитываются.",
            )
            return
        await message.edit_reply_markup(reply_markup=None)
        if parts[0] == "card_nav":
            if parts[2] == "kind":
                await state.update_data(kind="unknown")
                await send_file_menu(message, state)
            else:
                await send_home(message, state, upload=parts[2] == "replace", role=authenticated_user.role.value if authenticated_user else None)
            return
        if parts[0] == "card_kind":
            await state.update_data(kind=parts[2])
            if parts[2] == "contract":
                await send_file_menu(message, state)
                return
            party = "company"
        else:
            party = parts[2]
        await extract_and_show(message, state, callback.bot, party)

    @router.message(Command("conditions"))
    async def conditions(message: Message, state: FSMContext):
        pending = await state.get_data()
        if (message.chat.type != "private" or pending.get("owner_id") != message.from_user.id
                or pending.get("kind") != "contract" or await state.get_state() != CardDialog.choosing_party.state):
            await message.answer("Сначала загрузите договор и выберите тип «Договор» в меню файла.")
            return
        query = (message.text or "").split(maxsplit=1)
        if len(query) != 2:
            await message.answer("Например: /conditions оплата или /conditions расторжение.")
            return
        try:
            async with semaphore:
                with TemporaryDirectory(prefix="contract-read-") as directory:
                    path = Path(directory) / f"contract{pending['suffix']}"
                    await download(message.bot, pending, path)
                    excerpts = await service.search_contract(message.from_user.id, path, query[1])
            if not excerpts:
                await message.answer("Подходящие выдержки в этом файле не найдены. Попробуйте другое слово; условия не додумываю.")
            for excerpt in excerpts:
                await message.answer(
                    f"Источник: {pending['file_name'][:200]}\n{excerpt.reference}\n\n{excerpt.text}\n\n"
                    "Выдержка из загруженного файла; актуальность версии и допсоглашения не проверены.", parse_mode=None,
                )
        except (CompanyCardError, ContractInputError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception:
            await message.answer("Не удалось прочитать договор. Проверьте файл и повторите запрос.")

    async def extract_and_show(message, state, bot, party):
        pending = await state.get_data()
        started = monotonic()
        try:
            await message.answer(f"{PARTY_LABELS[party]}: извлекаю реквизиты…")
            async with semaphore:
                with TemporaryDirectory(prefix="company-card-") as directory:
                    path = Path(directory) / f"card{pending['suffix']}"
                    await download(bot, pending, path)
                    details = await service.extract(pending["owner_id"], path, party=party)
            labels = {
                "legal_entity_name": "Юрлицо", "inn": "ИНН", "kpp": "КПП", "ogrn": "ОГРН",
                "address": "Адрес", "signer_name": "Подписант", "signer_position": "Должность",
                "signer_basis": "Основание полномочий", "phone": "Телефон", "email": "Email",
                "bank_name": "Банк", "account": "Расчётный счёт",
                "correspondent_account": "Корреспондентский счёт", "bik": "БИК",
            }
            values = details.model_dump(exclude_none=True)
            values.update(values.pop("bank_details", {}))
            text = (
                f"{PARTY_LABELS[party]} — реквизиты (проверьте по оригиналу):\n\n"
                + "\n".join(f"{labels[key]}: {value}" for key, value in values.items())
                + f"\n\nОбработка: {monotonic() - started:.1f} с. Данные проекта не изменены."
            )
            for offset in range(0, len(text), 3500):
                await message.answer(text[offset:offset + 3500], parse_mode=None)
        except CompanyCardError as error:
            await message.answer(str(error), parse_mode=None)
        except Exception:
            await message.answer("Не удалось обработать файл. Проверьте соединение и настройки сервера.")
        finally:
            # Success or error: preserve this file and put the next action below the result.
            if (await state.get_data()).get("nonce") == pending["nonce"]:
                await send_file_menu(message, state)

    return router
