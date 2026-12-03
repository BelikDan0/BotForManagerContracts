"""Staff preparation, owner-confirmed publication and scoped draft delivery."""
from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
import shutil
import logging
from dataclasses import dataclass
from uuid import UUID, uuid4
from datetime import datetime, timezone

from sqlalchemy import select

from src.integrations.dialog_state import choice_pairs
from src.config import ENV_FILE
from src.integrations.company_card import CompanyDetails
from src.integrations.contract_documents import generate_contract_files
from src.integrations.contract_terms import ContractInputError, ContractTerms
from src.integrations.site_templates import SiteDetails, SITE_LABELS, SITE_PAYMENT_TERMS
from src.integrations.direct_templates import DirectDetails, DIRECT_PAYMENT_TERMS
from src.integrations.crm_templates import CrmDetails, CRM_PAYMENT_TERMS
from src.integrations.contract_validation import validate_parties
from src.integrations.seo_parties import seo_party_values
from src.integrations.contract_templates import (
    SeoDetails, validate_seo_card, GEO_PAYMENT_TERMS, GeoDetails, money_in_russian, russian_date,
    template_path, validate_template_terms, detect_template_profile,
)
from src.models import (
    AgencyLegalEntity, Brand, Contract, ContractStatus, Direction, DocType,
    Project, User, UserRole, DocumentRequest, DocumentRequestRevision, DocumentArchiveJob,
)
from src.services.access import active_user_for_update, visible_projects
from src.services.audit import add_audit
from src.integrations.financial_plan import build_financial_plan
from src.services.contract_finance import persist_financial_plan
from src.integrations.document_workflow import payload_digest, file_hash

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DraftFile:
    content: bytes
    version: int


def card_fields(card: CompanyDetails) -> dict:
    values = card.model_dump()
    values.pop("legal_entity_name")
    return values


def draft_values(customer: CompanyDetails, executor: CompanyDetails, brand: str,
                 direction: Direction, terms: ContractTerms) -> dict[str, str]:
    values = {
        "contract.number": terms.number,
        "contract.date": terms.agreement_date.strftime("%d.%m.%Y"),
        "contract.start_date": terms.start_date.strftime("%d.%m.%Y"),
        "contract.end_date": terms.end_date.strftime("%d.%m.%Y"),
        "contract.total_amount": format(terms.amount, ".2f"), "contract.currency": "RUB",
        "contract.subject": terms.services, "services.names": terms.services,
        "brand.name": brand, "terms.direction": direction.value,
        "terms.payment_terms": terms.payment_terms,
        "terms.billing_type": terms.billing_type,
        "terms.billing_label": "ежемесячно" if terms.billing_type == "monthly" else "разово",
    }
    for prefix, card in (("client", customer), ("executor", executor)):
        fields = card.model_dump(exclude_none=True)
        fields["name"] = fields.pop("legal_entity_name", "")
        fields.update(fields.pop("bank_details", {}) or {})
        for key in ("name", "inn", "kpp", "ogrn", "address", "signer_name", "signer_position",
                    "signer_basis", "phone", "email", "bank_name", "account", "correspondent_account", "bik"):
            values[f"{prefix}.{key}"] = fields.get(key) or ""
    return values


