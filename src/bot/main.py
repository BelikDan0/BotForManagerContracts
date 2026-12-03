import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from pydantic import ValidationError
from sqlalchemy import text
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from src.bot.statement_import import statement_import_router
from src.services.statement_import import StatementImportService
from src.bot.payment_settlement import payment_settlement_router
from src.services.payment_settlement import PaymentSettlementService
from src.bot.addenda import addenda_router
from src.services.addenda import AddendumService
from src.services.reminders import ReminderService, ReminderWorker

from src.bot.middleware import AccessMiddleware
from src.bot.integrations import integrations_router
from src.bot.contracts import contract_router
from src.bot.owner_commands import owner_router
from src.db.session import make_session_factory
from src.services.bootstrap import ensure_initial_owner
from src.services.owner import OwnerService
from src.bot.company_cards import company_card_router
from src.config import AppSettings, ENV_FILE
from src.integrations.company_card import CompanyCardExtractor, LLMSettings
from src.services.company_card import CompanyCardService
from src.services.contracts import ContractService
from src.bot.registry import registry_router
from src.integrations.google_sheets_adapter import GoogleSheetsAdapter
from src.services.sheets_repository import PostgresRegistryRepository
from src.services.sheets_sync import RegistrySyncWorker
from src.bot.assistant import assistant_router
from src.integrations.assistant_query import AssistantQueryInterpreter
from src.integrations.company_card import read_company_card
from src.services.assistant import AssistantService
from src.services.assistant_repository import AssistantRepository
from src.bot.contract_finance import contract_finance_router
from src.services.contract_finance import ContractFinanceService
from src.bot.project_controls import project_controls_router
from src.services.project_controls import ProjectControlService
from src.bot.storage import PostgresDialogStorage
from src.services.dialogs import DialogStore
from src.services.workspace import WorkspaceService
from src.bot.workspace import workspace_router
from src.services.document_workflow import DocumentWorkflow
from src.services.document_archive import DocumentArchiveWorker
from src.bot.document_workflow import document_workflow_router
from src.bot.telegram_transport import telegram_errors_router


