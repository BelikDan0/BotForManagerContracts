import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from docx import Document
from pypdf import PdfReader

from src.integrations.company_card import CompanyDetails
from src.integrations.contract_documents import generate_contract_files
from src.integrations.contract_terms import ContractInputError, TERMS_EXAMPLE, parse_contract_terms
from src.models import AuditLog, Contract, ContractStatus, Direction, User, UserRole
from src.services.contracts import ContractService, draft_values


class Session:
    def __init__(self):
        self.scalar = AsyncMock()
        self.get = AsyncMock()
        self.flush = AsyncMock()
        self.added = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def add(self, entity):
        if entity.id is None:
            entity.id = len(self.added) + 1
        self.added.append(entity)


def setup_service(tmp_path):
    session = Session()
    settings = SimpleNamespace(contract_template_path=None, pdf_font_path=None, libreoffice_path=None)
    service = ContractService(SimpleNamespace(begin=lambda: session), settings)
    service.output_root = tmp_path
    return service, session


def cards():
    return (
        CompanyDetails(legal_entity_name="Учебный заказчик", inn="0012345673", address="Учебный адрес 1", signer_name="Учебный подписант"),
        CompanyDetails(legal_entity_name="Учебный исполнитель", inn="0012345680", address="Учебный адрес 2", signer_name="Учебный подписант 2"),
    )


def create_arguments():
    customer, executor = cards()
    return dict(request_id="a50c5ac7-3540-4320-97ab-697870c3672d", customer=customer,
                executor=executor, brand_id=None, new_brand="Учебный бренд", direction=Direction.TRAFFIC_JET,
                terms=parse_contract_terms(TERMS_EXAMPLE), template_signature="demo-v1")


@pytest.mark.parametrize("role", [None, UserRole.PM, UserRole.SALES, UserRole.DISABLED])
def test_brand_correction_requires_owner(tmp_path, role):
    service, session = setup_service(tmp_path)
    actor = User(id=1, telegram_id=42, role=role, is_active=True) if role else None

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=actor)):
            with pytest.raises(ContractInputError):
                await service.correct_customer_brand(42, inn="0012345673", expected_brand_id=1,
                                                     brand_id=None, new_brand="Исправленный учебный бренд")
            session.scalar.assert_not_awaited()
        assert any(isinstance(row, AuditLog) and row.result == "denied" for row in session.added)
    asyncio.run(run())


def test_brand_correction_updates_only_selected_project_and_records_audit(tmp_path):
    service, session = setup_service(tmp_path)
    owner = User(id=1, telegram_id=42, role=UserRole.OWNER, is_active=True)
    project = SimpleNamespace(id=7, brand_id=1)
    session.scalar.return_value = project

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=owner)):
            brand_id, name = await service.correct_customer_brand(
                42, inn="0012345673", expected_brand_id=1,
                brand_id=None, new_brand="Исправленный учебный бренд")
        assert project.brand_id == brand_id
        assert name == "Исправленный учебный бренд"
        assert any(isinstance(row, AuditLog) and row.action == "correct_project_brand"
                   and row.target_id == 7 for row in session.added)
    asyncio.run(run())


def test_brand_correction_rejects_stale_binding(tmp_path):
    service, session = setup_service(tmp_path)
    owner = User(id=1, telegram_id=42, role=UserRole.OWNER, is_active=True)
    project = SimpleNamespace(id=7, brand_id=2)
    session.scalar.return_value = project

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=owner)):
            with pytest.raises(ContractInputError, match="изменился"):
                await service.correct_customer_brand(42, inn="0012345673", expected_brand_id=1,
                                                     brand_id=None, new_brand="Учебный бренд")
        assert project.brand_id == 2
        assert not any(row.__class__.__name__ == "Brand" for row in session.added)
    asyncio.run(run())


@pytest.mark.parametrize("role", [None, UserRole.PM, UserRole.SALES, UserRole.DISABLED])
def test_only_owner_can_commit_draft(tmp_path, role):
    service, session = setup_service(tmp_path)
    actor = User(id=1, telegram_id=42, role=role, is_active=True) if role is not None else None

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=actor)), patch(
            "src.services.contracts.generate_contract_files"
        ) as generate:
            with pytest.raises(ContractInputError):
                await service.create(42, **create_arguments())
            session.scalar.assert_not_awaited()
            generate.assert_not_called()
        assert any(isinstance(row, AuditLog) and row.result == "denied" for row in session.added)

    asyncio.run(run())