class ContractService:
    def __init__(self, sessions, settings):
        self.sessions = sessions
        self.settings = settings
        self.output_root = (ENV_FILE.parent / "storage/contracts").resolve()

    def template_info(self, kind: str | None = None) -> tuple[Path | None, str]:
        if kind is not None:
            template = template_path(kind)
            return template, f"{kind}-v1:" + sha256(template.read_bytes()).hexdigest()
        configured = self.settings.contract_template_path
        if not configured:
            return None, "demo-v1"
        template = Path(configured)
        template = template if template.is_absolute() else ENV_FILE.parent / template
        if not template.is_file() or template.suffix.lower() != ".docx":
            raise ContractInputError("Не найден DOCX-шаблон из CONTRACT_TEMPLATE_PATH.")
        return template, sha256(template.read_bytes()).hexdigest()

    def template_profile(self, kind: str | None = None) -> str | None:
        template, _ = self.template_info(kind)
        detected = detect_template_profile(template)
        if kind is not None and detected is not None and detected != kind:
            raise ContractInputError("Поля шаблона не соответствуют выбранному типу договора.")
        return detected or kind

    async def step(self, telegram_id: int, action: str, *, result: str = "success") -> bool:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            owner_only = action in {"create_draft_failed", "correct_project_brand_failed"}
            allowed = bool(actor and actor.role in ((UserRole.OWNER,) if owner_only else (UserRole.OWNER, UserRole.PM, UserRole.SALES)))
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="contract_workflow", target_id=None, action=action,
                      reason=("owner_workflow" if allowed else "owner_required") if owner_only else ("staff_preparation" if allowed else "staff_required"),
                      result=result if allowed else "denied")
        return allowed

    async def is_owner(self, telegram_id: int) -> bool:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            return bool(actor and actor.role == UserRole.OWNER)

    async def sales_choices(self, telegram_id: int, *, after=0) -> list[tuple[int, str]]:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            allowed = bool(actor and actor.role == UserRole.OWNER)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="users", target_id=None,
                      action="wizard_manager_choices", reason="owner_required", result="success" if allowed else "denied")
            if not allowed:
                return []
            return choice_pairs((await session.execute(select(User.telegram_id, User.full_name).where(
                User.role == UserRole.SALES, User.is_active, User.telegram_id > after,
            ).order_by(User.telegram_id).limit(9))).all())

    async def brands(self, telegram_id: int) -> list[tuple[int, str]]:
        if not await self.step(telegram_id, "list_brands"):
            raise ContractInputError("Создание договора доступно собственнику.")
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            if actor is None:
                raise ContractInputError("Доступ запрещён.")
            if actor.role != UserRole.OWNER:
                return []  # Staff type a brand; don't persist a directory of other clients in their FSM.
            return choice_pairs((await session.execute(select(Brand.id, Brand.name).order_by(Brand.id).limit(50))).all())

    async def customer_brand(self, telegram_id: int, inn: str) -> tuple[int, str] | None:
        if not await self.step(telegram_id, "lookup_customer_brand"):
            raise ContractInputError("Создание договора доступно собственнику.")
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            if actor is None:
                raise ContractInputError("Доступ запрещён.")
            row = (await session.execute(
                select(Brand.id, Brand.name).join(Project, Project.brand_id == Brand.id)
                .where(Project.inn == inn, Project.id.in_(visible_projects(actor).with_only_columns(Project.id)))
            )).first()
            return (row[0], row[1]) if row else None

    async def correct_customer_brand(
        self, telegram_id: int, *, inn: str, expected_brand_id: int,
        brand_id: int | None, new_brand: str | None,
    ) -> tuple[int, str]:
        """Explicit owner correction of one project's brand, not a brand rename."""
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                if actor is None or actor.role != UserRole.OWNER:
                    raise ContractInputError("Исправление бренда доступно собственнику.")
                project = await session.scalar(select(Project).where(Project.inn == inn).with_for_update())
                if project is None or project.brand_id != expected_brand_id:
                    raise ContractInputError("Бренд проекта изменился. Начните диалог заново, чтобы проверить актуальные данные.")
                if brand_id is not None:
                    brand = await session.get(Brand, brand_id)
                    if brand is None:
                        raise ContractInputError("Бренд не найден. Выберите существующий бренд заново.")
                else:
                    if not new_brand or not 1 <= len(new_brand.strip()) <= 255:
                        raise ContractInputError("Название бренда: от 1 до 255 символов.")
                    brand = Brand(name=new_brand.strip())
                    session.add(brand)
                    await session.flush()
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="brands", target_id=brand.id, action="create_brand",
                              reason="owner_confirmed_brand_correction", result="success")
                old_brand_id = project.brand_id
                project.brand_id = brand.id
                add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                          target_entity="projects", target_id=project.id, action="correct_project_brand",
                          reason=f"owner_confirmed:brand_id:{old_brand_id}->{brand.id}", result="success")
                result = (brand.id, brand.name)
            return result
        except Exception:
            await self.step(telegram_id, "correct_project_brand_failed", result="failed")
            raise

    async def create(
        self, telegram_id: int, *, request_id: str, customer: CompanyDetails,
        executor: CompanyDetails, brand_id: int | None, new_brand: str | None,
        direction: Direction, terms: ContractTerms, template_signature: str,
        template_kind: str | None = None, template_details: dict | None = None,
        explicit_payment_schedule: list[dict] | None = None,
        assigned_sales_telegram_id: int | None = None,
        approval_request_id: int | None = None, approval_revision: int | None = None,
    ) -> int:
        """A request is committed once; repeated confirmed callbacks return same ID."""
        request_key = f"contract_wizard:{UUID(request_id)}"
        directory = self.output_root / uuid4().hex
        committed = False
        try:
            async with self.sessions.begin() as session:
                # Serialize all creations by this owner, including duplicate callbacks.
                actor = await active_user_for_update(session, telegram_id)
                if actor is None or actor.role != UserRole.OWNER:
                    raise ContractInputError("Создание договора доступно собственнику.")
                approval = None
                if approval_request_id is not None:
                    approval = await session.get(DocumentRequest, approval_request_id, with_for_update=True)
                    if (approval is None or approval.kind != "create" or approval.revision != approval_revision
                            or approval.status not in {"pending", "approved"}):
                        raise ContractInputError("Заявка изменилась или уже возвращена. Откройте её заново.")
                    if approval.status == "approved":
                        add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="document_requests",
                                  target_id=approval.id, action="approve_contract_request", reason="idempotent_replay", result="success")
                        return approval.contract_id
                    actual = dict(request_id=request_id, customer=customer.model_dump(), executor=executor.model_dump(),
                                  brand_id=brand_id, new_brand=new_brand, direction=direction.value, terms=terms.serialize(),
                                  template_signature=template_signature, template_kind=template_kind, template_details=template_details,
                                  explicit_payment_schedule=explicit_payment_schedule, assigned_sales_telegram_id=assigned_sales_telegram_id)
                    if payload_digest(actual) != payload_digest(approval.payload):
                        raise ContractInputError("Условия отличаются от отправленной заявки. Требуется новое согласование.")
                    proposer = await session.get(User, approval.created_by)
                    if proposer is None or not proposer.is_active or proposer.role not in {UserRole.OWNER, UserRole.PM, UserRole.SALES}:
                        raise ContractInputError("Автор заявки больше не имеет доступа. Создание остановлено.")
                    current_project = await session.scalar(select(Project).where(Project.inn == customer.inn).with_for_update())
                    if proposer.role == UserRole.SALES and current_project and current_project.assigned_sales_id != proposer.id:
                        raise ContractInputError("Назначение проекта изменилось. Требуется новая заявка от ответственного сотрудника.")
                existing = await session.scalar(select(Contract).where(Contract.source_record_key == request_key))
                if existing is not None:
                    if approval is not None:
                        raise ContractInputError("Для этой анкеты договор уже существует. Проверьте историю заявки.")
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="contracts", target_id=existing.id,
                              action="create_draft", reason="idempotent_replay", result="success")
                    return existing.id
                template_profile = await asyncio.to_thread(self.template_profile, template_kind)
                for title, card in (("Заказчик", customer), ("Исполнитель", executor)):
                    missing = [label for key, label in (("legal_entity_name", "юрлицо"), ("inn", "ИНН"),
                               ("address", "адрес"), ("signer_name", "подписант")) if not getattr(card, key)]
                    if missing:
                        raise ContractInputError(title + ": не заполнены " + ", ".join(missing))
                if template_profile in {"geo", "seo", "crm", "direct", "site"}:
                    validate_seo_card(customer.model_dump(), customer=True, label=template_profile.upper())
                    validate_seo_card(executor.model_dump(), customer=False, label=template_profile.upper())
                validate_parties(customer, executor)
                validate_template_terms(template_profile, terms)
                geo_details = None
                if template_profile == "geo":
                    if not isinstance(template_details, dict) or set(template_details) != {"city", "customer_representative", "executor_representative", "queries"}:
                        raise ContractInputError("Заполните дополнительные данные GEO перед подтверждением.")
                    geo_details = GeoDetails(**template_details)
                    party_values = seo_party_values(customer.model_dump(), executor.model_dump(), geo_details, namespace="geo")
                seo_details = None
                if template_profile == "seo":
                    if (not isinstance(template_details, dict)
                            or not {"city", "region", "executor_representative", "sites", "queries"}.issubset(template_details)
                            or set(template_details) - {"city", "region", "executor_representative", "customer_reference", "customer_representative", "sites", "queries"}):
                        raise ContractInputError("Заполните дополнительные данные SEO перед подтверждением.")
                    seo_details = SeoDetails(**({"customer_reference": "именуемое"} | template_details))
                    party_values = seo_party_values(customer.model_dump(), executor.model_dump(), seo_details)
                crm_details = None
                if template_profile == "crm":
                    if not isinstance(template_details, dict) or set(template_details) != {"city", "customer_representative", "executor_representative", "court"}:
                        raise ContractInputError("Заполните дополнительные данные CRM перед подтверждением.")
                    crm_details = CrmDetails(**template_details)
                    party_values = crm_details.party_values(customer.model_dump(), executor.model_dump())
                direct_details = None
                if template_profile == "direct":
                    from src.integrations.direct_templates import DIRECT_LABELS
                    if not isinstance(template_details, dict) or set(template_details) != set(DIRECT_LABELS.values()):
                        raise ContractInputError("Заполните дополнительные данные Direct перед подтверждением.")
                    direct_details = DirectDetails(**template_details)
                    direct_details.validate_total(terms)
                    party_values = direct_details.party_values(customer.model_dump(), executor.model_dump())
                site_details = None
                if template_profile == "site":
                    if not isinstance(template_details, dict) or set(template_details) != set(SITE_LABELS.values()):
                        raise ContractInputError("Заполните дополнительные данные Site перед подтверждением.")
                    site_details = SiteDetails(**template_details)
                    site_details.validate_terms(terms)
                    party_values = site_details.party_values(customer.model_dump(), executor.model_dump())
                template, signature = await asyncio.to_thread(self.template_info, template_kind)
                if signature != template_signature:
                    raise ContractInputError("Шаблон изменился после проверки. Начните создание заново.")
                financial_plan = build_financial_plan(
                    terms, template_profile, details=template_details,
                    explicit_schedule=explicit_payment_schedule,
                ) if template is not None else None
                project = await session.scalar(select(Project).where(Project.inn == customer.inn).with_for_update())
                if project is not None:
                    # Never update existing project requisites as a side effect.
                    if brand_id != project.brand_id:
                        raise ContractInputError("Для этого ИНН уже существует проект. Выберите его бренд по ID; реквизиты проекта автоматически не изменяются.")
                if brand_id is not None:
                    brand = await session.get(Brand, brand_id)
                    if brand is None:
                        raise ContractInputError("Бренд с таким ID не найден.")
                else:
                    if not new_brand or not 1 <= len(new_brand.strip()) <= 255:
                        raise ContractInputError("Название нового бренда: от 1 до 255 символов.")
                    brand = Brand(name=new_brand.strip())
                    session.add(brand)
                    await session.flush()
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="brands", target_id=brand.id,
                              action="create_brand", reason="owner_confirmed", result="success")
                if project is None:
                    project = Project(brand_id=brand.id, legal_entity_name=customer.legal_entity_name,
                                      **card_fields(customer))
                    session.add(project)
                    await session.flush()
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="projects", target_id=project.id,
                              action="create_project", reason="owner_confirmed_requisites", result="success")
                if assigned_sales_telegram_id is not None:
                    manager = await session.scalar(select(User).where(
                        User.telegram_id == assigned_sales_telegram_id, User.role == UserRole.SALES, User.is_active,
                    ).with_for_update())
                    if manager is None:
                        raise ContractInputError("Выбранный менеджер больше недоступен. Выберите сотрудника заново.")
                    project.assigned_sales_id = manager.id
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="projects",
                              target_id=project.id, action="assign_sales", reason="owner_confirmed_wizard", result="success")
                duplicate = await session.scalar(select(Contract.id).where(
                    Contract.project_id == project.id, Contract.contract_number == terms.number,
                ))
                if duplicate:
                    raise ContractInputError(
                        f"У этой компании уже есть договор № {terms.number}. Скачать: /draft {duplicate}. "
                        "Для GEO, SEO, CRM, Direct и Site можно создать отдельные договоры для той же компании, "
                        "указав каждому свой номер. Нажмите «Исправить условия» и измените поле «Номер». "
                        "Новый договор не создан."
                    )
                agency = await session.scalar(select(AgencyLegalEntity).where(AgencyLegalEntity.inn == executor.inn))
                if agency is None:
                    same_name = await session.scalar(select(AgencyLegalEntity.id).where(AgencyLegalEntity.name == executor.legal_entity_name))
                    if same_name:
                        raise ContractInputError("Название исполнителя уже связано с другим ИНН. Проверьте реквизиты.")
                    agency = AgencyLegalEntity(name=executor.legal_entity_name, **card_fields(executor))
                    session.add(agency)
                    await session.flush()
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                              target_entity="agency_legal_entities", target_id=agency.id,
                              action="create_executor", reason="owner_confirmed_requisites", result="success")
                values = draft_values(customer, executor, brand.name, direction, terms)
                if geo_details is not None:
                    values.update(geo_details.values())
                    values.update(party_values)
                    values.update({"contract.date_long": russian_date(terms.agreement_date),
                                   "contract.amount_full": money_in_russian(terms.amount),
                                   "terms.payment_terms": GEO_PAYMENT_TERMS})
                if seo_details is not None:
                    values.update(seo_details.values())
                    values.update(party_values)
                    values.update({"contract.date_long": russian_date(terms.agreement_date),
                                   "contract.amount_full": money_in_russian(terms.amount)})
                if crm_details is not None:
                    values.update(crm_details.values())
                    values.update(party_values)
                    values.update({"contract.date_long": russian_date(terms.agreement_date),
                                   "contract.start_date_long": russian_date(terms.start_date),
                                   "contract.end_date_long": russian_date(terms.end_date),
                                   "contract.amount_full": money_in_russian(terms.amount),
                                   "contract.amount_numeric": format(terms.amount, ",.2f").replace(",", " ").replace(".", ",") + " ₽",
                                   "terms.payment_terms": CRM_PAYMENT_TERMS})
                if direct_details is not None:
                    values.update(direct_details.values())
                    values.update(party_values)
                    values.update({"contract.date_long": russian_date(terms.agreement_date),
                                   "terms.payment_terms": DIRECT_PAYMENT_TERMS})
                if site_details is not None:
                    values.update(site_details.values(terms))
                    values.update(party_values)
                    values.update({"contract.date_long": russian_date(terms.agreement_date),
                                   "terms.payment_terms": SITE_PAYMENT_TERMS})
                docx, pdf = await asyncio.to_thread(
                    generate_contract_files, values, directory, template=template,
                    font_path=self.settings.pdf_font_path, libreoffice_path=self.settings.libreoffice_path,
                )
                contract = Contract(
                    project_id=project.id, executor_legal_entity_id=agency.id,
                    contract_number=terms.number, version=1, doc_type=DocType.CONTRACT,
                    status=ContractStatus.DRAFT, total_amount=terms.amount, currency="RUB",
                    subject=terms.services, agreement_date=terms.agreement_date,
                    start_date=terms.start_date, end_date=terms.end_date, created_by=actor.id,
                    file_docx_path=str(docx), file_pdf_path=str(pdf),
                    template_name=template.name if template else "demo-v1",
                    source_system="contract_wizard", source_record_key=request_key,
                    terms_json={"direction": direction.value, "payment_terms": values["terms.payment_terms"],
                                "billing_type": terms.billing_type, "confirmed_by": actor.id,
                                "explicit_payment_schedule": explicit_payment_schedule,
                                "financial_plan": [payment.serialize() for payment in financial_plan.payments] if financial_plan else [],
                                "template_kind": template_kind, "template_profile": template_profile, "template_details": template_details,
                                "template_signature": signature, "demo": template is None,
                                **({"direct_pricing": direct_details.pricing_snapshot()} if direct_details is not None else {}),
                                **({"site_payment_plan": site_details.payment_snapshot(terms)} if site_details is not None else {}),
                                "customer_snapshot": customer.model_dump(),
                                "executor_snapshot": executor.model_dump(), "render_values": values},
                )
                session.add(contract)
                await session.flush()
                contract_id = contract.id
                if approval is not None:
                    approval.status, approval.contract_id, approval.project_id = "approved", contract.id, project.id
                    approval.reviewed_by, approval.reviewed_at, approval.review_comment = actor.id, datetime.now(timezone.utc), None
                    revision_record = await session.get(DocumentRequestRevision, (approval.id, approval.revision))
                    if revision_record is None:
                        raise ContractInputError("История редакции заявки недоступна. Создание остановлено.")
                    revision_record.status, revision_record.reviewed_by, revision_record.reviewed_at = "approved", actor.id, approval.reviewed_at
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="document_requests",
                              target_id=approval.id, action="approve_contract_request",
                              reason=f"revision={approval.revision};contract_id={contract.id}", result="success")
                if template is not None:
                    for kind, path in (("draft_docx", docx), ("draft_pdf", pdf)):
                        session.add(DocumentArchiveJob(job_key=f"contract:{contract.id}:v{contract.version}:{kind}",
                            contract_id=contract.id, kind=kind, file_path=str(path), file_sha256=await asyncio.to_thread(file_hash, path),
                            status="pending", attempts=0))
                if financial_plan is not None:
                    await persist_financial_plan(session, contract, financial_plan, direction=direction,
                                                 actor=actor, telegram_id=telegram_id)
                add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                          target_entity="contracts", target_id=contract.id,
                          action="create_draft", reason="owner_confirmed_demo" if template is None else "owner_confirmed_template",
                          result="success")
            committed = True
            logger.info("Contract draft created contract_id=%s mode=%s", contract_id, "demo" if template is None else "template")
            return contract_id
        except Exception as error:
            logger.info("Contract draft creation failed exception=%s", type(error).__name__)
            await self.step(telegram_id, "create_draft_failed", result="failed")
            raise
        finally:
            if not committed and directory.exists():
                await asyncio.to_thread(shutil.rmtree, directory, True)

    async def list_drafts(self, telegram_id: int) -> list[tuple[int, str, int]]:
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            rows = []
            if actor is not None:
                rows = list((await session.execute(select(
                    Contract.id, Contract.contract_number, Contract.version,
                ).where(
                    Contract.status == ContractStatus.DRAFT,
                    Contract.project_id.in_(visible_projects(actor).with_only_columns(Project.id)),
                ).order_by(Contract.id.desc()).limit(20))).all())
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="contracts", target_id=None, action="list_drafts",
                      reason="scoped_query" if actor is not None else "insufficient_access",
                      result="success" if actor is not None else "denied")
        if actor is None:
            raise ContractInputError("Доступ запрещён.")
        return rows

    async def draft_file(self, telegram_id: int, contract_id: int, extension: str) -> DraftFile:
        if extension not in ("docx", "pdf"):
            raise ContractInputError("Неизвестный формат.")
        async with self.sessions.begin() as session:
            actor = await active_user_for_update(session, telegram_id)
            contract = None
            if actor is not None:
                contract = await session.scalar(select(Contract).where(
                    Contract.id == contract_id, Contract.status == ContractStatus.DRAFT,
                    Contract.project_id.in_(visible_projects(actor).with_only_columns(Project.id)),
                ))
            allowed = contract is not None
            reason, result = ("draft_only", "success") if allowed else ("not_found_or_forbidden", "denied")
            if allowed:
                stored = contract.file_docx_path if extension == "docx" else contract.file_pdf_path
                path = Path(stored).resolve() if stored else None
                if path is None or not path.is_relative_to(self.output_root) or not path.is_file():
                    allowed = False
                    reason, result = "file_missing", "failed"
                else:
                    try:
                        content = await asyncio.to_thread(path.read_bytes)
                        version = contract.version
                    except OSError:
                        allowed = False
                        reason, result = "file_read_failed", "failed"
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="contracts", target_id=contract_id, action="download_draft",
                      reason=reason, result=result)
        if not allowed:
            raise ContractInputError("Черновик не найден или доступ запрещён.")
        return DraftFile(content, version)
