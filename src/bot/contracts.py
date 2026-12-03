"""Private, owner-confirmed contract wizard. No automatic external publishing."""
import asyncio
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from src.integrations.dialog_state import DialogStorageError
from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from src.integrations.financial_plan import build_financial_plan, needs_explicit_schedule, parse_explicit_schedule
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError

from src.bot.company_cards import LimitedDownload
from src.integrations.company_card import CompanyCardError, CompanyDetails
from src.integrations.contract_terms import ContractInputError, ContractTerms, parse_contract_terms
from src.integrations.contract_templates import (
    SEO_DETAILS_EXAMPLE, SEO_NOTICE, parse_seo_details, validate_seo_card, missing_seo_card_fields,
    GEO_DETAILS_EXAMPLE, GEO_NOTICE, TEMPLATE_NAMES, parse_geo_details,
    terms_example, validate_template_terms,
)
from src.models import Direction
from src.services.document_preparation import DocumentPreparationError
from src.integrations.site_templates import SITE_NOTICE, SITE_DETAILS_EXAMPLE, parse_site_details
from src.integrations.direct_templates import DIRECT_NOTICE, DIRECT_DETAILS_EXAMPLE, parse_direct_details
from src.integrations.crm_templates import CRM_NOTICE, CRM_DETAILS_EXAMPLE, parse_crm_details
from src.integrations.contract_validation import validate_parties
from src.integrations.seo_parties import seo_party_values
from src.integrations.registry_presentation import sync_notice


TEMPLATE_NOTICES = {"geo": GEO_NOTICE, "seo": SEO_NOTICE, "crm": CRM_NOTICE,
                    "direct": DIRECT_NOTICE, "site": SITE_NOTICE}


class ContractWizard(StatesGroup):
    manager = State()
    prepared = State()
    template = State()
    customer_upload = State()
    customer_review = State()
    executor_upload = State()
    executor_review = State()
    direction = State()
    brand = State()
    brand_review = State()
    terms = State()
    geo_details = State()
    seo_details = State()
    crm_details = State()
    direct_details = State()
    site_details = State()
    confirm = State()
    payment_plan = State()
    complete = State()


CARD_LABELS = {
    "Юрлицо": "legal_entity_name", "ИНН": "inn", "КПП": "kpp", "ОГРН": "ogrn",
    "Адрес": "address", "Подписант": "signer_name", "Должность": "signer_position",
    "Основание полномочий": "signer_basis", "Телефон": "phone", "Email": "email",
    "Банк": "bank_name", "Расчётный счёт": "account", "Корреспондентский счёт": "correspondent_account", "БИК": "bik",
}
BANK_FIELDS = {"bank_name", "account", "correspondent_account", "bik"}


def card_text(card: CompanyDetails) -> str:
    data = card.model_dump()
    data.update(data.pop("bank_details", {}) or {})
    return "\n".join(f"{label}: {data.get(key) or 'Не указано'}" for label, key in CARD_LABELS.items())


def edit_card(card: dict, text: str) -> CompanyDetails:
    data = dict(card)
    bank = dict(data.get("bank_details") or {})
    for line in text.splitlines():
        label, sep, value = line.partition(":")
        key = CARD_LABELS.get(label.strip())
        if not sep or key is None:
            raise ContractInputError("Используйте название поля из карточки и двоеточие, например «Адрес: ...».")
        target = bank if key in BANK_FIELDS else data
        target[key] = value.strip() or None
    data["bank_details"] = bank or None
    try:
        return CompanyDetails.model_validate(data)
    except ValidationError:
        raise ContractInputError("Исправленные реквизиты не прошли проверку формата или контрольных цифр. Проверьте исходный документ.") from None