def test_confirmed_request_is_created_once_and_snapshots_are_stored(tmp_path):
    service, session = setup_service(tmp_path)
    owner = User(id=1, telegram_id=42, role=UserRole.OWNER, is_active=True)
    session.scalar.side_effect = [None, None, None, None, None]

    def generate(values, directory, **kwargs):
        directory.mkdir(parents=True)
        paths = (directory / "draft.docx", directory / "draft.pdf")
        for path in paths:
            path.write_bytes(b"synthetic-document")
        return paths

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=owner)), patch(
            "src.services.contracts.generate_contract_files", side_effect=generate
        ) as generate_mock:
            key = await service.create(42, **create_arguments())
            contract = next(row for row in session.added if isinstance(row, Contract))
            assert contract.id == key
            assert contract.status == ContractStatus.DRAFT
            assert contract.terms_json["customer_snapshot"]["inn"] == "0012345673"
            assert contract.terms_json["render_values"]["contract.total_amount"] == "60000.00"
            session.scalar.side_effect = [contract]
            assert await service.create(42, **create_arguments()) == key
            assert generate_mock.call_count == 1
            assert sum(isinstance(row, Contract) for row in session.added) == 1
            assert any(isinstance(row, AuditLog) and row.reason == "idempotent_replay" for row in session.added)

    asyncio.run(run())


def test_failed_pdf_cleans_files_and_does_not_add_contract(tmp_path):
    service, session = setup_service(tmp_path)
    owner = User(id=1, telegram_id=42, role=UserRole.OWNER, is_active=True)
    session.scalar.side_effect = [None, None, None, None, None]

    def fail(values, directory, **kwargs):
        directory.mkdir(parents=True)
        (directory / "draft.docx").write_bytes(b"synthetic")
        raise ContractInputError("PDF unavailable")

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=owner)), patch(
            "src.services.contracts.generate_contract_files", side_effect=fail
        ):
            with pytest.raises(ContractInputError):
                await service.create(42, **create_arguments())
        assert not list(tmp_path.iterdir())
        assert not any(isinstance(row, Contract) for row in session.added)
        assert any(isinstance(row, AuditLog) and row.result == "failed" for row in session.added)

    asyncio.run(run())


def test_real_template_persists_confirmed_finance_in_contract_transaction(tmp_path):
    service, session = setup_service(tmp_path)
    owner = User(id=1, telegram_id=42, role=UserRole.OWNER, is_active=True)
    session.scalar.side_effect = [None, None, None, None, None]
    arguments = create_arguments()
    arguments["template_signature"] = "custom-signature"
    arguments["explicit_payment_schedule"] = [{
        "name": "Период", "amount": "60000.00", "due_date": "2026-12-05",
        "period_start": "2026-12-01", "period_end": "2026-12-31",
    }]
    def generate(values, directory, **kwargs):
        directory.mkdir(parents=True)
        paths = (directory / "draft.docx", directory / "draft.pdf")
        for path in paths:
            path.write_bytes(b"synthetic-document")
        return paths
    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=owner)), patch.object(
            service, "template_info", return_value=(tmp_path / "custom.docx", "custom-signature")
        ), patch.object(service, "template_profile", return_value=None), patch(
            "src.services.contracts.generate_contract_files", side_effect=generate
        ), patch("src.services.contracts.persist_financial_plan", new=AsyncMock()) as persist:
            key = await service.create(42, **arguments)
            contract = next(row for row in session.added if isinstance(row, Contract))
            persist.assert_awaited_once()
            assert persist.call_args.args[0] is session
            assert persist.call_args.args[1] is contract
            assert len(persist.call_args.args[2].payments) == 1
            assert contract.terms_json["financial_plan"][0]["due_date"] == "2026-12-05"
            session.scalar.side_effect = [contract]
            assert await service.create(42, **arguments) == key
            persist.assert_awaited_once()
    asyncio.run(run())


def test_draft_delivery_applies_sales_scope_and_draft_status(tmp_path):
    service, session = setup_service(tmp_path)
    sales = User(id=9, telegram_id=42, role=UserRole.SALES, is_active=True)
    session.scalar.return_value = None

    async def run():
        with patch("src.services.contracts.active_user_for_update", new=AsyncMock(return_value=sales)):
            with pytest.raises(ContractInputError):
                await service.draft_file(42, 999, "pdf")
        query = session.scalar.call_args.args[0]
        assert "assigned_sales_id" in str(query)
        assert ContractStatus.DRAFT in query.compile().params.values()
        assert 9 in query.compile().params.values()
        assert any(isinstance(row, AuditLog) and row.result == "denied" for row in session.added)

    asyncio.run(run())


def test_demo_word_and_pdf_include_same_validated_values(tmp_path):
    customer, executor = cards()
    values = draft_values(customer, executor, "Учебный бренд", Direction.TRAFFIC_JET, parse_contract_terms(TERMS_EXAMPLE))
    try:
        docx, pdf = generate_contract_files(values, tmp_path)
    except ContractInputError as error:
        if "PDF_FONT_PATH" in str(error):
            pytest.skip("Cyrillic font is not installed")
        raise
    word_text = "\n".join(paragraph.text for paragraph in Document(docx).paragraphs)
    pdf_text = "\n".join(page.extract_text() for page in PdfReader(pdf).pages)
    for text in (word_text, pdf_text):
        assert "УЧЕБНЫЙ ЧЕРНОВИК" in text
        assert "60000.00" in text
        assert "0012345673" in text
        assert "26-11/01" in text
