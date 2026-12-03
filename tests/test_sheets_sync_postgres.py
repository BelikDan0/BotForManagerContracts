"""PostgreSQL acceptance tests in a disposable schema, never in application tables.

Requires installed project dependencies and TEST_DATABASE_URL using asyncpg.
An unset URL skips the suite; DATABASE_URL is deliberately not a fallback.
"""
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if TEST_DATABASE_URL:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import func, select, text, update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.models import (
        AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, AuditLog,
        Brand, Contract, ContractStatus, DocType, InvoiceAndPayment, PaymentRecordStatus,
        Project, RegistrySyncState, User, UserRole, ContractService, Obligation,
        RegistryContractStatus, WorkStatus, Direction,
    )
    from src.services.sheets_repository import PostgresRegistryRepository
    from src.services.sheets_sync import RegistrySyncWorker, SyncFailure
    from src.integrations.assistant_query import AssistantQuery
    from src.services.assistant_repository import AssistantRepository
    from src.services.contract_finance import ContractFinanceService
    from src.integrations.contract_terms import ContractInputError
    from src.services.project_controls import ProjectControlService
    from src.services.owner import OwnerService
    from src.services.dialogs import DialogStore
    from src.services.workspace import WorkspaceService
    from src.models import BotDialog
    from src.models import DocumentRequest, DocumentRequestRevision, SignedSubmission, DocumentArchiveJob, FileAccessPermission
    from src.services.document_workflow import DocumentWorkflow
    from src.services.contracts import ContractService as DraftService
    from src.integrations.company_card import CompanyDetails
    from src.integrations.contract_terms import parse_contract_terms, TERMS_EXAMPLE
    from src.integrations.document_workflow import file_hash


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set; PostgreSQL tests require an isolated test DB")
class SheetsPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def make_document_workflow(self):
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        settings = SimpleNamespace(contract_template_path=None, pdf_font_path=None, libreoffice_path=None,
                                   google_drive_sync_enabled=False, google_drive_folder_id="")
        drafts = DraftService(self.sessions, settings)
        drafts.output_root = Path(temporary.name)
        return DocumentWorkflow(self.sessions, drafts)

    def questionnaire(self):
        customer = CompanyDetails(legal_entity_name="Synthetic customer", inn="0012345673", address="Synthetic address 1", signer_name="Synthetic signer A")
        executor = CompanyDetails(legal_entity_name="Synthetic executor", inn="0012345680", address="Synthetic address 2", signer_name="Synthetic signer B")
        return dict(request_id=str(uuid4()), customer=customer.model_dump(), executor=executor.model_dump(),
            brand_id=None, new_brand="Synthetic new brand", brand_name="Synthetic new brand", direction="Traffic Jet",
            terms=parse_contract_terms(TERMS_EXAMPLE).serialize(), template_signature="synthetic-working-template",
            template_kind=None, explicit_payment_schedule=[{"name": "Synthetic period", "amount": "60000.00", "due_date": "2026-12-05",
                "period_start": "2026-12-01", "period_end": "2026-12-31"}])

    async def test_document_request_return_revision_approval_and_replay(self):
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=801, full_name="Synthetic sales", role=UserRole.SALES))
        flow = await self.make_document_workflow()
        data = self.questionnaire()
        flow.contracts.template_info = Mock(return_value=(flow.root / "synthetic.docx", "synthetic-working-template"))
        flow.contracts.template_profile = Mock(return_value=None)
        key = await flow.submit(801, data, private=True)
        self.assertEqual(await flow.submit(801, data, private=True), key)
        with self.assertRaises(ContractInputError):
            await flow.approve(801, key, 1, private=True)
        await flow.return_request(100, key, 1, "Уточните услуги", private=True)
        data["terms"]["services"] = "Synthetic revised service"
        self.assertEqual(await flow.submit(801, data, private=True), key)
        with self.assertRaises(ContractInputError):
            await flow.approve(100, key, 1, private=True)
        def generate(values, directory, **kwargs):
            directory.mkdir(parents=True)
            paths = directory / "draft.docx", directory / "draft.pdf"
            for path in paths:
                path.write_bytes(b"synthetic-document")
            return paths
        with patch.object(flow.contracts, "template_info", return_value=(flow.root / "synthetic.docx", "synthetic-working-template")), \
             patch.object(flow.contracts, "template_profile", return_value=None), \
             patch("src.services.contracts.generate_contract_files", side_effect=generate) as renderer:
            contract_id = await flow.approve(100, key, 2, private=True)
            self.assertEqual(await flow.approve(100, key, 2, private=True), contract_id)
            self.assertEqual(renderer.call_count, 1)
        async with self.sessions() as session:
            request = await session.get(DocumentRequest, key)
            contract = await session.get(Contract, contract_id)
            project = await session.get(Project, contract.project_id)
            sales = await session.scalar(select(User).where(User.telegram_id == 801))
            self.assertEqual((request.status, request.revision, request.contract_id), ("approved", 2, contract_id))
            self.assertEqual(project.assigned_sales_id, sales.id)
            self.assertEqual(contract.status, ContractStatus.DRAFT)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)), 2)
            revisions = list((await session.scalars(select(DocumentRequestRevision).where(
                DocumentRequestRevision.request_id == key).order_by(DocumentRequestRevision.revision))).all())
            self.assertEqual([item.status for item in revisions], ["returned", "approved"])
            self.assertEqual(revisions[0].review_comment, "Уточните услуги")
            self.assertEqual(revisions[0].payload["terms"]["services"], "SEO")

    async def prepare_signature(self):
        from datetime import datetime, timezone
        flow = await self.make_document_workflow()
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=802, full_name="Synthetic uploader", role=UserRole.SALES))
        await OwnerService(self.sessions).assign_sales(100, self.project_id, 802)
        reference = flow.root / "reference.docx"
        reference.write_bytes(b"synthetic-reference")
        async with self.sessions.begin() as session:
            contract = await session.get(Contract, self.contract_id)
            contract.status, contract.file_docx_path = ContractStatus.DRAFT, str(reference)
            contract.terms_json = {"confirmed_by": self.owner_id, "demo": False, "direction": "Traffic Jet",
                                   "customer_snapshot": {"inn": "0123456789"}, "executor_snapshot": {"inn": "0012345680"}}
        original = b"synthetic-signed-content"
        with patch("src.services.document_workflow.extract_document_text", return_value="Synthetic text"):
            submission_id = await flow.upload(802, self.contract_id, str(uuid4()), original, ".pdf",
                datetime.now(timezone.utc).strftime("%d.%m.%Y"), private=True)
        return flow, submission_id, original, reference

    async def test_signed_registration_and_one_time_access_do_not_confirm_payment(self):
        flow, key, original, _ = await self.prepare_signature()
        with self.assertRaises(ContractInputError):
            await flow.accept(802, key, private=True)
        with self.assertRaises(ContractInputError):
            await flow.preview(802, key, private=True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Contract, self.contract_id)).status, ContractStatus.DRAFT)
        self.assertEqual(await flow.accept(100, key, private=True), self.contract_id)
        self.assertEqual(await flow.accept(100, key, private=True), self.contract_id)
        snapshot = await self.repo.snapshot()
        self.assertEqual(snapshot["Договоры"][0]["status"], ContractStatus.SIGNED)
        self.assertEqual(snapshot["Договоры"][0]["signed_submission_id"], key)
        self.assertIsNotNone(snapshot["Договоры"][0]["signed_date"])
        async with self.sessions() as session:
            self.assertEqual((await session.get(Project, self.project_id)).payment_status.value, "ожидает")
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)), 1)
        with self.assertRaises(ContractInputError):
            await flow.signed_file(802, self.contract_id, private=True)
        request = await flow.request_file(802, self.contract_id, private=True)
        await flow.grant(100, request, 1, private=True)
        await flow.grant(100, request, 1, private=True)
        content, suffix = await flow.signed_file(802, self.contract_id, private=True)
        self.assertEqual((content, suffix), (original, ".pdf"))
        with self.assertRaises(ContractInputError):
            await flow.signed_file(802, self.contract_id, private=True)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(FileAccessPermission)), 1)

    async def test_signature_reference_change_blocks_registration(self):
        flow, key, _, reference = await self.prepare_signature()
        reference.write_bytes(b"changed-reference")
        with self.assertRaisesRegex(ContractInputError, "изменились"):
            await flow.accept(100, key, private=True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Contract, self.contract_id)).status, ContractStatus.DRAFT)
            self.assertEqual((await session.get(SignedSubmission, key)).status, "pending")

    async def test_old_pending_comparison_can_be_rechecked_against_original_pdf(self):
        flow, key, original, reference = await self.prepare_signature()
        pdf = flow.root / "original.pdf"
        pdf.write_bytes(original)
        async with self.sessions.begin() as session:
            contract = await session.get(Contract, self.contract_id)
            contract.file_pdf_path = str(pdf)
            submission = await session.get(SignedSubmission, key)
            submission.checks = {"matched": [], "warnings": ["Текст отличается от согласованного черновика"], "signature_verified": False}
        text = "Договор SYNTHETIC-1. ИНН 0123456789, 0012345680. Сумма 1234.50."
        with patch("src.services.document_workflow.extract_document_text", return_value=text):
            await flow.recheck(802, key, private=True)
        async with self.sessions() as session:
            submission = await session.get(SignedSubmission, key)
            self.assertEqual(submission.status, "pending")
            self.assertEqual(submission.checks["file_match"], "identical")
            self.assertEqual(submission.checks["comparison_reference_format"], "pdf")
            self.assertEqual(submission.checks["warnings"], [])
            self.assertFalse(submission.checks["signature_verified"])
            self.assertEqual(submission.reference_sha256, file_hash(reference))
            self.assertEqual((await session.get(Contract, self.contract_id)).status, ContractStatus.DRAFT)

    async def test_pdf_template_changes_after_comparison_block_acceptance(self):
        flow, key, original, _ = await self.prepare_signature()
        pdf = flow.root / "original.pdf"
        pdf.write_bytes(original)
        async with self.sessions.begin() as session:
            (await session.get(Contract, self.contract_id)).file_pdf_path = str(pdf)
        with patch("src.services.document_workflow.extract_document_text", return_value="Synthetic text"):
            await flow.recheck(802, key, private=True)
        pdf.write_bytes(b"changed-pdf-after-comparison")
        with self.assertRaisesRegex(ContractInputError, "изменились"):
            await flow.accept(100, key, private=True)

    async def test_accepting_one_signature_closes_other_pending_copies(self):
        from datetime import datetime, timezone
        flow, key, _, _ = await self.prepare_signature()
        with patch("src.services.document_workflow.extract_document_text", return_value="Synthetic text"):
            other = await flow.upload(802, self.contract_id, str(uuid4()), b"another-synthetic-copy", ".pdf",
                                      datetime.now(timezone.utc).strftime("%d.%m.%Y"), private=True)
        await flow.accept(100, key, private=True)
        with self.assertRaises(ContractInputError):
            await flow.accept(100, other, private=True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(SignedSubmission, other)).status, "rejected")
            self.assertEqual((await session.get(Contract, self.contract_id)).signed_submission_id, key)

    async def test_signature_acceptance_and_archive_queue_roll_back_on_audit_failure(self):
        flow, key, _, _ = await self.prepare_signature()
        with patch("src.services.document_workflow.add_audit", side_effect=RuntimeError("PRIVATE_AUDIT_FAILURE")):
            with self.assertRaises(ContractInputError):
                await flow.accept(100, key, private=True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Contract, self.contract_id)).status, ContractStatus.DRAFT)
            self.assertEqual((await session.get(SignedSubmission, key)).status, "pending")
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)), 0)

    async def test_signed_permission_is_revoked_by_project_transfer(self):
        flow, key, _, _ = await self.prepare_signature()
        await flow.accept(100, key, private=True)
        request = await flow.request_file(802, self.contract_id, private=True)
        await flow.grant(100, request, 1, private=True)
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=803, full_name="Synthetic replacement", role=UserRole.SALES))
        await OwnerService(self.sessions).assign_sales(100, self.project_id, 803)
        with self.assertRaises(ContractInputError):
            await flow.signed_file(802, self.contract_id, private=True)
        async with self.sessions() as session:
            permission = await session.scalar(select(FileAccessPermission))
            self.assertFalse(permission.is_used)

    async def test_document_archive_retries_without_false_success(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from src.services.document_archive import DocumentArchiveWorker
        flow, key, _, _ = await self.prepare_signature()
        await flow.accept(100, key, private=True)
        drive = Mock()
        drive.reserve_file_id.return_value = "synthetic-reserved-file-id"
        drive.archive_document_once.side_effect = TimeoutError("PRIVATE_GOOGLE_RESPONSE")
        worker = DocumentArchiveWorker(self.sessions, self.engine,
            SimpleNamespace(google_drive_sync_enabled=True, google_drive_folder_id="synthetic-root"), flow.root, drive=drive)
        self.assertTrue(await worker.run_once())
        async with self.sessions.begin() as session:
            job = await session.scalar(select(DocumentArchiveJob))
            self.assertEqual(job.status, "retry")
            self.assertIsNone(job.drive_file_id)
            self.assertNotIn("PRIVATE", job.error_code)
            job.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        drive.archive_document_once.side_effect = None
        drive.archive_document_once.return_value = "synthetic-drive-file"
        self.assertTrue(await worker.run_once())
        async with self.sessions() as session:
            job = await session.scalar(select(DocumentArchiveJob))
            self.assertEqual((job.status, job.drive_file_id), ("synced", "synthetic-drive-file"))
            self.assertEqual((await session.get(Contract, self.contract_id)).drive_file_id, "synthetic-drive-file")

    async def test_workspace_old_buttons_stop_working_after_project_transfer(self):
        async with self.sessions.begin() as session:
            session.add_all([User(telegram_id=701, full_name="Synthetic sales A", role=UserRole.SALES),
                             User(telegram_id=702, full_name="Synthetic sales B", role=UserRole.SALES)])
        owner = OwnerService(self.sessions)
        desk = WorkspaceService(self.sessions)
        await owner.assign_sales(100, self.project_id, 701)
        screen = await desk.project(701, self.project_id, private=True)
        self.assertIn("Synthetic company", screen.text)
        await owner.assign_sales(100, self.project_id, 702)
        for method in (desk.contract, desk.schedule, desk.history):
            screen = await method(701, self.contract_id, private=True)
            self.assertNotIn("Synthetic company", screen.text)
            self.assertNotIn("1234", screen.text)
            self.assertIn("не найден среди доступных", screen.text)
        self.assertIn("Synthetic company", (await desk.contract(702, self.contract_id, private=True)).text)

    async def test_dialog_survives_restart_and_menu_without_clearing_questionnaire(self):
        store = DialogStore(self.sessions)
        data = {"request_id": "synthetic", "owner_id": 100, "terms_text": "Synthetic terms"}
        await store.write("synthetic-key", 100, private=True, data=data)
        await store.write("synthetic-key", 100, private=True, state="ContractWizard:terms", change_state=True)
        await store.write("synthetic-key", 100, private=True, state=None, change_state=True)
        await store.write("synthetic-key", 100, private=True, data={})
        reopened = DialogStore(self.sessions)
        self.assertEqual(await reopened.read("synthetic-key", 100, private=True), (None, {}))
        self.assertEqual(await reopened.read("synthetic-key", 100, private=True, saved=True), ("ContractWizard:terms", data))
        await reopened.write("synthetic-key", 100, private=True, state="ContractWizard:complete", change_state=True)
        self.assertEqual(await store.read("synthetic-key", 100, private=True, saved=True), (None, {}))

    async def test_dialog_cannot_be_read_or_overwritten_by_another_owner(self):
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=703, full_name="Other owner", role=UserRole.OWNER))
        store = DialogStore(self.sessions)
        await store.write("synthetic-key", 100, private=True, data={"private": "Synthetic data"})
        self.assertEqual(await store.read("synthetic-key", 703, private=True), (None, {}))
        self.assertEqual(await store.write("synthetic-key", 703, private=True, data={"private": "changed"}), {})
        self.assertEqual((await store.read("synthetic-key", 100, private=True))[1], {"private": "Synthetic data"})

    async def test_dialog_role_change_revokes_old_saved_data(self):
        store = DialogStore(self.sessions)
        await store.write("synthetic-key", 100, private=True, data={"request_id": "synthetic"})
        await store.write("synthetic-key", 100, private=True, state="ContractWizard:confirm", change_state=True)
        async with self.sessions.begin() as session:
            await session.execute(update(User).where(User.telegram_id == 100).values(role=UserRole.PM))
        self.assertEqual(await store.read("synthetic-key", 100, private=True, saved=True), (None, {}))

    async def test_sales_questionnaire_loses_access_after_project_transfer(self):
        async with self.sessions.begin() as session:
            session.add_all([User(telegram_id=704, full_name="Synthetic sales A", role=UserRole.SALES),
                             User(telegram_id=705, full_name="Synthetic sales B", role=UserRole.SALES)])
        await OwnerService(self.sessions).assign_sales(100, self.project_id, 704)
        store = DialogStore(self.sessions)
        await store.write("synthetic-key", 704, private=True, data={
            "request_id": "synthetic", "owner_id": 704, "brand_locked": True, "customer": {"inn": "0123456789"},
        })
        await store.write("synthetic-key", 704, private=True, state="ContractWizard:terms", change_state=True)
        self.assertEqual((await store.read("synthetic-key", 704, private=True, saved=True))[0], "ContractWizard:terms")
        await OwnerService(self.sessions).assign_sales(100, self.project_id, 705)
        self.assertEqual(await store.read("synthetic-key", 704, private=True, saved=True), (None, {}))

    async def test_dialog_update_rolls_back_when_audit_fails(self):
        store = DialogStore(self.sessions)
        with patch("src.services.dialogs.add_audit", side_effect=RuntimeError("PRIVATE_AUDIT_PAYLOAD")):
            with self.assertRaisesRegex(RuntimeError, "Анкета недоступна"):
                await store.write("synthetic-key", 100, private=True, data={"private": "Synthetic data"})
        async with self.sessions() as session:
            self.assertIsNone(await session.get(BotDialog, "synthetic-key"))

    async def test_staff_can_prepare_but_cannot_publish_a_contract(self):
        from src.services.contracts import ContractService as DraftService
        from types import SimpleNamespace
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=706, full_name="Synthetic sales", role=UserRole.SALES))
        service = DraftService(self.sessions, SimpleNamespace())
        self.assertTrue(await service.step(706, "enter_terms"))
        self.assertFalse(await service.is_owner(706))
        self.assertEqual(await service.brands(706), [])
        with self.assertRaisesRegex(ContractInputError, "собственнику"):
            await service.create(706, request_id=str(uuid4()), customer=None, executor=None,
                                 brand_id=None, new_brand="Synthetic", direction=Direction.CHILLY_PEPPER,
                                 terms=None, template_signature="synthetic")
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(Contract)), 1)

    async def asyncSetUp(self):
        self.schema = "sheets_test_" + uuid4().hex
        self.engine = create_async_engine(
            TEST_DATABASE_URL, connect_args={"server_settings": {"search_path": self.schema}},
        )
        self.addAsyncCleanup(self.cleanup_database)
        async with self.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            def migrate(sync_connection):
                cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
                cfg.attributes["connection"] = sync_connection
                with patch.dict(os.environ, {"DATABASE_URL": TEST_DATABASE_URL}):
                    command.upgrade(cfg, "head")
            await connection.run_sync(migrate)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.repo = PostgresRegistryRepository(self.sessions, self.engine, max_attempts=3)
        async with self.sessions.begin() as session:
            owner = User(telegram_id=100, full_name="Synthetic owner", role=UserRole.OWNER)
            session.add(owner)
            brand = Brand(name="Synthetic brand")
            session.add(brand)
            await session.flush()
            project = Project(brand_id=brand.id, legal_entity_name="Synthetic company", inn="0123456789")
            session.add(project)
            await session.flush()
            self.owner_id, self.project_id = owner.id, project.id
            contract = Contract(
                project_id=project.id, contract_number="SYNTHETIC-1", doc_type=DocType.CONTRACT,
                status=ContractStatus.SIGNED, total_amount=Decimal("1234.50"), created_by=owner.id,
            )
            session.add(contract)
            await session.flush()
            self.contract_id = contract.id

    async def cleanup_database(self):
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            await self.engine.dispose()

    async def state(self):
        async with self.sessions() as session:
            return await session.get(RegistrySyncState, 1)

    async def test_trigger_and_audit_rollback_together_with_domain_change(self):
        before = await self.state()
        async with self.sessions() as session:
            await session.execute(update(Project).where(Project.id == self.project_id).values(legal_entity_name="Rolled back"))
            changed = await session.get(RegistrySyncState, 1)
            self.assertGreater(changed.requested_version, before.requested_version)
            await session.rollback()
        after = await self.state()
        self.assertEqual(after.requested_version, before.requested_version)
        async with self.sessions() as session:
            project = await session.get(Project, self.project_id)
            self.assertEqual(project.legal_entity_name, "Synthetic company")
            queued = await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "registry_dirty"))
            self.assertEqual(queued, before.requested_version)

    async def test_snapshot_filters_unconfirmed_and_demo_records(self):
        async with self.sessions.begin() as session:
            for number, terms in (
                ("UNCONFIRMED", None),
                ("DEMO", {"confirmed_by": self.owner_id, "demo": True}),
                ("CONFIRMED", {"confirmed_by": self.owner_id, "demo": False}),
            ):
                session.add(Contract(project_id=self.project_id, contract_number=number,
                                     doc_type=DocType.CONTRACT, status=ContractStatus.DRAFT,
                                     total_amount=Decimal("10.00"), created_by=self.owner_id, terms_json=terms))
            for status in (PaymentRecordStatus.CONFIRMED, PaymentRecordStatus.MANUAL_REVIEW):
                session.add(InvoiceAndPayment(amount=Decimal("12.30"), payment_date=date(2026, 11, 14), status=status))
            for kind, status, number in (
                (AccountingDocumentType.INVOICE, AccountingDocumentStatus.ISSUED, "INVOICE"),
                (AccountingDocumentType.ACT, AccountingDocumentStatus.PREPARED, "ACT"),
                (AccountingDocumentType.UPD, AccountingDocumentStatus.PLANNED, "NOT_CREATED"),
            ):
                session.add(AccountingDocument(contract_id=self.contract_id, document_type=kind,
                            period_start=date(2026, 11, 1), number=number, amount=Decimal("10.00"), status=status))
        snapshot = await self.repo.snapshot()
        self.assertEqual({row["contract_number"] for row in snapshot["Договоры"]}, {"SYNTHETIC-1", "CONFIRMED"})
        self.assertEqual([row["number"] for row in snapshot["Счета"]], ["INVOICE"])
        self.assertEqual([row["number"] for row in snapshot["Закрывающие документы"]], ["ACT"])
        self.assertEqual(len(snapshot["Поступления"]), 1)
        self.assertEqual(snapshot["Поступления"][0]["amount"], Decimal("12.30"))

    async def test_worker_commits_success_and_its_audit(self):
        adapter = AsyncMock()
        adapter.mock = False
        await RegistrySyncWorker(self.repo, adapter).run_once()
        state = await self.state()
        self.assertEqual(state.status, "synced")
        self.assertEqual(state.completed_version, state.requested_version)
        async with self.sessions() as session:
            audit = (await session.scalars(select(AuditLog).where(AuditLog.action == "registry_sync_finished"))).one()
            self.assertEqual(audit.result, "success")

    async def test_advisory_lock_excludes_second_worker(self):
        async with self.repo.lock() as first:
            async with self.repo.lock() as second:
                self.assertTrue(first)
                self.assertFalse(second)

    async def test_changes_during_google_write_are_not_lost(self):
        async def mutate(_):
            async with self.sessions.begin() as session:
                await session.execute(update(Project).where(Project.id == self.project_id).values(legal_entity_name="Confirmed change"))
        adapter = AsyncMock()
        adapter.mock = False
        adapter.rebuild_all.side_effect = mutate
        await RegistrySyncWorker(self.repo, adapter).run_once()
        state = await self.state()
        self.assertEqual(state.status, "pending")
        self.assertGreater(state.requested_version, state.completed_version)

    async def test_crashed_running_attempt_is_reclaimed(self):
        async with self.repo.lock():
            await self.repo.claim(mock=False)
        self.assertEqual((await self.state()).status, "running")
        adapter = AsyncMock()
        adapter.mock = False
        await RegistrySyncWorker(self.repo, adapter).run_once()
        self.assertEqual((await self.state()).status, "synced")

    async def test_completion_rolls_back_when_audit_is_unavailable(self):
        async with self.repo.lock():
            attempt = await self.repo.claim(mock=False)
            with patch("src.services.sheets_repository.add_audit", side_effect=RuntimeError("audit unavailable")):
                with self.assertRaises(RuntimeError):
                    await self.repo.finish(attempt, None, mock=False)
        state = await self.state()
        self.assertEqual(state.status, "running")
        self.assertEqual(state.completed_version, 0)

    async def test_owner_private_chat_required_and_denials_are_audited(self):
        async with self.sessions.begin() as session:
            for telegram_id, role, active in (
                (101, UserRole.PM, True), (102, UserRole.SALES, True),
                (103, UserRole.DISABLED, False), (104, UserRole.OWNER, False),
            ):
                session.add(User(telegram_id=telegram_id, full_name="Synthetic", role=role, is_active=active))
        before = (await self.state()).requested_version
        for telegram_id, private in ((101, True), (102, True), (103, True), (104, True), (999, True), (100, False)):
            self.assertFalse(await self.repo.request_rebuild(telegram_id, private=private))
            self.assertIsNone(await self.repo.status(telegram_id, private=private))
        self.assertEqual((await self.state()).requested_version, before)
        self.assertTrue(await self.repo.request_rebuild(100, private=True))
        self.assertIsNotNone(await self.repo.status(100, private=True))
        async with self.sessions() as session:
            denied = await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result == "denied"))
            self.assertEqual(denied, 12)

    async def test_assistant_sales_cannot_discover_foreign_requisites(self):
        async with self.sessions.begin() as session:
            sales = User(telegram_id=201, full_name="Synthetic sales", role=UserRole.SALES)
            session.add(sales)
            await session.flush()
            await session.execute(update(Project).where(Project.id == self.project_id).values(assigned_sales_id=sales.id))
            brand = Brand(name="Foreign brand")
            session.add(brand)
            await session.flush()
            session.add(Project(brand_id=brand.id, legal_entity_name="Foreign company", inn="1123456789"))
        repo = AssistantRepository(self.sessions, storage_root=Path("/tmp/synthetic"), read_document=lambda _: "")
        own = await repo.search(201, AssistantQuery("requisites", project_id=self.project_id, fields=("inn",)))
        self.assertIn("0123456789", own.text)
        foreign = await repo.search(201, AssistantQuery("requisites", company="Foreign company"))
        missing = await repo.search(201, AssistantQuery("requisites", company="Nonexistent company"))
        self.assertEqual(foreign.text, missing.text)
        self.assertNotIn("1123456789", foreign.text)
        self.assertNotIn("Foreign company", foreign.text)

    async def test_assistant_owner_pm_and_blocked_permissions(self):
        async with self.sessions.begin() as session:
            session.add_all([
                User(telegram_id=202, full_name="Synthetic PM", role=UserRole.PM),
                User(telegram_id=203, full_name="Synthetic disabled", role=UserRole.DISABLED, is_active=False),
            ])
        repo = AssistantRepository(self.sessions, storage_root=Path("/tmp/synthetic"), read_document=lambda _: "")
        for telegram_id in (100, 202):
            answer = await repo.search(telegram_id, AssistantQuery("requisites", project_id=self.project_id))
            self.assertIn("0123456789", answer.text)
        for telegram_id in (203, 999):
            self.assertFalse(await repo.authorize(telegram_id, private=True))
            answer = await repo.search(telegram_id, AssistantQuery("requisites", project_id=self.project_id))
            self.assertEqual(answer.text, "Доступ запрещён.")
        answer = await repo.search(202, AssistantQuery("create_contract"))
        self.assertFalse(answer.create_contract)
        self.assertTrue((await repo.search(100, AssistantQuery("create_contract"))).create_contract)

    async def prepare_site_finance(self):
        async with self.sessions.begin() as session:
            await session.execute(update(Contract).where(Contract.id == self.contract_id).values(
                status=ContractStatus.DRAFT, total_amount=Decimal("95000.00"), subject="Разработка сайта",
                agreement_date=date(2026, 11, 14), start_date=date(2026, 12, 1), end_date=date(2027, 1, 5),
                terms_json={"demo": False, "confirmed_by": self.owner_id, "billing_type": "one_time",
                            "payment_terms": "50% после подписания договора; 50% после акта",
                            "template_profile": "site", "template_kind": "site", "direction": "Traffic Jet"},
            ))

    async def test_site_finance_populates_services_schedule_and_export(self):
        await self.prepare_site_finance()
        await ContractFinanceService(self.sessions).populate(100, self.contract_id)
        snapshot = await self.repo.snapshot()
        self.assertEqual(len(snapshot["Услуги"]), 1)
        self.assertEqual(snapshot["Услуги"][0]["service_name"], "Разработка сайта")
        self.assertEqual(len(snapshot["График оплат"]), 2)
        self.assertEqual([row["amount_due"] for row in snapshot["График оплат"]], [Decimal("47500.00")] * 2)
        self.assertTrue(all(row["due_date"] is None for row in snapshot["График оплат"]))
        self.assertEqual({row["due_event"] for row in snapshot["График оплат"]}, {"agreement_signed", "acceptance_act_signed"})
        self.assertEqual(snapshot["Счета"], [])
        self.assertEqual(snapshot["Поступления"], [])

    async def test_finance_replay_preserves_partial_payment_and_resolved_date(self):
        await self.prepare_site_finance()
        service = ContractFinanceService(self.sessions)
        await service.populate(100, self.contract_id)
        async with self.sessions.begin() as session:
            obligation = await session.scalar(select(Obligation).where(
                Obligation.contract_id == self.contract_id, Obligation.source_key == "site_advance"))
            obligation.amount_paid = Decimal("20000.00")
            obligation.due_date = date(2026, 12, 5)
        response = await service.populate(100, self.contract_id)
        self.assertIn("Добавлено услуг: 0; обязательств: 0", response)
        async with self.sessions() as session:
            payments = list((await session.scalars(select(Obligation).where(Obligation.contract_id == self.contract_id))).all())
            self.assertEqual(len(payments), 2)
            advance = next(row for row in payments if row.source_key == "site_advance")
            self.assertEqual(advance.amount_paid, Decimal("20000.00"))
            self.assertEqual(advance.due_date, date(2026, 12, 5))
            self.assertEqual(await session.scalar(select(func.count()).select_from(ContractService)), 1)

    async def test_finance_denies_nonowners_and_keeps_audit(self):
        await self.prepare_site_finance()
        async with self.sessions.begin() as session:
            session.add_all([
                User(telegram_id=301, full_name="PM", role=UserRole.PM),
                User(telegram_id=302, full_name="Sales", role=UserRole.SALES),
                User(telegram_id=303, full_name="Disabled", role=UserRole.DISABLED, is_active=False),
            ])
        service = ContractFinanceService(self.sessions)
        for telegram_id in (301, 302, 303, 999):
            self.assertEqual(await service.populate(telegram_id, self.contract_id), "Операция доступна только собственнику.")
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(Obligation)), 0)
            denied = await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "populate_contract_finance", AuditLog.result == "denied"))
            self.assertEqual(denied, 4)

    async def test_finance_rolls_back_all_rows_and_outbox_when_audit_fails(self):
        from src.services.audit import add_audit
        await self.prepare_site_finance()
        before = (await self.state()).requested_version
        def audit(session, **kwargs):
            if kwargs["target_entity"] == "obligations":
                raise RuntimeError("synthetic audit failure")
            add_audit(session, **kwargs)
        with patch("src.services.contract_finance.add_audit", side_effect=audit):
            with self.assertRaises(RuntimeError):
                await ContractFinanceService(self.sessions).populate(100, self.contract_id)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(Obligation)), 0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(ContractService)), 0)
        self.assertEqual((await self.state()).requested_version, before)

    async def test_finance_refuses_unkeyed_existing_obligations(self):
        await self.prepare_site_finance()
        async with self.sessions.begin() as session:
            session.add(Obligation(contract_id=self.contract_id, stage_name="Старое обязательство",
                                   due_date=date(2026, 12, 1), amount_due=Decimal("95000.00")))
        with self.assertRaises(ContractInputError):
            await ContractFinanceService(self.sessions).populate(100, self.contract_id)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(Obligation)), 1)

    async def prepare_overview_team(self):
        await self.prepare_site_finance()
        await ContractFinanceService(self.sessions).populate(100, self.contract_id)
        async with self.sessions.begin() as session:
            session.add_all([
                User(telegram_id=401, full_name="Assigned manager", role=UserRole.SALES),
                User(telegram_id=402, full_name="Assigned specialist", role=UserRole.PM),
                User(telegram_id=403, full_name="Foreign sales", role=UserRole.SALES),
                User(telegram_id=404, full_name="Blocked", role=UserRole.DISABLED, is_active=False),
            ])
        async with self.sessions() as session:
            return await session.scalar(select(ContractService.id).where(ContractService.contract_id == self.contract_id))

    async def test_overview_uses_assigned_staff_and_never_infers_signing(self):
        service_id = await self.prepare_overview_team()
        controls = ProjectControlService(self.sessions)
        self.assertTrue((await OwnerService(self.sessions).assign_sales(100, self.project_id, 401)).ok)
        self.assertTrue((await controls.assign_responsible(100, service_id, 402, private=True)).ok)
        snapshot = await self.repo.snapshot()
        row = snapshot["Клиенты"][0]
        self.assertEqual(row["manager"], "Assigned manager")
        self.assertEqual(row["specialist"], "Assigned specialist")
        self.assertEqual(row["status"], "Активен")
        self.assertEqual(row["document_status"], "Черновик")
        self.assertEqual(row["project_id"], self.project_id)
        self.assertEqual(row["contract_id"], self.contract_id)
        self.assertEqual(row["service_id"], service_id)
        self.assertEqual(snapshot["Архив"], [])

    async def test_project_archive_and_reopen_keep_contract_and_payment_states(self):
        await self.prepare_overview_team()
        controls = ProjectControlService(self.sessions)
        original = (await self.repo.snapshot())["Клиенты"][0]["id"]
        self.assertTrue((await controls.set_project_status(100, self.project_id, WorkStatus.COMPLETED.value, private=True)).ok)
        snapshot = await self.repo.snapshot()
        self.assertEqual(snapshot["Клиенты"], [])
        self.assertEqual(snapshot["Архив"][0]["id"], original)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Contract, self.contract_id)).status, ContractStatus.DRAFT)
            self.assertEqual(await session.scalar(select(func.sum(Obligation.amount_paid))), Decimal("0.00"))
        await controls.set_project_status(100, self.project_id, WorkStatus.ACTIVE.value, private=True)
        snapshot = await self.repo.snapshot()
        self.assertEqual(snapshot["Архив"], [])
        self.assertEqual(snapshot["Клиенты"][0]["id"], original)
        await controls.set_registry_status(100, self.contract_id, RegistryContractStatus.ARCHIVED.value, private=True)
        self.assertEqual((await self.repo.snapshot())["Клиенты"], [])

    async def test_contract_activation_preserves_draft_and_explains_project_pause(self):
        await self.prepare_overview_team()
        controls = ProjectControlService(self.sessions)
        await controls.set_registry_status(100, self.contract_id, RegistryContractStatus.PAUSED.value, private=True)
        result = await controls.set_registry_status(100, self.contract_id, RegistryContractStatus.ACTIVE.value, private=True)
        self.assertTrue(result.ok)
        self.assertIn("Сохранено в БД", result.message)
        snapshot = await self.repo.snapshot()
        self.assertEqual(snapshot["Клиенты"][0]["status"], "Активен")
        self.assertEqual(snapshot["Клиенты"][0]["document_status"], "Черновик")
        self.assertEqual(snapshot["Договоры"][0]["status"], ContractStatus.DRAFT)
        self.assertEqual(snapshot["Договоры"][0]["registry_status"], RegistryContractStatus.ACTIVE)
        await controls.set_project_status(100, self.project_id, WorkStatus.PAUSED.value, private=True)
        result = await controls.set_registry_status(100, self.contract_id, RegistryContractStatus.ACTIVE.value, private=True)
        self.assertIn("В сводке: На паузе", result.message)
        self.assertIn("Рабочий статус проекта: на паузе", result.message)
        self.assertEqual((await self.repo.snapshot())["Клиенты"][0]["status"], "На паузе")

    async def test_controls_deny_nonowners_groups_blocked_staff_and_foreign_sales(self):
        service_id = await self.prepare_overview_team()
        controls = ProjectControlService(self.sessions)
        for user_id, private in ((401, True), (402, True), (404, True), (999, True), (100, False)):
            self.assertFalse((await controls.set_project_status(user_id, self.project_id, WorkStatus.COMPLETED.value, private=private)).ok)
            self.assertFalse((await controls.assign_responsible(user_id, service_id, 402, private=private)).ok)
            self.assertFalse((await controls.employees(user_id, private=private)).ok)
        for target in (403, 404):
            self.assertFalse((await controls.assign_responsible(100, service_id, target, private=True)).ok)
        self.assertTrue((await controls.assign_responsible(100, service_id, 402, private=True)).ok)
        self.assertTrue((await controls.assign_responsible(100, service_id, None, private=True)).ok)
        self.assertEqual((await self.repo.snapshot())["Клиенты"][0]["specialist"], "Не назначен")

    async def test_staff_block_queues_overview_refresh_and_removes_stale_name(self):
        service_id = await self.prepare_overview_team()
        controls = ProjectControlService(self.sessions)
        await controls.assign_responsible(100, service_id, 402, private=True)
        before = (await self.state()).requested_version
        await OwnerService(self.sessions).block_employee(100, 402)
        self.assertGreater((await self.state()).requested_version, before)
        self.assertEqual((await self.repo.snapshot())["Клиенты"][0]["specialist"], "Не назначен")

    async def test_controls_roll_back_status_and_outbox_on_audit_failure(self):
        from src.services.audit import add_audit
        await self.prepare_overview_team()
        before = (await self.state()).requested_version
        def audit(session, **kwargs):
            if kwargs["target_entity"] == "projects" and kwargs["result"] == "success":
                raise RuntimeError("synthetic audit failure")
            add_audit(session, **kwargs)
        with patch("src.services.project_controls.add_audit", side_effect=audit):
            with self.assertRaises(RuntimeError):
                await ProjectControlService(self.sessions).set_project_status(100, self.project_id, WorkStatus.COMPLETED.value, private=True)
        self.assertEqual((await self.state()).requested_version, before)
        self.assertTrue((await self.repo.snapshot())["Клиенты"])


if __name__ == "__main__":
    unittest.main()