from src.bot.bank_simulation import bank_simulation_router
from src.services.bank_simulation import BankSimulationService
from src.services.payment_notifications import PaymentNotificationWorker
from src.services.bank_polling import BankStatementWorker
from src.bot.invoices import invoice_router
from src.services.invoices import InvoiceService
from src.services.closing_documents import ClosingService
from src.bot.closing_documents import closing_router


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = AppSettings()
        llm_settings = LLMSettings(_env_file=ENV_FILE)
    except ValidationError as error:
        fields = ", ".join(".".join(map(str, item["loc"])) or "configuration" for item in error.errors())
        raise SystemExit(f"Проверьте настройки .env: {fields}") from None
    # HTTP request URLs can contain the Telegram token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    sessions, engine = make_session_factory(settings.database_url.get_secret_value())
    sync_stop = asyncio.Event()
    sync_task = None
    archive_task = None
    payment_task = None
    bank_task = None
    scheduler = None
    calendar_tasks = set()
    try:
        async with engine.connect() as connection:
            if not await connection.scalar(text("SELECT to_regclass('bot_dialogs') IS NOT NULL")):
                raise SystemExit("Требуется обновление БД: остановите бота, выполните python -m alembic upgrade head и запустите снова.")
            if not await connection.scalar(text("SELECT to_regclass('document_archive_jobs') IS NOT NULL")):
                raise SystemExit("Для оформления документов требуется миграция 0007: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('payment_notifications') IS NOT NULL")):
                raise SystemExit("Для симулятора банка требуется миграция 0008: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('bank_poll_state') IS NOT NULL")):
                raise SystemExit("Для мониторинга тестового банковского счёта требуется миграция 0009: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'accounting_documents' AND column_name = 'snapshot_json')")):
                raise SystemExit("Для счетов требуется миграция 0010: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('closing_cases') IS NOT NULL")):
                raise SystemExit("Для актов и УПД требуется миграция 0011: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('contract_completions') IS NOT NULL AND to_regclass('closing_submissions') IS NOT NULL")):
                raise SystemExit("Для полного завершения договора требуется миграция 0012: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('reminder_deliveries') IS NOT NULL AND to_regclass('addenda') IS NOT NULL")):
                raise SystemExit("Для напоминаний и допсоглашений требуется обновление БД: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('payment_decisions') IS NOT NULL AND to_regclass('payment_refunds') IS NOT NULL AND to_regclass('payment_allocations') IS NOT NULL")):
                raise SystemExit("Для распределения поступлений и возвратов требуется миграция 0015: python -m alembic upgrade head")
            if not await connection.scalar(text("SELECT to_regclass('statement_imports') IS NOT NULL AND to_regclass('statement_operations') IS NOT NULL")):
                raise SystemExit("Для загрузки банковской выписки требуется миграция 0016: python -m alembic upgrade head")
        if settings.owner_telegram_id is not None:
            await ensure_initial_owner(sessions, settings.owner_telegram_id)
        dispatcher = Dispatcher(storage=PostgresDialogStorage(DialogStore(sessions, open_test_mode=settings.bot_open_test_mode)),
                                events_isolation=SimpleEventIsolation())
        dispatcher.update.outer_middleware(AccessMiddleware(sessions, open_test_mode=settings.bot_open_test_mode))
        dispatcher.include_router(telegram_errors_router())
        dispatcher.include_router(owner_router(OwnerService(sessions)))
        dispatcher.include_router(contract_finance_router(ContractFinanceService(sessions)))
        bank_service = BankSimulationService(sessions, enabled=settings.bank_simulation_enabled)
        bank_poller = BankStatementWorker(sessions, bank_service, poll_seconds=settings.bank_poll_seconds)
        bank_service.poller = bank_poller
        settlements = PaymentSettlementService(sessions, bank_service)
        dispatcher.include_router(statement_import_router(StatementImportService(sessions, bank_service), settlements))
        dispatcher.include_router(payment_settlement_router(settlements))
        dispatcher.include_router(bank_simulation_router(bank_service))
        dispatcher.include_router(integrations_router(settings, sessions))
        registry = PostgresRegistryRepository(
            sessions, engine, max_attempts=settings.google_sheets_sync_max_attempts,
            overview_enabled=settings.google_sheets_overview_enabled,
        )
        sheets = GoogleSheetsAdapter.from_settings(
            settings, mock=True if not settings.google_sheets_sync_enabled else None,
        )
        dispatcher.include_router(project_controls_router(
            ProjectControlService(sessions), sync_enabled=settings.google_sheets_sync_enabled, sync_mock=sheets.mock,
            overviews_enabled=sheets.overview_enabled,
        ))
        dispatcher.include_router(registry_router(
            registry, enabled=settings.google_sheets_sync_enabled, mock=sheets.mock,
        ))
        if settings.google_sheets_sync_enabled:
            worker = RegistrySyncWorker(registry, sheets, poll_seconds=settings.google_sheets_sync_poll_seconds)
            sync_task = asyncio.create_task(worker.run(sync_stop), name="google-registry-sync")
        async with CompanyCardExtractor(llm_settings) as extractor, Bot(token=settings.telegram_bot_token.get_secret_value()) as bot:
            if settings.bank_simulation_enabled:
                bank_task = asyncio.create_task(bank_poller.run(sync_stop), name="bank-statement-poll")
            payment_task = asyncio.create_task(PaymentNotificationWorker(sessions, bot).run(sync_stop), name="payment-notifications")
            cards = CompanyCardService(
                sessions, extractor, open_test_mode=settings.bot_open_test_mode,
            )
            contract_service = ContractService(sessions, settings)
            addenda = AddendumService(sessions, settings, contract_service.output_root)
            reminders = ReminderWorker(sessions, bot, bank=bank_poller if settings.bank_simulation_enabled else None,
                hour=settings.reminders_hour_msk, root=contract_service.output_root)
            dispatcher.include_router(addenda_router(addenda, ReminderService(sessions, settings, contract_service.output_root)))
            async def calendar_tick():
                task = asyncio.current_task()
                calendar_tasks.add(task)
                try:
                    await addenda.activate_due()
                    if settings.reminders_enabled:
                        await reminders.tick()
                except Exception as error:
                    logging.getLogger(__name__).error("Calendar job error=%s", type(error).__name__)
                finally:
                    calendar_tasks.discard(task)
            # Persistent jobs are in PostgreSQL; scheduler ticks recover missed stages after restart.
            await calendar_tick()
            scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
            scheduler.add_job(calendar_tick, "interval", minutes=1, id="contract-calendar", max_instances=1, coalesce=True)
            scheduler.start()
            dispatcher.include_router(invoice_router(InvoiceService(sessions, settings, contract_service.output_root), bank_service))
            dispatcher.include_router(closing_router(ClosingService(sessions, settings, contract_service.output_root)))
            document_flow = DocumentWorkflow(sessions, contract_service)
            dispatcher.include_router(document_workflow_router(document_flow))
            if settings.google_drive_sync_enabled and settings.google_drive_folder_id:
                archive_task = asyncio.create_task(DocumentArchiveWorker(sessions, engine, settings, contract_service.output_root).run(sync_stop), name="document-archive")
            dispatcher.include_router(workspace_router(
                WorkspaceService(sessions), contract_service, OwnerService(sessions), ProjectControlService(sessions),
                sync_enabled=settings.google_sheets_sync_enabled, sync_mock=sheets.mock,
                overviews_enabled=sheets.overview_enabled,
            ))
            dispatcher.include_router(contract_router(
                contract_service, cards,
                sync_enabled=settings.google_sheets_sync_enabled, sync_mock=sheets.mock,
                overviews_enabled=sheets.overview_enabled,
                workflow=document_flow,
            ))
            dispatcher.include_router(company_card_router(cards))
            assistant = AssistantService(
                AssistantRepository(
                    sessions, storage_root=ENV_FILE.parent / "storage/contracts",
                    read_document=lambda path: read_company_card(path, llm_settings),
                ),
                AssistantQueryInterpreter(extractor.client, llm_settings),
            )
            dispatcher.include_router(assistant_router(assistant))
            await dispatcher.start_polling(bot)
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
            if calendar_tasks:
                await asyncio.gather(*tuple(calendar_tasks), return_exceptions=True)
        sync_stop.set()
        try:
            await asyncio.gather(*(task for task in (sync_task, archive_task, payment_task, bank_task) if task is not None), return_exceptions=True)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