def contract_router(service, cards, *, sync_enabled: bool = True,
                    sync_mock: bool = False, overviews_enabled: bool = True, workflow=None) -> Router:
    router = Router(name="contract_wizard")
    processing = asyncio.Semaphore(2)

    def keyboard(nonce, actions):
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=label, callback_data=f"cw:{nonce}:{action}")
        ] for action, label in actions])

    async def authorized(message, telegram_id, action):
        if message.chat.type != "private" or message.chat.id != telegram_id:
            await message.answer("Создание договоров доступно в личном чате.")
            return False
        if not await service.step(telegram_id, action):
            await message.answer("Подготовка анкеты доступна сотрудникам в личном чате.")
            return False
        return True

    async def prompt(message, state, text, actions):
        data = await state.get_data()
        for offset in range(0, len(text), 3500):
            final = offset + 3500 >= len(text)
            sent = await message.answer(
                text[offset:offset + 3500],
                reply_markup=keyboard(data["nonce"], actions) if final and actions else None, parse_mode=None,
            )
        await state.update_data(prompt_id=sent.message_id)

    async def saved_dialog(state):
        if hasattr(state.storage, "saved_dialog"):
            return await state.storage.saved_dialog(state.key)
        return await state.get_state(), await state.get_data()

    async def start(message, state, telegram_id, *, restart=False):
        if not await authorized(message, telegram_id, "start_contract"):
            return
        saved_state, _ = await saved_dialog(state)
        if not restart and saved_state and saved_state.startswith("ContractWizard:") and saved_state != ContractWizard.complete.state:
            await message.answer("У вас есть сохранённая анкета договора.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Продолжить анкету", callback_data="contract:resume")],
                [InlineKeyboardButton(text="Начать новую вместо сохранённой", callback_data="contract:restart")],
            ]))
            return
        await state.set_data({"owner_id": telegram_id, "request_id": str(uuid4()),
                              "nonce": uuid4().hex[:16]})
        await state.set_state(ContractWizard.template)
        actions = [("t_" + key, label) for key, label in TEMPLATE_NAMES.items()]
        if service.settings.contract_template_path:
            actions.append(("t_custom", "Настроенный DOCX-шаблон"))
        await prompt(message, state, "Выберите тип договора. Подключены GEO, SEO, CRM, Direct и Site по вашим образцам. Направление агентства выберем отдельно.", actions)

    @router.message(Command("new_contract"))
    async def new_contract(message: Message, state: FSMContext):
        try:
            await start(message, state, message.from_user.id)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.callback_query(F.data.in_({"contract:new", "contract:restart"}))
    async def new_button(callback: CallbackQuery, state: FSMContext):
        await answer_callback(callback)
        if isinstance(callback.message, Message):
            try:
                await start(callback.message, state, callback.from_user.id, restart=callback.data == "contract:restart")
            except ContractInputError as error:
                await callback.message.answer(str(error), parse_mode=None)

    async def show_card(message, state, party):
        data = await state.get_data()
        title = "Заказчик" if party == "customer" else "Исполнитель"
        card = CompanyDetails.model_validate(data[party])
        extra = ""
        if data.get("template_profile", data.get("template_kind")) in {"geo", "seo", "crm", "direct", "site"}:
            profile_label = data.get("template_profile", data.get("template_kind")).upper()
            missing = missing_seo_card_fields(card.model_dump(), customer=party == "customer", profile=profile_label)
            labels = {value: key for key, value in CARD_LABELS.items()}
            extra = "\n\nДля " + profile_label + " обязательно заполнить: " + ", ".join(labels[field] for field in missing) if missing else "\n\nВсе обязательные поля " + profile_label + " заполнены."
        await prompt(message, state,
            f"{title} — проверьте реквизиты по оригиналу:\n\n{card_text(card)}\n\n"
            "Исправления можно прислать текстом, по одному полю на строку, например:\n"
            "Адрес: ...\nПодписант: ...\n\nДля замены карточки отправьте другой файл. "
            "Название, ИНН, адрес и подписант обязательны; шаблон может требовать остальные поля." + extra,
            [(party, "Сохранить исправления реквизитов" if data.get("editing_party") == party else "Реквизиты верны, продолжить")],
        )

    @router.message(StateFilter(ContractWizard.customer_upload, ContractWizard.customer_review,
                                ContractWizard.executor_upload, ContractWizard.executor_review), F.document)
    async def upload(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "upload_requisites"):
            return
        data = await state.get_data()
        if data.get("owner_id") != message.from_user.id:
            await message.answer("Начните заново: /new_contract.")
            return
        current = await state.get_state()
        party = "customer" if current in (ContractWizard.customer_upload.state, ContractWizard.customer_review.state) else "executor"
        source = message.document
        suffix = Path(source.file_name or "").suffix.lower()
        limit = cards.extractor.settings.max_file_bytes
        if suffix not in (".docx", ".pdf") or source.file_size is None or not 0 < source.file_size <= limit:
            await message.answer("Пришлите DOCX/PDF в пределах установленного размера.")
            return
        try:
            await message.answer("Читаю карточку компании…")
            async with processing:
                with TemporaryDirectory(prefix="contract-card-") as temporary:
                    path = Path(temporary) / f"card{suffix}"
                    with LimitedDownload(limit) as buffer:
                        await message.bot.download(source.file_id, destination=buffer)
                        await asyncio.to_thread(path.write_bytes, buffer.getvalue())
                    details = await cards.extract(message.from_user.id, path, party="company")
            if not await authorized(message, message.from_user.id, "requisites_extracted"):
                return
            updates = {party: details.model_dump()}
            if party == "customer" and details.inn != (data.get(party) or {}).get("inn"):
                updates.update(brand_locked=False, brand_id=None, new_brand=None, brand_name=None, correct_brand_from=None)
            await state.update_data(**updates)
            await state.set_state(ContractWizard.customer_review if party == "customer" else ContractWizard.executor_review)
            await show_card(message, state, party)
        except (CompanyCardError, ContractInputError) as error:
            await service.step(message.from_user.id, "requisites_failed", result="failed")
            await message.answer(str(error), parse_mode=None)
        except Exception:
            await service.step(message.from_user.id, "requisites_failed", result="failed")
            await message.answer("Не удалось прочитать файл. Проверьте настройки модели и повторите загрузку.")

    @router.message(StateFilter(ContractWizard.customer_review, ContractWizard.executor_review), F.text, ~F.text.startswith("/"))
    async def correct(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "correct_requisites"):
            return
        party = "customer" if await state.get_state() == ContractWizard.customer_review.state else "executor"
        data = await state.get_data()
        try:
            card = edit_card(data[party], message.text)
            updates = {party: card.model_dump()}
            if party == "customer" and card.inn != data[party].get("inn"):
                updates.update(brand_locked=False, brand_id=None, new_brand=None, brand_name=None, correct_brand_from=None)
            await state.update_data(**updates)
            await show_card(message, state, party)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.callback_query(F.data.startswith("cw:"))
    async def advance(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if not isinstance(message, Message):
            await answer_callback(callback)
            return
        data = await state.get_data()
        parts = (callback.data or "").split(":")
        current = await state.get_state()
        expected = {
            ContractWizard.template.state: {"t_" + key for key in (*TEMPLATE_NAMES, "custom")},
            ContractWizard.customer_review.state: {"customer"},
            ContractWizard.executor_review.state: {"executor"},
            ContractWizard.direction.state: {"d0", "d1", "d2"},
            ContractWizard.brand.state: {"b" + str(key) for key, _ in data.get("brand_choices", [])},
            ContractWizard.brand_review.state: {"brand_ok", "brand_edit"},
            ContractWizard.confirm.state: {"create", "edit", "save", "submit", "choose_manager", "edit_customer", "edit_executor", "edit_details", "edit_brand"},
            ContractWizard.manager.state: {"m" + str(key) for key, _ in data.get("manager_choices", [])}
                | {"manager_keep", "managers_next"},
        }.get(current, set())
        if (len(parts) != 3 or parts[1] != data.get("nonce") or parts[2] not in expected
                or data.get("owner_id") != callback.from_user.id or data.get("prompt_id") != message.message_id):
            await answer_callback(callback, "Это меню устарело. Используйте последнее сообщение или /new_contract.", show_alert=True)
            return
        await answer_callback(callback)
        if not await authorized(message, callback.from_user.id, "confirm_step"):
            return
        action = parts[2]
        try:
            if action.startswith("t_"):
                kind = None if action == "t_custom" else action[2:]
                if kind is None and not service.settings.contract_template_path:
                    raise ContractInputError("Другой DOCX-шаблон не настроен.")
                _, signature = await asyncio.to_thread(service.template_info, kind)
                profile = await asyncio.to_thread(service.template_profile, kind)
                await state.update_data(template_kind=kind, template_profile=profile, template_signature=signature)
                await state.set_state(ContractWizard.customer_upload)
                mode = TEMPLATE_NOTICES.get(profile, "Заполнение настроенного DOCX-шаблона.")
                await message.answer(
                    mode + "\n\nШаг 1/5. Пришлите карточку ЗАКАЗЧИКА (одного юрлица или ИП), DOCX/PDF с текстом. "
                    "Затем проверим реквизиты. Отмена: /cancel.", parse_mode=None,
                )
            elif action in ("customer", "executor"):
                card = CompanyDetails.model_validate(data[action])
                if data.get("template_profile", data.get("template_kind")) in {"geo", "seo", "crm", "direct", "site"}:
                    validate_seo_card(card.model_dump(), customer=action == "customer", label=data.get("template_profile", data.get("template_kind")).upper())
                if not all((card.legal_entity_name, card.inn, card.address, card.signer_name)):
                    await message.answer("Заполните название, ИНН, адрес и подписанта. Отправьте исправления текстом или другую карточку.")
                    return
                if data.get("editing_party") == action:
                    await state.update_data(editing_party=None)
                    if action == "customer" and card.inn != data.get("editing_original_inn"):
                        await state.update_data(editing_brand=True)
                        existing = await service.customer_brand(callback.from_user.id, card.inn)
                        if existing:
                            await state.update_data(brand_id=existing[0], new_brand=None, brand_name=existing[1], brand_locked=True)
                            await review_brand(message, state)
                        else:
                            await choose_brand(message, state, callback.from_user.id)
                    else:
                        validate_parties(CompanyDetails.model_validate(data["customer"]), CompanyDetails.model_validate(data["executor"]))
                        await show_confirmation(message, state)
                    return
                if action == "customer":
                    await state.set_state(ContractWizard.executor_upload)
                    await message.answer("Шаг 2/5. Пришлите карточку ИСПОЛНИТЕЛЯ (юрлицо или ИП агентства), DOCX/PDF с текстом.")
                else:
                    validate_parties(CompanyDetails.model_validate(data["customer"]), card)
                    await state.set_state(ContractWizard.direction)
                    await prompt(message, state, "Шаг 3/5. Выберите направление агентства, которое оказывает услуги. Бренд клиента укажем отдельно:",
                                 [(f"d{i}", direction.value) for i, direction in enumerate(Direction)])
            elif action.startswith("d"):
                await state.update_data(direction=list(Direction)[int(action[1:])].value)
                existing = await service.customer_brand(callback.from_user.id, data["customer"]["inn"])
                if existing:
                    await state.update_data(brand_id=existing[0], new_brand=None, brand_name=existing[1], brand_locked=True)
                    await review_brand(message, state)
                else:
                    await choose_brand(message, state, callback.from_user.id)
            elif action == "brand_ok":
                if data.get("correct_brand_from") is not None:
                    corrected = await service.correct_customer_brand(
                        callback.from_user.id, inn=data["customer"]["inn"],
                        expected_brand_id=data["correct_brand_from"],
                        brand_id=data.get("brand_id"), new_brand=data.get("new_brand"),
                    )
                    await state.update_data(brand_id=corrected[0], brand_name=corrected[1],
                                            new_brand=None, correct_brand_from=None, brand_locked=True)
                    await message.answer("Привязка бренда проекта исправлена. Сохранённые файлы прежних договоров не изменены.")
                if data.get("editing_brand"):
                    await state.update_data(editing_brand=False)
                    await show_confirmation(message, state)
                    return
                await state.set_state(ContractWizard.terms)
                await message.answer("Шаг 4/5. Пришлите условия одним сообщением по образцу. Замените номер, даты и сумму на свои:\n\n" + terms_example(data.get("template_profile", data.get("template_kind"))))
            elif action == "brand_edit":
                if data.get("brand_locked"):
                    if not await service.is_owner(callback.from_user.id):
                        raise ContractInputError("Бренд существующего проекта изменяет собственник.")
                    await state.update_data(correct_brand_from=data["brand_id"],
                                            correct_brand_old_name=data["brand_name"])
                await choose_brand(message, state, callback.from_user.id)
            elif action.startswith("b"):
                key = int(action[1:])
                name = next(name for brand_id, name in data["brand_choices"] if brand_id == key)
                await state.update_data(brand_id=key, new_brand=None, brand_name=name)
                await review_brand(message, state)
            elif action == "edit":
                await state.set_state(ContractWizard.terms)
                await message.answer("Пришлите исправленные условия целиком:\n\n" + terms_example(data.get("template_profile", data.get("template_kind"))))
            elif action in {"edit_customer", "edit_executor"}:
                party = action.removeprefix("edit_")
                await state.update_data(editing_party=party, editing_original_inn=data[party].get("inn"))
                await state.set_state(ContractWizard.customer_review if party == "customer" else ContractWizard.executor_review)
                await show_card(message, state, party)
            elif action == "edit_brand":
                if data.get("brand_locked") and not await service.is_owner(callback.from_user.id):
                    raise ContractInputError("Бренд существующего проекта изменяет собственник.")
                await state.update_data(editing_brand=True)
                if data.get("brand_locked"):
                    await state.update_data(correct_brand_from=data["brand_id"], correct_brand_old_name=data["brand_name"])
                await choose_brand(message, state, callback.from_user.id)
            elif action == "edit_details":
                profile = data.get("template_profile", data.get("template_kind"))
                forms = {"geo": (ContractWizard.geo_details, GEO_DETAILS_EXAMPLE), "seo": (ContractWizard.seo_details, SEO_DETAILS_EXAMPLE),
                         "crm": (ContractWizard.crm_details, CRM_DETAILS_EXAMPLE), "direct": (ContractWizard.direct_details, DIRECT_DETAILS_EXAMPLE),
                         "site": (ContractWizard.site_details, SITE_DETAILS_EXAMPLE)}
                if profile not in forms:
                    raise ContractInputError("У этого шаблона нет отдельной анкеты приложения.")
                form, example = forms[profile]
                await state.set_state(form)
                await prompt(message, state, "Пришлите исправленные данные приложения целиком:\n\n" + example
                             + "\n\nРанее введено:\n" + data.get("template_details_text", ""), [])
            elif action == "choose_manager":
                await choose_manager(message, state, callback.from_user.id)
            elif action == "managers_next":
                await choose_manager(message, state, callback.from_user.id, after=data.get("manager_next", 0))
            elif action == "manager_keep" or action.startswith("m"):
                if not await service.is_owner(callback.from_user.id):
                    raise ContractInputError("Назначать менеджера может только собственник.")
                if action == "manager_keep":
                    await state.update_data(assigned_sales_telegram_id=None, assigned_sales_name=None)
                else:
                    selected = int(action[1:])
                    name = dict(data["manager_choices"])[selected]
                    await state.update_data(assigned_sales_telegram_id=selected, assigned_sales_name=name)
                await show_confirmation(message, state)
            elif action == "save":
                await state.set_state(ContractWizard.prepared)
                await message.answer("Анкета сохранена. Договор ещё не создан. Продолжить или исправить её можно кнопкой «Продолжить анкету» в меню или /resume_contract.")
            elif action == "submit":
                if workflow is None:
                    raise ContractInputError("Согласование пока не подключено.")
                from src.bot.document_workflow import notify_document, show_flow
                key = await workflow.submit(callback.from_user.id, data, private=True)
                await state.set_state(ContractWizard.prepared)
                delivered = await notify_document(message, workflow, callback.from_user.id, key, owners=True)
                screen = await workflow.request_view(callback.from_user.id, key, private=True)
                if not delivered:
                    from src.services.workspace import Screen
                    screen = Screen(screen.text + "\nУведомление не доставлено; заявка сохранена в очереди согласований.", screen.buttons)
                await show_flow(message, screen)
            elif action == "create":
                if not await service.is_owner(callback.from_user.id):
                    raise ContractInputError("Анкету можно сохранить. Создание договора подтверждает собственник.")
                profile = await asyncio.to_thread(service.template_profile, data.get("template_kind"))
                if profile in {"geo", "seo", "crm", "direct", "site"} and data.get("template_profile", data.get("template_kind")) != profile:
                    await state.update_data(template_profile=profile, template_details=None, template_details_text="")
                    await state.set_state(ContractWizard.terms)
                    await message.answer(
                        "Распознан шаблон " + profile.upper() + ". Перед генерацией нужно заполнить его дополнительные данные. "
                        "Пришлите условия заново по образцу; затем бот запросит данные шаблона:\n\n" + terms_example(profile),
                        parse_mode=None,
                    )
                    return
                await message.answer("Формирую Word и PDF…")
                contract_id = await service.create(
                    callback.from_user.id, request_id=data["request_id"],
                    customer=CompanyDetails.model_validate(data["customer"]),
                    executor=CompanyDetails.model_validate(data["executor"]),
                    brand_id=data.get("brand_id"), new_brand=data.get("new_brand"),
                    direction=Direction(data["direction"]), terms=ContractTerms.from_dict(data["terms"]),
                    template_signature=data["template_signature"],
                    template_kind=data.get("template_kind"), template_details=data.get("template_details"),
                    explicit_payment_schedule=data.get("explicit_payment_schedule"),
                    assigned_sales_telegram_id=data.get("assigned_sales_telegram_id"),
                )
                await state.set_data({"owner_id": callback.from_user.id, "contract_id": contract_id})
                await state.set_state(ContractWizard.complete)
                notice = ("Учебный черновик не выгружается в Google Таблицу."
                          if data.get("template_signature") == "demo-v1" else
                          "Услуги и график оплат сохранены в БД. "
                          + sync_notice(enabled=sync_enabled, mock=sync_mock, overviews_enabled=overviews_enabled))
                await message.answer(
                    f"Черновик сохранён в БД, ID договора: {contract_id}, версия 1. {notice} "
                    f"Повторное скачивание: /draft {contract_id}.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Открыть карточку договора", callback_data=f"desk:contract:{contract_id}"),
                    ]]))
                await deliver(message, callback.from_user.id, contract_id)
        except DialogStorageError:
            await message.answer("Не удалось сохранить состояние анкеты в БД. Попробуйте /resume_contract. "
                                 "Если договор уже создан, найдите его через /drafts. Повтор подтверждения защищён от дублей.")
        except ImportError:
            await message.answer("Не установлены библиотеки генерации. Выполните pip install -r requirements.txt и перезапустите бота.")
        except (ContractInputError, DocumentPreparationError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception:
            await service.step(callback.from_user.id, "contract_workflow_failed", result="failed")
            await message.answer("Не удалось завершить операцию. Проверьте зависимости и настройки PDF. Если ID уже выдан, используйте /draft ID; иначе повторите подтверждение.")

    async def choose_brand(message, state, telegram_id):
        brands = await service.brands(telegram_id)
        await state.update_data(brand_choices=brands, brand_locked=False)
        await state.set_state(ContractWizard.brand)
        await prompt(message, state,
            "Укажите бренд КЛИЕНТА — название бизнеса, чьи карточки продвигаем. "
            "Например: «Ромашка». Chilly Pepper, Traffic Jet и Resto Communication — направления агентства.\n\n"
            + ("Выберите бренд кнопкой или отправьте «Новый: Название клиента»." if brands else
               "Сохранённых брендов нет. Отправьте название бренда клиента обычным текстом."),
            [("b" + str(key), name) for key, name in brands])

    async def review_brand(message, state):
        data = await state.get_data()
        await state.set_state(ContractWizard.brand_review)
        warning = ("\nНазвание совпадает с направлением агентства. Проверьте: это действительно бренд заказчика?"
                   if data["brand_name"].casefold() in {d.value.casefold() for d in Direction} else "")
        correction = data.get("correct_brand_from") is not None
        actions = [("brand_ok", "Подтверждаю исправление бренда проекта" if correction else "Подтверждаю бренд клиента")]
        if not data.get("brand_locked") or await service.is_owner(data["owner_id"]):
            actions.append(("brand_edit", "Исправить бренд проекта" if data.get("brand_locked") else "Выбрать другой бренд"))
        await prompt(message, state,
            f"Заказчик: {data['customer']['legal_entity_name']}\n"
            f"Направление агентства: {data['direction']}\n"
            f"Бренд клиента / объект продвижения: {data['brand_name']}" + warning
            + (f"\nИсправление бренда проекта: {data['correct_brand_old_name']} → {data['brand_name']}. "
               "Подтверждение изменит привязку этого проекта в базе. Старые файлы договоров останутся прежними."
               if correction else "\nБренд найден по ИНН существующего проекта." if data.get("brand_locked") else ""),
            actions)

    @router.message(ContractWizard.brand, F.text, ~F.text.startswith("/"))
    async def brand(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "select_brand"):
            return
        label, sep, value = message.text.partition(":")
        value = value.strip()
        if not sep:
            label, value = "новый", message.text.strip()
        if not value or len(value) > 255:
            await message.answer("Отправьте название бренда клиента (до 255 символов) или выберите его кнопкой.")
            return
        if label.strip().casefold() == "id" and value.isascii() and value.isdigit() and len(value) <= 10 and 0 < int(value) <= 2147483647:
            choices = dict((await state.get_data()).get("brand_choices", []))
            if int(value) not in choices:
                await message.answer("Выберите бренд из показанного списка или создайте новый.")
                return
            await state.update_data(brand_id=int(value), new_brand=None, brand_name=choices[int(value)])
        elif label.strip().casefold() == "новый":
            await state.update_data(brand_id=None, new_brand=value, brand_name=value)
        else:
            await message.answer("Выберите бренд кнопкой или отправьте «Новый: Название бренда клиента».")
            return
        await review_brand(message, state)

    @router.message(ContractWizard.terms, F.text, ~F.text.startswith("/"))
    async def terms(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_terms"):
            return
        try:
            parsed = parse_contract_terms(message.text)
            data = await state.get_data()
            profile = await asyncio.to_thread(service.template_profile, data.get("template_kind"))
            validate_template_terms(profile, parsed)
            data["template_profile"] = profile
            await state.update_data(template_profile=profile)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(terms=parsed.serialize(), terms_text=message.text, explicit_payment_schedule=None)
        if data.get("template_profile", data.get("template_kind")) == "geo":
            await state.set_state(ContractWizard.geo_details)
            await message.answer(
                "Данные для преамбулы и приложений GEO. Пришлите четыре поля по образцу. "
                "Фразы представителей перепишите из преамбулы/доверенности полностью, в нужном падеже и с основанием полномочий; "
                "бот их не склоняет и не выдумывает. Для ИП, подписывающего самостоятельно, укажите «лично». Город можно указать с «г.» или без. "
                "Укажите 5–20 запросов, по которым покупатели ищут товары или услуги ЗАКАЗЧИКА, "
                "а не услуги агентства, через точку с запятой:\n\n" + GEO_DETAILS_EXAMPLE,
                parse_mode=None,
            )
            return
        if data.get("template_profile", data.get("template_kind")) == "seo":
            await state.set_state(ContractWizard.seo_details)
            await message.answer(
                "Данные SEO для преамбулы и приложения. Укажите два сайта и целевые запросы клиента. "
                "Для юридического лица укажите полную фразу представителя с основанием полномочий. "
                "Если ИП подписывает сам, в поле его представителя напишите «лично».\n\n" + SEO_DETAILS_EXAMPLE,
                parse_mode=None,
            )
            return
        if data.get("template_profile", data.get("template_kind")) == "crm":
            await state.set_state(ContractWizard.crm_details)
            await message.answer(
                "Данные CRM для преамбулы. Для юрлица укажите представителя с основанием полномочий; "
                "для ИП, подписывающего самостоятельно, — «лично». "
                "Название суда укажите в предложном падеже: оно вставляется после «в».\n\n" + CRM_DETAILS_EXAMPLE,
                parse_mode=None,
            )
            return
        if data.get("template_profile", data.get("template_kind")) == "direct":
            await state.set_state(ContractWizard.direct_details)
            await message.answer(
                "Данные Direct. Сумма в условиях — первый период Директа + разовый ИИ-модуль. "
                "Цену последующих периодов укажите отдельно; рекламный бюджет не входит. "
                "Для юрлица укажите представителя с основанием полномочий; для ИП, подписывающего самостоятельно, — «лично».\n\n" + DIRECT_DETAILS_EXAMPLE,
                parse_mode=None,
            )
            return
        if data.get("template_profile", data.get("template_kind")) == "site":
            await state.set_state(ContractWizard.site_details)
            await message.answer(
                "Данные Site. Окончание в условиях — срок этапа 4. Укажите сроки первых трёх этапов по порядку. "
                "Для юрлица — представитель с основанием полномочий; для ИП, подписывающего самостоятельно, — «лично». "
                "Email заявок может отличаться от email карточки. Суд — в форме для фразы «в …». "
                "Проверьте налоговую формулировку исполнителя: бот не определяет её по ИНН.\n\n" + SITE_DETAILS_EXAMPLE,
                parse_mode=None,
            )
            return
        await show_confirmation(message, state)

    @router.message(ContractWizard.site_details, F.text, ~F.text.startswith("/"))
    async def site_details(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_site_details"):
            return
        try:
            details = parse_site_details(message.text)
            data = await state.get_data()
            details.validate_terms(ContractTerms.from_dict(data["terms"]))
            details.party_values(data["customer"], data["executor"])
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(template_details=asdict(details), template_details_text=message.text)
        await show_confirmation(message, state)

    @router.message(ContractWizard.direct_details, F.text, ~F.text.startswith("/"))
    async def direct_details(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_direct_details"):
            return
        try:
            details = parse_direct_details(message.text)
            data = await state.get_data()
            details.validate_total(ContractTerms.from_dict(data["terms"]))
            details.party_values(data["customer"], data["executor"])
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(template_details=asdict(details), template_details_text=message.text)
        await show_confirmation(message, state)

    @router.message(ContractWizard.crm_details, F.text, ~F.text.startswith("/"))
    async def crm_details(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_crm_details"):
            return
        try:
            details = parse_crm_details(message.text)
            data = await state.get_data()
            details.party_values(data["customer"], data["executor"])
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(template_details=asdict(details), template_details_text=message.text)
        await show_confirmation(message, state)

    @router.message(ContractWizard.seo_details, F.text, ~F.text.startswith("/"))
    async def seo_details(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_seo_details"):
            return
        try:
            details = parse_seo_details(message.text)
            data = await state.get_data()
            seo_party_values(data["customer"], data["executor"], details)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(template_details=asdict(details), template_details_text=message.text)
        await show_confirmation(message, state)

    @router.message(ContractWizard.geo_details, F.text, ~F.text.startswith("/"))
    async def geo_details(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_geo_details"):
            return
        try:
            details = parse_geo_details(message.text)
            data = await state.get_data()
            seo_party_values(data["customer"], data["executor"], details, namespace="geo")
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(template_details=asdict(details), template_details_text=message.text)
        await show_confirmation(message, state)

    @router.message(ContractWizard.payment_plan, F.text, ~F.text.startswith("/"))
    async def payment_plan(message: Message, state: FSMContext):
        if not await authorized(message, message.from_user.id, "enter_payment_plan"):
            return
        data = await state.get_data()
        try:
            schedule = parse_explicit_schedule(message.text, ContractTerms.from_dict(data["terms"]))
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await state.update_data(explicit_payment_schedule=schedule)
        await show_confirmation(message, state)

    async def choose_manager(message, state, telegram_id, *, after=0):
        if not await service.is_owner(telegram_id):
            raise ContractInputError("Назначать менеджера может только собственник.")
        choices = await service.sales_choices(telegram_id, after=after)
        await state.update_data(manager_choices=choices[:8], manager_next=choices[7][0] if len(choices) > 8 else 0)
        await state.set_state(ContractWizard.manager)
        actions = [("m" + str(key), name) for key, name in choices[:8]]
        if len(choices) > 8:
            actions.append(("managers_next", "Следующие сотрудники →"))
        actions.append(("manager_keep", "Без изменения назначения"))
        await prompt(message, state, "Выберите менеджера продаж. Назначение сохранится вместе с договором после подтверждения собственником.", actions)

    async def show_confirmation(message, state):
        data = await state.get_data()
        terms = ContractTerms.from_dict(data["terms"])
        profile = data.get("template_profile", data.get("template_kind"))
        real_template = bool(data.get("template_kind") or getattr(service.settings, "contract_template_path", None))
        summary = ""
        if real_template:
            if needs_explicit_schedule(profile, terms) and data.get("explicit_payment_schedule") is None:
                await state.set_state(ContractWizard.payment_plan)
                await message.answer(
                    "Уточните график платежей: свободного текста условий недостаточно для точных начислений. "
                    "По одному платежу на строку:\nНазвание | Сумма | Дата платежа | Начало периода | Конец периода\n\n"
                    f"Оплата | {terms.amount:.2f} | ДД.ММ.ГГГГ | {terms.start_date:%d.%m.%Y} | {terms.end_date:%d.%m.%Y}\n\n"
                    "Для разовой оплаты сумма строк должна совпадать с ценой договора. "
                    "Для ежемесячной — с ценой каждого явно указанного периода. "
                    "Даты должны соответствовать согласованным условиям договора.", parse_mode=None,
                )
                return
            try:
                plan = build_financial_plan(terms, profile, details=data.get("template_details"),
                                            explicit_schedule=data.get("explicit_payment_schedule"))
                summary = plan.summary() + "\n\n"
            except ContractInputError as error:
                await message.answer(str(error), parse_mode=None)
                return
        await state.set_state(ContractWizard.confirm)
        owner = await service.is_owner(data["owner_id"])
        actions = ([("create", "Подтверждаю — создать Word и PDF"), ("choose_manager", "Выбрать менеджера")]
                   if owner else ([("submit", "Передать собственнику на согласование")] if workflow is not None else [])
                   + [("save", "Сохранить подготовленную анкету")])
        actions.append(("edit", "Исправить условия"))
        actions += [("edit_customer", "Исправить реквизиты заказчика"), ("edit_executor", "Исправить реквизиты исполнителя")]
        if profile in {"geo", "seo", "crm", "direct", "site"}:
            actions.append(("edit_details", "Исправить данные приложения"))
        if owner or not data.get("brand_locked"):
            actions.append(("edit_brand", "Исправить бренд"))
        await prompt(message, state,
            ("Шаг 5/5. Подтверждение собственником\n\n" if owner else "Шаг 5/5. Проверка анкеты\nДоговор создаётся после подтверждения собственником.\n\n")
            + f"Заказчик: {data['customer']['legal_entity_name']}, ИНН {data['customer']['inn']}\n"
            f"Исполнитель: {data['executor']['legal_entity_name']}, ИНН {data['executor']['inn']}\n"
            f"Бренд клиента: {data.get('brand_name') or data.get('new_brand') or 'ID ' + str(data.get('brand_id'))}\nНаправление агентства: {data['direction']}\n\n"
            + data["terms_text"] + "\n\n" + data.get("template_details_text", "") + "\n\n"
            + TEMPLATE_NOTICES.get(data.get("template_profile", data.get("template_kind")), "Настроенный DOCX-шаблон.") + "\n"
            + summary + (f"Менеджер: {data.get('assigned_sales_name') or 'Назначение не меняется; для нового клиента менеджер не выбран'}.\n\n"
                         if owner else "")
            + ("Подтверждаете реквизиты, коммерческие условия и график для создания черновика Word/PDF?"
               if owner else "Проверьте данные и сохраните анкету."), actions,
        )

    async def resume(message, state, telegram_id):
        if not await authorized(message, telegram_id, "resume_contract"):
            return
        saved_state, data = await saved_dialog(state)
        valid = {value.state for value in ContractWizard.__all_states__} - {ContractWizard.complete.state}
        if saved_state not in valid or data.get("owner_id") != telegram_id or not data.get("request_id"):
            await message.answer("Доступной сохранённой анкеты нет. Начните новую через меню.")
            return
        await state.set_data(data)
        await state.set_state(saved_state)
        await state.update_data(nonce=uuid4().hex[:16], prompt_id=None)
        if saved_state == ContractWizard.template.state:
            actions = [("t_" + key, label) for key, label in TEMPLATE_NAMES.items()]
            if service.settings.contract_template_path:
                actions.append(("t_custom", "Настроенный DOCX-шаблон"))
            await prompt(message, state, "Продолжаем анкету. Выберите тип договора.", actions)
        elif saved_state in {ContractWizard.customer_upload.state, ContractWizard.executor_upload.state}:
            party = "заказчика" if saved_state == ContractWizard.customer_upload.state else "исполнителя"
            await message.answer(f"Продолжаем анкету. Пришлите карточку {party} в DOCX/PDF.")
        elif saved_state in {ContractWizard.customer_review.state, ContractWizard.executor_review.state}:
            await show_card(message, state, "customer" if saved_state == ContractWizard.customer_review.state else "executor")
        elif saved_state == ContractWizard.direction.state:
            await prompt(message, state, "Выберите направление агентства:",
                         [(f"d{i}", value.value) for i, value in enumerate(Direction)])
        elif saved_state == ContractWizard.brand.state:
            await choose_brand(message, state, telegram_id)
        elif saved_state == ContractWizard.brand_review.state:
            await review_brand(message, state)
        elif saved_state == ContractWizard.manager.state:
            await choose_manager(message, state, telegram_id)
        elif saved_state == ContractWizard.terms.state:
            text = "Продолжаем анкету. Пришлите условия по образцу:\n\n" + terms_example(data.get("template_profile", data.get("template_kind")))
            if data.get("terms_text"):
                text += "\n\nРанее введённые условия:\n" + data["terms_text"]
            await message.answer(text, parse_mode=None)
        elif saved_state in {ContractWizard.confirm.state, ContractWizard.prepared.state, ContractWizard.payment_plan.state}:
            await show_confirmation(message, state)
        else:
            examples = {ContractWizard.geo_details.state: GEO_DETAILS_EXAMPLE, ContractWizard.seo_details.state: SEO_DETAILS_EXAMPLE,
                        ContractWizard.crm_details.state: CRM_DETAILS_EXAMPLE, ContractWizard.direct_details.state: DIRECT_DETAILS_EXAMPLE,
                        ContractWizard.site_details.state: SITE_DETAILS_EXAMPLE}
            await message.answer("Продолжаем анкету. Дополните данные шаблона:\n\n" + examples[saved_state], parse_mode=None)

    @router.message(Command("resume_contract"))
    async def resume_command(message: Message, state: FSMContext):
        try:
            await resume(message, state, message.from_user.id)
        except (ContractInputError, KeyError, ValueError):
            await message.answer("Не удалось продолжить анкету. Проверьте доступ или начните новую через /new_contract.")

    @router.callback_query(F.data == "contract:resume")
    async def resume_button(callback: CallbackQuery, state: FSMContext):
        await answer_callback(callback)
        if isinstance(callback.message, Message):
            try:
                await resume(callback.message, state, callback.from_user.id)
            except (ContractInputError, KeyError, ValueError):
                await callback.message.answer("Не удалось продолжить анкету. Проверьте доступ или начните новую через /new_contract.")

    async def deliver(message, telegram_id, contract_id):
        for extension in ("docx", "pdf"):
            payload = await service.draft_file(telegram_id, contract_id, extension)
            await message.answer_document(BufferedInputFile(
                payload.content, filename=f"contract-{contract_id}-v{payload.version}-draft.{extension}",
            ))

    @router.message(Command("drafts"))
    async def drafts(message: Message):
        if message.chat.type != "private":
            await message.answer("Список доступен в личном чате.")
            return
        try:
            rows = await service.list_drafts(message.from_user.id)
            await message.answer(
                "Последние доступные черновики:\n\n" + ("\n".join(
                    f"ID {key} — № {number}, версия {version}; скачать: /draft {key}"
                    for key, number, version in rows
                ) or "Черновиков пока нет."), parse_mode=None,
            )
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.message(Command("draft"))
    async def draft(message: Message):
        if message.chat.type != "private":
            await message.answer("Скачивание доступно в личном чате.")
            return
        parts = (message.text or "").split()
        if (len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit()
                or len(parts[1]) > 10 or not 0 < int(parts[1]) <= 2147483647):
            await message.answer("Формат: /draft <ID договора>")
            return
        try:
            await deliver(message, message.from_user.id, int(parts[1]))
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    return router
